//! Provides the PLL-STATUS-001 privileged scheduler helper entry point.
//!
//! The helper runs as root and delegates scheduler reads and writes to the fixed socket service.
//!
//! # Boundaries
//!
//! This binary accepts one configured non-root daemon UID. It exposes no client-selected paths,
//! commands, or scheduler policy.
use processlasso_daemon::local_accounts::read_local_passwd;
use std::io;

/// Parse the administrator's sole allowed argument and start the fixed socket helper.
fn main() {
    if let Err(error) = run() {
        eprintln!("processlasso-privileged: {error}");
        std::process::exit(1);
    }
}

/// Resolve the explicit PLL-STATUS-001 daemon identity and start the privileged helper.
fn run() -> io::Result<()> {
    let uid = parse_uid(std::env::args().skip(1))?;
    processlasso_daemon::scheduler_helper::run_privileged_helper(uid)
}

/// Accept one PLL-STATUS-001 numeric UID or root-managed local account name.
fn parse_uid(mut arguments: impl Iterator<Item = String>) -> io::Result<u32> {
    let invalid = || {
        io::Error::new(
            io::ErrorKind::InvalidInput,
            "usage: processlasso-privileged --daemon-uid UID | --daemon-user USER (non-root)",
        )
    };
    let flag = arguments.next().ok_or_else(invalid)?;
    let text = arguments.next().ok_or_else(invalid)?;
    if text.is_empty() || arguments.next().is_some() {
        return Err(invalid());
    }
    if flag == "--daemon-user" {
        return resolve_local_user(&text);
    }
    if flag != "--daemon-uid" || !text.bytes().all(|byte| byte.is_ascii_digit()) {
        return Err(invalid());
    }
    let uid = text.parse::<u32>().map_err(|_| invalid())?;
    if uid == 0 || uid == u32::MAX {
        return Err(invalid());
    }
    Ok(uid)
}

/// Read bounded root-owned local account data; PLL-STATUS-001 avoids network/NSS dependencies.
fn resolve_local_user(name: &str) -> io::Result<u32> {
    local_user_uid(name, &read_local_passwd()?)
}

/// Resolve exactly one local record to a non-root UID; duplicates and malformed records fail closed.
fn local_user_uid(name: &str, passwd: &str) -> io::Result<u32> {
    let invalid = || {
        io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid non-root local daemon account",
        )
    };
    if name.is_empty() || name.contains([':', '\n', '\r', '\0']) {
        return Err(invalid());
    }
    let mut matches = passwd.lines().filter_map(|line| {
        let fields: Vec<_> = line.split(':').collect();
        (fields.first().copied() == Some(name)).then_some(fields)
    });
    let fields = matches.next().ok_or_else(|| {
        io::Error::new(
            io::ErrorKind::NotFound,
            "daemon account is absent from /etc/passwd",
        )
    })?;
    if fields.len() != 7
        || matches.next().is_some()
        || !fields[2].bytes().all(|b| b.is_ascii_digit())
    {
        return Err(invalid());
    }
    let uid = fields[2].parse::<u32>().map_err(|_| invalid())?;
    if uid == 0 || uid == u32::MAX {
        return Err(invalid());
    }
    Ok(uid)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    /// PLL-STATUS-001 resolves static records and rejects root, duplicates, and malformed IDs.
    fn local_accounts_are_explicit_and_non_root() {
        let records = "root:x:0:0:root:/root:/bin/bash\nprocesslasso-linux:x:987:987:daemon:/nonexistent:/usr/bin/nologin\n";
        assert_eq!(local_user_uid("processlasso-linux", records).unwrap(), 987);
        for (name, contents) in [
            ("root", records),
            ("missing", records),
            ("", records),
            ("bad:name", records),
            ("daemon", "daemon:x:+1:1:name:/tmp:/bin/false"),
            ("daemon", "daemon:x:4294967295:1:name:/tmp:/bin/false"),
            (
                "daemon",
                "daemon:x:2:2:name:/tmp:/bin/false\ndaemon:x:3:3:name:/tmp:/bin/false",
            ),
        ] {
            assert!(local_user_uid(name, contents).is_err());
        }
        assert!(parse_uid(["--daemon-user", "root"].into_iter().map(str::to_owned)).is_err());
        assert!(parse_uid(
            ["--daemon-user", "root", "extra"]
                .into_iter()
                .map(str::to_owned)
        )
        .is_err());
    }

    #[test]
    /// Reject root, reserved UID, missing/extra flags, signed and overflowing inputs.
    fn strict_admin_uid() {
        for arguments in [
            vec![],
            vec!["--daemon-uid", "0"],
            vec!["--daemon-uid", "4294967295"],
            vec!["--daemon-uid", "+1"],
            vec!["--daemon-uid", "1", "extra"],
            vec!["--daemon-uid", "4294967296"],
            vec!["--path", "1000"],
        ] {
            assert!(parse_uid(arguments.into_iter().map(str::to_owned)).is_err());
        }
        assert_eq!(
            parse_uid(["--daemon-uid", "1000"].into_iter().map(str::to_owned)).unwrap(),
            1000
        );
    }
}
