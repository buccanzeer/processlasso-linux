//! Provides the PLL-STATUS-001 version-1 local settings and runtime service.
//!
//! The service authenticates Unix-socket peers by UID, serves bounded newline-delimited JSON,
//! serializes durable settings revisions, and publishes one daemon-owned process and hardware
//! sampling loop through latest-value runtime frames, with opt-in scheduler reconciliation.
//!
//! # Boundaries
//!
//! The service accepts explicit development UIDs or local production group enrollment, persists
//! settings and game membership, and owns the socket protocol plus its bounded registration
//! ingress. Runtime polling publishes process, game, device, and scheduler status. Scheduler
//! control is disabled unless startup explicitly opts in.
//! Development startup binds the requested socket path as-is; an operator verifies and removes a
//! stale development socket before restarting. Production adopts the manager-owned listening socket
//! and snapshots root-managed local enrollment before starting workers.
mod activation;
mod automatic_policy;
mod drm_runtime;
mod launch_placement;
mod process_control;
mod runtime;
mod scheduler_runtime;
mod settings;
use launch_placement::LaunchPlacementRequest;
use process_control::ProcessAction;
use processlasso_daemon::{
    local_accounts::{enrolled_accounts, ENROLLMENT_GROUP},
    process_sampler::ProcessIdentity,
    process_signal::ProcessSignal,
};
use serde::Deserialize;
use serde_json::{Map, Value};
use settings::{error, wire, Store};
use std::{
    collections::{HashMap, HashSet},
    fs::{self, File, OpenOptions},
    io::{self, BufRead, BufReader, Read, Write},
    os::{
        fd::{AsRawFd, FromRawFd, OwnedFd},
        unix::{
            fs::{OpenOptionsExt, PermissionsExt},
            net::{UnixListener, UnixStream},
        },
    },
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicUsize, Ordering},
        mpsc, Arc, Mutex,
    },
    thread,
    time::Duration,
};
const MAX_JSON: usize = 1024 * 1024;
const MAX_CONNECTIONS: usize = 32;
const QUEUE_DEPTH: usize = 16;
const MAX_SUBSCRIBERS: usize = 24;

/// Shared stream admission caps settings and runtime subscriptions at 24, preserving eight
/// connection slots under the 32-connection limit for non-stream requests (PLL-STATUS-001).
struct Subscription(Arc<AtomicUsize>);
impl Subscription {
    /// Atomically reserve a settings or runtime stream slot.
    fn acquire(budget: &Arc<AtomicUsize>) -> Option<Self> {
        let mut count = budget.load(Ordering::SeqCst);
        loop {
            if count >= MAX_SUBSCRIBERS {
                return None;
            }
            match budget.compare_exchange(count, count + 1, Ordering::SeqCst, Ordering::SeqCst) {
                Ok(_) => return Some(Self(budget.clone())),
                Err(current) => count = current,
            }
        }
    }
}
impl Drop for Subscription {
    /// Release stream admission on disconnect, timeout, or write error.
    fn drop(&mut self) {
        self.0.fetch_sub(1, Ordering::SeqCst);
    }
}

/// Subscription sockets send events only; closure or client data ends the stream.
fn subscription_closed(stream: &UnixStream) -> bool {
    let mut event = libc::pollfd {
        fd: stream.as_raw_fd(),
        events: libc::POLLIN,
        revents: 0,
    };
    unsafe { libc::poll(&mut event, 1, 0) != 0 }
}

/// CLI paths and kernel-authenticated UID enrollment (PLL-STATUS-001).
struct Options {
    socket: Option<PathBuf>,
    systemd_socket: bool,
    enrollment_group: bool,
    state: PathBuf,
    runtime_state_dir: Option<PathBuf>,
    allowed: HashSet<u32>,
    enable_scheduler_control: bool,
}
impl Options {
    /// Parse explicit state and either development UID enrollment or systemd activation (PLL-STATUS-001).
    fn parse() -> Result<Self, String> {
        Self::parse_args(std::env::args().skip(1))
    }

