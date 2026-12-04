//! Provides a read-only Linux `/proc` sampler for PLL-STATUS-001 process snapshots.
//!
//! The API returns owned process identities, ownership IDs, command names, CPU percentages, nice
//! values, and resident memory. Session recovery can read one bounded inherited game marker after
//! rechecking process identity and ownership; other environment entries stay outside the API data.
//!
//! # Boundaries
//!
//! The sampler reads `/proc` and host accounting units, keeps CPU baselines between calls, and
//! limits its effects to reads and in-memory state. The daemon controls the sampling cadence.

use crate::{hardware::GpuProcessSample, process_policy::EffectivePolicy};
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
    pub uids: [u32; 4],
    /// Internal process state used to exclude zombies from session membership; omitted on the wire.
    #[serde(skip)]
    pub is_zombie: bool,
    pub nice: i32,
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

struct ProcessBaseline {
    ticks: u64,
    at: Instant,
    comm: String,
    name: Option<String>,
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

    /// Read a live PID identity only when all four Linux UIDs match the requested owner.
    pub fn owned_live_identity(&self, pid: u32, uid: u32) -> Option<ProcessIdentity> {
        let (stat, uids) = read_process(&self.proc_root.join(pid.to_string()), pid)?;
        (uids == [uid; 4] && !stat.is_zombie).then_some(stat.identity)
    }

    /// Preserve a known lifetime when one scan omitted it and its exit cannot be confirmed.
    pub fn may_still_be_live(&self, identity: ProcessIdentity, uid: u32) -> bool {
        let path = self.proc_root.join(identity.pid.to_string());
        match read_process(&path, identity.pid) {
            Some((stat, uids)) => stat.identity == identity && uids == [uid; 4] && !stat.is_zombie,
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

    /// Use an injected monotonic instant for deterministic CPU-delta fixture checks.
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
            let Some((stat, uids)) = read_process(&entry.path(), pid) else {
                continue;
            };
            let Some(mem_rss) = stat.rss_pages.checked_mul(self.page_size) else {
                continue;
            };
            let previous = self.previous.get(&stat.identity);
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
            next.insert(
                stat.identity,
                ProcessBaseline {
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
                uids,
                is_zombie: stat.is_zombie,
                nice: stat.nice,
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

/// Bracket ownership reads with stat identities to reject exits, PID reuse, and malformed records.
fn read_process(directory: &Path, pid: u32) -> Option<(ProcessStat, [u32; 4])> {
    let before = parse_stat(&read_proc_file(&directory.join("stat")).ok()?, pid)?;
    let uids = parse_status(&read_proc_file(&directory.join("status")).ok()?, pid)?;
    let after = parse_stat(&read_proc_file(&directory.join("stat")).ok()?, pid)?;
    if before.identity != after.identity || after.cpu_ticks < before.cpu_ticks {
        return None;
    }
    Some((after, uids))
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
