//! Provides the PLL-STATUS-001 process and hardware polling owner and bounded runtime frames.
//!
//! The polling thread creates the process and hardware samplers, publishes an initial frame, and
//! then publishes one generation per monitor interval. Each frame includes its daemon instance,
//! generation, settings revision, process result, and independently optional hardware readings.
//!
//! # Boundaries
//!
//! This module owns samplers, game and scheduler controllers, manual process commands and their
//! ordering, cadence, and one latest complete frame. Client connections read replaceable publications, so
//! subscriber lifetimes do not control sampling or retain intermediate generations.
use crate::{
    automatic_policy::{AutomaticPolicy, PolicyPass, ProcessStatePaths},
    drm_runtime::DrmRuntime,
    process_control::{ProcessAction, ProcessControls},
    scheduler_runtime::{SchedulerController, SchedulerSettings, SchedulerStatus},
    settings::{error, Store},
    MAX_JSON,
};
use processlasso_daemon::{
    hardware::{HardwareSample, LinuxHardwareSampler},
    probalance::ProBalanceSettings,
    process_policy::{AffinityKind, PolicySet},
    process_sampler::{LinuxProcessSampler, ProcessIdentity, ProcessSample},
    scheduler_helper::SchedulerHelperBackend,
    sessions::{PublicSession, Registration, SessionRegistry, MAX_SESSION_NAME_BYTES},
};
use serde::Serialize;
use std::{
    collections::{HashMap, HashSet, VecDeque},
    fs::{self, File},
    io::{self, Read, Write},
    os::fd::{AsRawFd, OwnedFd},
    path::PathBuf,
    sync::{mpsc, Arc, Condvar, Mutex},
    thread,
    time::{Duration, Instant, SystemTime},
};

/// NVML process utilization uses host UNIX time in microseconds.
fn epoch_micros() -> Option<u64> {
    SystemTime::now()
        .duration_since(SystemTime::UNIX_EPOCH)
        .ok()?
        .as_micros()
        .try_into()
        .ok()
}

const MAX_PENDING_REGISTRATIONS: usize = 16;
const REGISTRATION_TIMEOUT: Duration = Duration::from_secs(2);
const MAX_PENDING_PROCESS_ACTIONS: usize = 8;
const PROCESS_ACTION_TIMEOUT: Duration = Duration::from_secs(2);

/// Latest immutable publication and effective cadence for the single sampler owner.
pub(crate) struct Runtime {
    instance: Arc<str>,
    latest: Mutex<Publication>,
    published: Condvar,
    inputs: Mutex<RuntimeInputs>,
    changed: Condvar,
}

/// Publish the frame and its process-action eligibility from the same completed scan.
struct Publication {
    generation: u64,
    frame: Arc<Vec<u8>>,
    owners: HashMap<ProcessIdentity, u32>,
}

fn process_owners(samples: Option<&[ProcessSample]>) -> HashMap<ProcessIdentity, u32> {
    samples
        .unwrap_or_default()
        .iter()
        .filter_map(|sample| {
            let uid = sample.uids[0];
            (!sample.is_zombie && sample.uids == [uid; 4]).then_some((sample.identity, uid))
        })
        .collect()
}

/// One committed revision of all settings used by the polling owner.
#[derive(Clone)]
pub(crate) struct PollingSettings {
    revision: u64,
    interval: Duration,
    scheduler: SchedulerSettings,
    policies: Arc<PolicySet>,
    probalance: Arc<ProBalanceSettings>,
}

impl PollingSettings {
    pub(crate) fn from_store(store: &Store) -> Self {
        Self {
            revision: store.saved.revision,
            interval: interval(store),
            scheduler: SchedulerSettings::from_store(store),
            policies: Arc::new(PolicySet::from_settings(&store.saved.settings)),
            probalance: Arc::new(ProBalanceSettings::from_settings(&store.saved.settings)),
        }
    }
}

/// Project saved policies and process-state fields onto eligible owner samples (PLL-STATUS-001).
///
/// Explicit saved affinity and nice values are recorded before manual controls suppress planned
/// writes. The CPU default is planned only when game membership is verified and the exact process
/// lifetime is not a member. Membership remains false when verification is unavailable.
fn project_policies(
    samples: Option<&mut [ProcessSample]>,
    policies: &PolicySet,
    allowed: &HashSet<u32>,
    games: &HashSet<ProcessIdentity>,
    games_verified: bool,
    controls: &ProcessControls,
) {
    let Some(samples) = samples else { return };
    for row in samples {
        let uid = row.uids[0];
        if row.is_zombie || uid == 0 || row.uids != [uid; 4] || !allowed.contains(&uid) {
            continue;
        }
        row.in_game = games_verified && games.contains(&row.identity);
        let name = row.name.as_deref().unwrap_or(&row.comm);
        let allow_default = games_verified && !row.in_game;
        row.planned_policy = policies.resolve(name, allow_default).and_then(|policy| {
            row.always_affinity = policy
                .affinity
                .as_ref()
                .filter(|affinity| affinity.kind == AffinityKind::Always)
                .map(|affinity| affinity.cpulist.to_string());
            row.always_nice = policy.nice.clone();
            row.always_ionice = policy.ionice.clone();
            controls.planned(uid, row.identity, policy)
        });
    }
}