    /// Parse exclusive activation/enrollment modes and valueless opt-ins (PLL-STATUS-001).
    fn parse_args(mut args: impl Iterator<Item = String>) -> Result<Self, String> {
        let (mut socket, mut state, mut allowed) = (None, None, HashSet::new());
        let mut enable_scheduler_control = false;
        let mut systemd_socket = false;
        let mut enrollment_group = false;
        let mut runtime_state_dir = None;
        while let Some(arg) = args.next() {
            if arg == "--systemd-socket" {
                if systemd_socket {
                    return Err(format!("unknown or duplicate option {arg}"));
                }
                systemd_socket = true;
                continue;
            }
            if arg == "--enable-scheduler-control" {
                if enable_scheduler_control {
                    return Err(format!("unknown or duplicate option {arg}"));
                }
                enable_scheduler_control = true;
                continue;
            }
            let value = args
                .next()
                .ok_or_else(|| format!("missing value for {arg}"))?;
            match arg.as_str() {
                "--socket" if socket.is_none() => socket = Some(PathBuf::from(value)),
                "--enrollment-group" if !enrollment_group => {
                    if value != ENROLLMENT_GROUP {
                        return Err("--enrollment-group must be processlasso-users".into());
                    }
                    enrollment_group = true;
                }
                "--state" if state.is_none() => state = Some(PathBuf::from(value)),
                "--runtime-state-dir" if runtime_state_dir.is_none() => {
                    runtime_state_dir = Some(PathBuf::from(value));
                }
                "--allow-uid" => {
                    allowed.insert(value.parse().map_err(|_| "invalid UID")?);
                }
                _ => return Err(format!("unknown or duplicate option {arg}")),
            }
        }
        if systemd_socket {
            if socket.is_some() || !enrollment_group || !allowed.is_empty() {
                return Err("--systemd-socket requires --enrollment-group and excludes --socket/--allow-uid".into());
            }
        } else {
            if enrollment_group {
                return Err("--enrollment-group requires --systemd-socket".into());
            }
            if allowed.is_empty() {
                return Err("at least one --allow-uid is required".into());
            }
            if socket.is_none() {
                return Err("--socket is required".into());
            }
        }
        Ok(Self {
            socket,
            systemd_socket,
            enrollment_group,
            state: state.ok_or("--state is required")?,
            runtime_state_dir,
            allowed,
            enable_scheduler_control,
        })
    }
}

#[derive(Clone, Copy)]
struct Peer {
    uid: u32,
    pid: u32,
}

/// Read the kernel-authenticated peer UID and PID for this Unix connection.
fn peer_credentials(stream: &UnixStream) -> io::Result<Peer> {
    let mut creds: libc::ucred = unsafe { std::mem::zeroed() };
    let mut len = std::mem::size_of::<libc::ucred>() as libc::socklen_t;
    let result = unsafe {
        libc::getsockopt(
            stream.as_raw_fd(),
            libc::SOL_SOCKET,
            libc::SO_PEERCRED,
            &mut creds as *mut _ as *mut libc::c_void,
            &mut len,
        )
    };
    if result != 0 {
        return Err(io::Error::last_os_error());
    }
    if len as usize != std::mem::size_of::<libc::ucred>() || creds.pid <= 0 {
        return Err(io::Error::other("invalid peer credentials"));
    }
    Ok(Peer {
        uid: creds.uid,
        pid: creds.pid as u32,
    })
}

