//! Read the trusted local account files used by daemon enrollment and helper authentication.
//!
//! # Boundaries
//!
//! The operating system owns these files. Each service applies its own account selection policy.
use std::fs::OpenOptions;
use std::io::{self, Read};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};

const LIMIT: u64 = 8 * 1024 * 1024;

/// Read the root-managed local user database.
pub fn read_local_passwd() -> io::Result<String> {
    read_account_file("/etc/passwd")
}

/// Read the root-managed local group database.
pub fn read_local_group() -> io::Result<String> {
    read_account_file("/etc/group")
}

fn read_account_file(path: &str) -> io::Result<String> {
    let file = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)?;
    let metadata = file.metadata()?;
    if !metadata.is_file() || metadata.uid() != 0 || metadata.mode() & 0o022 != 0 {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "untrusted local account database",
        ));
    }
    if metadata.len() > LIMIT {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "oversized local account database",
        ));
    }
    let mut data = String::new();
    file.take(LIMIT + 1).read_to_string(&mut data)?;
    if data.len() as u64 > LIMIT {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "oversized local account database",
        ));
    }
    Ok(data)
}