struct RuntimeInputs {
    settings: PollingSettings,
    registrations: VecDeque<RegisterGame>,
    process_actions: VecDeque<PendingProcessAction>,
}

/// A scoped manual command waiting to be dispatched by the polling owner.
struct PendingProcessAction {
    uid: u32,
    identity: ProcessIdentity,
    action: ProcessAction,
    deadline: Instant,
    reply: mpsc::SyncSender<io::Result<()>>,
}

impl PendingProcessAction {
    /// Recheck live ownership after queuing, then give the socket handler one result.
    fn dispatch(self, sampler: &LinuxProcessSampler, controls: &mut ProcessControls) {
        let result = if Instant::now() >= self.deadline {
            Err(io::Error::new(
                io::ErrorKind::TimedOut,
                "process action expired in queue",
            ))
        } else if sampler.owned_live_identity(self.identity.pid, self.uid) != Some(self.identity) {
            Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "process lifetime changed",
            ))
        } else {
            controls.apply(self.uid, self.identity, self.action, self.deadline)
        };
        let _ = self.reply.send(result);
    }
}

struct RegisterGame {
    uid: u32,
    pid: u32,
    peer_fd: OwnedFd,
    name: String,
    deadline: Instant,
    reply: mpsc::SyncSender<Result<Registration, Arc<Vec<u8>>>>,
}

impl RegisterGame {
    /// Resolve the kernel-authenticated, still-live connection peer and persist its session registration.
    ///
    /// The pidfd, UID, and PID identify the original peer; the process sampler confirms all four UIDs
    /// and the same non-zombie PID lifetime before the registry stores its private token.
    fn register(
        &self,
        sampler: &LinuxProcessSampler,
        sessions: &mut SessionRegistry,
    ) -> Result<Registration, Arc<Vec<u8>>> {
        let mut event = libc::pollfd {
            fd: self.peer_fd.as_raw_fd(),
            events: libc::POLLIN,
            revents: 0,
        };
        if Instant::now() >= self.deadline || unsafe { libc::poll(&mut event, 1, 0) } != 0 {
            return Err(error(
                "game_peer_unavailable",
                "game registration peer is no longer available",
            ));
        }
        let Some(root) = sampler.owned_live_identity(self.pid, self.uid) else {
            return Err(error(
                "game_peer_unavailable",
                "could not verify the game registration peer",
            ));
        };
        if unsafe { libc::poll(&mut event, 1, 0) } != 0 {
            return Err(error(
                "game_peer_unavailable",
                "could not verify the game registration peer",
            ));
        }
        match sessions.register(self.uid, root, self.name.clone()) {
            Ok(registration) => Ok(registration),
            Err(err) if err.kind() == io::ErrorKind::InvalidInput => {
                Err(error("invalid_game", "invalid game registration"))
            }
            Err(_) => Err(error(
                "game_registration_failed",
                "could not save game registration",
            )),
        }
    }
}

/// Reconcile registry membership from the latest complete process scan and private marker reads.
///
/// An unavailable scan preserves the registry state; marker results are memoized per process
/// identity for this scan and never enter the public runtime frame.
fn reconcile_sessions(
    sessions: &mut SessionRegistry,
    sampler: &LinuxProcessSampler,
    processes: Option<&[ProcessSample]>,
) -> bool {
    let mut markers = HashMap::new();
    let result = sessions.reconcile_with_probes(
        processes,
        |row, token| {
            markers
                .entry(row.identity)
                .or_insert_with(|| sampler.game_marker(row))
                .as_deref()
                == Some(token)
        },
        |identity, uid| sampler.may_still_be_live(identity, uid),
    );
    result.unwrap_or_else(|err| {
        eprintln!("processlasso-daemon: game session reconciliation failed: {err}");
        false
    })
}

/// Serialize directly into a bounded buffer, rejecting complete oversized snapshots.
struct Bounded(Vec<u8>);
impl Write for Bounded {
    /// Enforce the JSON payload limit before allocation; serialization failures become errors.
    fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
        if bytes.len() > MAX_JSON.saturating_sub(self.0.len()) {
            return Err(io::Error::other("runtime exceeds wire size limit"));
        }
        self.0.extend_from_slice(bytes);
        Ok(bytes.len())
    }
    /// The in-memory frame needs no flush.
    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