/// Obtain a kernel-pinned pidfd with `SO_PEERPIDFD` (Linux 6.5+) for game registration.
///
/// The runtime checks the live connection peer around its `/proc` identity reads, so PID reuse
/// cannot transfer a registration to a different process. The operation requires kernel support.
fn peer_pidfd(stream: &UnixStream) -> io::Result<OwnedFd> {
    let mut fd: libc::c_int = -1;
    let mut len = std::mem::size_of_val(&fd) as libc::socklen_t;
    let result = unsafe {
        libc::getsockopt(
            stream.as_raw_fd(),
            libc::SOL_SOCKET,
            libc::SO_PEERPIDFD,
            (&mut fd as *mut libc::c_int).cast(),
            &mut len,
        )
    };
    if result != 0 {
        return Err(io::Error::last_os_error());
    }
    if fd < 0 {
        return Err(io::Error::other("invalid peer pidfd"));
    }
    // A successful SO_PEERPIDFD call transfers a new descriptor to this process.
    let fd = unsafe { OwnedFd::from_raw_fd(fd) };
    if len as usize != std::mem::size_of::<libc::c_int>() {
        return Err(io::Error::other("invalid peer pidfd reply"));
    }
    Ok(fd)
}

/// Settings scope; account identity always comes from the kernel-authenticated peer.
#[derive(Clone, Copy, Default, Deserialize)]
#[serde(rename_all = "snake_case")]
enum SettingsScope {
    #[default]
    Shared,
    Account,
}

/// One store per enrolled UID bounds cached state by enrollment and the per-store wire limit.
type AccountStores = HashMap<u32, Arc<Mutex<Store>>>;

/// Strict version-1 request envelope; unknown fields and request types are rejected.
#[derive(Deserialize)]
#[serde(tag = "type", deny_unknown_fields)]
enum Request {
    #[serde(rename = "get")]
    Get {
        version: u32,
        #[serde(default)]
        scope: SettingsScope,
    },
    #[serde(rename = "subscribe")]
    Subscribe {
        version: u32,
        #[serde(default)]
        scope: SettingsScope,
    },
    #[serde(rename = "get_runtime")]
    GetRuntime { version: u32 },
    #[serde(rename = "get_threads")]
    GetThreads {
        version: u32,
        instance: String,
        pid: u32,
        start_time_ticks: u64,
    },
    #[serde(rename = "subscribe_runtime")]
    SubscribeRuntime { version: u32 },
    #[serde(rename = "register_game")]
    RegisterGame {
        version: u32,
        name: String,
        placement: Option<LaunchPlacementRequest>,
    },
    #[serde(rename = "signal_process")]
    SignalProcess {
        version: u32,
        instance: String,
        pid: u32,
        start_time_ticks: u64,
        signal: ProcessSignal,
    },
    #[serde(rename = "renice_process")]
    ReniceProcess {
        version: u32,
        instance: String,
        pid: u32,
        start_time_ticks: u64,
        nice: i32,
    },
    #[serde(rename = "set_process_affinity")]
    SetProcessAffinity {
        version: u32,
        instance: String,
        pid: u32,
        start_time_ticks: u64,
        cpulist: String,
    },
    #[serde(rename = "set_process_ionice")]
    SetProcessIonice {
        version: u32,
        instance: String,
        pid: u32,
        start_time_ticks: u64,
        class: u8,
        level: u8,
    },
    #[serde(rename = "patch")]
    Patch {
        version: u32,
        base_revision: u64,
        #[serde(default)]
        scope: SettingsScope,
        changes: Map<String, Value>,
    },
}

