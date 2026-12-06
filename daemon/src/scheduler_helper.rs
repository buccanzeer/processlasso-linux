//! Implements the fixed PLL-STATUS-001 socket for privileged scheduler and process operations.
//!
//! The non-root daemon owns policy and authenticates the root helper; the helper accepts only its
//! configured daemon UID and dispatches scheduler operations or vetted process controls.
//!
//! # Boundaries
//!
//! This module uses the fixed systemd socket endpoint and one bounded versioned frame per
//! connection. Requests carry typed preferences or exact process lifetimes and typed actions.
use crate::cpu_list::MAX_CPU_RANGES;
use crate::local_accounts::enrolled_accounts;
use crate::process_nice::{
    set_owned_process_affinity, set_owned_process_conditional_affinity,
    set_owned_process_conditional_io, set_owned_process_conditional_nice, set_owned_process_ionice,
    set_owned_process_nice, validate_affinity_ranges, validate_conditional_affinity,
    validate_conditional_io, validate_conditional_nice, ConditionalAffinityWrite,
    ConditionalIoWrite, ConditionalNiceWrite, MAX_CONDITIONAL_AFFINITY_WRITES,
    MAX_CONDITIONAL_IO_WRITES, MAX_CONDITIONAL_NICE_WRITES,
};
use crate::process_sampler::ProcessIdentity;
use crate::process_signal::{
    signal_owned_process, PartialAffinity, PartialIoNice, PartialNice, ProcessSignal,
};
use crate::scheduler::{Preference, SchedulerBackend};
use crate::scheduler_linux::LinuxSchedulerBackend;
use std::io::{self, Read, Write};
use std::mem;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd, RawFd};
use std::os::unix::net::{UnixListener, UnixStream};
use std::time::Duration;

const SOCKET_PATH: &str = "/run/processlasso-linux/scheduler.sock";
const TIMEOUT: Duration = Duration::from_millis(500);
const MAGIC: [u8; 4] = *b"PLL1";
/// Kind 7 extension: byte length:u32, then entry count:u32 and repeated TID/start, expected/target
/// range counts, and inclusive u16 range pairs. Full-domain masks admit at most 32768 ranges each.
/// (PLL-STATUS-001).
const MAX_CONDITIONAL_AFFINITY_PAYLOAD: usize =
    4 + MAX_CONDITIONAL_AFFINITY_WRITES * (20 + 8 * MAX_CPU_RANGES);
const PROCESS_MAGIC: [u8; 4] = *b"PLP1";

/// Daemon-side PLL-STATUS-001 backend; each operation uses an independently authenticated connection.
pub struct SchedulerHelperBackend;
impl SchedulerHelperBackend {
    /// Select the fixed system helper endpoint without opening a connection.
    pub fn system() -> Self {
        Self
    }

    /// Send one bounded typed request after authenticating the root helper.
    fn request(&self, operation: u8, value: u8) -> io::Result<u8> {
        let mut stream = authenticated_helper()?;
        exchange(
            &mut stream,
            &[b'P', b'L', b'L', b'1', operation, value, 0, 0],
            MAGIC,
        )
    }
}
impl SchedulerBackend for SchedulerHelperBackend {
    /// Read a known mode through the privileged helper, preserving transport failures.
    fn read(&mut self) -> io::Result<Preference> {
        decode_mode(self.request(1, 0)?)
    }
    /// Apply only a typed AMD mode through the privileged helper.
    fn apply(&mut self, preference: Preference) -> io::Result<()> {
        if self.request(2, encode_mode(preference))? != 0 {
            return Err(invalid("invalid apply reply"));
        }
        Ok(())
    }
}

/// Typed process action sent to the helper after daemon authentication.
///
/// Conditional nice, affinity, and I/O variants carry exact thread lifetimes with original,
/// expected, and target values. The helper verifies enrollment and account ownership before
/// bounded conditional writes.
#[derive(Clone)]
pub enum ProcessOperation {
    Signal(ProcessSignal),
    Nice(i32),
    Affinity(Vec<u16>),
    Ionice { class: u8, level: u8 },
    ConditionalNice(Vec<ConditionalNiceWrite>),
    ConditionalIo(Vec<ConditionalIoWrite>),
    ConditionalAffinity(Vec<ConditionalAffinityWrite>),
}

/// Request a typed action under the authenticated account's credentials.
pub fn request_process_action(
    uid: u32,
    identity: ProcessIdentity,
    operation: ProcessOperation,
) -> io::Result<()> {
    let request = encode_process_request(uid, identity, operation).map_err(process_not_applied)?;
    let mut stream = authenticated_helper()
        .map_err(transport_error)
        .map_err(process_not_applied)?;
    if exchange(&mut stream, &request, PROCESS_MAGIC)? != 0 {
        return Err(invalid("invalid process action reply"));
    }
    Ok(())
}

/// Request typed DRM observations for a bounded homogeneous-UID batch (PLL-STATUS-001).
/// Returned rows carry per-PID monotonic scan times in request order; absent rows are incomplete.
pub fn request_drm_observations(
    uid: u32,
    identities: &[ProcessIdentity],
) -> io::Result<Vec<Option<crate::drm_transport::DrmObservation>>> {
    let request = crate::drm_transport::request(uid, identities)?;
    let mut stream = authenticated_helper()?;
    stream.write_all(&request)?;
    stream.shutdown(std::net::Shutdown::Write)?;
    crate::drm_transport::read_reply(&mut stream, identities.len())
}

/// A failure before sending an action or a verified helper refusal with no successful writes.
#[derive(Debug)]
struct ProcessNotApplied(io::Error);

impl std::fmt::Display for ProcessNotApplied {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        self.0.fmt(formatter)
    }
}

impl std::error::Error for ProcessNotApplied {}

fn process_not_applied(err: io::Error) -> io::Error {
    io::Error::new(err.kind(), ProcessNotApplied(err))
}

/// Return true only when dispatch did not occur or the helper verified a no-write refusal.
///
/// Malformed replies, partial application, and transport errors after dispatch return false because
/// a process write may have occurred.
pub fn process_action_was_rejected(err: &io::Error) -> bool {
    err.get_ref()
        .is_some_and(|source| source.is::<ProcessNotApplied>())
}

