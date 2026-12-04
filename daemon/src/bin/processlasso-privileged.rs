//! Provides the PLL-STATUS-001 privileged scheduler helper entry point.
//!
//! The helper runs as root and delegates scheduler reads and writes to the fixed socket service.
//!
//! # Boundaries
//!
//! This binary accepts one configured non-root daemon UID. It exposes no client-selected paths,
//! commands, or scheduler policy.
use std::io;

/// Parse the administrator's sole allowed argument and start the fixed socket helper.
fn main() {
    if let Err(error) = run() {
        eprintln!("processlasso-privileged: {error}");
        std::process::exit(1);
    }
}

/// Require one explicit non-root numeric daemon UID; paths and arbitrary commands are unsupported.
fn run() -> io::Result<()> {
    let uid = parse_uid(std::env::args().skip(1))?;
    processlasso_daemon::scheduler_helper::run_privileged_helper(uid)
}

/// Accept only the complete `--daemon-uid UID` form with an unambiguous decimal UID.
fn parse_uid(mut arguments: impl Iterator<Item = String>) -> io::Result<u32> {
    let invalid = || {
        io::Error::new(
            io::ErrorKind::InvalidInput,
            "usage: processlasso-privileged --daemon-uid UID (non-root)",
        )
    };
    if arguments.next().as_deref() != Some("--daemon-uid") {
        return Err(invalid());
    }
    let text = arguments.next().ok_or_else(invalid)?;
    if text.is_empty()
        || !text.bytes().all(|byte| byte.is_ascii_digit())
        || arguments.next().is_some()
    {
        return Err(invalid());
    }
    let uid = text.parse::<u32>().map_err(|_| invalid())?;
    if uid == 0 || uid == u32::MAX {
        return Err(invalid());
    }
    Ok(uid)
}

#[cfg(test)]
mod tests {
    use super::*;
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
