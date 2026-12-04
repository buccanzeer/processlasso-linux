//! Validate manager-owned sockets and local account enrollment for PLL-STATUS-001.
//!
//! # Boundaries
//!
//! This module adopts the inherited daemon listener and reads root-managed local account files to
//! produce the UID enrollment snapshot. The socket manager owns socket creation, permissions, and
//! pathname lifetime.
use processlasso_daemon::local_accounts::{read_local_group, read_local_passwd};
use std::{
    collections::HashSet,
    io,
    os::{
        fd::{FromRawFd, RawFd},
        unix::net::UnixListener,
    },
    path::Path,
};

pub const SOCKET_PATH: &str = "/run/processlasso-linux/daemon.sock";
pub const ENROLLMENT_GROUP: &str = "processlasso-users";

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

/// Resolve local supplementary and primary group membership at startup, excluding root/service UID.
/// PLL-STATUS-001 intentionally uses root-managed local accounts; remote NSS sources are unsupported.
pub fn enrolled_uids(service_uid: u32) -> io::Result<HashSet<u32>> {
    enrollment(&read_local_group()?, &read_local_passwd()?, service_uid)
}

/// Convert validated local account rows into a UID set; missing/duplicate target groups fail closed.
fn enrollment(groups: &str, passwd: &str, service_uid: u32) -> io::Result<HashSet<u32>> {
    let invalid = || io::Error::other("invalid local enrollment database");
    let mut selected = None;
    for line in groups
        .lines()
        .filter(|line| !line.is_empty() && !line.starts_with('#'))
    {
        let fields: Vec<_> = line.splitn(5, ':').collect();
        if fields.len() != 4 {
            return Err(invalid());
        }
        if fields[0] == ENROLLMENT_GROUP {
            let gid = fields[2].parse::<u32>().map_err(|_| invalid())?;
            if selected.is_some() {
                return Err(invalid());
            }
            selected = Some((
                gid,
                fields[3]
                    .split(',')
                    .filter(|name| !name.is_empty())
                    .collect::<HashSet<_>>(),
            ));
        }
    }
    let (gid, members) =
        selected.ok_or_else(|| io::Error::other("local processlasso-users group is missing"))?;
    let mut allowed = HashSet::new();
    for line in passwd
        .lines()
        .filter(|line| !line.is_empty() && !line.starts_with('#'))
    {
        let fields: Vec<_> = line.splitn(8, ':').collect();
        if fields.len() != 7 {
            return Err(invalid());
        }
        let uid = fields[2].parse::<u32>().map_err(|_| invalid())?;
        let primary_gid = fields[3].parse::<u32>().map_err(|_| invalid())?;
        if uid != 0 && uid != service_uid && (primary_gid == gid || members.contains(fields[0])) {
            allowed.insert(uid);
        }
    }
    Ok(allowed)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::fd::AsRawFd;
    /// Supplementary and primary enrollment exclude privileged/service accounts and ignore orphans.
    #[test]
    fn fixture_membership() {
        let groups = "processlasso-users:x:995:alice,root,daemon,orphan\n";
        let passwd = "root:x:0:0::/:/bin/sh\nalice:x:1000:1000::/:/bin/sh\nbob:x:1001:995::/:/bin/sh\ndaemon:x:987:987::/:/bin/false\n";
        assert_eq!(
            enrollment(groups, passwd, 987).unwrap(),
            HashSet::from([1000, 1001])
        );
        assert!(enrollment("processlasso-users:x:995:\n", "", 987)
            .unwrap()
            .is_empty());
        assert!(enrollment("", passwd, 987).is_err());
        assert!(enrollment("processlasso-users:x:oops:\n", passwd, 987).is_err());
        assert!(enrollment(groups, "broken", 987).is_err());
        assert!(enrollment(&format!("{groups}{groups}"), passwd, 987).is_err());
    }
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