/// Encode PLL-STATUS-001 actions with bounded CPU lists or conditional per-thread controls.
///
/// Conditional affinity carries a TID/start-time pair, expected and target range counts, and
/// inclusive u16 range pairs. The helper validates the full framed payload before creating the
/// account-credential worker.
fn encode_process_request(
    uid: u32,
    identity: ProcessIdentity,
    operation: ProcessOperation,
) -> io::Result<Vec<u8>> {
    let mut request = vec![0; 24];
    request[..4].copy_from_slice(&PROCESS_MAGIC);
    match operation {
        ProcessOperation::ConditionalAffinity(writes) => {
            validate_conditional_affinity(&writes)?;
            if identity.start_time_ticks == 0 {
                return Err(invalid("invalid leader lifetime"));
            }
            request[4] = 7;
            let length = 4 + writes
                .iter()
                .map(|w| 20 + 4 * (w.expected.len() + w.target.len()))
                .sum::<usize>();
            request.extend_from_slice(&(length as u32).to_le_bytes());
            request.extend_from_slice(&(writes.len() as u32).to_le_bytes());
            for write in writes {
                request.extend_from_slice(&write.thread.pid.to_le_bytes());
                request.extend_from_slice(&write.thread.start_time_ticks.to_le_bytes());
                request.extend_from_slice(&(write.expected.len() as u32).to_le_bytes());
                request.extend_from_slice(&(write.target.len() as u32).to_le_bytes());
                for (start, end) in write.expected.iter().chain(&write.target) {
                    request.extend_from_slice(&start.to_le_bytes());
                    request.extend_from_slice(&end.to_le_bytes());
                }
            }
        }
        ProcessOperation::ConditionalNice(writes) => {
            validate_conditional_nice(&writes)?;
            if identity.start_time_ticks == 0 {
                return Err(invalid("invalid leader lifetime"));
            }
            request[4] = 8;
            request.extend_from_slice(&(writes.len() as u32).to_le_bytes());
            for write in writes {
                request.extend_from_slice(&write.thread.pid.to_le_bytes());
                request.extend_from_slice(&write.thread.start_time_ticks.to_le_bytes());
                request.extend_from_slice(&[
                    write.expected as i8 as u8,
                    write.target as i8 as u8,
                    write.original as i8 as u8,
                    0,
                ]);
            }
        }
        ProcessOperation::ConditionalIo(writes) => {
            validate_conditional_io(&writes)?;
            if identity.start_time_ticks == 0 {
                return Err(invalid("invalid leader lifetime"));
            }
            request[4] = 6;
            request.extend_from_slice(&(writes.len() as u32).to_le_bytes());
            for write in writes {
                request.extend_from_slice(&write.thread.pid.to_le_bytes());
                request.extend_from_slice(&write.thread.start_time_ticks.to_le_bytes());
                request.extend_from_slice(&[
                    write.expected.0,
                    write.expected.1,
                    write.target.0,
                    write.target.1,
                ]);
            }
        }
        ProcessOperation::Signal(ProcessSignal::Terminate) => request[4] = 1,
        ProcessOperation::Signal(ProcessSignal::Kill) => request[4] = 2,
        ProcessOperation::Nice(nice) if (-20..=19).contains(&nice) => {
            request[4] = 3;
            request[5] = (nice as i8) as u8;
        }
        ProcessOperation::Nice(_) => return Err(invalid("nice must be between -20 and 19")),
        ProcessOperation::Affinity(cpus) => {
            validate_cpus(&cpus)?;
            request[4] = 4;
            request.extend_from_slice(&(cpus.len() as u32).to_le_bytes());
            for cpu in cpus {
                request.extend_from_slice(&cpu.to_le_bytes());
            }
        }
        ProcessOperation::Ionice { class, level } => {
            validate_ionice(class, level)?;
            request[4] = 5;
            request[5] = class;
            request[6] = level;
        }
    }
    request[8..12].copy_from_slice(&uid.to_le_bytes());
    request[12..16].copy_from_slice(&identity.pid.to_le_bytes());
    request[16..24].copy_from_slice(&identity.start_time_ticks.to_le_bytes());
    Ok(request)
}

/// Require one canonical, nonempty u16 CPU set before allocation or privileged execution.
fn validate_cpus(cpus: &[u16]) -> io::Result<()> {
    if cpus.is_empty() || cpus.len() > 65536 || cpus.windows(2).any(|pair| pair[0] >= pair[1]) {
        return Err(invalid("invalid process CPU list"));
    }
    Ok(())
}

/// Accept Linux I/O classes 0..3 with canonical zero levels for none and idle.
fn validate_ionice(class: u8, level: u8) -> io::Result<()> {
    match (class, level) {
        (0 | 3, 0) | (1 | 2, 0..=7) => Ok(()),
        _ => Err(invalid("invalid process I/O priority")),
    }
}

/// Connect only to the root system socket and limit a stalled transaction.
fn authenticated_helper() -> io::Result<UnixStream> {
    let stream = connect_system()?;
    check_peer(&stream, 0)?;
    configure_stream(&stream)?;
    Ok(stream)
}

/// Run the root-only PLL-STATUS-001 helper with a validated inherited listener and owned backend.
pub fn run_privileged_helper(daemon_uid: u32) -> io::Result<()> {
    if unsafe { libc::geteuid() } != 0 || daemon_uid == 0 {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "root helper requires a non-root daemon UID",
        ));
    }
    let listener = inherited_listener()?;
    let mut backend = LinuxSchedulerBackend::system();
    loop {
        match listener.accept() {
            Ok((mut stream, _)) => {
                let _ = serve_connection(&mut stream, daemon_uid, &mut backend);
            }
            Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
            Err(error) => return Err(error),
        }
    }
}

/// Connect with a deadline even when a full Unix socket backlog would block a normal connect.
fn connect_system() -> io::Result<UnixStream> {
    let fd = unsafe {
        libc::socket(
            libc::AF_UNIX,
            libc::SOCK_STREAM | libc::SOCK_CLOEXEC | libc::SOCK_NONBLOCK,
            0,
        )
    };
    if fd < 0 {
        return Err(io::Error::last_os_error());
    }
    // Ownership closes the descriptor on every subsequent error path.
    let fd = unsafe { OwnedFd::from_raw_fd(fd) };
    let mut address: libc::sockaddr_un = unsafe { mem::zeroed() };
    address.sun_family = libc::AF_UNIX as _;
    for (target, source) in address.sun_path.iter_mut().zip(SOCKET_PATH.bytes()) {
        *target = source as _;
    }
    let result = unsafe {
        libc::connect(
            fd.as_raw_fd(),
            &address as *const _ as *const libc::sockaddr,
            mem::size_of_val(&address) as _,
        )
    };
    if result < 0 {
        let error = io::Error::last_os_error();
        // Linux reports a full Unix backlog as EAGAIN without starting a pending connection.
        if error.raw_os_error() != Some(libc::EINPROGRESS) {
            return Err(error);
        }
        let mut descriptor = libc::pollfd {
            fd: fd.as_raw_fd(),
            events: libc::POLLOUT,
            revents: 0,
        };
        let ready = unsafe { libc::poll(&mut descriptor, 1, TIMEOUT.as_millis() as _) };
        if ready == 0 {
            return Err(io::Error::new(
                io::ErrorKind::TimedOut,
                "privileged helper connect timed out",
            ));
        }
        if ready < 0 {
            return Err(io::Error::last_os_error());
        }
        let error = socket_option(fd.as_raw_fd(), libc::SO_ERROR)?;
        if error != 0 {
            return Err(io::Error::from_raw_os_error(error));
        }
    }
    let stream = UnixStream::from(fd);
    stream.set_nonblocking(false)?;
    Ok(stream)
}

/// Accept only systemd's single listening descriptor for this process at the fixed Unix path.
fn inherited_listener() -> io::Result<UnixListener> {
    if std::env::var("LISTEN_PID").ok().as_deref() != Some(&std::process::id().to_string())
        || std::env::var("LISTEN_FDS").ok().as_deref() != Some("1")
    {
        return Err(invalid("expected one systemd listening descriptor"));
    }
    validate_listener(3)?;
    let flags = unsafe { libc::fcntl(3, libc::F_GETFD) };
    if flags < 0 || unsafe { libc::fcntl(3, libc::F_SETFD, flags | libc::FD_CLOEXEC) } < 0 {
        return Err(io::Error::last_os_error());
    }
    // Descriptor 3 is taken only after its listening endpoint has been validated.
    let listener = unsafe { UnixListener::from_raw_fd(3) };
    listener.set_nonblocking(false)?;
    Ok(listener)
}