/// Borrow one polling attempt and bounded scheduler status; null processes represent failed `/proc` enumeration.
#[derive(Clone, Copy, Serialize)]
struct Frame<'a> {
    version: u32,
    #[serde(rename = "type")]
    kind: &'static str,
    instance: &'a str,
    generation: u64,
    settings_revision: u64,
    processes: Option<&'a [ProcessSample]>,
    hardware: &'a HardwareSample,
    games: &'a [PublicSession],
    games_verified: bool,
    scheduler: SchedulerStatus,
}

/// Encode a runtime frame, dropping optional text enrichment if the JSON limit is exceeded.
///
/// Process identity, metrics, and compact status markers such as verified game membership remain
/// when that reduced frame fits the JSON limit (PLL-STATUS-001).
fn encode_previews(base: Frame<'_>, mut processes: Option<&mut [ProcessSample]>) -> Arc<Vec<u8>> {
    if let Some(encoded) = try_encode(Frame {
        processes: processes.as_deref(),
        ..base
    }) {
        return encoded;
    }
    let mut had_enrichment = false;
    if let Some(rows) = &mut processes {
        for row in rows.iter_mut() {
            let policy = row.planned_policy.take();
            let name = row.name.take();
            let current_affinity = row.current_affinity.take();
            let affinity_variants = row.affinity_variants.take();
            let current_ionice = row.current_ionice.take();
            let always_affinity = row.always_affinity.take();
            let always_nice = row.always_nice.take();
            let always_ionice = row.always_ionice.take();
            had_enrichment |= policy.is_some()
                || name.is_some()
                || current_affinity.is_some()
                || affinity_variants.is_some()
                || current_ionice.is_some()
                || always_affinity.is_some()
                || always_nice.is_some()
                || always_ionice.is_some();
        }
    }
    if had_enrichment {
        return encode(Frame {
            processes: processes.as_deref(),
            ..base
        });
    }
    oversized_runtime()
}

fn oversized_runtime() -> Arc<Vec<u8>> {
    error(
        "runtime_too_large",
        "runtime snapshot exceeds wire size limit",
    )
}

/// Encode one complete generation or a bounded explicit error.
fn encode(frame: Frame<'_>) -> Arc<Vec<u8>> {
    try_encode(frame).unwrap_or_else(oversized_runtime)
}

fn try_encode(frame: impl Serialize) -> Option<Arc<Vec<u8>>> {
    let mut output = Bounded(Vec::new());
    serde_json::to_writer(&mut output, &frame).ok()?;
    output.0.push(b'\n');
    Some(Arc::new(output.0))
}

/// Select the first configured monitor key, parse milliseconds, then clamp to 500–10000 ms.
///
/// The precedence matches `config.py`: `interval_ms`, `process_scan_interval_ms`,
/// `display_refresh_interval_ms`, then `rule_enforce_interval_ms`; the default is 1000 ms.
pub(crate) fn interval(store: &Store) -> Duration {
    let monitor = store.saved.settings.get("monitor");
    let value = [
        "interval_ms",
        "process_scan_interval_ms",
        "display_refresh_interval_ms",
        "rule_enforce_interval_ms",
    ]
    .into_iter()
    .find_map(|key| monitor.and_then(|m| m.get(key)));
    let millis = value
        .and_then(|v| {
            v.as_i64()
                .map(|n| n.clamp(500, 10000) as u64)
                .or_else(|| v.as_u64().map(|n| n.clamp(500, 10000)))
                .or_else(|| {
                    v.as_str()
                        .and_then(|s| s.trim().parse::<i64>().ok())
                        .map(|n| n.clamp(500, 10000) as u64)
                })
        })
        .unwrap_or(1000);
    Duration::from_millis(millis)
}

