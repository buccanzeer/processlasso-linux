//! Read the trusted local account files used by daemon enrollment and helper authentication.
//!
//! # Boundaries
//!
//! The operating system owns these files. Each service applies its own account selection policy.
use std::collections::{HashMap, HashSet};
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

/// The administrator-managed local group used by both services.
pub const ENROLLMENT_GROUP: &str = "processlasso-users";

/// Resolve local enrollment to the primary GID of each non-root, non-service UID.
/// PLL-STATUS-001 intentionally uses root-managed local accounts; remote NSS sources are unsupported.
pub fn enrolled_accounts(service_uid: u32) -> io::Result<HashMap<u32, u32>> {
    enrollment(&read_local_group()?, &read_local_passwd()?, service_uid)
}

/// Convert validated local account rows into a UID set; missing/duplicate target groups fail closed.
fn enrollment(groups: &str, passwd: &str, service_uid: u32) -> io::Result<HashMap<u32, u32>> {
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
    let mut allowed = HashMap::new();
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
        if uid != 0
            && uid != service_uid
            && uid != u32::MAX
            && primary_gid != u32::MAX
            && (primary_gid == gid || members.contains(fields[0]))
        {
            allowed.entry(uid).or_insert(primary_gid);
        }
    }
    Ok(allowed)
}

#[cfg(test)]
mod tests {
    use super::*;
    /// Supplementary and primary enrollment exclude privileged/service accounts and ignore orphans.
    #[test]
    fn fixture_membership() {
        let groups = "processlasso-users:x:995:alice,root,daemon,orphan\n";
        let passwd = "root:x:0:0::/:/bin/sh\nalice:x:1000:1000::/:/bin/sh\nbob:x:1001:995::/:/bin/sh\ndaemon:x:987:987::/:/bin/false\n";
        assert_eq!(
            enrollment(groups, passwd, 987).unwrap(),
            HashMap::from([(1000, 1000), (1001, 995)])
        );
        assert!(enrollment("processlasso-users:x:995:\n", "", 987)
            .unwrap()
            .is_empty());
        assert!(enrollment("", passwd, 987).is_err());
        assert!(enrollment("processlasso-users:x:oops:\n", passwd, 987).is_err());
        assert!(enrollment(groups, "broken", 987).is_err());
        assert!(enrollment(&format!("{groups}{groups}"), passwd, 987).is_err());
    }
}