/// Validate descriptor type, listening state, family and exact filesystem socket name.
fn validate_listener(fd: RawFd) -> io::Result<()> {
    if socket_option(fd, libc::SO_TYPE)? != libc::SOCK_STREAM
        || socket_option(fd, libc::SO_ACCEPTCONN)? != 1
    {
        return Err(invalid("expected a listening Unix stream socket"));
    }
    let mut address: libc::sockaddr_un = unsafe { mem::zeroed() };
    let mut length = mem::size_of_val(&address) as libc::socklen_t;
    if unsafe {
        libc::getsockname(
            fd,
            &mut address as *mut _ as *mut libc::sockaddr,
            &mut length,
        )
    } < 0
    {
        return Err(io::Error::last_os_error());
    }
    let offset = mem::offset_of!(libc::sockaddr_un, sun_path);
    let size = (length as usize)
        .checked_sub(offset)
        .ok_or_else(|| invalid("invalid socket address"))?;
    let expected = SOCKET_PATH.as_bytes();
    if address.sun_family != libc::AF_UNIX as libc::sa_family_t
        || size != expected.len() + 1
        || size > address.sun_path.len()
        || address.sun_path[..expected.len()]
            .iter()
            .map(|byte| *byte as u8)
            .ne(expected.iter().copied())
        || address.sun_path[expected.len()] != 0
    {
        return Err(invalid("unexpected helper socket endpoint"));
    }
    Ok(())
}

/// Read one integer SOL_SOCKET property with a checked result length.
fn socket_option(fd: RawFd, option: libc::c_int) -> io::Result<libc::c_int> {
    let mut value: libc::c_int = 0;
    let mut length = mem::size_of_val(&value) as libc::socklen_t;
    if unsafe {
        libc::getsockopt(
            fd,
            libc::SOL_SOCKET,
            option,
            &mut value as *mut _ as *mut libc::c_void,
            &mut length,
        )
    } < 0
    {
        return Err(io::Error::last_os_error());
    }
    if length as usize != mem::size_of_val(&value) {
        return Err(invalid("invalid socket option length"));
    }
    Ok(value)
}

/// Authenticate kernel-reported effective peer UID before reading or writing the protocol.
fn check_peer(stream: &UnixStream, expected: u32) -> io::Result<()> {
    let mut credentials: libc::ucred = unsafe { mem::zeroed() };
    let mut length = mem::size_of_val(&credentials) as libc::socklen_t;
    if unsafe {
        libc::getsockopt(
            stream.as_raw_fd(),
            libc::SOL_SOCKET,
            libc::SO_PEERCRED,
            &mut credentials as *mut _ as *mut libc::c_void,
            &mut length,
        )
    } < 0
    {
        return Err(io::Error::last_os_error());
    }
    if length as usize != mem::size_of_val(&credentials) || credentials.uid != expected {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "privileged helper peer UID rejected",
        ));
    }
    Ok(())
}

/// Bound accepted and connected stream reads/writes to one short local operation.
fn configure_stream(stream: &UnixStream) -> io::Result<()> {
    stream.set_read_timeout(Some(TIMEOUT))?;
    stream.set_write_timeout(Some(TIMEOUT))
}

/// Reserve WouldBlock for the helper's explicit partial-application result.
fn transport_error(error: io::Error) -> io::Error {
    if error.kind() == io::ErrorKind::WouldBlock {
        io::Error::new(io::ErrorKind::TimedOut, error)
    } else {
        error
    }
}

/// Exchange a single bounded frame; EOF delimits the request and prevents trailing commands.
fn exchange(stream: &mut UnixStream, request: &[u8], magic: [u8; 4]) -> io::Result<u8> {
    stream.write_all(request).map_err(transport_error)?;
    stream
        .shutdown(std::net::Shutdown::Write)
        .map_err(transport_error)?;
    let mut reply = [0; 8];
    stream.read_exact(&mut reply).map_err(transport_error)?;
    let mut extra = [0];
    if stream.read(&mut extra).map_err(transport_error)? != 0 {
        return Err(invalid("invalid privileged helper reply"));
    }
    decode_reply(reply, magic)
}

/// Confirm the reply shape before distinguishing refusal from an uncertain write.
fn decode_reply(reply: [u8; 8], magic: [u8; 4]) -> io::Result<u8> {
    if reply[..4] != magic || reply[6..] != [0, 0] {
        return Err(invalid("invalid privileged helper reply"));
    }
    let refusal = match reply[4] {
        0 => return Ok(reply[5]),
        1 if reply[5] == 0 => io::Error::new(
            io::ErrorKind::PermissionDenied,
            "privileged operation denied",
        ),
        2 if reply[5] == 0 => {
            io::Error::new(io::ErrorKind::NotFound, "privileged operation unavailable")
        }
        3 if reply[5] == 0 => invalid("privileged operation invalid"),
        4 if reply[5] == 0 => return Err(io::Error::other("privileged operation failed")),
        5 if magic == PROCESS_MAGIC && reply[5] == 0 => {
            return Err(io::ErrorKind::WouldBlock.into())
        }
        _ => return Err(invalid("invalid privileged helper status")),
    };
    Err(if magic == PROCESS_MAGIC {
        process_not_applied(refusal)
    } else {
        refusal
    })
}

/// Serve one authenticated request against the exclusively owned typed backend.
fn serve_connection(
    stream: &mut UnixStream,
    daemon_uid: u32,
    backend: &mut impl SchedulerBackend,
) -> io::Result<()> {
    check_peer(stream, daemon_uid)?;
    configure_stream(stream)?;
    let mut prefix = [0; 8];
    stream.read_exact(&mut prefix)?;
    if prefix[..4] == crate::drm_transport::MAGIC {
        let (uid, identities) =
            crate::drm_transport::read_request(stream, prefix[4..8].try_into().unwrap())?;
        let result = enrolled_accounts(daemon_uid).and_then(|accounts| {
            let gid = *accounts.get(&uid).ok_or(io::ErrorKind::PermissionDenied)?;
            crate::drm_transport::collect(uid, gid, &identities)
        });
        return crate::drm_transport::write_reply(stream, result);
    }
    serve_prefixed_frame(stream, backend, prefix, |uid, identity, operation| {
        let enrolled = enrolled_accounts(daemon_uid)?;
        let gid = *enrolled.get(&uid).ok_or(io::ErrorKind::PermissionDenied)?;
        match operation {
            ProcessOperation::ConditionalNice(writes) => {
                set_owned_process_conditional_nice(identity, uid, gid, writes)
            }
            ProcessOperation::ConditionalIo(writes) => {
                set_owned_process_conditional_io(identity, uid, gid, writes)
            }
            ProcessOperation::ConditionalAffinity(writes) => {
                set_owned_process_conditional_affinity(identity, uid, gid, writes)
            }
            ProcessOperation::Signal(signal) => signal_owned_process(identity, uid, gid, signal),
            ProcessOperation::Nice(nice) => set_owned_process_nice(identity, uid, gid, nice),
            ProcessOperation::Affinity(cpus) => {
                set_owned_process_affinity(identity, uid, gid, cpus)
            }
            ProcessOperation::Ionice { class, level } => {
                set_owned_process_ionice(identity, uid, gid, class, level)
            }
        }
    })
}