impl Runtime {
    /// Create samplers and opt-in scheduler owner, then publish generation one immediately (PLL-STATUS-001).
    ///
    /// A random instance identifier distinguishes daemon restarts. The background owner publishes
    /// later generations at the effective monitor cadence and continues independently of clients.
    pub(crate) fn start(
        settings: PollingSettings,
        session_path: PathBuf,
        allowed: &HashSet<u32>,
        scheduler_path: PathBuf,
        enable_scheduler_control: bool,
        process_state_paths: Option<ProcessStatePaths>,
    ) -> io::Result<Arc<Self>> {
        let revision = settings.revision;
        let interval = settings.interval;
        let scheduler_settings = settings.scheduler;
        let mut random = [0u8; 16];
        File::open("/dev/urandom")?.read_exact(&mut random)?;
        let instance: Arc<str> = random
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect::<String>()
            .into();
        let mut sampler = LinuxProcessSampler::system()?;
        let mut hardware = LinuxHardwareSampler::system();
        let boot_id = fs::read_to_string("/proc/sys/kernel/random/boot_id")?;
        let mut sessions = SessionRegistry::open(session_path, boot_id.trim().to_owned())?;
        sessions.retain_enrolled(allowed)?;
        let mut drm = process_state_paths
            .as_ref()
            .and_then(|_| DrmRuntime::start().ok());
        let (mut controls, mut automatic_policy) =
            AutomaticPolicy::open(process_state_paths, boot_id.trim());
        let mut scheduler = SchedulerController::new(
            enable_scheduler_control.then(SchedulerHelperBackend::system),
            scheduler_path,
            boot_id.trim().to_owned(),
        );
        let initial_hardware = hardware.sample();
        let mut samples = sampler.sample().ok();
        let mut previous_scan = samples.as_ref().and_then(|_| epoch_micros());
        let games_verified = reconcile_sessions(&mut sessions, &sampler, samples.as_deref());
        let game_members = sessions.member_identities().collect();
        let owners = process_owners(samples.as_deref());
        if samples.is_some() {
            controls.prune(&owners, &sampler);
        }
        project_policies(
            samples.as_deref_mut(),
            &settings.policies,
            allowed,
            &game_members,
            games_verified,
            &controls,
        );
        if let Some(samples) = samples.as_deref_mut() {
            automatic_policy.project_probalance_status(samples, &owners, allowed, &controls);
        }
        let allowed = allowed.clone();
        let runtime = Arc::new(Self {
            instance: instance.clone(),
            latest: Mutex::new(Publication {
                generation: 1,
                frame: encode_previews(
                    Frame {
                        version: 1,
                        kind: "runtime",
                        instance: &instance,
                        generation: 1,
                        settings_revision: revision,
                        processes: None,
                        hardware: &initial_hardware,
                        games: &sessions.public(),
                        games_verified,
                        scheduler: scheduler.reconcile(
                            revision,
                            scheduler_settings,
                            &sessions,
                            games_verified,
                        ),
                    },
                    samples.as_deref_mut(),
                ),
                owners,
            }),
            published: Condvar::new(),
            inputs: Mutex::new(RuntimeInputs {
                settings,
                registrations: VecDeque::new(),
                process_actions: VecDeque::new(),
            }),
            changed: Condvar::new(),
        });
        let worker = runtime.clone();
        thread::Builder::new()
            .name("pll-runtime".into())
            .spawn(move || {
                let mut generation = 1u64;
                let mut last_interval = interval;
                let mut last_scheduler = scheduler_settings;
                let mut next_poll = Instant::now() + last_interval;
                loop {
                    let (settings, pending, action) = {
                        let current = worker.inputs.lock().unwrap();
                        let (mut current, _) = worker
                            .changed
                            .wait_timeout_while(
                                current,
                                next_poll.saturating_duration_since(Instant::now()),
                                |current| {
                                    current.settings.interval == last_interval
                                        && current.settings.scheduler == last_scheduler
                                        && current.registrations.is_empty()
                                        && current.process_actions.is_empty()
                                },
                            )
                            .unwrap();
                        (
                            current.settings.clone(),
                            std::mem::take(&mut current.registrations),
                            current.process_actions.pop_front(),
                        )
                    };
                    for registration in pending {
                        let result = registration.register(&sampler, &mut sessions);
                        if result.is_ok() {
                            // A newly registered root confirms game demand even when other
                            // memberships need the next full scan.
                            scheduler.reconcile(
                                settings.revision,
                                settings.scheduler,
                                &sessions,
                                true,
                            );
                        }
                        let _ = registration.reply.send(result);
                    }
                    if let Some(action) = action {
                        action.dispatch(&sampler, &mut controls);
                    }
                    // Command wakes leave the nominal process scan deadline alone.
                    if settings.interval == last_interval
                        && settings.scheduler == last_scheduler
                        && Instant::now() < next_poll
                    {
                        continue;
                    }
                    last_interval = settings.interval;
                    last_scheduler = settings.scheduler;
                    let (hardware_sample, gpu) =
                        hardware.sample_with_process_metrics(previous_scan);
                    let mut samples = if previous_scan.is_some() {
                        sampler.sample_with_gpu(&gpu)
                    } else {
                        sampler.sample()
                    }
                    .ok();
                    if samples.is_none() {
                        sampler.invalidate_cpu_intervals();
                    }
                    previous_scan = samples.as_ref().and_then(|_| epoch_micros());
                    if let Some(drm) = &mut drm {
                        drm.project(
                            samples.as_deref_mut().unwrap_or(&mut []),
                            &allowed,
                            last_interval.saturating_mul(2),
                        );
                    }
                    let games_verified =
                        reconcile_sessions(&mut sessions, &sampler, samples.as_deref());
                    let game_members = sessions.member_identities().collect();
                    let owners = process_owners(samples.as_deref());
                    if samples.is_some() {
                        controls.prune(&owners, &sampler);
                    }
                    project_policies(
                        samples.as_deref_mut(),
                        &settings.policies,
                        &allowed,
                        &game_members,
                        games_verified,
                        &controls,
                    );
                    let settings_current =
                        worker.inputs.lock().unwrap().settings.revision == settings.revision;
                    if let Some(samples) = samples.as_deref().filter(|_| settings_current) {
                        automatic_policy.reconcile(PolicyPass {
                            sampler: &sampler,
                            samples,
                            owners: &owners,
                            allowed: &allowed,
                            game_members: &game_members,
                            games_verified,
                            controls: &controls,
                            probalance: &settings.probalance,
                        });
                    }
                    if let Some(samples) = samples.as_deref_mut() {
                        automatic_policy
                            .project_probalance_status(samples, &owners, &allowed, &controls);
                    }
                    // Preserve generation ordering rather than wrap to an identifier clients have seen.
                    let Some(next) = generation.checked_add(1) else {
                        return;
                    };
                    generation = next;
                    let frame = encode_previews(
                        Frame {
                            version: 1,
                            kind: "runtime",
                            instance: &instance,
                            generation,
                            settings_revision: settings.revision,
                            processes: None,
                            hardware: &hardware_sample,
                            games: &sessions.public(),
                            games_verified,
                            scheduler: scheduler.reconcile(
                                settings.revision,
                                settings.scheduler,
                                &sessions,
                                games_verified,
                            ),
                        },
                        samples.as_deref_mut(),
                    );
                    let publication = Publication {
                        generation,
                        frame,
                        owners,
                    };
                    *worker.latest.lock().unwrap() = publication;
                    worker.published.notify_all();
                    next_poll = Instant::now() + last_interval;
                }
            })?;
        Ok(runtime)
    }