/// Serve bounded requests, selecting private settings and placement only by authenticated peer UID.
///
/// Account commits publish only to that UID; shared commits update runtime policy. A successful
/// `register_game` reply returns its session ID and marker token only to that caller.
fn connection(
    mut stream: UnixStream,
    peer: Peer,
    store: Arc<Mutex<Store>>,
    accounts: Arc<AccountStores>,
    runtime: Arc<runtime::Runtime>,
    budget: Arc<AtomicUsize>,
    process_actions_enabled: bool,
) -> io::Result<()> {
    stream.set_read_timeout(Some(Duration::from_secs(30)))?;
    stream.set_write_timeout(Some(Duration::from_secs(5)))?;
    let mut reader = BufReader::new(stream.try_clone()?);
    loop {
        let mut line = Vec::new();
        let count = reader
            .by_ref()
            .take((MAX_JSON + 2) as u64)
            .read_until(b'\n', &mut line)?;
        if count == 0 {
            return Ok(());
        }
        if line.last() != Some(&b'\n') || line.len() > MAX_JSON + 1 {
            stream.write_all(&error("request_too_large", "expected bounded newline JSON"))?;
            return Ok(());
        }
        let request = match serde_json::from_slice::<Request>(&line) {
            Ok(r) => r,
            Err(_) => {
                stream.write_all(&error("invalid_request", "invalid versioned request"))?;
                continue;
            }
        };
        let version = match &request {
            Request::Get { version, .. }
            | Request::Subscribe { version, .. }
            | Request::Patch { version, .. }
            | Request::GetRuntime { version }
            | Request::GetThreads { version, .. }
            | Request::SubscribeRuntime { version }
            | Request::RegisterGame { version, .. }
            | Request::SignalProcess { version, .. }
            | Request::ReniceProcess { version, .. }
            | Request::SetProcessAffinity { version, .. }
            | Request::SetProcessIonice { version, .. } => *version,
        };
        if version != 1 {
            stream.write_all(&error("unsupported_version", "protocol version must be 1"))?;
            continue;
        }
        if let Request::GetThreads {
            instance,
            pid,
            start_time_ticks,
            ..
        } = request
        {
            let identity = ProcessIdentity {
                pid,
                start_time_ticks,
            };
            stream.write_all(&runtime.thread_frame(&instance, identity))?;
            continue;
        }
        if let Request::RegisterGame {
            name, placement, ..
        } = request
        {
            let placement = if let Some(request) = placement {
                let result = {
                    let locked = accounts[&peer.uid].lock().unwrap();
                    launch_placement::prepare(&locked.saved, &request)
                };
                match result {
                    Ok(placement) => Some(placement),
                    Err(response) => {
                        stream.write_all(&response)?;
                        continue;
                    }
                }
            } else {
                None
            };
            let registration = peer_pidfd(&stream)
                .map_err(|_| {
                    error(
                        "game_peer_unavailable",
                        "could not obtain a live game registration peer",
                    )
                })
                .and_then(|fd| runtime.register_game(peer.uid, peer.pid, fd, name));
            match registration {
                Ok(registered) => {
                    let mut payload = serde_json::json!({
                        "version": 1, "type": "game_registered",
                        "id": registered.id, "token": registered.token,
                    });
                    if let Some(placement) = placement {
                        payload["placement"] = serde_json::json!(placement);
                    }
                    let mut frame = serde_json::to_vec(&payload)?;
                    frame.push(b'\n');
                    stream.write_all(&frame)?;
                }
                Err(response) => stream.write_all(&response)?,
            }
            continue;
        }
        let action = match &request {
            Request::SignalProcess {
                instance,
                pid,
                start_time_ticks,
                signal,
                ..
            } => Some((
                instance,
                *pid,
                *start_time_ticks,
                ProcessAction::Signal(*signal),
                "process_signaled",
            )),
            Request::ReniceProcess {
                instance,
                pid,
                start_time_ticks,
                nice,
                ..
            } => Some((
                instance,
                *pid,
                *start_time_ticks,
                ProcessAction::Nice(*nice),
                "process_reniced",
            )),
            Request::SetProcessAffinity {
                instance,
                pid,
                start_time_ticks,
                cpulist,
                ..
            } => Some((
                instance,
                *pid,
                *start_time_ticks,
                ProcessAction::Affinity(cpulist.clone()),
                "process_affinity_set",
            )),
            Request::SetProcessIonice {
                instance,
                pid,
                start_time_ticks,
                class,
                level,
                ..
            } => Some((
                instance,
                *pid,
                *start_time_ticks,
                ProcessAction::IoPriority {
                    class: *class,
                    level: *level,
                },
                "process_ionice_set",
            )),
            _ => None,
        };
        if let Some((instance, pid, start_time_ticks, operation, reply)) = action {
            let identity = ProcessIdentity {
                pid,
                start_time_ticks,
            };
            let response = if !process_actions_enabled {
                error(
                    "process_action_unavailable",
                    "process actions require the system helper",
                )
            } else {
                match runtime.process_action(instance, identity, peer.uid, operation) {
                    Ok(()) => {
                        Arc::new(format!("{{\"version\":1,\"type\":\"{reply}\"}}\n").into_bytes())
                    }
                    Err(err) => match err.kind() {
                        io::ErrorKind::PermissionDenied => error(
                            "process_action_denied",
                            "process selection is stale, belongs to another account, or was refused by Linux",
                        ),
                        io::ErrorKind::InvalidData | io::ErrorKind::InvalidInput => {
                            error("invalid_process_action", "invalid process action")
                        }
                        io::ErrorKind::WouldBlock => error(
                            "process_action_partial",
                            "some thread writes succeeded before the full action could be verified",
                        ),
                        _ => error(
                            "process_action_unavailable",
                            "the daemon could not confirm the full process action",
                        ),
                    },
                }
            };
            stream.write_all(&response)?;
            continue;
        }
        if matches!(
            request,
            Request::GetRuntime { .. } | Request::SubscribeRuntime { .. }
        ) {
            if matches!(request, Request::GetRuntime { .. }) {
                stream.write_all(&runtime.latest(None).1)?;
                continue;
            }
            let Some(_slot) = Subscription::acquire(&budget) else {
                stream.write_all(&error("busy", "subscriber limit reached"))?;
                return Ok(());
            };
            let (mut generation, frame) = runtime.latest(None);
            stream.write_all(&frame)?;
            loop {
                let (next, frame) = runtime.latest(Some(generation));
                if next != generation {
                    stream.write_all(&frame)?;
                    generation = next;
                }
                if subscription_closed(&stream) {
                    return Ok(());
                }
            }
        }
        let account_scope = matches!(
            request,
            Request::Get {
                scope: SettingsScope::Account,
                ..
            } | Request::Patch {
                scope: SettingsScope::Account,
                ..
            } | Request::Subscribe {
                scope: SettingsScope::Account,
                ..
            }
        );
        let selected = if account_scope {
            &accounts[&peer.uid]
        } else {
            &store
        };
        let mut locked = selected.lock().unwrap();
        match request {
            Request::Get { .. } => {
                let response = wire(&locked.saved, "snapshot").unwrap();
                drop(locked);
                stream.write_all(&response)?;
            }
            Request::Patch {
                base_revision,
                changes,
                ..
            } => {
                let previous_revision = locked.saved.revision;
                let response = locked.patch(base_revision, &changes);
                if !account_scope && locked.saved.revision != previous_revision {
                    runtime.update_settings(runtime::PollingSettings::from_store(&locked));
                }
                drop(locked);
                stream.write_all(&response)?;
            }
            Request::Subscribe { .. } => {
                let Some(_slot) = Subscription::acquire(&budget) else {
                    drop(locked);
                    stream.write_all(&error("busy", "subscriber limit reached"))?;
                    return Ok(());
                };
                let (tx, rx) = mpsc::sync_channel(QUEUE_DEPTH);
                let snapshot = wire(&locked.saved, "snapshot").unwrap();
                let alive = Arc::new(());
                locked
                    .subscribers
                    .retain(|(_, alive)| alive.strong_count() > 0);
                locked.subscribers.push((tx, Arc::downgrade(&alive)));
                drop(locked);
                stream.write_all(&snapshot)?;
                loop {
                    match rx.recv_timeout(Duration::from_secs(1)) {
                        Ok(frame) => stream.write_all(&frame)?,
                        Err(mpsc::RecvTimeoutError::Disconnected) => break,
                        Err(mpsc::RecvTimeoutError::Timeout) => {}
                    }
                    if subscription_closed(&stream) {
                        break;
                    }
                }
                drop(alive);
                return Ok(());
            }
            Request::GetRuntime { .. }
            | Request::GetThreads { .. }
            | Request::SubscribeRuntime { .. }
            | Request::RegisterGame { .. }
            | Request::SignalProcess { .. }
            | Request::ReniceProcess { .. }
            | Request::SetProcessAffinity { .. }
            | Request::SetProcessIonice { .. } => unreachable!(),
        }
    }
}