/// Validate one complete request and emit one fixed response using an already authenticated stream.
#[cfg(test)]
fn serve_frame(
    stream: &mut (impl Read + Write),
    backend: &mut impl SchedulerBackend,
    process_action: impl FnOnce(u32, ProcessIdentity, ProcessOperation) -> io::Result<()>,
) -> io::Result<()> {
    let mut prefix = [0; 8];
    stream.read_exact(&mut prefix)?;
    serve_prefixed_frame(stream, backend, prefix, process_action)
}

/// Dispatch a validated transport prefix while retaining the existing process control framing.
fn serve_prefixed_frame(
    stream: &mut (impl Read + Write),
    backend: &mut impl SchedulerBackend,
    prefix: [u8; 8],
    process_action: impl FnOnce(u32, ProcessIdentity, ProcessOperation) -> io::Result<()>,
) -> io::Result<()> {
    let mut request = [0; 24];
    request[..8].copy_from_slice(&prefix);
    let magic: [u8; 4] = request[..4].try_into().unwrap();
    if magic == PROCESS_MAGIC {
        stream.read_exact(&mut request[8..])?;
    }
    let mut payload = Vec::new();
    if magic == PROCESS_MAGIC && matches!(request[4], 4 | 6 | 7 | 8) {
        let mut count = [0; 4];
        stream.read_exact(&mut count)?;
        let count = u32::from_le_bytes(count) as usize;
        let (maximum, width) = if request[4] == 7 {
            (MAX_CONDITIONAL_AFFINITY_PAYLOAD, 1)
        } else if request[4] == 8 {
            (MAX_CONDITIONAL_NICE_WRITES, 16)
        } else if request[4] == 6 {
            (MAX_CONDITIONAL_IO_WRITES, 16)
        } else {
            (65536, 2)
        };
        if !(1..=maximum).contains(&count) {
            return Err(invalid("invalid affinity CPU count"));
        }
        payload.resize(count * width, 0);
        stream.read_exact(&mut payload)?;
    }
    let mut extra = [0];
    if stream.read(&mut extra)? != 0 {
        return Err(invalid("trailing privileged request"));
    }
    let result = if magic == PROCESS_MAGIC {
        execute_process_payload(request, &payload, process_action).map(|()| 0)
    } else {
        execute(request[..8].try_into().unwrap(), backend)
    };
    let (status, value) = match result {
        Ok(value) => (0, value),
        Err(error) => (
            match error.kind() {
                io::ErrorKind::PermissionDenied => 1,
                io::ErrorKind::NotFound | io::ErrorKind::Unsupported => 2,
                io::ErrorKind::InvalidInput | io::ErrorKind::InvalidData => 3,
                io::ErrorKind::WouldBlock
                    if magic == PROCESS_MAGIC
                        && error.get_ref().is_some_and(|source| {
                            source.is::<PartialNice>()
                                || source.is::<PartialAffinity>()
                                || source.is::<PartialIoNice>()
                        }) =>
                {
                    5
                }
                _ => 4,
            },
            0,
        ),
    };
    stream.write_all(&[magic[0], magic[1], magic[2], magic[3], status, value, 0, 0])
}

/// Decode bounded kind 7 bytes, validating all counts before allocating masks (PLL-STATUS-001).
fn decode_conditional_affinity(payload: &[u8]) -> io::Result<Vec<ConditionalAffinityWrite>> {
    if payload.len() < 4 || payload.len() > MAX_CONDITIONAL_AFFINITY_PAYLOAD {
        return Err(invalid("invalid conditional affinity payload length"));
    }
    let count = u32::from_le_bytes(payload[..4].try_into().unwrap()) as usize;
    if !(1..=MAX_CONDITIONAL_AFFINITY_WRITES).contains(&count) || payload.len() < 4 + count * 28 {
        return Err(invalid("invalid conditional affinity count"));
    }
    let mut bytes = &payload[4..];
    let mut writes = Vec::with_capacity(count);
    for _ in 0..count {
        if bytes.len() < 20 {
            return Err(invalid("truncated conditional affinity entry"));
        }
        let thread = ProcessIdentity {
            pid: u32::from_le_bytes(bytes[..4].try_into().unwrap()),
            start_time_ticks: u64::from_le_bytes(bytes[4..12].try_into().unwrap()),
        };
        let expected_count = u32::from_le_bytes(bytes[12..16].try_into().unwrap()) as usize;
        let target_count = u32::from_le_bytes(bytes[16..20].try_into().unwrap()) as usize;
        if !(1..=MAX_CPU_RANGES).contains(&expected_count)
            || !(1..=MAX_CPU_RANGES).contains(&target_count)
            || bytes.len() - 20 < (expected_count + target_count) * 4
        {
            return Err(invalid("invalid conditional affinity range count"));
        }
        bytes = &bytes[20..];
        let mut read_ranges = |count: usize| -> io::Result<Vec<(u16, u16)>> {
            let mut ranges = Vec::with_capacity(count);
            for pair in bytes[..count * 4].as_chunks::<4>().0 {
                ranges.push((
                    u16::from_le_bytes(pair[..2].try_into().unwrap()),
                    u16::from_le_bytes(pair[2..].try_into().unwrap()),
                ));
            }
            bytes = &bytes[count * 4..];
            validate_affinity_ranges(&ranges)?;
            Ok(ranges)
        };
        let expected = read_ranges(expected_count)?;
        let target = read_ranges(target_count)?;
        writes.push(ConditionalAffinityWrite {
            thread,
            expected,
            target,
        });
    }
    if !bytes.is_empty() {
        return Err(invalid("trailing conditional affinity entries"));
    }
    validate_conditional_affinity(&writes)?;
    Ok(writes)
}

/// Decode fixed PLP1 fixtures before consulting account or process state.
#[cfg(test)]
fn execute_process(
    request: [u8; 24],
    perform: impl FnOnce(u32, ProcessIdentity, ProcessOperation) -> io::Result<()>,
) -> io::Result<()> {
    execute_process_payload(request, &[], perform)
}

