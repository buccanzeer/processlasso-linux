//! Provides the PLL-STATUS-001 version-1 local settings service.
//!
//! The service authenticates Unix-socket peers by UID, serves bounded newline-delimited JSON,
//! and serializes durable settings revisions with subscriber notification.
//!
//! # Boundaries
//!
//! The service accepts explicitly enrolled UIDs and owns the settings state and socket protocol.
//! Launch commands run in the invoking account, and this slice covers settings service behavior.
//! Development startup binds the requested socket path as-is; an operator verifies and removes a
//! stale development socket before restarting.
mod settings;
use serde::Deserialize;
use serde_json::{Map, Value};
use settings::{error, wire, Store};
use std::{
    collections::HashSet,
    fs::{self, File, OpenOptions},
    io::{self, BufRead, BufReader, Read, Write},
    os::{
        fd::AsRawFd,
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

/// CLI paths and kernel-authenticated UID enrollment (PLL-STATUS-001).
struct Options {
    socket: PathBuf,
    state: PathBuf,
    allowed: HashSet<u32>,
}
impl Options {
    /// Parse explicit socket and state paths plus one or more enrolled UIDs (PLL-STATUS-001).
    fn parse() -> Result<Self, String> {
        let mut args = std::env::args().skip(1);
        let (mut socket, mut state, mut allowed) = (None, None, HashSet::new());
        while let Some(arg) = args.next() {
            let value = args
                .next()
                .ok_or_else(|| format!("missing value for {arg}"))?;
            match arg.as_str() {
                "--socket" if socket.is_none() => socket = Some(PathBuf::from(value)),
                "--state" if state.is_none() => state = Some(PathBuf::from(value)),
                "--allow-uid" => {
                    allowed.insert(value.parse().map_err(|_| "invalid UID")?);
                }
                _ => return Err(format!("unknown or duplicate option {arg}")),
            }
        }
        if allowed.is_empty() {
            return Err("at least one --allow-uid is required".into());
        }
        Ok(Self {
            socket: socket.ok_or("--socket is required")?,
            state: state.ok_or("--state is required")?,
            allowed,
        })
    }
}

/// Read Linux peer credentials; failure denies access without a fallback.
fn peer_uid(stream: &UnixStream) -> io::Result<u32> {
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
    if len as usize != std::mem::size_of::<libc::ucred>() {
        return Err(io::Error::other("invalid peer credentials"));
    }
    Ok(creds.uid)
}

/// Strict request envelope; sections themselves retain typed extension fields.
#[derive(Deserialize)]
#[serde(tag = "type", deny_unknown_fields)]
enum Request {
    #[serde(rename = "get")]
    Get { version: u32 },
    #[serde(rename = "subscribe")]
    Subscribe { version: u32 },
    #[serde(rename = "patch")]
    Patch {
        version: u32,
        base_revision: u64,
        changes: Map<String, Value>,
    },
}

/// Serve bounded newline-delimited version-1 JSON; register before returning a subscription snapshot.
fn connection(mut stream: UnixStream, store: Arc<Mutex<Store>>) -> io::Result<()> {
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
            Request::Get { version }
            | Request::Subscribe { version }
            | Request::Patch { version, .. } => *version,
        };
        if version != 1 {
            stream.write_all(&error("unsupported_version", "protocol version must be 1"))?;
            continue;
        }
        let mut locked = store.lock().unwrap();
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
                let response = locked.patch(base_revision, &changes);
                drop(locked);
                stream.write_all(&response)?;
            }
            Request::Subscribe { .. } => {
                let (tx, rx) = mpsc::sync_channel(QUEUE_DEPTH);
                let snapshot = wire(&locked.saved, "snapshot").unwrap();
                let alive = Arc::new(());
                locked
                    .subscribers
                    .retain(|(_, alive)| alive.strong_count() > 0);
                if locked.subscribers.len() >= MAX_SUBSCRIBERS {
                    drop(locked);
                    stream.write_all(&error("busy", "subscriber limit reached"))?;
                    return Ok(());
                }
                locked.subscribers.push((tx, Arc::downgrade(&alive)));
                drop(locked);
                stream.write_all(&snapshot)?;
                loop {
                    match rx.recv_timeout(Duration::from_secs(1)) {
                        Ok(frame) => stream.write_all(&frame)?,
                        Err(mpsc::RecvTimeoutError::Disconnected) => break,
                        Err(mpsc::RecvTimeoutError::Timeout) => {}
                    }
                    let mut event = libc::pollfd {
                        fd: stream.as_raw_fd(),
                        events: libc::POLLIN,
                        revents: 0,
                    };
                    // Subscription connections carry events only; data or closure requires reconnect.
                    if unsafe { libc::poll(&mut event, 1, 0) } != 0 {
                        break;
                    }
                }
                drop(alive);
                return Ok(());
            }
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

/// Bind the requested path without removing an existing socket; admit configured peer UIDs only.
fn run(options: Options) -> Result<(), String> {
    let _lock = lock_state(&options.state).map_err(|e| e.to_string())?;
    let store = Arc::new(Mutex::new(Store::open(options.state)?));
    let listener = UnixListener::bind(&options.socket).map_err(|e| e.to_string())?;
    fs::set_permissions(&options.socket, fs::Permissions::from_mode(0o660))
        .map_err(|e| e.to_string())?;
    let active = Arc::new(AtomicUsize::new(0));
    for incoming in listener.incoming() {
        let mut stream = incoming.map_err(|e| e.to_string())?;
        if !peer_uid(&stream).is_ok_and(|uid| options.allowed.contains(&uid)) {
            let _ = stream.write_all(&error("unauthorized", "peer UID is not enrolled"));
            continue;
        }
        if active.load(Ordering::SeqCst) >= MAX_CONNECTIONS {
            let _ = stream.write_all(&error("busy", "connection limit reached"));
            continue;
        }
        active.fetch_add(1, Ordering::SeqCst);
        let (store, active) = (store.clone(), active.clone());
        thread::spawn(move || {
            let _ = connection(stream, store);
            active.fetch_sub(1, Ordering::SeqCst);
        });
    }
    Ok(())
}

/// Report startup failure and exit; this settings service does not acquire runtime privileges.
fn main() {
    if let Err(e) = Options::parse().and_then(run) {
        eprintln!("processlasso-daemon: {e}");
        std::process::exit(1);
    }
}
