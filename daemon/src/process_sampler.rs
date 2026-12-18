//! Provides a read-only Linux `/proc` sampler for PLL-STATUS-001 process snapshots.
//!
//! The API returns owned process identities, ownership IDs, command names, CPU percentages, nice
//! values, and resident memory. Targeted thread observations include nice values and optional
//! affinity and I/O priority, including the default class, after ownership and lifetime checks.
//! Session recovery can read
//! one bounded inherited game marker after rechecking process identity and ownership; other
//! environment entries stay outside the API data.
//!
//! # Boundaries
//!
//! The sampler reads `/proc` and host accounting units, keeps CPU baselines between calls, and
//! limits its effects to reads and in-memory state. The daemon controls the sampling cadence.

use crate::{
    cpu_list::{format_cpu_ranges, normalize_cpu_ranges, parse_cpu_ranges},
    hardware::GpuProcessSample,
    probalance::ProBalanceStatus,
    process_policy::{EffectivePolicy, IoPriority, NicePolicy},
};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, HashMap};
use std::fs::{self, File};
use std::io::{self, BufRead, BufReader, Read};
use std::path::{Path, PathBuf};
use std::time::Instant;

const MAX_PROC_FILE_BYTES: u64 = 65_536;
const MAX_ARG0_BYTES: u64 = 4096;
const MAX_BASENAME_BYTES: usize = 1024;
const MAX_ENVIRONMENT_BYTES: u64 = 1024 * 1024;
/// Task entries examined per thread group per scan, so one huge group cannot stall the poller.
const MAX_GROUP_TASKS: usize = 512;
const GAME_MARKER: &[u8] = b"PROCESS_LASSO_GAME_SESSION=";

/// PID and kernel start ticks distinguish a process lifetime within one boot (PLL-STATUS-001).
#[derive(Clone, Copy, Debug, Deserialize, Eq, Hash, PartialEq, Serialize)]
pub struct ProcessIdentity {
    pub pid: u32,
    pub start_time_ticks: u64,
}

/// Detached process metrics; UIDs are real, effective, saved, then filesystem (Linux order).
#[derive(Clone, Debug, Serialize)]
pub struct ProcessSample {
    #[serde(flatten)]
    pub identity: ProcessIdentity,
    pub parent_pid: u32,
    pub comm: String,
    /// The executable basename when available and meaningfully different from comm.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub name: Option<String>,
    /// Policy proposed from shared settings for an eligible process lifetime.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub planned_policy: Option<EffectivePolicy>,
    /// Canonical CPU set covering the process and every readable thread in its thread group: the
    /// union of the leader's mask and each task's mask. Missing or malformed CPU lists are
    /// omitted (PLL-STATUS-001).
    #[serde(skip_serializing_if = "Option::is_none")]
    pub current_affinity: Option<String>,
    /// Distinct CPU sets observed across this thread group, present only when its threads differ.
    /// Uniform, single-threaded, and unreadable groups omit the field (PLL-STATUS-001).
    #[serde(skip_serializing_if = "Option::is_none")]
    pub affinity_variants: Option<u16>,
    /// Linux I/O class and level observed on the process leader, absent when the read fails or a
    /// test proc root stands in for `/proc`. Class 0 means no explicit I/O priority (PLL-STATUS-001).
    #[serde(skip_serializing_if = "Option::is_none")]
    pub current_ionice: Option<(u8, u8)>,
    /// Explicit saved exact-name affinity, retained even while a temporary manual rule suppresses
    /// it from `planned_policy`.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub always_affinity: Option<String>,
    /// Explicit saved exact-name nice policy, retained even while a temporary manual rule suppresses
    /// it from `planned_policy`.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub always_nice: Option<NicePolicy>,
    /// Explicit saved exact-name I/O priority rule, retained even while a temporary manual rule
    /// suppresses it from `planned_policy`.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub always_ionice: Option<IoPriority>,
    /// Whether this eligible owner is a verified session member with this exact process lifetime
    /// (PLL-STATUS-001).
    #[serde(skip_serializing_if = "std::ops::Not::not")]
    pub in_game: bool,
    pub uids: [u32; 4],
    /// Internal process state used to exclude zombies from session membership; omitted on the wire.
    #[serde(skip)]
    pub is_zombie: bool,
    pub nice: i32,
    /// Observed leader-only temporary nice state; absent without corroborated journal ownership.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub probalance_status: Option<ProBalanceStatus>,
    /// Resident bytes from stat RSS pages and the host page size.
    pub mem_rss: u64,
    /// One fully occupied core is 100%; a new identity starts at zero.
    pub cpu_percent: f64,
    /// GPU shader utilization and framebuffer bytes are absent when no valid reading was available.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub gpu_percent: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub gpu_memory_used: Option<u64>,
}

/// Public task metrics for an expanded process. CPU time is cumulative per TID lifetime.
#[derive(Debug, Serialize)]
pub struct ThreadSample {
    pub tid: u32,
    pub start_time_ticks: u64,
    pub comm: String,
    pub cpu_seconds: f64,
    pub nice: i32,
    pub affinity: Option<String>,
    pub ionice: Option<(u8, u8)>,
}

/// One same-owner thread's boot-local identity, nice value, and optional observed controls.
///
/// `identity.pid` is the thread ID. Affinity is a sorted, merged list of inclusive CPU ranges;
/// I/O priority is the Linux class and level, including default class `(0, 0)`. Each optional
/// field is absent when its value is unavailable or cannot be parsed, independently of the other
/// control field.
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct ThreadObservation {
    pub identity: ProcessIdentity,
    pub nice: i32,
    pub affinity: Option<Vec<(u16, u16)>>,
    pub ionice: Option<(u8, u8)>,
}

/// Targeted observations for one verified process lifetime.
///
/// `complete` is true when every task entry was examined and its thread identity and ownership were
/// validated within the budget. Optional control values may still be absent. Partial results
/// preserve valid observations, while false completeness leaves unseen or unread threads unresolved
/// for callers evaluating ownership.
#[derive(Clone, Debug, Default, Eq, PartialEq)]
pub struct OwnedThreads {
    pub observations: Vec<ThreadObservation>,
    pub complete: bool,
}

struct ProcessBaseline {
    cpu_sample_seconds: Option<f64>,
    cpu_contiguous: bool,
    ticks: u64,
    at: Instant,
    comm: String,
    name: Option<String>,
}

/// A resumed directory walk tied to one verified owner and leader lifetime.
pub struct OwnedThreadCursor {
    identity: ProcessIdentity,
    uid: u32,
    entries: std::iter::Peekable<fs::ReadDir>,
    paged: bool,
}

/// Owns CPU and process-name baselines; callers schedule calls at the configured monitor cadence.
pub struct LinuxProcessSampler {
    proc_root: PathBuf,
    ticks_per_second: u64,
    page_size: u64,
    previous: HashMap<ProcessIdentity, ProcessBaseline>,
}

/// Parsed stat fields needed for identity, metrics, and cross-read validation.
struct ProcessStat {
    identity: ProcessIdentity,
    parent_pid: u32,
    comm: String,
    cpu_ticks: u64,
    nice: i32,
    rss_pages: u64,
    is_zombie: bool,
}

