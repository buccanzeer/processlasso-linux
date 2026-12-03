//! Provides the PLL-STATUS-001 process and hardware polling owner and bounded runtime frames.
//!
//! The polling thread creates the process and hardware samplers, publishes an initial frame, and
//! then publishes one generation per monitor interval. Each frame includes its daemon instance,
//! generation, settings revision, process result, and independently optional hardware readings.
//!
//! # Boundaries
//!
//! This module owns sampler and session-registry lifetimes, cadence, bounded game-registration
//! commands, and one latest complete frame. Client connections read replaceable publications, so
//! subscriber lifetimes do not control sampling or retain intermediate generations.
use crate::{
    settings::{error, Store},
    MAX_JSON,
};
use processlasso_daemon::{
    hardware::{HardwareSample, LinuxHardwareSampler},
    process_sampler::{LinuxProcessSampler, ProcessSample},
    sessions::{PublicSession, SessionRegistry, MAX_SESSION_NAME_BYTES},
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
    time::{Duration, Instant},
};

const MAX_PENDING_REGISTRATIONS: usize = 16;
const REGISTRATION_TIMEOUT: Duration = Duration::from_secs(2);

/// Latest immutable publication and effective cadence for the single sampler owner.
pub(crate) struct Runtime {
    latest: Mutex<(u64, Arc<Vec<u8>>)>,
    published: Condvar,
    inputs: Mutex<RuntimeInputs>,
    changed: Condvar,
}

#[derive(Clone, Copy)]
struct PollingSettings {
    revision: u64,
    interval: Duration,
}

struct RuntimeInputs {
    settings: PollingSettings,
    registrations: VecDeque<RegisterGame>,
}