/// Decode PLP1 controls only after the full bounded frame and EOF have been checked.
fn execute_process_payload(
    request: [u8; 24],
    payload: &[u8],
    perform: impl FnOnce(u32, ProcessIdentity, ProcessOperation) -> io::Result<()>,
) -> io::Result<()> {
    if request[..4] != PROCESS_MAGIC
        || (!matches!(request[4], 4 | 6 | 7 | 8) && !payload.is_empty())
    {
        return Err(invalid("invalid process action payload"));
    }
    let operation = match (request[4], &request[5..8]) {
        (7, [0, 0, 0]) => {
            ProcessOperation::ConditionalAffinity(decode_conditional_affinity(payload)?)
        }
        (8, [0, 0, 0]) => {
            let (entries, trailing) = payload.as_chunks::<16>();
            if entries.is_empty()
                || entries.len() > MAX_CONDITIONAL_NICE_WRITES
                || !trailing.is_empty()
                || entries.iter().any(|entry| entry[15] != 0)
            {
                return Err(invalid("invalid conditional nice payload"));
            }
            let writes: Vec<_> = entries
                .iter()
                .map(|entry| ConditionalNiceWrite {
                    thread: ProcessIdentity {
                        pid: u32::from_le_bytes(entry[..4].try_into().unwrap()),
                        start_time_ticks: u64::from_le_bytes(entry[4..12].try_into().unwrap()),
                    },
                    expected: i32::from(entry[12] as i8),
                    target: i32::from(entry[13] as i8),
                    original: i32::from(entry[14] as i8),
                })
                .collect();
            validate_conditional_nice(&writes)?;
            ProcessOperation::ConditionalNice(writes)
        }
        (6, [0, 0, 0]) => {
            let (entries, trailing) = payload.as_chunks::<16>();
            if entries.is_empty()
                || entries.len() > MAX_CONDITIONAL_IO_WRITES
                || !trailing.is_empty()
            {
                return Err(invalid("invalid conditional I/O payload length"));
            }
            let writes: Vec<_> = entries
                .iter()
                .map(|entry| ConditionalIoWrite {
                    thread: ProcessIdentity {
                        pid: u32::from_le_bytes(entry[..4].try_into().unwrap()),
                        start_time_ticks: u64::from_le_bytes(entry[4..12].try_into().unwrap()),
                    },
                    expected: (entry[12], entry[13]),
                    target: (entry[14], entry[15]),
                })
                .collect();
            validate_conditional_io(&writes)?;
            ProcessOperation::ConditionalIo(writes)
        }
        (1, [0, 0, 0]) => ProcessOperation::Signal(ProcessSignal::Terminate),
        (2, [0, 0, 0]) => ProcessOperation::Signal(ProcessSignal::Kill),
        (3, [value, 0, 0]) if (-20..=19).contains(&(*value as i8)) => {
            ProcessOperation::Nice(i32::from(*value as i8))
        }
        (4, [0, 0, 0]) => {
            let (pairs, trailing) = payload.as_chunks::<2>();
            if pairs.len() > 65536 || !trailing.is_empty() {
                return Err(invalid("invalid affinity payload length"));
            }
            let cpus: Vec<u16> = pairs.iter().copied().map(u16::from_le_bytes).collect();
            validate_cpus(&cpus)?;
            ProcessOperation::Affinity(cpus)
        }
        (5, [class, level, 0]) => {
            validate_ionice(*class, *level)?;
            ProcessOperation::Ionice {
                class: *class,
                level: *level,
            }
        }
        _ => return Err(invalid("invalid process action")),
    };
    let uid = u32::from_le_bytes(request[8..12].try_into().unwrap());
    let pid = u32::from_le_bytes(request[12..16].try_into().unwrap());
    let start_time_ticks = u64::from_le_bytes(request[16..24].try_into().unwrap());
    if uid == 0 || uid == u32::MAX || pid == 0 || pid > i32::MAX as u32 {
        return Err(invalid("invalid process action identity"));
    }
    if matches!(request[4], 6..=8) && start_time_ticks == 0 {
        return Err(invalid("invalid leader lifetime"));
    }
    perform(
        uid,
        ProcessIdentity {
            pid,
            start_time_ticks,
        },
        operation,
    )
}

/// Decode the complete versioned request before any backend side effect.
fn execute(request: [u8; 8], backend: &mut impl SchedulerBackend) -> io::Result<u8> {
    if request[..4] != MAGIC || request[6..] != [0, 0] {
        return Err(invalid("invalid scheduler request"));
    }
    match (request[4], request[5]) {
        (1, 0) => backend.read().map(encode_mode),
        (2, value) => {
            backend.apply(decode_mode(value)?)?;
            Ok(0)
        }
        _ => Err(invalid("unsupported scheduler request")),
    }
}