/// Hold a process-wide state lock so separate listeners cannot split revisions.
fn lock_state(path: &Path) -> io::Result<File> {
    let file = OpenOptions::new()
        .create(true)
        .truncate(false)
        .write(true)
        .mode(0o600)
        .open(path.with_extension("lock"))?;
    if unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } != 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(file)
}

/// Resolve enrollment, lock the shared/account writer family and load one private store per enrolled UID.
/// PLL-STATUS-001 preserves development startup behavior and removes boot-state entries for UIDs
/// that are no longer enrolled.
fn run(mut options: Options) -> Result<(), String> {
    if options.enrollment_group {
        options.allowed = enrolled_accounts(unsafe { libc::geteuid() })
            .map_err(|e| e.to_string())?
            .into_keys()
            .collect();
    }
    let activated_listener = if options.systemd_socket {
        Some(activation::listener().map_err(|e| e.to_string())?)
    } else {
        None
    };
    let _lock = lock_state(&options.state).map_err(|e| e.to_string())?;
    let (registry_path, scheduler_path) = match &options.runtime_state_dir {
        Some(directory) => {
            if !directory.is_dir() {
                return Err("runtime state directory must exist before startup".into());
            }
            (
                directory.join("sessions.json"),
                directory.join("scheduler.json"),
            )
        }
        None => {
            // Development compatibility. The system unit supplies a boot-local directory.
            let mut registry = options.state.as_os_str().to_owned();
            registry.push(".sessions");
            let mut scheduler = options.state.as_os_str().to_owned();
            scheduler.push(".scheduler");
            (PathBuf::from(registry), PathBuf::from(scheduler))
        }
    };
    let process_state_paths = options.systemd_socket.then(|| {
        let path = |name: &str| {
            options.runtime_state_dir.as_ref().map_or_else(
                || options.state.with_extension(name),
                |directory| directory.join(name),
            )
        };
        automatic_policy::ProcessStatePaths {
            manual: path("manual-overrides.json"),
            affinity: path("affinity-policy.json"),
            io: path("io-policy.json"),
            nice: path("nice-policy.json"),
        }
    });
    // The shared-state flock also owns every derived account filename for one durable writer.
    let mut accounts = HashMap::new();
    for uid in &options.allowed {
        let mut path = options.state.as_os_str().to_owned();
        path.push(format!(".account-{uid}.json"));
        accounts.insert(
            *uid,
            Arc::new(Mutex::new(Store::open_account(PathBuf::from(path))?)),
        );
    }
    let accounts = Arc::new(accounts);
    let store = Store::open(options.state)?;
    let runtime = runtime::Runtime::start(
        runtime::PollingSettings::from_store(&store),
        registry_path,
        &options.allowed,
        scheduler_path,
        options.enable_scheduler_control,
        process_state_paths,
    )
    .map_err(|e| e.to_string())?;
    let store = Arc::new(Mutex::new(store));
    let budget = Arc::new(AtomicUsize::new(0));
    let listener = match activated_listener {
        Some(listener) => listener,
        None => {
            let path = options
                .socket
                .as_ref()
                .ok_or("missing development socket")?;
            let listener = UnixListener::bind(path).map_err(|e| e.to_string())?;
            fs::set_permissions(path, fs::Permissions::from_mode(0o660))
                .map_err(|e| e.to_string())?;
            listener
        }
    };
    let active = Arc::new(AtomicUsize::new(0));
    for incoming in listener.incoming() {
        let mut stream = incoming.map_err(|e| e.to_string())?;
        let Ok(peer) = peer_credentials(&stream).and_then(|peer| {
            if options.allowed.contains(&peer.uid) {
                Ok(peer)
            } else {
                Err(io::Error::from(io::ErrorKind::PermissionDenied))
            }
        }) else {
            let _ = stream.write_all(&error("unauthorized", "peer UID is not enrolled"));
            continue;
        };
        if active.load(Ordering::SeqCst) >= MAX_CONNECTIONS {
            let _ = stream.write_all(&error("busy", "connection limit reached"));
            continue;
        }
        active.fetch_add(1, Ordering::SeqCst);
        let (store, active, runtime, budget) = (
            store.clone(),
            active.clone(),
            runtime.clone(),
            budget.clone(),
        );
        let accounts = accounts.clone();
        let process_actions_enabled = options.systemd_socket;
        thread::spawn(move || {
            let _ = connection(
                stream,
                peer,
                store,
                accounts,
                runtime,
                budget,
                process_actions_enabled,
            );
            active.fetch_sub(1, Ordering::SeqCst);
        });
    }
    Ok(())
}