impl LinuxProcessSampler {
    /// Initialize `/proc` sampling from the host's clock-tick and page-size units.
    pub fn system() -> io::Result<Self> {
        // sysconf has no pointer arguments or process state mutation.
        let ticks = unsafe { libc::sysconf(libc::_SC_CLK_TCK) };
        let page_size = unsafe { libc::sysconf(libc::_SC_PAGESIZE) };
        if ticks <= 0 || page_size <= 0 {
            return Err(io::Error::other("invalid host process accounting units"));
        }
        Ok(Self {
            proc_root: PathBuf::from("/proc"),
            ticks_per_second: ticks as u64,
            page_size: page_size as u64,
            previous: HashMap::new(),
        })
    }

    /// Enumerate `/proc` once and return owned records; enumeration failure retains prior baselines.
    pub fn sample(&mut self) -> io::Result<Vec<ProcessSample>> {
        self.sample_at(Instant::now(), None)
    }

    /// Run the single process scan and join a driver sample taken after the previous scan.
    ///
    /// A PID must span both successful scans with the same kernel start time. Unmatched
    /// or zombie processes retain absent GPU fields.
    pub fn sample_with_gpu(
        &mut self,
        gpu: &BTreeMap<u32, GpuProcessSample>,
    ) -> io::Result<Vec<ProcessSample>> {
        self.sample_at(Instant::now(), Some(gpu))
    }

    /// Valid monotonic CPU interval for this scan's exact lifetime (PLL-STATUS-001).
    pub fn cpu_sample_seconds(&self, identity: ProcessIdentity) -> Option<f64> {
        self.previous.get(&identity)?.cpu_sample_seconds
    }

    /// Break CPU continuity after a failed scan while preserving published metrics semantics.
    pub fn invalidate_cpu_intervals(&mut self) {
        for baseline in self.previous.values_mut() {
            baseline.cpu_contiguous = false;
        }
    }

    /// Read a live PID identity only when all four Linux UIDs match the requested owner.
    pub fn owned_live_identity(&self, pid: u32, uid: u32) -> Option<ProcessIdentity> {
        let (stat, uids, _) = read_process(&self.proc_root.join(pid.to_string()), pid)?;
        (uids == [uid; 4] && !stat.is_zombie).then_some(stat.identity)
    }

    /// Read only the requested task directory, without changing policy cursors or CPU baselines.
    /// Reject a changed leader, and mark churn or a full reply as a partial snapshot.
    pub fn thread_samples(
        &self,
        identity: ProcessIdentity,
        uid: u32,
        mut bytes: usize,
    ) -> io::Result<(Vec<ThreadSample>, bool)> {
        let verify = || {
            if self.owned_live_identity(identity.pid, uid) != Some(identity) {
                return Err(io::Error::other("thread group changed"));
            }
            Ok(())
        };
        verify()?;
        let tasks = self.proc_root.join(identity.pid.to_string()).join("task");
        let mut rows = Vec::new();
        let mut complete = true;
        // Even unreadable entries consume work. Bound the walk by the reply capacity.
        let max_entries = bytes / std::mem::size_of::<ThreadSample>();
        for (index, entry) in fs::read_dir(tasks)?.enumerate() {
            if index >= max_entries {
                complete = false;
                break;
            }
            let row = entry.ok().and_then(|entry| {
                let tid = entry.file_name().to_str()?.parse::<u32>().ok()?;
                let (stat, uids, status) = read_process(&entry.path(), tid)?;
                if stat.is_zombie || uids != [uid; 4] {
                    return None;
                }
                let ionice = observe_ionice(&self.proc_root, tid);
                let after = parse_stat(&read_proc_file(&entry.path().join("stat")).ok()?, tid)?;
                if after.identity != stat.identity || after.is_zombie {
                    return None;
                }
                Some(ThreadSample {
                    tid,
                    start_time_ticks: stat.identity.start_time_ticks,
                    comm: stat.comm,
                    cpu_seconds: stat.cpu_ticks as f64 / self.ticks_per_second as f64,
                    nice: stat.nice,
                    affinity: parse_affinity(&status).map(|ranges| format_cpu_ranges(&ranges)),
                    ionice,
                })
            });
            let Some(row) = row else {
                complete = false;
                continue;
            };
            let size = serde_json::to_vec(&row)?.len() + 1;
            let Some(remaining) = bytes.checked_sub(size) else {
                complete = false;
                break;
            };
            bytes = remaining;
            rows.push(row);
        }
        verify()?;
        rows.sort_unstable_by_key(|row| row.tid);
        Ok((rows, complete))
    }

    /// Read targeted control observations for one same-owner leader lifetime (PLL-STATUS-001).
    ///
    /// The scan examines at most `budget` task entries, rechecking the leader and each thread's
    /// lifetime and all four UIDs around reads. Authorization mismatch returns an incomplete empty
    /// result. Per-entry failures mark the result incomplete while preserving valid observations;
    /// failure to enumerate the task directory is returned as an I/O error. Missing or malformed
    /// affinity and I/O-priority values remain independently absent in each observation.
    pub fn owned_threads(
        &self,
        identity: ProcessIdentity,
        uid: u32,
        budget: usize,
    ) -> io::Result<OwnedThreads> {
        self.owned_thread_page(identity, uid, budget, &mut None)
    }

    /// Resume bounded observation of a large thread group without revisiting its prefix.
    ///
    /// A resumed walk does not prove which earlier threads still exist. Only a single successful
    /// page covering the directory marks its result complete for absence-based recovery pruning.
    pub fn owned_thread_page(
        &self,
        identity: ProcessIdentity,
        uid: u32,
        budget: usize,
        cursor: &mut Option<OwnedThreadCursor>,
    ) -> io::Result<OwnedThreads> {
        if self.owned_live_identity(identity.pid, uid) != Some(identity) {
            *cursor = None;
            return Ok(OwnedThreads::default());
        }
        if budget == 0 {
            return Ok(OwnedThreads::default());
        }
        if cursor
            .as_ref()
            .is_none_or(|scan| scan.identity != identity || scan.uid != uid)
        {
            *cursor = None;
            let tasks = self.proc_root.join(identity.pid.to_string()).join("task");
            *cursor = Some(OwnedThreadCursor {
                identity,
                uid,
                entries: fs::read_dir(tasks)?.peekable(),
                paged: false,
            });
        }
        let scan = cursor.as_mut().unwrap();
        let mut result = OwnedThreads {
            observations: Vec::new(),
            complete: !scan.paged,
        };
        for entry in scan.entries.by_ref().take(budget) {
            let Ok(entry) = entry else {
                result.complete = false;
                continue;
            };
            let tid = entry
                .file_name()
                .to_str()
                .and_then(|name| {
                    (!name.is_empty() && name.bytes().all(|byte| byte.is_ascii_digit()))
                        .then(|| name.parse::<u32>().ok())
                        .flatten()
                })
                .filter(|&tid| tid > 0);
            let observation = tid.and_then(|tid| {
                if self.owned_live_identity(identity.pid, uid) != Some(identity) {
                    return None;
                }
                let directory = entry.path();
                let before = parse_stat(&read_proc_file(&directory.join("stat")).ok()?, tid)?;
                let status = read_proc_file(&directory.join("status")).ok()?;
                if before.is_zombie || parse_status(&status, tid)? != [uid; 4] {
                    return None;
                }
                let affinity = parse_affinity(&status);
                let ionice = observe_ionice(&self.proc_root, tid);
                let (after, uids, _) = read_process(&directory, tid)?;
                if before.identity != after.identity
                    || uids != [uid; 4]
                    || after.is_zombie
                    || self.owned_live_identity(identity.pid, uid) != Some(identity)
                {
                    return None;
                }
                Some(ThreadObservation {
                    identity: after.identity,
                    nice: after.nice,
                    affinity,
                    ionice,
                })
            });
            match observation {
                Some(observation) => result.observations.push(observation),
                None => result.complete = false,
            }
        }
        if self.owned_live_identity(identity.pid, uid) != Some(identity) {
            *cursor = None;
            return Ok(OwnedThreads::default());
        }
        if scan.entries.peek().is_some() {
            scan.paged = true;
            result.complete = false;
        } else {
            *cursor = None;
        }
        result
            .observations
            .sort_unstable_by_key(|item| item.identity.pid);
        Ok(result)
    }