/// Encode the two allowed AMD preference values without accepting kernel paths or raw text.
fn encode_mode(mode: Preference) -> u8 {
    match mode {
        Preference::Cache => 1,
        Preference::Frequency => 2,
    }
}
/// Decode only known typed AMD modes under PLL-STATUS-001.
fn decode_mode(value: u8) -> io::Result<Preference> {
    match value {
        1 => Ok(Preference::Cache),
        2 => Ok(Preference::Frequency),
        _ => Err(invalid("unsupported scheduler mode")),
    }
}
/// Construct a static protocol-validation error without exposing backend details.
fn invalid(message: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

#[cfg(test)]
mod tests {
    /// Kind 8 bounds count before allocation and rejects truncation and trailing data.
    #[test]
    fn conditional_nice_frame_bounds() {
        let identity = ProcessIdentity {
            pid: 42,
            start_time_ticks: 8,
        };
        let write = ConditionalNiceWrite {
            thread: identity,
            original: 0,
            expected: 0,
            target: 5,
        };
        let frame = encode_process_request(
            1001,
            identity,
            ProcessOperation::ConditionalNice(vec![write]),
        )
        .unwrap();
        let mut oversized = frame.clone();
        oversized[24..28].copy_from_slice(&65u32.to_le_bytes());
        let mut zero = frame.clone();
        zero[24..28].copy_from_slice(&0u32.to_le_bytes());
        let mut reserved = frame.clone();
        reserved[43] = 1;
        for input in [
            oversized,
            zero,
            reserved,
            frame[..43].to_vec(),
            [frame.clone(), vec![0]].concat(),
        ] {
            let mut wire = Wire {
                input: io::Cursor::new(input),
                output: vec![],
            };
            let mut backend = Backend {
                mode: Preference::Cache,
                writes: 0,
            };
            let result = serve_frame(&mut wire, &mut backend, |_, _, _| {
                panic!("invalid dispatch")
            });
            assert!(result.is_err() || wire.output.get(4) == Some(&3));
            assert_eq!(backend.writes, 0);
        }
        let mut wire = Wire {
            input: io::Cursor::new(frame),
            output: vec![],
        };
        let mut backend = Backend {
            mode: Preference::Cache,
            writes: 0,
        };
        serve_frame(&mut wire, &mut backend, |_, _, op| {
            let ProcessOperation::ConditionalNice(actual) = op else {
                panic!("wrong operation")
            };
            assert_eq!(actual, vec![write]);
            Ok(())
        })
        .unwrap();
        assert_eq!(&wire.output, b"PLP1\0\0\0\0");
    }

    /// The wire bounds count before allocation and rejects truncation and trailing bytes.
    #[test]
    fn conditional_io_wire_bounds() {
        let identity = ProcessIdentity {
            pid: 42,
            start_time_ticks: 8,
        };
        let write = ConditionalIoWrite {
            thread: ProcessIdentity {
                pid: 43,
                start_time_ticks: 9,
            },
            expected: (0, 0),
            target: (2, 4),
        };
        let frame =
            encode_process_request(1001, identity, ProcessOperation::ConditionalIo(vec![write]))
                .unwrap();
        let mut oversized = frame.clone();
        oversized[24..28].copy_from_slice(&65u32.to_le_bytes());
        let mut zero = frame.clone();
        zero[24..28].copy_from_slice(&0u32.to_le_bytes());
        let mut reserved = frame.clone();
        reserved[7] = 1;
        for input in [
            oversized,
            zero,
            reserved,
            frame[..43].to_vec(),
            [frame.clone(), vec![0]].concat(),
        ] {
            let mut wire = Wire {
                input: io::Cursor::new(input),
                output: vec![],
            };
            let mut backend = Backend {
                mode: Preference::Cache,
                writes: 0,
            };
            let result = serve_frame(&mut wire, &mut backend, |_, _, _| {
                panic!("invalid dispatch")
            });
            assert!(result.is_err() || wire.output.get(4) == Some(&3));
            assert_eq!(backend.writes, 0);
        }
        let mut wire = Wire {
            input: io::Cursor::new(frame),
            output: vec![],
        };
        let mut backend = Backend {
            mode: Preference::Cache,
            writes: 0,
        };
        serve_frame(&mut wire, &mut backend, |_, _, operation| {
            assert!(matches!(operation, ProcessOperation::ConditionalIo(_)));
            Ok(())
        })
        .unwrap();
        assert_eq!(wire.output[4], 0);
    }

    /// Kind seven preserves full-domain masks and refuses malformed frames before dispatch.
    #[test]
    fn conditional_affinity_protocol() {
        let identity = ProcessIdentity {
            pid: 42,
            start_time_ticks: 8,
        };
        let writes = vec![ConditionalAffinityWrite {
            thread: ProcessIdentity {
                pid: 43,
                start_time_ticks: 9,
            },
            expected: vec![(0, u16::MAX)],
            target: vec![(0, 0), (u16::MAX, u16::MAX)],
        }];
        let frame = encode_process_request(
            1001,
            identity,
            ProcessOperation::ConditionalAffinity(writes.clone()),
        )
        .unwrap();
        assert_eq!(frame[4], 7);
        assert_eq!(
            u32::from_le_bytes(frame[24..28].try_into().unwrap()) as usize,
            frame.len() - 28
        );
        let mut backend = Backend {
            mode: Preference::Cache,
            writes: 0,
        };
        let mut wire = Wire {
            input: io::Cursor::new(frame.clone()),
            output: vec![],
        };
        serve_frame(&mut wire, &mut backend, |_, actual, operation| {
            assert_eq!(actual, identity);
            let ProcessOperation::ConditionalAffinity(actual) = operation else {
                panic!("wrong action")
            };
            assert_eq!(actual, writes);
            Ok(())
        })
        .unwrap();
        assert_eq!(wire.output[4], 0);
        let mut bad_count = frame.clone();
        bad_count[28..32].copy_from_slice(&65u32.to_le_bytes());
        let mut bad_range_count = frame.clone();
        bad_range_count[44..48].copy_from_slice(&32769u32.to_le_bytes());
        let mut bad_length = frame.clone();
        bad_length[24..28]
            .copy_from_slice(&((MAX_CONDITIONAL_AFFINITY_PAYLOAD + 1) as u32).to_le_bytes());
        let mut bad_reserved = frame.clone();
        bad_reserved[5] = 1;
        let mut stale = frame.clone();
        stale[16..24].fill(0);
        let mut overlap = frame.clone();
        overlap[60..62].copy_from_slice(&0u16.to_le_bytes());
        for bytes in [
            bad_count,
            bad_range_count,
            bad_length,
            bad_reserved,
            stale,
            overlap,
            frame[..frame.len() - 1].to_vec(),
            [frame, vec![0]].concat(),
        ] {
            let mut wire = Wire {
                input: io::Cursor::new(bytes),
                output: vec![],
            };
            let result = serve_frame(&mut wire, &mut backend, |_, _, _| {
                panic!("invalid dispatch")
            });
            assert!(result.is_err() || wire.output.get(4) == Some(&3));
        }
    }

    /// The admitted byte bound includes 64 entries with two maximally fragmented u16 masks.
    #[test]
    fn conditional_affinity_maximum_protocol() {
        let ranges: Vec<_> = (0..=u16::MAX).step_by(2).map(|cpu| (cpu, cpu)).collect();
        let writes: Vec<_> = (1..=64)
            .map(|pid| ConditionalAffinityWrite {
                thread: ProcessIdentity {
                    pid,
                    start_time_ticks: 1,
                },
                expected: ranges.clone(),
                target: ranges.clone(),
            })
            .collect();
        let frame = encode_process_request(
            1001,
            ProcessIdentity {
                pid: 1,
                start_time_ticks: 1,
            },
            ProcessOperation::ConditionalAffinity(writes.clone()),
        )
        .unwrap();
        assert_eq!(frame.len(), 28 + MAX_CONDITIONAL_AFFINITY_PAYLOAD);
        assert_eq!(decode_conditional_affinity(&frame[28..]).unwrap(), writes);
    }

    /// Kind six roundtrips unsorted exact lifetimes and rejects malformed entries (PLL-STATUS-001).
    #[test]
    fn conditional_io_protocol() {
        let identity = ProcessIdentity {
            pid: 42,
            start_time_ticks: 8,
        };
        let writes = vec![
            ConditionalIoWrite {
                thread: ProcessIdentity {
                    pid: 44,
                    start_time_ticks: 10,
                },
                expected: (0, 0),
                target: (2, 4),
            },
            ConditionalIoWrite {
                thread: ProcessIdentity {
                    pid: 43,
                    start_time_ticks: 9,
                },
                expected: (3, 0),
                target: (0, 0),
            },
        ];
        let request = encode_process_request(
            1001,
            identity,
            ProcessOperation::ConditionalIo(writes.clone()),
        )
        .unwrap();
        assert_eq!(request.len(), 28 + 32);
        assert_eq!(&request[24..28], &2u32.to_le_bytes());
        let header = request[..24].try_into().unwrap();
        execute_process_payload(header, &request[28..], |uid, actual, operation| {
            assert_eq!(uid, 1001);
            assert_eq!(actual, identity);
            let ProcessOperation::ConditionalIo(actual) = operation else {
                panic!("wrong operation")
            };
            assert_eq!(actual, writes);
            Ok(())
        })
        .unwrap();
        for length in [0, 15, 17] {
            assert!(
                execute_process_payload(header, &vec![0; length], |_, _, _| panic!(
                    "invalid dispatch"
                ))
                .is_err()
            );
        }
        let mut duplicate = request[28..].to_vec();
        duplicate[16..20].copy_from_slice(&44u32.to_le_bytes());
        assert!(
            execute_process_payload(header, &duplicate, |_, _, _| panic!("duplicate dispatch"))
                .is_err()
        );
        let mut realtime = request[28..].to_vec();
        realtime[12] = 1;
        assert!(
            execute_process_payload(header, &realtime, |_, _, _| panic!("RT dispatch")).is_err()
        );
    }

    use super::*;
    /// Owned backend fixture records mutations without privileged hardware access.
    struct Backend {
        mode: Preference,
        writes: usize,
    }
    impl SchedulerBackend for Backend {
        /// Return the fixture's current typed preference.
        fn read(&mut self) -> io::Result<Preference> {
            Ok(self.mode)
        }
        /// Record a typed fixture mutation.
        fn apply(&mut self, mode: Preference) -> io::Result<()> {
            self.mode = mode;
            self.writes += 1;
            Ok(())
        }
    }
    #[test]
    /// Malformed, unknown and trailing-reserved requests never mutate the backend.
    fn malformed_frames_do_not_write() {
        let mut backend = Backend {
            mode: Preference::Cache,
            writes: 0,
        };
        for frame in [
            *b"BAD!\x02\x01\0\0",
            *b"PLL1\x03\0\0\0",
            *b"PLL1\x02\x03\0\0",
            *b"PLL1\x02\x01\0\x01",
            *b"PLL1\x01\x01\0\0",
        ] {
            assert!(execute(frame, &mut backend).is_err());
        }
        assert_eq!(backend.writes, 0);
    }
    /// Duplex fixture separates bounded request bytes from the captured response.
    struct Wire {
        input: io::Cursor<Vec<u8>>,
        output: Vec<u8>,
    }
    impl Read for Wire {
        /// Return only the fixture request and then EOF.
        fn read(&mut self, bytes: &mut [u8]) -> io::Result<usize> {
            self.input.read(bytes)
        }
    }
    impl Write for Wire {
        /// Capture the fixed helper response for exact protocol assertions.
        fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
            self.output.extend_from_slice(bytes);
            Ok(bytes.len())
        }
        /// The in-memory fixture has no buffered output.
        fn flush(&mut self) -> io::Result<()> {
            Ok(())
        }
    }
    #[test]
    /// Read and both apply modes traverse the fixed protocol with owned injected state.
    fn typed_protocol_roundtrip() {
        for (operation, value, expected) in [(1, 0, 1), (2, 1, 0), (2, 2, 0)] {
            let mut wire = Wire {
                input: io::Cursor::new(vec![b'P', b'L', b'L', b'1', operation, value, 0, 0]),
                output: vec![],
            };
            let mut backend = Backend {
                mode: Preference::Cache,
                writes: 0,
            };
            serve_frame(&mut wire, &mut backend, |_, _, _| {
                panic!("unexpected process action")
            })
            .unwrap();
            assert_eq!(wire.output, [b'P', b'L', b'L', b'1', 0, expected, 0, 0]);
            assert_eq!(backend.writes, usize::from(operation == 2));
        }
    }
    #[test]
    /// Truncated or trailing frames fail before any typed backend mutation.
    fn incomplete_and_trailing_protocol_rejected() {
        for input in [
            b"PLL1\x02\x01\0".to_vec(),
            b"PLL1\x02\x01\0\0extra".to_vec(),
        ] {
            let mut wire = Wire {
                input: io::Cursor::new(input),
                output: vec![],
            };
            let mut backend = Backend {
                mode: Preference::Cache,
                writes: 0,
            };
            assert!(serve_frame(&mut wire, &mut backend, |_, _, _| panic!(
                "unexpected process action"
            ))
            .is_err());
            assert_eq!(backend.writes, 0);
            assert!(wire.output.is_empty());
        }
    }
    #[test]
    /// A process frame dispatches exactly the encoded UID and lifetime; malformed requests do nothing.
    fn typed_process_frame() {
        let mut frame = b"PLP1\x01\0\0\0".to_vec();
        frame.extend(1001u32.to_le_bytes());
        frame.extend(52u32.to_le_bytes());
        frame.extend(9876543210u64.to_le_bytes());
        let mut backend = Backend {
            mode: Preference::Cache,
            writes: 0,
        };
        let mut wire = Wire {
            input: io::Cursor::new(frame.clone()),
            output: vec![],
        };
        serve_frame(&mut wire, &mut backend, |uid, identity, signal| {
            assert_eq!(uid, 1001);
            assert_eq!(
                identity,
                ProcessIdentity {
                    pid: 52,
                    start_time_ticks: 9876543210
                }
            );
            assert!(matches!(
                signal,
                ProcessOperation::Signal(ProcessSignal::Terminate)
            ));
            Ok(())
        })
        .unwrap();
        assert_eq!(wire.output, b"PLP1\0\0\0\0");
        assert_eq!(backend.writes, 0);
        for input in [frame[..23].to_vec(), [frame.clone(), vec![0]].concat()] {
            let mut wire = Wire {
                input: io::Cursor::new(input),
                output: vec![],
            };
            assert!(serve_frame(&mut wire, &mut backend, |_, _, _| panic!(
                "invalid process frame executed"
            ))
            .is_err());
        }
        frame[5] = 1;
        let mut wire = Wire {
            input: io::Cursor::new(frame),
            output: vec![],
        };
        serve_frame(&mut wire, &mut backend, |_, _, _| {
            panic!("reserved bytes executed")
        })
        .unwrap();
        assert_eq!(wire.output, b"PLP1\x03\0\0\0");
    }

    #[test]
    fn connection_wait_cannot_report_partial_application() {
        assert_eq!(
            transport_error(io::ErrorKind::WouldBlock.into()).kind(),
            io::ErrorKind::TimedOut
        );
    }

    /// Nice frames carry a signed bounded target and reject out-of-range values.
    #[test]
    fn typed_nice_frame() {
        let mut frame = [0u8; 24];
        frame[..4].copy_from_slice(&PROCESS_MAGIC);
        frame[4] = 3;
        frame[5] = (-12i8) as u8;
        frame[8..12].copy_from_slice(&1001u32.to_le_bytes());
        frame[12..16].copy_from_slice(&52u32.to_le_bytes());
        frame[16..24].copy_from_slice(&99u64.to_le_bytes());
        execute_process(frame, |uid, identity, operation| {
            assert_eq!(
                (uid, identity.pid, identity.start_time_ticks),
                (1001, 52, 99)
            );
            assert!(matches!(operation, ProcessOperation::Nice(-12)));
            Ok(())
        })
        .unwrap();
        for invalid_value in [-21i8, 20, 127] {
            frame[5] = invalid_value as u8;
            assert!(execute_process(frame, |_, _, _| panic!("invalid nice action")).is_err());
        }
    }

    /// Affinity and I/O controls round-trip with the same UID and exact process lifetime.
    #[test]
    fn bounded_control_frames_roundtrip() {
        let identity = ProcessIdentity {
            pid: 52,
            start_time_ticks: 99,
        };
        for operation in [
            ProcessOperation::Affinity(vec![0, 3, 65535]),
            ProcessOperation::Ionice { class: 2, level: 7 },
        ] {
            let frame = encode_process_request(1001, identity, operation.clone()).unwrap();
            let mut wire = Wire {
                input: io::Cursor::new(frame),
                output: vec![],
            };
            let mut backend = Backend {
                mode: Preference::Cache,
                writes: 0,
            };
            serve_frame(&mut wire, &mut backend, |uid, received, decoded| {
                assert_eq!(uid, 1001);
                assert_eq!(received, identity);
                match (operation, decoded) {
                    (ProcessOperation::Affinity(expected), ProcessOperation::Affinity(actual)) => {
                        assert_eq!(expected, actual)
                    }
                    (
                        ProcessOperation::Ionice { class: a, level: b },
                        ProcessOperation::Ionice { class: c, level: d },
                    ) => assert_eq!((a, b), (c, d)),
                    _ => panic!("unexpected operation"),
                }
                Ok(())
            })
            .unwrap();
            assert_eq!(wire.output, b"PLP1\0\0\0\0");
        }
    }

    /// Oversized, truncated, duplicate, noncanonical and trailing controls cannot dispatch.
    #[test]
    fn invalid_control_frames_cannot_apply() {
        let identity = ProcessIdentity {
            pid: 52,
            start_time_ticks: 99,
        };
        for operation in [
            ProcessOperation::Affinity(vec![]),
            ProcessOperation::Affinity(vec![1, 1]),
            ProcessOperation::Ionice { class: 0, level: 1 },
            ProcessOperation::Ionice { class: 4, level: 0 },
            ProcessOperation::Ionice { class: 2, level: 8 },
            ProcessOperation::Ionice { class: 3, level: 1 },
        ] {
            assert!(encode_process_request(1001, identity, operation).is_err());
        }
        let frame =
            encode_process_request(1001, identity, ProcessOperation::Affinity(vec![1, 3])).unwrap();
        let mut oversized = frame.clone();
        oversized[24..28].copy_from_slice(&65537u32.to_le_bytes());
        let mut duplicate = frame.clone();
        duplicate[30..32].copy_from_slice(&1u16.to_le_bytes());
        let mut reserved = frame.clone();
        reserved[5] = 1;
        let mut noncanonical = encode_process_request(
            1001,
            identity,
            ProcessOperation::Ionice { class: 3, level: 0 },
        )
        .unwrap();
        noncanonical[6] = 1;
        for input in [
            oversized,
            duplicate,
            reserved,
            noncanonical,
            frame[..31].to_vec(),
            [frame, vec![0]].concat(),
        ] {
            let mut wire = Wire {
                input: io::Cursor::new(input),
                output: vec![],
            };
            let mut backend = Backend {
                mode: Preference::Cache,
                writes: 0,
            };
            let _ = serve_frame(&mut wire, &mut backend, |_, _, _| {
                panic!("invalid control dispatched")
            });
            assert_eq!(backend.writes, 0);
        }
    }

    #[test]
    fn verified_helper_refusal_is_distinct_from_ambiguous_failure() {
        for code in 1..=3 {
            let reply = [b'P', b'L', b'P', b'1', code, 0, 0, 0];
            assert!(process_action_was_rejected(
                &decode_reply(reply, PROCESS_MAGIC).unwrap_err()
            ));
        }
        for (code, reserved) in [(1, 1), (3, 1), (4, 0), (5, 0), (9, 0)] {
            let reply = [b'P', b'L', b'P', b'1', code, 0, 0, reserved];
            assert!(!process_action_was_rejected(
                &decode_reply(reply, PROCESS_MAGIC).unwrap_err()
            ));
        }
    }

    /// Only explicit backend partial markers map to partial protocol status.
    #[test]
    fn controls_preserve_partial_status() {
        for partial in [
            io::Error::new(io::ErrorKind::WouldBlock, PartialAffinity),
            io::Error::new(io::ErrorKind::WouldBlock, PartialIoNice),
            io::ErrorKind::WouldBlock.into(),
        ] {
            let marked = partial.get_ref().is_some();
            let frame = encode_process_request(
                1001,
                ProcessIdentity {
                    pid: 52,
                    start_time_ticks: 99,
                },
                ProcessOperation::Ionice { class: 0, level: 0 },
            )
            .unwrap();
            let mut wire = Wire {
                input: io::Cursor::new(frame),
                output: vec![],
            };
            let mut backend = Backend {
                mode: Preference::Cache,
                writes: 0,
            };
            serve_frame(&mut wire, &mut backend, |_, _, _| Err(partial)).unwrap();
            assert_eq!(wire.output[4], if marked { 5 } else { 4 });
        }
    }

    #[test]
    /// Kernel credentials reject a foreign UID before any backend access.
    fn foreign_uid_rejected() {
        let (_client, mut server) = UnixStream::pair().unwrap();
        let mut backend = Backend {
            mode: Preference::Cache,
            writes: 0,
        };
        let foreign = unsafe { libc::geteuid() }.wrapping_add(1);
        assert_eq!(
            serve_connection(&mut server, foreign, &mut backend)
                .unwrap_err()
                .kind(),
            io::ErrorKind::PermissionDenied
        );
        assert_eq!(backend.writes, 0);
    }
    #[test]
    /// Non-listening and closed descriptors fail inherited socket validation.
    fn invalid_listener_rejected() {
        let (_client, server) = UnixStream::pair().unwrap();
        assert!(validate_listener(server.as_raw_fd()).is_err());
        assert!(validate_listener(-1).is_err());
    }
}

