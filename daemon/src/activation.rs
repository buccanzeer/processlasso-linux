//! Validate the manager-owned daemon socket for PLL-STATUS-001.
//!
//! # Boundaries
//!
//! This module adopts the inherited listener. The socket manager owns socket creation, permissions,
//! and pathname lifetime.
use std::{
    io,
    os::{
        fd::{FromRawFd, RawFd},
        unix::net::UnixListener,
    },
    path::Path,
};

pub const SOCKET_PATH: &str = "/run/processlasso-linux/daemon.sock";

/// Adopt exactly descriptor 3 after validating activation metadata and its kernel socket state.
/// PLL-STATUS-001 leaves pathname permissions and lifetime with the socket manager.
pub fn listener() -> io::Result<UnixListener> {
    validate_environment(
        std::env::var("LISTEN_PID").ok().as_deref(),
        std::env::var("LISTEN_FDS").ok().as_deref(),
        std::process::id(),
    )?;
    validate_socket(3, Path::new(SOCKET_PATH))?;
    let flags = unsafe { libc::fcntl(3, libc::F_GETFD) };
    if flags < 0 || unsafe { libc::fcntl(3, libc::F_SETFD, flags | libc::FD_CLOEXEC) } < 0 {
        return Err(io::Error::last_os_error());
    }
    // Validation established that fd 3 is the inherited listener; ownership closes only this copy.
    Ok(unsafe { UnixListener::from_raw_fd(3) })
}

/// Require one systemd descriptor addressed to this process (PLL-STATUS-001).
fn validate_environment(pid: Option<&str>, count: Option<&str>, current: u32) -> io::Result<()> {
    if pid.and_then(|s| s.parse::<u32>().ok()) != Some(current) || count != Some("1") {
        return Err(io::Error::other(
            "expected LISTEN_PID=self and LISTEN_FDS=1",
        ));
    }
    Ok(())
}

/// Check family, type, listening state, and exact filesystem address without mutating the socket.
fn validate_socket(fd: RawFd, expected: &Path) -> io::Result<()> {
    for (option, wanted) in [(libc::SO_TYPE, libc::SOCK_STREAM), (libc::SO_ACCEPTCONN, 1)] {
        let mut value: libc::c_int = 0;
        let mut length = std::mem::size_of_val(&value) as libc::socklen_t;
        if unsafe {
            libc::getsockopt(
                fd,
                libc::SOL_SOCKET,
                option,
                (&mut value as *mut libc::c_int).cast(),
                &mut length,
            )
        } != 0
        {
            return Err(io::Error::last_os_error());
        }
        if length as usize != std::mem::size_of_val(&value) || value != wanted {
            return Err(io::Error::other(
                "activation descriptor must be a listening stream socket",
            ));
        }
    }
    let mut address: libc::sockaddr_un = unsafe { std::mem::zeroed() };
    let mut length = std::mem::size_of_val(&address) as libc::socklen_t;
    if unsafe {
        libc::getsockname(
            fd,
            (&mut address as *mut libc::sockaddr_un).cast(),
            &mut length,
        )
    } != 0
    {
        return Err(io::Error::last_os_error());
    }
    let offset = std::mem::offset_of!(libc::sockaddr_un, sun_path);
    let bytes = expected.as_os_str().as_encoded_bytes();
    if address.sun_family != libc::AF_UNIX as libc::sa_family_t
        || length as usize != offset + bytes.len() + 1
        || bytes.len() >= address.sun_path.len()
    {
        return Err(io::Error::other(
            "activation socket has an unexpected address",
        ));
    }
    let actual: Vec<u8> = address.sun_path[..bytes.len()]
        .iter()
        .map(|b| *b as u8)
        .collect();
    if actual != bytes || address.sun_path[bytes.len()] != 0 {
        return Err(io::Error::other(
            "activation socket has an unexpected address",
        ));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::fd::AsRawFd;
    /// Activation requires an exact process match and a single inherited descriptor.
    #[test]
    fn activation_metadata() {
        assert!(validate_environment(Some("42"), Some("1"), 42).is_ok());
        for (pid, count) in [
            (None, Some("1")),
            (Some("41"), Some("1")),
            (Some("42"), Some("2")),
            (Some("42"), None),
        ] {
            assert!(validate_environment(pid, count, 42).is_err());
        }
    }
    /// A listening filesystem stream socket passes; wrong paths and socket types fail.
    #[test]
    fn activation_socket_validation() {
        let path = std::env::temp_dir().join(format!("pll-activation-{}.sock", std::process::id()));
        let listener = UnixListener::bind(&path).unwrap();
        assert!(validate_socket(-1, &path).is_err());
        assert!(validate_socket(listener.as_raw_fd(), &path).is_ok());
        assert!(validate_socket(listener.as_raw_fd(), Path::new(SOCKET_PATH)).is_err());
        let (stream, _) = std::os::unix::net::UnixStream::pair().unwrap();
        assert!(validate_socket(stream.as_raw_fd(), &path).is_err());
        let datagram = std::os::unix::net::UnixDatagram::unbound().unwrap();
        assert!(validate_socket(datagram.as_raw_fd(), &path).is_err());
        std::fs::remove_file(path).unwrap();
    }
}