    /// Retain debt unless the selected thread is confirmed gone, reused or no longer owned.
    pub fn thread_may_still_be_live(
        &self,
        leader: ProcessIdentity,
        thread: ProcessIdentity,
        uid: u32,
    ) -> bool {
        if self.owned_live_identity(leader.pid, uid) != Some(leader) {
            return true;
        }
        let directory = self
            .proc_root
            .join(leader.pid.to_string())
            .join("task")
            .join(thread.pid.to_string());
        let may_live = match read_process(&directory, thread.pid) {
            Some((stat, uids, _)) => stat.identity == thread && uids == [uid; 4] && !stat.is_zombie,
            None => {
                !matches!(fs::metadata(directory), Err(err) if err.kind() == io::ErrorKind::NotFound)
            }
        };
        may_live || self.owned_live_identity(leader.pid, uid) != Some(leader)
    }

    /// Preserve a known lifetime when one scan omitted it and its exit cannot be confirmed.
    pub fn may_still_be_live(&self, identity: ProcessIdentity, uid: u32) -> bool {
        let path = self.proc_root.join(identity.pid.to_string());
        match read_process(&path, identity.pid) {
            Some((stat, uids, _)) => {
                stat.identity == identity && uids == [uid; 4] && !stat.is_zombie
            }
            None => {
                !matches!(fs::metadata(path), Err(err) if err.kind() == io::ErrorKind::NotFound)
            }
        }
    }

    /// Read the bounded inherited game marker after checking owner and lifetime before and after.
    ///
    /// The result is only the marker value; unrelated environment entries are not returned.
    pub fn game_marker(&self, sample: &ProcessSample) -> Option<String> {
        let ProcessIdentity { pid, .. } = sample.identity;
        let owner = sample.uids[0];
        if sample.is_zombie || self.owned_live_identity(pid, owner) != Some(sample.identity) {
            return None;
        }
        let environ = self.proc_root.join(pid.to_string()).join("environ");
        let bytes = read_proc_bytes(&environ, MAX_ENVIRONMENT_BYTES).ok()?;
        if self.owned_live_identity(pid, owner) != Some(sample.identity) {
            return None;
        }
        let suffix = bytes
            .split(|&byte| byte == 0)
            .find_map(|entry| entry.strip_prefix(GAME_MARKER))?;
        if suffix.is_empty() || suffix.len() > 128 {
            return None;
        }
        std::str::from_utf8(suffix).ok().map(str::to_owned)
    }

    /// Scan process leaders and capture their status alongside identity-checked metrics.
    ///
    /// The leader's status supplies its CPU mask and the thread count; groups reporting more than
    /// one thread contribute each readable task's mask, so `current_affinity` covers the whole
    /// thread group. Malformed affinity leaves the process sample available with that field
    /// omitted. `now` and `gpu` supply deterministic accounting time and optional driver
    /// observations for fixture checks.
    fn sample_at(
        &mut self,
        now: Instant,
        gpu: Option<&BTreeMap<u32, GpuProcessSample>>,
    ) -> io::Result<Vec<ProcessSample>> {
        let entries = fs::read_dir(&self.proc_root)?;
        let mut samples = Vec::new();
        let mut next = HashMap::new();
        for entry in entries {
            let entry = entry?;
            let name = entry.file_name();
            let Some(name) = name.to_str() else { continue };
            if name.is_empty() || !name.bytes().all(|byte| byte.is_ascii_digit()) {
                continue;
            }
            let Ok(pid) = name.parse::<u32>() else {
                continue;
            };
            if pid == 0 {
                continue;
            }
            let Some((stat, uids, status)) = read_process(&entry.path(), pid) else {
                continue;
            };
            let Some(mem_rss) = stat.rss_pages.checked_mul(self.page_size) else {
                continue;
            };
            let previous = self.previous.get(&stat.identity);
            let cpu_sample_seconds = previous.and_then(|old| {
                let elapsed = now.checked_duration_since(old.at)?.as_secs_f64();
                (old.cpu_contiguous && elapsed > 0.0 && stat.cpu_ticks >= old.ticks)
                    .then_some(elapsed)
            });
            let cpu_percent = previous.map_or(0.0, |old| {
                let elapsed = now
                    .checked_duration_since(old.at)
                    .map_or(0.0, |d| d.as_secs_f64());
                match stat.cpu_ticks.checked_sub(old.ticks) {
                    Some(delta) if elapsed > 0.0 => {
                        delta as f64 / self.ticks_per_second as f64 / elapsed * 100.0
                    }
                    _ => 0.0,
                }
            });
            let gpu = gpu
                .and_then(|samples| samples.get(&pid))
                .filter(|_| !stat.is_zombie && previous.is_some())
                .copied()
                .unwrap_or_default();
            let name = match previous {
                Some(old) if old.comm == stat.comm => old.name.clone(),
                _ if !stat.is_zombie => process_basename(&entry.path(), &stat),
                _ => None,
            };
            let (current_affinity, affinity_variants) =
                group_affinity(&self.proc_root, pid, &status);
            next.insert(
                stat.identity,
                ProcessBaseline {
                    cpu_sample_seconds,
                    cpu_contiguous: true,
                    ticks: stat.cpu_ticks,
                    at: now,
                    comm: stat.comm.clone(),
                    name: name.clone(),
                },
            );
            samples.push(ProcessSample {
                identity: stat.identity,
                parent_pid: stat.parent_pid,
                comm: stat.comm,
                name,
                planned_policy: None,
                current_affinity,
                affinity_variants,
                current_ionice: observe_ionice(&self.proc_root, pid),
                always_affinity: None,
                always_nice: None,
                always_ionice: None,
                in_game: false,
                uids,
                is_zombie: stat.is_zombie,
                nice: stat.nice,
                probalance_status: None,
                mem_rss,
                cpu_percent,
                gpu_percent: gpu.utilization,
                gpu_memory_used: gpu.memory_used,
            });
        }
        samples.sort_unstable_by_key(|sample| sample.identity.pid);
        self.previous = next;
        Ok(samples)
    }
}