    /// Publish committed revision, cadence, and typed scheduler inputs atomically (PLL-STATUS-001).
    ///
    /// The caller holds the store lock to preserve commit order. The polling thread uses this
    /// copy of the settings so a slow disk save cannot block sampling. Cadence or scheduler changes
    /// wake the owner for a fresh verified sample; other edits join the next scheduled sample.
    pub(crate) fn update_settings(&self, settings: PollingSettings) {
        let mut inputs = self.inputs.lock().unwrap();
        let changed = inputs.settings.interval != settings.interval
            || inputs.settings.scheduler != settings.scheduler;
        inputs.settings = settings;
        if changed {
            self.changed.notify_one();
        }
    }

    /// Enqueue a bounded registration command for the single polling owner and await its reply.
    ///
    /// At most 16 commands wait in the queue, and each request has a two-second deadline. The
    /// socket handler transfers the live-peer pidfd and does no process or persistence work.
    pub(crate) fn register_game(
        &self,
        uid: u32,
        pid: u32,
        peer_fd: OwnedFd,
        name: String,
    ) -> Result<Registration, Arc<Vec<u8>>> {
        if name.len() > MAX_SESSION_NAME_BYTES {
            return Err(error("invalid_game", "game name exceeds limit"));
        }
        let deadline = Instant::now() + REGISTRATION_TIMEOUT;
        let (reply, result) = mpsc::sync_channel(1);
        {
            let mut inputs = self.inputs.lock().unwrap();
            if inputs.registrations.len() >= MAX_PENDING_REGISTRATIONS {
                return Err(error("busy", "game registration queue is full"));
            }
            inputs.registrations.push_back(RegisterGame {
                uid,
                pid,
                peer_fd,
                name,
                deadline,
                reply,
            });
            self.changed.notify_one();
        }
        result
            .recv_timeout(deadline.saturating_duration_since(Instant::now()))
            .unwrap_or_else(|_| {
                Err(error(
                    "game_registration_timeout",
                    "game registration result unavailable",
                ))
            })
    }