/// Report startup failure and exit; scheduler control requires explicit startup opt-in.
fn main() {
    if let Err(e) = Options::parse().and_then(run) {
        eprintln!("processlasso-daemon: {e}");
        std::process::exit(1);
    }
}

#[cfg(test)]
mod option_tests {
    use super::*;
    /// Production activation is explicit, exclusive, and retains empty local group enrollment.
    #[test]
    fn production_mode_requires_group() {
        let parse = |args: &[&str]| Options::parse_args(args.iter().map(|s| s.to_string()));
        let base = [
            "--systemd-socket",
            "--enrollment-group",
            "processlasso-users",
            "--state",
            "/tmp/fixture.json",
        ];
        let options = parse(&base).unwrap();
        assert!(options.systemd_socket);
        assert!(options.allowed.is_empty());
        for extra in [
            vec!["--allow-uid", "1000"],
            vec!["--socket", "/tmp/x"],
            vec!["--systemd-socket"],
            vec!["--enrollment-group", "processlasso-users"],
        ] {
            let mut args = base.to_vec();
            args.extend(extra);
            assert!(parse(&args).is_err());
        }
        assert!(parse(&["--systemd-socket", "--state", "/tmp/x"]).is_err());
        assert!(parse(&[
            "--systemd-socket",
            "--enrollment-group",
            "other",
            "--state",
            "/tmp/x"
        ])
        .is_err());
    }