#[cfg(test)]
mod conditional_nice_tests {
    use super::*;

    /// Build one signed-boundary kind 8 frame for PLP1 validation tests (PLL-STATUS-001).
    fn frame() -> (Vec<u8>, ConditionalNiceWrite) {
        let write = ConditionalNiceWrite {
            thread: ProcessIdentity {
                pid: 41,
                start_time_ticks: 101,
            },
            original: -20,
            expected: 19,
            target: -1,
        };
        let frame = encode_process_request(
            1001,
            ProcessIdentity {
                pid: 40,
                start_time_ticks: 100,
            },
            ProcessOperation::ConditionalNice(vec![write]),
        )
        .unwrap();
        (frame, write)
    }

    /// Kind 8 roundtrips signed values and dispatches only after a complete bounded frame.
    #[test]
    fn nice_wire_roundtrip() {
        let (frame, write) = frame();
        assert_eq!(frame.len(), 44);
        assert_eq!(frame[4], 8);
        assert_eq!(&frame[24..28], &1u32.to_le_bytes());
        assert_eq!(&frame[40..44], &[19, 255, 236, 0]);
        execute_process_payload(
            frame[..24].try_into().unwrap(),
            &frame[28..],
            |uid, identity, op| {
                assert_eq!(uid, 1001);
                assert_eq!(identity.pid, 40);
                let ProcessOperation::ConditionalNice(actual) = op else {
                    panic!("wrong operation")
                };
                assert_eq!(actual, vec![write]);
                Ok(())
            },
        )
        .unwrap();
    }

    /// Invalid reserved bytes, lifetimes, values and payload bounds refuse dispatch.
    #[test]
    fn nice_wire_refuses_malformed() {
        let (frame, _) = frame();
        let header: [u8; 24] = frame[..24].try_into().unwrap();
        let good = frame[28..].to_vec();
        let reject = |header, payload: &[u8]| {
            assert!(
                execute_process_payload(header, payload, |_, _, _| panic!("invalid dispatch"))
                    .is_err()
            );
        };
        reject(header, &[]);
        reject(header, &good[..15]);
        reject(header, &good.repeat(MAX_CONDITIONAL_NICE_WRITES + 1));
        reject(header, &good.repeat(2));
        for (index, value) in [(12, 20), (13, 235), (14, 20), (15, 1)] {
            let mut bad = good.clone();
            bad[index] = value;
            reject(header, &bad);
        }
        let mut bad = header;
        bad[16..24].fill(0);
        reject(bad, &good);
        let mut bad = header;
        bad[5] = 1;
        reject(bad, &good);
    }
}