    /// Validate a published lifetime and submit one request with a bounded wait.
    ///
    /// The worker handles it once. A timed-out caller may have lost the result of an
    /// in-flight write, so the caller must not replay the request.
    pub(crate) fn process_action(
        &self,
        instance: &str,
        identity: ProcessIdentity,
        uid: u32,
        action: ProcessAction,
    ) -> io::Result<()> {
        if instance != &*self.instance
            || self.latest.lock().unwrap().owners.get(&identity) != Some(&uid)
        {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "invalid process selection",
            ));
        }
        let deadline = Instant::now() + PROCESS_ACTION_TIMEOUT;
        let (reply, result) = mpsc::sync_channel(1);
        {
            let mut inputs = self.inputs.lock().unwrap();
            if inputs.process_actions.len() >= MAX_PENDING_PROCESS_ACTIONS {
                return Err(io::Error::other("process action queue is full"));
            }
            inputs.process_actions.push_back(PendingProcessAction {
                uid,
                identity,
                action,
                deadline,
                reply,
            });
            self.changed.notify_one();
        }
        result
            .recv_timeout(deadline.saturating_duration_since(Instant::now()))
            .unwrap_or_else(|_| {
                Err(io::Error::new(
                    io::ErrorKind::TimedOut,
                    "process action result unavailable",
                ))
            })
    }

    /// Public process details are read on demand by the connection worker. Release the
    /// publication lock before walking tasks so large groups cannot stall the main poller.
    pub(crate) fn thread_frame(&self, instance: &str, identity: ProcessIdentity) -> Arc<Vec<u8>> {
        #[derive(Serialize)]
        struct Threads {
            version: u32,
            #[serde(rename = "type")]
            kind: &'static str,
            complete: bool,
            threads: Vec<processlasso_daemon::process_sampler::ThreadSample>,
        }
        let unavailable = || {
            error(
                "threads_unavailable",
                "process changed or threads unavailable",
            )
        };
        if instance != &*self.instance {
            return unavailable();
        }
        let Some(uid) = self.latest.lock().unwrap().owners.get(&identity).copied() else {
            return unavailable();
        };
        let mut frame = Threads {
            version: 1,
            kind: "threads",
            complete: false,
            threads: Vec::new(),
        };
        let budget = MAX_JSON - serde_json::to_vec(&frame).unwrap().len();
        let Ok((threads, complete)) = LinuxProcessSampler::system()
            .and_then(|reader| reader.thread_samples(identity, uid, budget))
        else {
            return unavailable();
        };
        frame.threads = threads;
        frame.complete = complete;
        try_encode(frame).unwrap_or_else(unavailable)
    }

    /// Return the current shared frame, waiting up to one second when `after` is still current.
    ///
    /// The result is the latest complete generation, so a caller may skip intermediate frames.
    pub(crate) fn latest(&self, after: Option<u64>) -> (u64, Arc<Vec<u8>>) {
        let mut latest = self.latest.lock().unwrap();
        if after == Some(latest.generation) {
            latest = self
                .published
                .wait_timeout_while(latest, Duration::from_secs(1), |v| {
                    Some(v.generation) == after
                })
                .unwrap()
                .0;
        }
        (latest.generation, latest.frame.clone())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use processlasso_daemon::process_sampler::ProcessIdentity;
    /// Cadence preserves config.py defaults, clamps, and legacy key precedence.
    #[test]
    fn monitor_cadence_matches_configuration() {
        let path = std::env::temp_dir()
            .join(format!("pll-runtime-interval-{}", std::process::id()))
            .join("absent.json");
        let mut store = Store::open(path).unwrap();
        assert_eq!(interval(&store), Duration::from_millis(1000));
        for (monitor, expected) in [
            (serde_json::json!({"interval_ms":-1}), 500),
            (serde_json::json!({"interval_ms":10001}), 10000),
            (serde_json::json!({"interval_ms":750}), 750),
            (
                serde_json::json!({"process_scan_interval_ms":800,"display_refresh_interval_ms":900}),
                800,
            ),
            (
                serde_json::json!({"interval_ms":1200,"process_scan_interval_ms":800}),
                1200,
            ),
        ] {
            store.saved.settings.insert("monitor".into(), monitor);
            assert_eq!(interval(&store), Duration::from_millis(expected));
        }
    }

    /// Expired work never dispatches, and admission rejects stale and excess requests.
    #[test]
    fn manual_queue_bounds_and_expiration() {
        let path = std::env::temp_dir()
            .join(format!("pll-runtime-action-{}", std::process::id()))
            .join("absent.json");
        let store = Store::open(path).unwrap();
        let identity = ProcessIdentity {
            pid: 42,
            start_time_ticks: 100,
        };
        let pending = |deadline, reply| PendingProcessAction {
            identity,
            uid: 1000,
            action: ProcessAction::Nice(10),
            deadline,
            reply,
        };
        let runtime = Runtime {
            instance: "current".into(),
            latest: Mutex::new(Publication {
                generation: 1,
                frame: Arc::new(vec![]),
                owners: HashMap::from([(identity, 1000)]),
            }),
            published: Condvar::new(),
            inputs: Mutex::new(RuntimeInputs {
                settings: PollingSettings::from_store(&store),
                registrations: VecDeque::new(),
                process_actions: (0..MAX_PENDING_PROCESS_ACTIONS)
                    .map(|_| pending(Instant::now(), mpsc::sync_channel(1).0))
                    .collect(),
            }),
            changed: Condvar::new(),
        };
        for (instance, uid) in [("stale", 1000), ("current", 1001)] {
            assert_eq!(
                runtime
                    .process_action(instance, identity, uid, ProcessAction::Nice(4))
                    .unwrap_err()
                    .kind(),
                io::ErrorKind::PermissionDenied,
            );
        }
        assert_eq!(
            runtime
                .process_action("current", identity, 1000, ProcessAction::Nice(4))
                .unwrap_err()
                .to_string(),
            "process action queue is full",
        );
        assert_eq!(
            runtime.inputs.lock().unwrap().process_actions.len(),
            MAX_PENDING_PROCESS_ACTIONS
        );

        let (reply, result) = mpsc::sync_channel(1);
        pending(Instant::now(), reply).dispatch(
            &LinuxProcessSampler::system().unwrap(),
            &mut ProcessControls::open(None, "fixture"),
        );
        assert_eq!(
            result.try_recv().unwrap().unwrap_err().kind(),
            io::ErrorKind::TimedOut
        );
    }

    /// Check saved controls survive manual suppression and game membership uses verified lifetimes.
    ///
    /// The fixture also checks that defaults remain separate from explicit rules, unknown names
    /// receive no saved fields, and owners outside the allowlist receive no projected state.
    #[test]
    fn saved_process_state_and_verified_membership() {
        use processlasso_daemon::{
            manual_overrides::{ManualOverrides, PolicyField},
            process_policy::{IoPriority, NicePolicy},
        };
        let row = ProcessSample {
            identity: ProcessIdentity {
                pid: 42,
                start_time_ticks: 7,
            },
            parent_pid: 1,
            comm: "worker".into(),
            name: Some("Game.EXE".into()),
            planned_policy: None,
            current_affinity: None,
            affinity_variants: None,
            current_ionice: None,
            always_affinity: None,
            always_nice: None,
            always_ionice: None,
            in_game: false,
            uids: [1000; 4],
            is_zombie: false,
            nice: 0,
            probalance_status: None,
            mem_rss: 0,
            cpu_percent: 0.0,
            gpu_percent: None,
            gpu_memory_used: None,
        };
        let policies = PolicySet::from_settings(
            serde_json::json!({
                "cpu": {"default_affinity":"0-1"},
                "process_policies": [
                    {"process_name":"game.exe", "affinity":"4,2-3", "nice":5,
                     "ionice_class":2, "ionice_level":4}
                ]
            })
            .as_object()
            .unwrap(),
        );
        let path =
            std::env::temp_dir().join(format!("pll-runtime-state-{}.json", std::process::id()));
        let mut overrides = ManualOverrides::open(path.clone(), "boot").unwrap();
        overrides
            .record(1000, row.identity, PolicyField::Affinity)
            .unwrap();
        overrides
            .record(1000, row.identity, PolicyField::Nice)
            .unwrap();
        overrides
            .record(1000, row.identity, PolicyField::IoPriority)
            .unwrap();
        let controls = ProcessControls::open(Some(path.clone()), "boot");
        let allowed = HashSet::from([1000]);
        let members = HashSet::from([row.identity]);
        let mut rows = [row.clone()];
        project_policies(
            Some(&mut rows),
            &policies,
            &allowed,
            &members,
            true,
            &controls,
        );
        assert_eq!(rows[0].always_affinity.as_deref(), Some("2-4"));
        assert_eq!(rows[0].always_nice, Some(NicePolicy::Absolute { value: 5 }));
        assert_eq!(
            rows[0].always_ionice,
            Some(IoPriority {
                class: 2,
                level: Some(4),
            })
        );
        assert!(rows[0].planned_policy.is_none());
        assert!(rows[0].in_game);
        let mut unverified = [row.clone()];
        project_policies(
            Some(&mut unverified),
            &policies,
            &allowed,
            &members,
            false,
            &controls,
        );
        assert!(!unverified[0].in_game);
        let mut reused = [ProcessSample {
            identity: ProcessIdentity {
                start_time_ticks: 8,
                ..row.identity
            },
            ..row.clone()
        }];
        project_policies(
            Some(&mut reused),
            &policies,
            &allowed,
            &members,
            true,
            &controls,
        );
        assert!(!reused[0].in_game);
        let mut fallback = [ProcessSample {
            identity: ProcessIdentity {
                start_time_ticks: 9,
                ..row.identity
            },
            name: None,
            comm: "other".into(),
            ..row.clone()
        }];
        project_policies(
            Some(&mut fallback),
            &policies,
            &allowed,
            &HashSet::new(),
            true,
            &controls,
        );
        assert!(fallback[0].always_affinity.is_none());
        assert!(fallback[0].always_nice.is_none());
        assert!(fallback[0].always_ionice.is_none());
        assert_eq!(
            fallback[0]
                .planned_policy
                .as_ref()
                .unwrap()
                .affinity
                .as_ref()
                .unwrap()
                .kind,
            AffinityKind::Default
        );
        let mut denied = [row];
        project_policies(
            Some(&mut denied),
            &policies,
            &HashSet::new(),
            &members,
            true,
            &controls,
        );
        assert!(denied[0].always_affinity.is_none());
        assert!(denied[0].always_nice.is_none());
        fs::remove_file(path).unwrap();
    }

    /// Check that failed process enumeration becomes null and oversized frames become bounded errors.
    #[test]
    fn unavailable_and_oversized_frames() {
        let hardware = HardwareSample {
            cpu_percent: None,
            cpu_mhz: None,
            ram: None,
            gpus: None,
        };
        let frame = Frame {
            version: 1,
            kind: "runtime",
            instance: "instance",
            generation: 1,
            settings_revision: 0,
            processes: None,
            hardware: &hardware,
            games: &[],
            games_verified: false,
            scheduler: SchedulerStatus {
                state: crate::scheduler_runtime::SchedulerState::Disabled,
                applied_revision: None,
                observed_preference: None,
            },
        };
        let failed: serde_json::Value = serde_json::from_slice(&encode(frame)).unwrap();
        assert!(failed["processes"].is_null());
        assert!(failed["hardware"].is_object());
        assert!(failed["hardware"]["cpu_mhz"].is_null());
        assert!(failed["hardware"]["ram"].is_null());
        assert_eq!(failed["games_verified"], false);
        let sample = ProcessSample {
            identity: ProcessIdentity {
                pid: 1,
                start_time_ticks: 2,
            },
            parent_pid: 0,
            comm: "x".repeat(MAX_JSON),
            name: None,
            planned_policy: None,
            current_affinity: None,
            affinity_variants: None,
            current_ionice: None,
            always_affinity: None,
            always_nice: None,
            always_ionice: None,
            in_game: false,
            uids: [0; 4],
            is_zombie: false,
            nice: 0,
            probalance_status: None,
            mem_rss: 0,
            cpu_percent: 0.0,
            gpu_percent: None,
            gpu_memory_used: None,
        };
        let mut preview = [ProcessSample {
            comm: "worker".into(),
            name: Some("x".repeat(MAX_JSON)),
            current_affinity: Some("1,".repeat(MAX_JSON)),
            affinity_variants: Some(3),
            always_affinity: Some("2,".repeat(MAX_JSON)),
            always_nice: Some(processlasso_daemon::process_policy::NicePolicy::Absolute {
                value: 5,
            }),
            current_ionice: Some((2, 4)),
            always_ionice: Some(processlasso_daemon::process_policy::IoPriority {
                class: 2,
                level: Some(4),
            }),
            in_game: true,
            probalance_status: Some(processlasso_daemon::probalance::ProBalanceStatus::Throttled),
            ..sample.clone()
        }];
        let trimmed = encode_previews(frame, Some(&mut preview));
        let public: serde_json::Value = serde_json::from_slice(&trimmed).unwrap();
        assert_eq!(public["processes"][0]["comm"], "worker");
        assert_eq!(public["processes"][0]["probalance_status"], "throttled");
        assert!(public["processes"][0].get("name").is_none());
        assert!(public["processes"][0].get("current_affinity").is_none());
        assert!(public["processes"][0].get("affinity_variants").is_none());
        assert!(public["processes"][0].get("always_affinity").is_none());
        assert!(public["processes"][0].get("current_ionice").is_none());
        assert!(public["processes"][0].get("always_ionice").is_none());
        assert!(public["processes"][0].get("always_nice").is_none());
        assert_eq!(public["processes"][0]["in_game"], true);

        let oversized = encode(Frame {
            generation: 2,
            processes: Some(&[sample]),
            games_verified: true,
            ..frame
        });
        assert!(oversized.len() <= MAX_JSON + 1);
        let failed: serde_json::Value = serde_json::from_slice(&oversized).unwrap();
        assert_eq!(failed["code"], "runtime_too_large");
    }
}