    /// Scheduler opt-in is valueless, defaults off, and rejects duplicate flags.
    #[test]
    fn scheduler_control_requires_explicit_flag() {
        let base = [
            "--socket",
            "/tmp/fixture.sock",
            "--state",
            "/tmp/fixture.json",
            "--allow-uid",
            "1000",
        ];
        let parse = |args: Vec<&str>| Options::parse_args(args.into_iter().map(String::from));
        assert!(!parse(base.to_vec()).unwrap().enable_scheduler_control);
        let mut args = vec!["--enable-scheduler-control"];
        args.extend(base);
        assert!(parse(args.clone()).unwrap().enable_scheduler_control);
        args.push("--enable-scheduler-control");
        assert!(parse(args).is_err());
    }
    /// Version-1 process controls require strict typed fields and reject extra or fractional data.
    #[test]
    fn process_control_envelopes_are_strict() {
        for raw in [
            r#"{"type":"set_process_affinity","version":1,"instance":"test","pid":52,"start_time_ticks":99,"cpulist":"0-3"}"#,
            r#"{"type":"set_process_ionice","version":1,"instance":"test","pid":52,"start_time_ticks":99,"class":2,"level":7}"#,
        ] {
            assert!(serde_json::from_str::<Request>(raw).is_ok());
            let mut value: Value = serde_json::from_str(raw).unwrap();
            value["extra"] = Value::Bool(true);
            assert!(serde_json::from_value::<Request>(value).is_err());
        }
        for value in [
            serde_json::json!(-1),
            serde_json::json!(256),
            serde_json::json!(1.5),
            serde_json::json!("2"),
        ] {
            let mut raw = serde_json::json!({"type":"set_process_ionice","version":1,"instance":"test","pid":52,"start_time_ticks":99,"class":2,"level":7});
            raw["level"] = value;
            assert!(serde_json::from_value::<Request>(raw).is_err());
        }
    }
}