struct RegisterGame {
    uid: u32,
    pid: u32,
    peer_fd: OwnedFd,
    name: String,
    deadline: Instant,
    reply: mpsc::SyncSender<Arc<Vec<u8>>>,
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
    ) -> Arc<Vec<u8>> {
        let mut event = libc::pollfd {
            fd: self.peer_fd.as_raw_fd(),
            events: libc::POLLIN,
            revents: 0,
        };
        if Instant::now() >= self.deadline || unsafe { libc::poll(&mut event, 1, 0) } != 0 {
            return error(
                "game_peer_unavailable",
                "game registration peer is no longer available",
            );
        }
        let Some(root) = sampler.owned_live_identity(self.pid, self.uid) else {
            return error(
                "game_peer_unavailable",
                "could not verify the game registration peer",
            );
        };
        if unsafe { libc::poll(&mut event, 1, 0) } != 0 {
            return error(
                "game_peer_unavailable",
                "could not verify the game registration peer",
            );
        }
        match sessions.register(self.uid, root, self.name.clone()) {
            Ok(registration) => {
                let mut frame = serde_json::to_vec(&serde_json::json!({
                    "version":1,"type":"game_registered","id":registration.id,"token":registration.token
                })).expect("registration response is serializable");
                frame.push(b'\n');
                Arc::new(frame)
            }
            Err(err) if err.kind() == io::ErrorKind::InvalidInput => {
                error("invalid_game", "invalid game registration")
            }
            Err(_) => error(
                "game_registration_failed",
                "could not save game registration",
            ),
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

/// Borrow one polling attempt during encoding; null processes represent failed `/proc` enumeration.
#[derive(Serialize)]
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
}

/// Encode one complete generation or a bounded explicit error (PLL-STATUS-001).
fn encode(
    instance: &str,
    generation: u64,
    revision: u64,
    processes: Option<&[ProcessSample]>,
    hardware: &HardwareSample,
    games: &[PublicSession],
    games_verified: bool,
) -> Arc<Vec<u8>> {
    let mut output = Bounded(Vec::new());
    let frame = Frame {
        version: 1,
        kind: "runtime",
        instance,
        generation,
        settings_revision: revision,
        processes,
        hardware,
        games,
        games_verified,
    };
    if serde_json::to_writer(&mut output, &frame).is_err() {
        return error(
            "runtime_too_large",
            "runtime snapshot exceeds wire size limit",
        );
    }
    output.0.push(b'\n');
    Arc::new(output.0)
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
    /// Create one process sampler and one hardware sampler, then publish generation one immediately.
    ///
    /// A random instance identifier distinguishes daemon restarts. The background owner publishes
    /// later generations at the effective monitor cadence and continues independently of clients.
    pub(crate) fn start(
        revision: u64,
        interval: Duration,
        session_path: PathBuf,
        allowed: &HashSet<u32>,
    ) -> io::Result<Arc<Self>> {
        let mut random = [0u8; 16];
        File::open("/dev/urandom")?.read_exact(&mut random)?;
        let instance: String = random.iter().map(|b| format!("{b:02x}")).collect();
        let mut sampler = LinuxProcessSampler::system()?;
        let mut hardware = LinuxHardwareSampler::system();
        let boot_id = fs::read_to_string("/proc/sys/kernel/random/boot_id")?;
        let mut sessions = SessionRegistry::open(session_path, boot_id.trim().to_owned())?;
        sessions.retain_enrolled(allowed)?;
        let samples = sampler.sample().ok();
        let games_verified = reconcile_sessions(&mut sessions, &sampler, samples.as_deref());
        let runtime = Arc::new(Self {
            latest: Mutex::new((
                1,
                encode(
                    &instance,
                    1,
                    revision,
                    samples.as_deref(),
                    &hardware.sample(),
                    &sessions.public(),
                    games_verified,
                ),
            )),
            published: Condvar::new(),
            inputs: Mutex::new(RuntimeInputs {
                settings: PollingSettings { revision, interval },
                registrations: VecDeque::new(),
            }),
            changed: Condvar::new(),
        });
        let worker = runtime.clone();
        thread::Builder::new()
            .name("pll-runtime".into())
            .spawn(move || {
                let mut generation = 1u64;
                let mut last_interval = interval;
                let mut next_poll = Instant::now() + last_interval;
                loop {
                    let (settings, pending) = {
                        let current = worker.inputs.lock().unwrap();
                        let (mut current, _) = worker
                            .changed
                            .wait_timeout_while(
                                current,
                                next_poll.saturating_duration_since(Instant::now()),
                                |current| {
                                    current.settings.interval == last_interval
                                        && current.registrations.is_empty()
                                },
                            )
                            .unwrap();
                        (current.settings, std::mem::take(&mut current.registrations))
                    };
                    for registration in pending {
                        let frame = registration.register(&sampler, &mut sessions);
                        let _ = registration.reply.send(frame);
                    }
                    if settings.interval == last_interval && Instant::now() < next_poll {
                        continue;
                    }
                    last_interval = settings.interval;
                    let samples = sampler.sample().ok();
                    let games_verified =
                        reconcile_sessions(&mut sessions, &sampler, samples.as_deref());
                    // Preserve generation ordering rather than wrap to an identifier clients have seen.
                    let Some(next) = generation.checked_add(1) else {
                        return;
                    };
                    generation = next;
                    let frame = encode(
                        &instance,
                        generation,
                        settings.revision,
                        samples.as_deref(),
                        &hardware.sample(),
                        &sessions.public(),
                        games_verified,
                    );
                    *worker.latest.lock().unwrap() = (generation, frame);
                    worker.published.notify_all();
                    next_poll = Instant::now() + last_interval;
                }
            })?;
        Ok(runtime)
    }

    /// Publish an accepted revision and its cadence together, waking on an interval change.
    ///
    /// The caller holds the store lock to preserve commit order. The polling thread uses this
    /// copy of the settings so a slow disk save cannot block sampling.
    pub(crate) fn update_settings(&self, revision: u64, interval: Duration) {
        let mut inputs = self.inputs.lock().unwrap();
        let interval_changed = inputs.settings.interval != interval;
        inputs.settings = PollingSettings { revision, interval };
        if interval_changed {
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
    ) -> Arc<Vec<u8>> {
        if name.len() > MAX_SESSION_NAME_BYTES {
            return error("invalid_game", "game name exceeds limit");
        }
        let deadline = Instant::now() + REGISTRATION_TIMEOUT;
        let (reply, result) = mpsc::sync_channel(1);
        {
            let mut inputs = self.inputs.lock().unwrap();
            if inputs.registrations.len() >= MAX_PENDING_REGISTRATIONS {
                return error("busy", "game registration queue is full");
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
                error(
                    "game_registration_timeout",
                    "game registration result unavailable",
                )
            })
    }

    /// Return the current shared frame, waiting up to one second when `after` is still current.
    ///
    /// The result is the latest complete generation, so a caller may skip intermediate frames.
    pub(crate) fn latest(&self, after: Option<u64>) -> (u64, Arc<Vec<u8>>) {
        let mut latest = self.latest.lock().unwrap();
        if after == Some(latest.0) {
            latest = self
                .published
                .wait_timeout_while(latest, Duration::from_secs(1), |v| Some(v.0) == after)
                .unwrap()
                .0;
        }
        latest.clone()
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

    /// Check that failed process enumeration becomes null and oversized frames become bounded errors.
    #[test]
    fn unavailable_and_oversized_frames() {
        let hardware = HardwareSample {
            cpu_percent: None,
            ram: None,
            gpus: None,
        };
        let failed: serde_json::Value =
            serde_json::from_slice(&encode("instance", 1, 0, None, &hardware, &[], false)).unwrap();
        assert!(failed["processes"].is_null());
        assert!(failed["hardware"].is_object());
        assert!(failed["hardware"]["ram"].is_null());
        assert_eq!(failed["games_verified"], false);
        let sample = ProcessSample {
            identity: ProcessIdentity {
                pid: 1,
                start_time_ticks: 2,
            },
            parent_pid: 0,
            comm: "x".repeat(MAX_JSON),
            uids: [0; 4],
            is_zombie: false,
            nice: 0,
            mem_rss: 0,
            cpu_percent: 0.0,
        };
        let oversized = encode("instance", 2, 0, Some(&[sample]), &hardware, &[], true);
        assert!(oversized.len() <= MAX_JSON + 1);
        let failed: serde_json::Value = serde_json::from_slice(&oversized).unwrap();
        assert_eq!(failed["code"], "runtime_too_large");
    }
}
