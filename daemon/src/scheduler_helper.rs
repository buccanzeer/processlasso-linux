//! Implements the fixed PLL-STATUS-001 socket for privileged scheduler and process operations.
//!
//! The non-root daemon owns policy and authenticates the root helper; the helper accepts only its
//! configured daemon UID and dispatches scheduler operations or vetted process signals.
//!
//! # Boundaries
//!
//! This module uses the fixed systemd socket endpoint and one bounded versioned frame per
//! connection. Requests carry typed preferences or exact process lifetimes and signals.
use crate::local_accounts::enrolled_accounts;
use crate::process_sampler::ProcessIdentity;
use crate::process_signal::{signal_owned_process, ProcessSignal};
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

/// Request one typed signal under the authenticated account's UID.
pub fn request_process_signal(
    uid: u32,
    identity: ProcessIdentity,
    signal: ProcessSignal,
) -> io::Result<()> {
    let mut request = [0; 24];
    request[..4].copy_from_slice(&PROCESS_MAGIC);
    request[4] = match signal {
        ProcessSignal::Terminate => 1,
        ProcessSignal::Kill => 2,
    };
    request[8..12].copy_from_slice(&uid.to_le_bytes());
    request[12..16].copy_from_slice(&identity.pid.to_le_bytes());
    request[16..24].copy_from_slice(&identity.start_time_ticks.to_le_bytes());
    if exchange(&mut authenticated_helper()?, &request, PROCESS_MAGIC)? != 0 {
        return Err(invalid("invalid process signal reply"));
    }
    Ok(())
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

/// Exchange a single fixed frame; EOF delimits the request and prevents trailing commands.
fn exchange(stream: &mut UnixStream, request: &[u8], magic: [u8; 4]) -> io::Result<u8> {
    stream.write_all(request)?;
    stream.shutdown(std::net::Shutdown::Write)?;
    let mut reply = [0; 8];
    stream.read_exact(&mut reply)?;
    let mut extra = [0];
    if stream.read(&mut extra)? != 0 || reply[..4] != magic || reply[6..] != [0, 0] {
        return Err(invalid("invalid privileged helper reply"));
    }
    match reply[4] {
        0 => Ok(reply[5]),
        1 if reply[5] == 0 => Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "privileged operation denied",
        )),
        2 if reply[5] == 0 => Err(io::Error::new(
            io::ErrorKind::NotFound,
            "privileged operation unavailable",
        )),
        3 if reply[5] == 0 => Err(invalid("privileged operation invalid")),
        4 if reply[5] == 0 => Err(io::Error::other("privileged operation failed")),
        _ => Err(invalid("invalid privileged helper status")),
    }
}

/// Serve one authenticated request against the exclusively owned typed backend.
fn serve_connection(
    stream: &mut UnixStream,
    daemon_uid: u32,
    backend: &mut impl SchedulerBackend,
) -> io::Result<()> {
    check_peer(stream, daemon_uid)?;
    configure_stream(stream)?;
    serve_frame(stream, backend, |uid, identity, signal| {
        let enrolled = enrolled_accounts(daemon_uid)?;
        let gid = *enrolled.get(&uid).ok_or(io::ErrorKind::PermissionDenied)?;
        signal_owned_process(identity, uid, gid, signal)
    })
}

/// Validate one complete request and emit one fixed response using an already authenticated stream.
fn serve_frame(
    stream: &mut (impl Read + Write),
    backend: &mut impl SchedulerBackend,
    signal_process: impl FnOnce(u32, ProcessIdentity, ProcessSignal) -> io::Result<()>,
) -> io::Result<()> {
    let mut request = [0; 24];
    stream.read_exact(&mut request[..8])?;
    let magic: [u8; 4] = request[..4].try_into().unwrap();
    if magic == PROCESS_MAGIC {
        stream.read_exact(&mut request[8..])?;
    }
    let mut extra = [0];
    if stream.read(&mut extra)? != 0 {
        return Err(invalid("trailing privileged request"));
    }
    let result = if magic == PROCESS_MAGIC {
        execute_process(request, signal_process).map(|()| 0)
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
                _ => 4,
            },
            0,
        ),
    };
    stream.write_all(&[magic[0], magic[1], magic[2], magic[3], status, value, 0, 0])
}

/// Decode a full process frame before consulting account or process state.
fn execute_process(
    request: [u8; 24],
    perform: impl FnOnce(u32, ProcessIdentity, ProcessSignal) -> io::Result<()>,
) -> io::Result<()> {
    let signal = match (request[4], &request[5..8]) {
        (1, [0, 0, 0]) => ProcessSignal::Terminate,
        (2, [0, 0, 0]) => ProcessSignal::Kill,
        _ => return Err(invalid("invalid process signal")),
    };
    let uid = u32::from_le_bytes(request[8..12].try_into().unwrap());
    let pid = u32::from_le_bytes(request[12..16].try_into().unwrap());
    let start_time_ticks = u64::from_le_bytes(request[16..24].try_into().unwrap());
    if uid == 0 || uid == u32::MAX || pid == 0 || pid > i32::MAX as u32 {
        return Err(invalid("invalid process signal identity"));
    }
    perform(
        uid,
        ProcessIdentity {
            pid,
            start_time_ticks,
        },
        signal,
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
            assert!(matches!(signal, ProcessSignal::Terminate));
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