/// Derive a Wine or truncated executable name from bounded argv[0] and discard its path.
fn process_basename(directory: &Path, stat: &ProcessStat) -> Option<String> {
    let file = File::open(directory.join("cmdline")).ok()?;
    let mut first = Vec::new();
    BufReader::with_capacity(256, file)
        .take(MAX_ARG0_BYTES + 1)
        .read_until(0, &mut first)
        .ok()?;
    if first.pop() != Some(0) || first.len() as u64 > MAX_ARG0_BYTES {
        return None;
    }
    let argument = std::str::from_utf8(&first).ok()?;
    let name = if argument.contains('\\') && argument.to_ascii_lowercase().ends_with(".exe") {
        argument.rsplit(['/', '\\']).next()?
    } else if stat.comm.len() >= 15 {
        let basename = argument.rsplit('/').next()?;
        if basename.len() <= 15 {
            return None;
        }
        basename
    } else {
        return None;
    };
    if name.is_empty()
        || name.len() > MAX_BASENAME_BYTES
        || name == stat.comm
        || name.chars().any(char::is_control)
    {
        return None;
    }
    let observed = parse_stat(
        &read_proc_file(&directory.join("stat")).ok()?,
        stat.identity.pid,
    )?;
    (observed.identity == stat.identity && observed.comm == stat.comm).then(|| name.to_owned())
}

/// Bound `/proc` pseudo-file reads; oversized or unreadable per-process data is skipped by callers.
fn read_proc_file(path: &Path) -> io::Result<Vec<u8>> {
    read_proc_bytes(path, MAX_PROC_FILE_BYTES)
}

fn read_proc_bytes(path: &Path, limit: u64) -> io::Result<Vec<u8>> {
    let mut bytes = Vec::new();
    File::open(path)?.take(limit + 1).read_to_end(&mut bytes)?;
    if bytes.len() as u64 > limit {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "oversized proc record",
        ));
    }
    Ok(bytes)
}

/// Read one bounded status record and return it with stat data bracketed by identity checks.
///
/// UIDs and optional leader affinity are parsed from the same status bytes (PLL-STATUS-001).
fn read_process(directory: &Path, pid: u32) -> Option<(ProcessStat, [u32; 4], Vec<u8>)> {
    let before = parse_stat(&read_proc_file(&directory.join("stat")).ok()?, pid)?;
    let status = read_proc_file(&directory.join("status")).ok()?;
    let uids = parse_status(&status, pid)?;
    let after = parse_stat(&read_proc_file(&directory.join("stat")).ok()?, pid)?;
    if before.identity != after.identity || after.cpu_ticks < before.cpu_ticks {
        return None;
    }
    Some((after, uids, status))
}

/// Parse Linux stat fields after the final ')' because comm may contain spaces and parentheses.
fn parse_stat(bytes: &[u8], pid: u32) -> Option<ProcessStat> {
    let text = String::from_utf8_lossy(bytes);
    let (prefix, fields) = text.rsplit_once(')')?;
    let (observed_pid, comm) = prefix.split_once(" (")?;
    if observed_pid.parse::<u32>().ok()? != pid {
        return None;
    }
    let fields: Vec<&str> = fields.split_whitespace().collect();
    let cpu_ticks = fields
        .get(11)?
        .parse::<u64>()
        .ok()?
        .checked_add(fields.get(12)?.parse::<u64>().ok()?)?;
    Some(ProcessStat {
        identity: ProcessIdentity {
            pid,
            start_time_ticks: fields.get(19)?.parse().ok()?,
        },
        parent_pid: fields.get(1)?.parse().ok()?,
        comm: comm.to_owned(),
        cpu_ticks,
        nice: fields.get(16)?.parse().ok()?,
        rss_pages: fields.get(21)?.parse().ok()?,
        is_zombie: matches!(*fields.first()?, "Z" | "X" | "x"),
    })
}

/// Fold a thread group's CPU masks into their union, counting how many distinct sets appear.
///
/// The leader's record seeds the union and its `Threads:` line skips the task walk entirely for a
/// single-threaded group. Larger groups are walked in `/proc` order within `MAX_GROUP_TASKS`
/// entries, reusing the leader rather than rereading it. Tasks that vanish, fail their status
/// identity check, or carry an unreadable CPU list are skipped, so the union covers only what was
/// observed and the count only reflects readable tasks. A truncated walk still reports a union
/// that contains every mask it read (PLL-STATUS-001). A task that exits and has its ID reused
/// between the listing and its record is attributed to this group, which can only widen one
/// display cycle's union; policy writes never use these observations.
fn group_affinity(
    proc_root: &Path,
    pid: u32,
    leader_status: &[u8],
) -> (Option<String>, Option<u16>) {
    let mut ranges: Vec<(u16, u16)> = Vec::new();
    let mut distinct: Vec<Vec<(u16, u16)>> = Vec::new();
    let mut fold = |mask: Vec<(u16, u16)>| {
        if mask.is_empty() {
            return;
        }
        if !distinct.iter().any(|seen| *seen == mask) {
            distinct.push(mask.clone());
        }
        ranges.extend_from_slice(&mask);
    };
    fold(parse_affinity(leader_status).unwrap_or_default());
    if status_threads(leader_status) != Some(1) {
        if let Ok(entries) = fs::read_dir(proc_root.join(pid.to_string()).join("task")) {
            for entry in entries.take(MAX_GROUP_TASKS) {
                let Ok(entry) = entry else { continue };
                let Some(tid) = entry
                    .file_name()
                    .to_str()
                    .and_then(|name| name.parse::<u32>().ok())
                else {
                    continue;
                };
                if tid == pid {
                    continue;
                }
                let Ok(status) = read_proc_file(&entry.path().join("status")) else {
                    continue;
                };
                // Reuse the status identity check so a recycled TID record cannot widen the union.
                if parse_status(&status, tid).is_none() {
                    continue;
                }
                fold(parse_affinity(&status).unwrap_or_default());
            }
        }
    }
    normalize_cpu_ranges(&mut ranges);
    (
        (!ranges.is_empty()).then(|| format_cpu_ranges(&ranges)),
        (distinct.len() > 1).then(|| u16::try_from(distinct.len()).unwrap_or(u16::MAX)),
    )
}

/// Read a status record's thread count; absent or malformed counts stay unknown.
fn status_threads(bytes: &[u8]) -> Option<usize> {
    let text = std::str::from_utf8(bytes).ok()?;
    let mut values = text
        .lines()
        .filter_map(|line| line.strip_prefix("Threads:"));
    let value = values.next()?.trim();
    if value.is_empty() || values.next().is_some() {
        return None;
    }
    value.parse::<usize>().ok()
}

/// Parse a bounded CPU list into sorted merged inclusive ranges (PLL-STATUS-001).
fn parse_affinity(bytes: &[u8]) -> Option<Vec<(u16, u16)>> {
    let text = std::str::from_utf8(bytes).ok()?;
    let mut values = text
        .lines()
        .filter_map(|line| line.strip_prefix("Cpus_allowed_list:"));
    let value = values.next()?.trim();
    if values.next().is_some() || value.is_empty() {
        return None;
    }
    parse_cpu_ranges(value)
}

/// Read one positive TID's raw Linux I/O priority, including the default class.
fn thread_ionice(tid: u32) -> Option<(u8, u8)> {
    let tid = i32::try_from(tid).ok().filter(|&tid| tid > 0)?;
    // IOPRIO_WHO_PROCESS=1 targets precisely this TID and ioprio_get has no write side effects.
    let value = unsafe { libc::syscall(libc::SYS_ioprio_get, 1i32, tid) };
    canonical_ionice(value)
}

/// Observe one task's I/O priority, but only against the real `/proc`. Fixtures borrow process
/// numbers that live tasks may also hold, so a probe there would report someone else's priority.
fn observe_ionice(proc_root: &Path, tid: u32) -> Option<(u8, u8)> {
    (proc_root == Path::new("/proc"))
        .then(|| thread_ionice(tid))
        .flatten()
}

/// Decode Linux I/O priority: default and idle require level zero; RT and best-effort allow
/// levels 0–7 (PLL-STATUS-001).
fn canonical_ionice(value: libc::c_long) -> Option<(u8, u8)> {
    if value < 0 {
        return None;
    }
    let class = value >> 13;
    let level = value & 0x1fff;
    match (class, level) {
        (1 | 2, 0..=7) | (0 | 3, 0) => Some((class as u8, level as u8)),
        _ => None,
    }
}

/// Require exactly four Linux status UIDs and a matching process ID before exposing ownership.
fn parse_status(bytes: &[u8], pid: u32) -> Option<[u32; 4]> {
    let text = std::str::from_utf8(bytes).ok()?;
    let mut uids = None;
    let mut observed_pid = None;
    for line in text.lines() {
        if let Some(value) = line.strip_prefix("Uid:") {
            if uids.is_some() {
                return None;
            }
            let values: Vec<u32> = value
                .split_whitespace()
                .map(str::parse)
                .collect::<Result<_, _>>()
                .ok()?;
            uids = Some(values.try_into().ok()?);
        } else if let Some(value) = line.strip_prefix("Pid:") {
            if observed_pid.is_some() {
                return None;
            }
            observed_pid = Some(value.trim().parse::<u32>().ok()?);
        }
    }
    (observed_pid == Some(pid)).then_some(uids?)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicU64, Ordering};
    use std::time::Duration;

    static FIXTURE_ID: AtomicU64 = AtomicU64::new(0);

    /// Build one owned leader and its task fixtures with independently configurable UIDs.
    fn thread_fixture(fixture: &Fixture, tid: u32, uids: [u32; 4]) {
        fixture.process(tid, u64::from(tid) + 100, 15);
        let source = fixture.0.join(tid.to_string());
        let task = fixture.0.join("31/task").join(tid.to_string());
        fs::create_dir_all(&task).unwrap();
        fs::copy(source.join("stat"), task.join("stat")).unwrap();
        fs::write(
            task.join("status"),
            format!(
                "Pid: {tid}\nUid: {} {} {} {}\nCpus_allowed_list: 0-2,3,7-8\n",
                uids[0], uids[1], uids[2], uids[3]
            ),
        )
        .unwrap();
    }

    #[test]
    fn thread_details_check_lifetimes_ownership_and_response_size() {
        let (fixture, sampler) = Fixture::new();
        fixture.process(31, 131, 15);
        let leader = ProcessIdentity {
            pid: 31,
            start_time_ticks: 131,
        };
        fs::write(
            fixture.0.join("31/status"),
            "Pid: 31\nUid: 1000 1000 1000 1000\n",
        )
        .unwrap();
        thread_fixture(&fixture, 32, [1000; 4]);
        let (rows, complete) = sampler.thread_samples(leader, 1000, 1024).unwrap();
        assert!(complete);
        assert_eq!(rows.len(), 1);
        let row = &rows[0];
        assert_eq!((row.tid, row.start_time_ticks), (32, 132));
        assert_eq!(row.comm, "game (worker)");
        assert_eq!(row.cpu_seconds, 0.25);
        assert_eq!(row.affinity.as_deref(), Some("0-3,7-8"));
        assert_eq!(row.nice, -5);
        assert!(!sampler.thread_samples(leader, 1000, 1).unwrap().1);
        thread_fixture(&fixture, 33, [1001; 4]);
        let (rows, complete) = sampler.thread_samples(leader, 1000, 1024).unwrap();
        assert!(!complete);
        assert_eq!(rows.len(), 1);
        assert!(sampler.thread_samples(leader, 1001, 1024).is_err());
        fixture.process(31, 999, 15);
        fs::write(
            fixture.0.join("31/status"),
            "Pid: 31\nUid: 1000 1000 1000 1000\n",
        )
        .unwrap();
        assert!(sampler.thread_samples(leader, 1000, 1024).is_err());
    }

    /// Verify bounded owned records and optional controls without issuing fixture host syscalls.
    #[test]
    fn owned_threads_require_verified_leader_and_thread_ownership() {
        let (fixture, sampler) = Fixture::new();
        fixture.process(31, 131, 15);
        let identity = ProcessIdentity {
            pid: 31,
            start_time_ticks: 131,
        };
        assert!(!sampler.owned_threads(identity, 1000, 10).unwrap().complete);
        fs::write(
            fixture.0.join("31/status"),
            "Pid: 31\nUid: 1000 1000 1000 1000\n",
        )
        .unwrap();
        thread_fixture(&fixture, 32, [1000; 4]);
        let observed = sampler.owned_threads(identity, 1000, 10).unwrap();
        assert!(observed.complete);
        assert_eq!(
            observed.observations,
            vec![ThreadObservation {
                identity: ProcessIdentity {
                    pid: 32,
                    start_time_ticks: 132
                },
                nice: -5,
                affinity: Some(vec![(0, 3), (7, 8)]),
                ionice: None,
            }]
        );
        thread_fixture(&fixture, 33, [1000, 1001, 1000, 1000]);
        let partial = sampler.owned_threads(identity, 1000, 10).unwrap();
        assert!(!partial.complete);
        assert_eq!(partial.observations, observed.observations);
        let reused = ProcessIdentity {
            start_time_ticks: 130,
            ..identity
        };
        assert_eq!(
            sampler.owned_threads(reused, 1000, 10).unwrap(),
            OwnedThreads::default()
        );
    }

    /// Budget limits and malformed or dead task records retain ambiguity for the planner.
    #[test]
    fn owned_threads_preserve_partial_failures_and_budget() {
        let (fixture, sampler) = Fixture::new();
        fixture.process(31, 131, 15);
        fs::write(
            fixture.0.join("31/status"),
            "Pid: 31\nUid: 1000 1000 1000 1000\n",
        )
        .unwrap();
        let identity = ProcessIdentity {
            pid: 31,
            start_time_ticks: 131,
        };
        thread_fixture(&fixture, 32, [1000; 4]);
        thread_fixture(&fixture, 33, [1000; 4]);
        let limited = sampler.owned_threads(identity, 1000, 1).unwrap();
        assert!(!limited.complete);
        assert_eq!(limited.observations.len(), 1);
        let zero = sampler.owned_threads(identity, 1000, 0).unwrap();
        assert!(!zero.complete);
        assert!(zero.observations.is_empty());
        fs::remove_file(fixture.0.join("31/task/33/status")).unwrap();
        let partial = sampler.owned_threads(identity, 1000, 10).unwrap();
        assert!(!partial.complete);
        assert_eq!(partial.observations.len(), 1);
        let stat = fixture.0.join("31/task/32/stat");
        let zombie = fs::read_to_string(&stat).unwrap().replace(") S ", ") Z ");
        fs::write(&stat, zombie).unwrap();
        let dead = sampler.owned_threads(identity, 1000, 10).unwrap();
        assert!(!dead.complete);
        assert!(dead.observations.is_empty());
    }

    /// Prove exit or reuse without treating a live unreadable task as absent.
    #[test]
    fn exact_thread_liveness_preserves_unreadable_records() {
        let (fixture, sampler) = Fixture::new();
        fixture.process(31, 131, 15);
        fs::write(
            fixture.0.join("31/status"),
            "Pid: 31\nUid: 1000 1000 1000 1000\n",
        )
        .unwrap();
        let leader = ProcessIdentity {
            pid: 31,
            start_time_ticks: 131,
        };
        let thread = ProcessIdentity {
            pid: 32,
            start_time_ticks: 132,
        };
        thread_fixture(&fixture, 32, [1000; 4]);
        assert!(sampler.thread_may_still_be_live(leader, thread, 1000));
        assert!(!sampler.thread_may_still_be_live(
            leader,
            ProcessIdentity {
                start_time_ticks: 130,
                ..thread
            },
            1000
        ));
        fs::remove_file(fixture.0.join("31/task/32/status")).unwrap();
        assert!(sampler.thread_may_still_be_live(leader, thread, 1000));
        fs::remove_dir_all(fixture.0.join("31/task/32")).unwrap();
        assert!(!sampler.thread_may_still_be_live(leader, thread, 1000));
    }

    /// Page through oversized thread groups without treating a page as a full task census.
    #[test]
    fn owned_thread_pages_progress_through_large_groups() {
        let (fixture, sampler) = Fixture::new();
        fixture.process(31, 131, 15);
        fs::write(
            fixture.0.join("31/status"),
            "Pid: 31\nUid: 1000 1000 1000 1000\n",
        )
        .unwrap();
        let identity = ProcessIdentity {
            pid: 31,
            start_time_ticks: 131,
        };
        for tid in 32..37 {
            thread_fixture(&fixture, tid, [1000; 4]);
        }
        let mut cursor = None;
        let mut seen = Vec::new();
        for length in [2, 2, 1] {
            let page = sampler
                .owned_thread_page(identity, 1000, 2, &mut cursor)
                .unwrap();
            assert!(!page.complete);
            assert_eq!(page.observations.len(), length);
            seen.extend(page.observations.into_iter().map(|item| item.identity.pid));
        }
        assert!(cursor.is_none());
        seen.sort_unstable();
        assert_eq!(seen, vec![32, 33, 34, 35, 36]);
    }

    /// Use the live /proc path and real read-only control calls for the current thread.
    #[test]
    fn owned_threads_read_current_thread_from_linux() {
        let sampler = LinuxProcessSampler::system().unwrap();
        let pid = std::process::id();
        let uid = unsafe { libc::geteuid() };
        let tid = unsafe { libc::syscall(libc::SYS_gettid) } as u32;
        let identity = sampler.owned_live_identity(pid, uid).unwrap();
        let observations = sampler.owned_threads(identity, uid, 1024).unwrap();
        let thread = observations
            .observations
            .iter()
            .find(|thread| thread.identity.pid == tid)
            .unwrap();
        assert_eq!(thread.nice, unsafe {
            libc::getpriority(libc::PRIO_PROCESS, tid)
        });
        assert!(thread
            .affinity
            .as_ref()
            .is_some_and(|ranges| !ranges.is_empty()));
        assert_eq!(thread.ionice, thread_ionice(tid));
    }

    /// Missing or malformed optional fields defer only their own control values.
    #[test]
    fn thread_control_parsers_reject_ambiguous_values() {
        assert_eq!(
            parse_affinity(b"Cpus_allowed_list: 4-5,0-2,2-3\n"),
            Some(vec![(0, 5)])
        );
        for invalid in ["", "2-1", "65536", "0,,2", "1-2-3", "+1"] {
            assert!(parse_affinity(format!("Cpus_allowed_list: {invalid}\n").as_bytes()).is_none());
        }
        assert!(parse_affinity(b"Cpus_allowed_list: 0\nCpus_allowed_list: 1\n").is_none());
        assert_eq!(canonical_ionice((2 << 13) | 7), Some((2, 7)));
        assert_eq!(canonical_ionice(3 << 13), Some((3, 0)));
        assert_eq!(canonical_ionice(0), Some((0, 0)));
        for value in [
            -1,
            1,
            (1 << 13) | 8,
            (3 << 13) | 1,
            (4 << 13),
            (2 << 13) | 0x100,
        ] {
            assert!(canonical_ionice(value).is_none());
        }
    }

    #[test]
    fn game_probe_extracts_only_marker_and_distinguishes_unreadable_proc_record() {
        let (fixture, mut sampler) = Fixture::new();
        fixture.process(31, 120, 15);
        let directory = fixture.0.join("31");
        fs::write(
            directory.join("status"),
            b"Pid:\t31\nUid:\t1000\t1000\t1000\t1000\n",
        )
        .unwrap();
        fs::write(
            directory.join("environ"),
            b"PRIVATE=account-data\0PROCESS_LASSO_GAME_SESSION=game-token\0",
        )
        .unwrap();
        let sample = sampler.sample().unwrap().pop().unwrap();
        assert_eq!(sampler.game_marker(&sample).as_deref(), Some("game-token"));
        fs::remove_file(directory.join("status")).unwrap();
        assert!(sampler.may_still_be_live(sample.identity, 1000));
        assert!(sampler.game_marker(&sample).is_none());
        fs::remove_dir_all(directory).unwrap();
        assert!(!sampler.may_still_be_live(sample.identity, 1000));
    }

    /// Own a unique fixture tree and remove it even when an assertion unwinds.
    struct Fixture(PathBuf);

    impl Fixture {
        /// Create a fixture sampler with explicit accounting units and an empty CPU baseline.
        fn new() -> (Self, LinuxProcessSampler) {
            let path = std::env::temp_dir().join(format!(
                "pll-proc-{}-{}",
                std::process::id(),
                FIXTURE_ID.fetch_add(1, Ordering::Relaxed)
            ));
            fs::create_dir(&path).unwrap();
            let sampler = LinuxProcessSampler {
                proc_root: path.clone(),
                ticks_per_second: 100,
                page_size: 4096,
                previous: HashMap::new(),
            };
            (Self(path), sampler)
        }

        /// Write the exact kernel-field positions used by sampler fixtures, including tricky comm.
        fn process(&self, pid: u32, start: u64, ticks: u64) {
            let directory = self.0.join(pid.to_string());
            fs::create_dir_all(&directory).unwrap();
            let mut fields = vec!["0".to_owned(); 22];
            fields[0] = "S".into();
            fields[1] = "1".into();
            fields[11] = ticks.to_string();
            fields[12] = "10".into();
            fields[16] = "-5".into();
            fields[19] = start.to_string();
            fields[21] = "7".into();
            fs::write(
                directory.join("stat"),
                format!("{pid} (game (worker)) {}\n", fields.join(" ")),
            )
            .unwrap();
            fs::write(
                directory.join("status"),
                format!("Name:\tgame\nPid:\t{pid}\nUid:\t1000\t1001\t1002\t1003\n"),
            )
            .unwrap();
        }
    }

    impl Drop for Fixture {
        /// Remove only this test's unique fixture directory.
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    /// Leader affinity reuses validated status and malformed optional lists preserve the process row.
    #[test]
    fn samples_current_leader_affinity() {
        let (fixture, mut sampler) = Fixture::new();
        fixture.process(42, 100, 20);
        let status = fixture.0.join("42/status");
        let original = fs::read_to_string(&status).unwrap();
        for (suffix, expected) in [
            ("Cpus_allowed_list: 7,0-2,2-3\n", Some("0-3,7")),
            ("", None),
            ("Cpus_allowed_list: broken\n", None),
            ("Cpus_allowed_list: 0\nCpus_allowed_list: 1\n", None),
        ] {
            fs::write(&status, format!("{original}{suffix}")).unwrap();
            let samples = sampler.sample().unwrap();
            assert_eq!(samples.len(), 1);
            assert_eq!(samples[0].current_affinity.as_deref(), expected);
            let public = serde_json::to_value(&samples[0]).unwrap();
            assert_eq!(
                public.get("current_affinity").and_then(|v| v.as_str()),
                expected
            );
        }
        fs::write(
            &status,
            "Pid: 43\nUid: 1000 1000 1000 1000\nCpus_allowed_list: 0\n",
        )
        .unwrap();
        assert!(sampler.sample().unwrap().is_empty());
    }

    /// Rewrite a leader status with a chosen CPU list and thread count.
    fn leader_affinity(fixture: &Fixture, pid: u32, cpulist: &str, threads: usize) {
        fs::write(
            fixture.0.join(pid.to_string()).join("status"),
            format!(
                "Name:\tgame\nPid:\t{pid}\nUid:\t1000\t1000\t1000\t1000\n\
                 Threads:\t{threads}\nCpus_allowed_list:\t{cpulist}\n"
            ),
        )
        .unwrap();
    }

    /// Place one task record under a leader; its `Pid:` decides whether it identifies.
    fn task_affinity(fixture: &Fixture, pid: u32, tid: u32, cpulist: &str) {
        let task = fixture
            .0
            .join(pid.to_string())
            .join("task")
            .join(tid.to_string());
        fs::create_dir_all(&task).unwrap();
        fs::write(
            task.join("status"),
            format!(
                "Name:\tworker\nPid:\t{tid}\nUid:\t1000\t1000\t1000\t1000\n\
                 Threads:\t1\nCpus_allowed_list:\t{cpulist}\n"
            ),
        )
        .unwrap();
    }

    /// A thread group reports the union of its readable masks plus how many CPU sets differ.
    #[test]
    fn samples_group_affinity_and_counts_thread_variants() {
        let (fixture, mut sampler) = Fixture::new();
        fixture.process(31, 131, 15);
        task_affinity(&fixture, 31, 32, "1");
        task_affinity(&fixture, 31, 33, "8-15,24-31");
        leader_affinity(&fixture, 31, "0", 3);
        let rows = sampler.sample().unwrap();
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].current_affinity.as_deref(), Some("0-1,8-15,24-31"));
        assert_eq!(rows[0].affinity_variants, Some(3));
        let public = serde_json::to_value(&rows[0]).unwrap();
        assert_eq!(public["current_affinity"], "0-1,8-15,24-31");
        assert_eq!(public["affinity_variants"], 3);
        // Fixtures stand in for /proc, so no task's I/O priority is probed for a borrowed pid.
        assert!(rows[0].current_ionice.is_none());
        assert!(public.get("current_ionice").is_none());
        assert!(public.get("always_ionice").is_none());

        // Tasks that share the leader's set leave the variant count absent.
        task_affinity(&fixture, 31, 32, "0-3");
        task_affinity(&fixture, 31, 33, "3,0-2");
        leader_affinity(&fixture, 31, "0-3", 3);
        let public = serde_json::to_value(&sampler.sample().unwrap()[0]).unwrap();
        assert_eq!(public["current_affinity"], "0-3");
        assert!(public.get("affinity_variants").is_none());

        // `Threads: 1` means the leader is the whole group, so task records stay unread.
        leader_affinity(&fixture, 31, "4", 1);
        let rows = sampler.sample().unwrap();
        assert_eq!(rows[0].current_affinity.as_deref(), Some("4"));
        assert_eq!(rows[0].affinity_variants, None);

        // A task record that no longer identifies this TID cannot widen the union.
        fs::write(
            fixture.0.join("31/task/32/status"),
            "Pid:\t99\nUid:\t1000\t1000\t1000\t1000\nThreads:\t1\nCpus_allowed_list:\t30\n",
        )
        .unwrap();
        task_affinity(&fixture, 31, 33, "0");
        leader_affinity(&fixture, 31, "0", 2);
        let rows = sampler.sample().unwrap();
        assert_eq!(rows[0].current_affinity.as_deref(), Some("0"));
        assert_eq!(rows[0].affinity_variants, None);

        // An unreadable CPU list leaves the leader's set as the only observation.
        fs::write(
            fixture.0.join("31/task/32/status"),
            "Pid:\t32\nUid:\t1000\t1000\t1000\t1000\nThreads:\t1\nCpus_allowed_list:\tbroke\n",
        )
        .unwrap();
        let rows = sampler.sample().unwrap();
        assert_eq!(rows[0].current_affinity.as_deref(), Some("0"));
        assert_eq!(rows[0].affinity_variants, None);
    }

    /// The group walk spends its entry cap without exceeding it, however many tasks are listed.
    #[test]
    fn group_affinity_walk_stops_at_its_task_cap() {
        let (fixture, mut sampler) = Fixture::new();
        fixture.process(31, 131, 15);
        let listed = MAX_GROUP_TASKS + 8;
        for offset in 0..listed {
            let tid = 500 + offset as u32;
            task_affinity(&fixture, 31, tid, &format!("{}", offset as u16 + 32));
        }
        leader_affinity(&fixture, 31, "0-31", listed + 1);
        let rows = sampler.sample().unwrap();
        assert_eq!(rows.len(), 1);
        let variants = rows[0].affinity_variants.expect("differing thread masks");
        // Every task mask is distinct, so counting the whole listing would exceed the cap by far.
        assert!(
            (MAX_GROUP_TASKS as u16..=(MAX_GROUP_TASKS + 1) as u16).contains(&variants),
            "counted {variants} sets from {listed} listed tasks"
        );
    }

    /// Validate public metrics, ownership, detached records, and multicore CPU accounting.
    #[test]
    fn samples_cpu_deltas_and_detached_records() {
        let (fixture, mut sampler) = Fixture::new();
        fixture.process(42, 100, 20);
        let now = Instant::now();
        let first = sampler.sample_at(now, None).unwrap();
        assert_eq!(
            first[0].identity,
            ProcessIdentity {
                pid: 42,
                start_time_ticks: 100
            }
        );
        assert_eq!(first[0].parent_pid, 1);
        assert_eq!(first[0].comm, "game (worker)");
        assert_eq!(first[0].uids, [1000, 1001, 1002, 1003]);
        assert_eq!(first[0].nice, -5);
        assert_eq!(first[0].mem_rss, 7 * 4096);
        assert_eq!(first[0].cpu_percent, 0.0);
        fixture.process(42, 100, 320);
        let second = sampler
            .sample_at(now + Duration::from_secs(2), None)
            .unwrap();
        assert_eq!(second[0].cpu_percent, 150.0);
        assert_eq!(first[0].cpu_percent, 0.0);
        let serialized = serde_json::to_value(&second[0]).unwrap();
        assert!(serialized.get("probalance_status").is_none());
        assert_eq!(serialized["pid"], 42);
        assert!(serialized.get("cmdline").is_none());
    }

    /// Wine argv[0] yields only a bounded executable basename; other arguments remain private.
    #[test]
    fn executable_name_discards_paths_and_arguments() {
        let (fixture, mut sampler) = Fixture::new();
        fixture.process(42, 100, 20);
        fs::write(
            fixture.0.join("42/cmdline"),
            b"Z:\\private\\LongGame.exe\0ENV_SECRET\0",
        )
        .unwrap();
        let process = sampler.sample().unwrap().remove(0);
        assert_eq!(process.name.as_deref(), Some("LongGame.exe"));
        let frame = serde_json::to_string(&process).unwrap();
        assert!(!frame.contains("private"));
        assert!(!frame.contains("ENV_SECRET"));

        fixture.process(42, 101, 20);
        fs::write(
            fixture.0.join("42/cmdline"),
            vec![b'x'; MAX_ARG0_BYTES as usize + 1],
        )
        .unwrap();
        assert!(sampler.sample().unwrap()[0].name.is_none());
    }

    /// ProBalance interval validity excludes startup, failed scans, rollback, and reused PIDs.
    #[test]
    fn cpu_policy_intervals_require_contiguous_valid_counter_samples() {
        let (fixture, mut sampler) = Fixture::new();
        let now = Instant::now();
        fixture.process(42, 100, 20);
        let id = sampler.sample_at(now, None).unwrap()[0].identity;
        assert_eq!(sampler.cpu_sample_seconds(id), None);
        fixture.process(42, 100, 120);
        sampler
            .sample_at(now + Duration::from_secs(1), None)
            .unwrap();
        assert_eq!(sampler.cpu_sample_seconds(id), Some(1.0));
        sampler.invalidate_cpu_intervals();
        fixture.process(42, 100, 320);
        let sample = sampler
            .sample_at(now + Duration::from_secs(3), None)
            .unwrap();
        assert_eq!(sample[0].cpu_percent, 100.0);
        assert_eq!(sampler.cpu_sample_seconds(id), None);
        fixture.process(42, 100, 10);
        sampler
            .sample_at(now + Duration::from_secs(4), None)
            .unwrap();
        assert_eq!(sampler.cpu_sample_seconds(id), None);
        fixture.process(42, 101, 1000);
        let new_id = sampler
            .sample_at(now + Duration::from_secs(5), None)
            .unwrap()[0]
            .identity;
        assert_eq!(sampler.cpu_sample_seconds(new_id), None);
        assert_eq!(sampler.cpu_sample_seconds(id), None);
    }

    /// Current GPU observations require an identical predecessor, including after PID reuse.
    #[test]
    fn gpu_join_requires_the_previous_process_lifetime() {
        let (fixture, mut sampler) = Fixture::new();
        let now = Instant::now();
        let gpu = BTreeMap::from([(
            42,
            GpuProcessSample {
                utilization: Some(0.0),
                memory_used: Some(4096),
            },
        )]);
        fixture.process(42, 100, 20);
        let first = sampler.sample_at(now, Some(&gpu)).unwrap().remove(0);
        assert!(first.gpu_percent.is_none());
        let stable = sampler
            .sample_at(now + Duration::from_secs(1), Some(&gpu))
            .unwrap()
            .remove(0);
        assert_eq!(stable.gpu_percent, Some(0.0));
        assert_eq!(stable.gpu_memory_used, Some(4096));
        fixture.process(42, 101, 20);
        let replacement = sampler
            .sample_at(now + Duration::from_secs(2), Some(&gpu))
            .unwrap()
            .remove(0);
        assert!(replacement.gpu_memory_used.is_none());
        let public = serde_json::to_value(replacement).unwrap();
        assert!(public.get("gpu_memory_used").is_none());
    }

    /// PID reuse, missed generations, counter rollback, and zero elapsed time reset CPU safely.
    #[test]
    fn identity_and_missing_records_reset_baselines() {
        let (fixture, mut sampler) = Fixture::new();
        let now = Instant::now();
        fixture.process(42, 100, 20);
        sampler.sample_at(now, None).unwrap();
        fixture.process(42, 101, 900);
        assert_eq!(
            sampler
                .sample_at(now + Duration::from_secs(1), None)
                .unwrap()[0]
                .cpu_percent,
            0.0
        );
        fixture.process(42, 101, 10);
        assert_eq!(
            sampler
                .sample_at(now + Duration::from_secs(2), None)
                .unwrap()[0]
                .cpu_percent,
            0.0
        );
        fixture.process(42, 101, 20);
        assert_eq!(
            sampler
                .sample_at(now + Duration::from_secs(2), None)
                .unwrap()[0]
                .cpu_percent,
            0.0
        );
        fs::remove_file(fixture.0.join("42/status")).unwrap();
        assert!(sampler
            .sample_at(now + Duration::from_secs(3), None)
            .unwrap()
            .is_empty());
        fixture.process(42, 101, 500);
        assert_eq!(
            sampler
                .sample_at(now + Duration::from_secs(4), None)
                .unwrap()[0]
                .cpu_percent,
            0.0
        );
    }

    /// Invalid per-PID data is skipped; failed global enumeration is distinct from an empty tree.
    #[test]
    fn distinguishes_global_failure_and_skips_bad_entries() {
        let (fixture, mut sampler) = Fixture::new();
        let now = Instant::now();
        assert!(sampler.sample_at(now, None).unwrap().is_empty());
        fixture.process(42, 100, 20);
        fixture.process(43, 100, 20);
        fs::write(fixture.0.join("43/status"), "Pid:\t43\nUid:\t1 2 3\n").unwrap();
        fs::create_dir(fixture.0.join("self")).unwrap();
        assert_eq!(sampler.sample_at(now, None).unwrap().len(), 1);
        sampler.proc_root = fixture.0.join("missing");
        assert!(sampler
            .sample_at(now + Duration::from_secs(1), None)
            .is_err());
        sampler.proc_root = fixture.0.clone();
        fixture.process(42, 100, 220);
        assert_eq!(
            sampler
                .sample_at(now + Duration::from_secs(2), None)
                .unwrap()[0]
                .cpu_percent,
            100.0
        );
    }

    /// Malformed identity, unsigned counters, memory, and ownership cannot become public samples.
    #[test]
    fn rejects_malformed_kernel_records() {
        let (fixture, mut sampler) = Fixture::new();
        fixture.process(42, 100, 20);
        let directory = fixture.0.join("42");
        let stat = fs::read_to_string(directory.join("stat")).unwrap();
        assert!(parse_stat(stat.as_bytes(), 43).is_none());
        assert!(parse_stat(b"42 (truncated) S 1", 42).is_none());
        assert!(parse_status(b"Pid: 43\nUid: 1 2 3 4\n", 42).is_none());
        assert!(parse_status(b"Pid: 42\nUid: 1 2 3 4 5\n", 42).is_none());
        fs::write(
            directory.join("stat"),
            stat.trim_end().strip_suffix('7').unwrap().to_owned() + "-1\n",
        )
        .unwrap();
        assert!(sampler.sample().unwrap().is_empty());
        fixture.process(42, 100, 20);
        fs::write(
            directory.join("status"),
            vec![b'x'; MAX_PROC_FILE_BYTES as usize + 1],
        )
        .unwrap();
        assert!(sampler.sample().unwrap().is_empty());
    }
}
