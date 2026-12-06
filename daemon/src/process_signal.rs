//! Runs process controls with a pinned lifetime and dropped credentials (PLL-STATUS-001).
//!
//! The root helper opens a pidfd, checks the requested PID, owner, and boot-local start time,
//! then forks a child to perform a signal or per-thread nice, affinity, or I/O priority update.
//! The child permanently adopts the target account's user and group IDs, clears supplementary
//! groups and capabilities, and verifies those credentials before acting. Signals use the pidfd;
//! nice and manual affinity use bounded task-directory passes, while conditional I/O and affinity
//! use only their supplied thread lifetimes. Each listed thread receives ownership and lifetime
//! checks plus value readback. A control failure
//! after successful writes reports aggregate incomplete application
//! through a dedicated status stage, while a child timeout or another failure can leave the final
//! state unconfirmed. The parent receives a fixed-size stage and errno record and does not retry
//! an action with root credentials.
//!
//! # Boundaries
//!
//! This module reads process ownership and lifetime through `LinuxProcessSampler`, forks one
//! child per request, closes its inherited file descriptors except the pidfd and status pipe, and
//! bounds child lifetime with a kernel timer. It reports child status through the pipe. After the
//! fork, the child avoids allocation, locks, and Rust cleanup; kernel operations use libc/syscall
//! interfaces and `_exit` handles termination.

use crate::process_sampler::{LinuxProcessSampler, ProcessIdentity};
use std::io::{self, Read};
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};

/// The two process-control operations accepted by the helper (PLL-STATUS-001).
#[derive(Clone, Copy, Debug, serde::Deserialize)]
#[serde(rename_all = "snake_case")]
#[repr(i32)]
pub enum ProcessSignal {
    Terminate = libc::SIGTERM,
    Kill = libc::SIGKILL,
}

/// Signal a validated live process lifetime after the child adopts the requested account IDs.
///
/// The caller must be the single-threaded root helper. The parent opens a pidfd before checking
/// `/proc` ownership and start time, then checks the pidfd again in the child immediately before
/// signaling. This pins the selected kernel task across PID reuse. Reserved IDs, root accounts or
/// groups, stale lifetimes, and zombies fail closed. Credential or signal failures return the
/// child's operation stage and errno; the parent never retries the signal as root.
pub fn signal_owned_process(
    identity: ProcessIdentity,
    uid: u32,
    gid: u32,
    signal: ProcessSignal,
) -> io::Result<()> {
    run_owned_process(identity, uid, gid, ChildOperation::Signal(signal as i32))
}

/// One credential-dropped action, carrying only copied inputs (PLL-STATUS-001).
#[derive(Clone, Copy)]
pub(crate) enum ChildOperation<'a> {
    Signal(i32),
    ConditionalNice(
        ProcessIdentity,
        &'a [crate::process_nice::ConditionalNiceWrite],
    ),
    ConditionalIo(
        ProcessIdentity,
        &'a [crate::process_nice::ConditionalIoWrite],
    ),
    ConditionalAffinity(
        ProcessIdentity,
        &'a [crate::process_nice::PreparedAffinityWrite],
    ),
    Threads(ProcessIdentity, crate::process_nice::ThreadControl<'a>),
}

/// Validate a process lifetime and run one action under permanent account credentials.
///
/// The single-threaded root helper supplies authenticated account IDs. The child keeps only its
/// pidfd and report pipe, checks listed TID identities for conditional I/O or affinity without
/// discovering threads, and runs under a 250ms kernel deadline with no privileged retry.
pub(crate) fn run_owned_process(
    identity: ProcessIdentity,
    uid: u32,
    gid: u32,
    operation: ChildOperation<'_>,
) -> io::Result<()> {
    if unsafe { libc::geteuid() } != 0 {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "process helper requires root",
        ));
    }
    if uid == 0
        || uid == u32::MAX
        || gid == 0
        || gid == u32::MAX
        || identity.pid == 0
        || identity.pid > i32::MAX as u32
        || identity.start_time_ticks == 0
    {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid process identity or account",
        ));
    }
    // A pidfd pins the kernel task, while /proc supplies its owner and boot-local identity.
    let raw_pidfd = unsafe { libc::syscall(libc::SYS_pidfd_open, identity.pid as libc::pid_t, 0) };
    if raw_pidfd < 0 {
        return Err(io::Error::last_os_error());
    }
    let pidfd = unsafe { OwnedFd::from_raw_fd(raw_pidfd as i32) };
    let sampler = LinuxProcessSampler::system()?;
    if sampler.owned_live_identity(identity.pid, uid) != Some(identity) {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "process owner or lifetime mismatch",
        ));
    }
    ensure_live(pidfd.as_raw_fd())?;

    let mut pipes = [-1; 2];
    if unsafe { libc::pipe2(pipes.as_mut_ptr(), libc::O_CLOEXEC) } != 0 {
        return Err(io::Error::last_os_error());
    }
    let reader = unsafe { OwnedFd::from_raw_fd(pipes[0]) };
    let writer = unsafe { OwnedFd::from_raw_fd(pipes[1]) };
    let child = unsafe { libc::fork() };
    if child < 0 {
        return Err(io::Error::last_os_error());
    }
    if child == 0 {
        // No allocation, Rust cleanup, or locks are used in the forked child.
        unsafe {
            libc::close(reader.as_raw_fd());
            control_child(pidfd.as_raw_fd(), writer.as_raw_fd(), uid, gid, operation);
        }
    }
    drop(writer);
    let mut status = 0;
    loop {
        let waited = unsafe { libc::waitpid(child, &mut status, 0) };
        if waited == child {
            break;
        }
        let error = io::Error::last_os_error();
        if waited < 0 && error.kind() == io::ErrorKind::Interrupted {
            continue;
        }
        return Err(error);
    }
    if libc::WIFSIGNALED(status) && libc::WTERMSIG(status) == libc::SIGKILL {
        return Err(io::Error::new(
            io::ErrorKind::TimedOut,
            "process control child exceeded its deadline or was killed",
        ));
    }
    if !libc::WIFEXITED(status) || libc::WEXITSTATUS(status) != 0 {
        return Err(io::Error::other(
            "process control child terminated unexpectedly",
        ));
    }
    let mut report = [0u8; 8];
    std::fs::File::from(reader).read_exact(&mut report)?;
    let stage = i32::from_ne_bytes(report[..4].try_into().unwrap());
    let errno = i32::from_ne_bytes(report[4..].try_into().unwrap());
    if stage == 0 && errno == 0 {
        return Ok(());
    }
    if stage == PARTIAL_NICE_STAGE {
        return Err(io::Error::new(io::ErrorKind::WouldBlock, PartialNice));
    }
    if stage == PARTIAL_AFFINITY_STAGE {
        return Err(io::Error::new(io::ErrorKind::WouldBlock, PartialAffinity));
    }
    if stage == PARTIAL_IONICE_STAGE {
        return Err(io::Error::new(io::ErrorKind::WouldBlock, PartialIoNice));
    }
    let operation = match stage {
        1 => "clear supplementary groups",
        2 => "set permanent group IDs",
        3 => "disable retained capabilities",
        4 => "set permanent user IDs",
        5 => "clear capabilities",
        6 => "verify user IDs",
        7 => "verify group IDs",
        8 => "verify capabilities",
        9 => "check process exit state",
        10 => "send process signal",
        11 => "close inherited descriptors",
        12 => "create child deadline timer",
        13 => "arm child deadline timer",
        14 => "disable child dumping",
        15 => "validate process or thread identity",
        16 => "enumerate process threads",
        17 => "set thread nice (partial application possible)",
        18 => "read back thread nice (partial application possible)",
        20 => "set/read back thread affinity (partial application possible)",
        21 => "set/read back thread I/O priority (partial application possible)",
        _ => "invalid child status",
    };
    let error = io::Error::from_raw_os_error(if errno > 0 { errno } else { libc::EIO });
    Err(io::Error::new(
        error.kind(),
        format!("{operation}: {error}"),
    ))
}

/// Child report code reserved for an incomplete change after successful writes.
pub(crate) const PARTIAL_NICE_STAGE: i32 = 19;
/// Incomplete affinity after a successful numeric TID write.
pub(crate) const PARTIAL_AFFINITY_STAGE: i32 = 22;
/// Incomplete I/O priority after a successful numeric TID write.
pub(crate) const PARTIAL_IONICE_STAGE: i32 = 23;

/// Typed incomplete affinity result for helper response classification.
#[derive(Debug)]
pub(crate) struct PartialAffinity;
impl std::fmt::Display for PartialAffinity {
    /// Describe the incomplete affinity application.
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("partial affinity application")
    }
}
impl std::error::Error for PartialAffinity {}

/// Typed incomplete I/O priority result for helper response classification.
#[derive(Debug)]
pub(crate) struct PartialIoNice;
impl std::fmt::Display for PartialIoNice {
    /// Describe the incomplete I/O priority application.
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("partial I/O priority application")
    }
}
impl std::error::Error for PartialIoNice {}

#[derive(Debug)]
pub(crate) struct PartialNice;
impl std::fmt::Display for PartialNice {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("partial nice application")
    }
}
impl std::error::Error for PartialNice {}

/// Reject an exited pidfd after ownership validation; retry interrupted polls.
pub(crate) fn ensure_live(pidfd: i32) -> io::Result<()> {
    loop {
        let mut descriptor = libc::pollfd {
            fd: pidfd,
            events: libc::POLLIN,
            revents: 0,
        };
        let result = unsafe { libc::poll(&mut descriptor, 1, 0) };
        if result == 0 {
            return Ok(());
        }
        if result > 0 {
            return Err(io::Error::from_raw_os_error(libc::ESRCH));
        }
        let error = io::Error::last_os_error();
        if error.kind() != io::ErrorKind::Interrupted {
            return Err(error);
        }
    }
}

/// Linux capability ABI v3 header, used without allocator-dependent wrappers in the child.
#[repr(C)]
struct CapabilityHeader {
    version: u32,
    pid: i32,
}

/// One of the two 32-bit words in Linux's capability ABI v3.
#[derive(Clone, Copy)]
#[repr(C)]
struct CapabilityWord {
    effective: u32,
    permitted: u32,
    inheritable: u32,
}

/// Adopt account IDs, clear capabilities, and dispatch a copied control request.
///
/// After the fork, the child avoids allocation, locks, and Rust cleanup. It arms a kernel SIGKILL
/// timer before dropping account IDs, so the deadline still terminates it while stopped (PA-4),
/// then closes inherited descriptors except the pidfd and status pipe. It clears supplementary
/// groups, sets real, effective, and saved group and user IDs, disables retained capabilities, and
/// verifies filesystem IDs, empty supplementary groups, and empty capability sets before
/// performing the action. A failure writes its stage and errno to the pipe and exits; the caller
/// has no privileged fallback. The action receives only the pinned pidfd and copied request inputs.
unsafe fn control_child(
    pidfd: i32,
    report_fd: i32,
    uid: u32,
    gid: u32,
    operation: ChildOperation<'_>,
) -> ! {
    prepare_owned_child(pidfd, report_fd, uid, gid);
    loop {
        let mut descriptor = libc::pollfd {
            fd: pidfd,
            events: libc::POLLIN,
            revents: 0,
        };
        let result = libc::poll(&mut descriptor, 1, 0);
        if result == 0 {
            break;
        }
        if result > 0 {
            child_report(report_fd, 9, libc::ESRCH);
        }
        let errno = *libc::__errno_location();
        if errno != libc::EINTR {
            child_report(report_fd, 9, errno);
        }
    }
    let signal = match operation {
        ChildOperation::Signal(signal) => signal,
        ChildOperation::ConditionalNice(identity, writes) => {
            crate::process_nice::conditional_nice_child(pidfd, report_fd, identity, uid, writes);
        }
        ChildOperation::ConditionalIo(identity, writes) => {
            crate::process_nice::conditional_io_child(pidfd, report_fd, identity, uid, writes);
        }
        ChildOperation::ConditionalAffinity(identity, writes) => {
            crate::process_nice::conditional_affinity_child(
                pidfd, report_fd, identity, uid, writes,
            );
        }
        ChildOperation::Threads(identity, control) => {
            crate::process_nice::threads_child(pidfd, report_fd, identity, uid, &control);
        }
    };
    if libc::syscall(
        libc::SYS_pidfd_send_signal,
        pidfd,
        signal,
        std::ptr::null::<libc::siginfo_t>(),
        0,
    ) != 0
    {
        child_report(report_fd, 10, *libc::__errno_location());
    }
    child_report(report_fd, 0, 0);
}

/// Close inherited descriptors and permanently adopt account IDs for PLL-STATUS-001 workers.
/// Retains only `retained_fd` and `report_fd`; failures emit the existing fixed stage record.
/// This allocator-free setup arms the existing 250 ms kernel deadline before dropping IDs.
pub(crate) unsafe fn prepare_owned_child(retained_fd: i32, report_fd: i32, uid: u32, gid: u32) {
    arm_child_deadline(report_fd, 250_000_000);
    restrict_child_fds(retained_fd, report_fd);
    if libc::setgroups(0, std::ptr::null()) != 0 {
        child_report(report_fd, 1, *libc::__errno_location());
    }
    if libc::setresgid(gid, gid, gid) != 0 {
        child_report(report_fd, 2, *libc::__errno_location());
    }
    if libc::prctl(libc::PR_SET_KEEPCAPS, 0, 0, 0, 0) != 0 {
        child_report(report_fd, 3, *libc::__errno_location());
    }
    if libc::setresuid(uid, uid, uid) != 0 {
        child_report(report_fd, 4, *libc::__errno_location());
    }
    if libc::prctl(libc::PR_SET_DUMPABLE, 0, 0, 0, 0) != 0 {
        child_report(report_fd, 14, *libc::__errno_location());
    }
    let mut header = CapabilityHeader {
        version: 0x2008_0522,
        pid: 0,
    };
    let mut capabilities = [CapabilityWord {
        effective: 0,
        permitted: 0,
        inheritable: 0,
    }; 2];
    // Explicit clearing covers securebits configurations that preserve capabilities on setuid.
    if libc::syscall(libc::SYS_capset, &header, capabilities.as_ptr()) != 0 {
        child_report(report_fd, 5, *libc::__errno_location());
    }
    let (mut real, mut effective, mut saved) = (0, 0, 0);
    if libc::getresuid(&mut real, &mut effective, &mut saved) != 0 {
        child_report(report_fd, 6, *libc::__errno_location());
    }
    if real != uid || effective != uid || saved != uid || libc::setfsuid(!0) as u32 != uid {
        child_report(report_fd, 6, libc::EPERM);
    }
    if libc::getresgid(&mut real, &mut effective, &mut saved) != 0 {
        child_report(report_fd, 7, *libc::__errno_location());
    }
    if real != gid
        || effective != gid
        || saved != gid
        || libc::setfsgid(!0) as u32 != gid
        || libc::getgroups(0, std::ptr::null_mut()) != 0
    {
        child_report(report_fd, 7, libc::EPERM);
    }
    if libc::syscall(libc::SYS_capget, &mut header, capabilities.as_mut_ptr()) != 0 {
        child_report(report_fd, 8, *libc::__errno_location());
    }
    for word in &capabilities {
        if word.effective != 0 || word.permitted != 0 || word.inheritable != 0 {
            child_report(report_fd, 8, libc::EPERM);
        }
    }
}

/// Arm a one-shot kernel SIGKILL deadline before dropping account IDs (PA-4).
///
/// `nanoseconds` sets the monotonic timer interval. The timer signal terminates the child even
/// while it is stopped. Timer creation and arming failures report their operation stage and errno
/// through `report_fd`, then exit. Linux returns the timer ID as an integer, so this uses direct
/// syscalls without a libc timer wrapper or post-fork allocation.
unsafe fn arm_child_deadline(report_fd: i32, nanoseconds: libc::c_long) {
    let mut event = std::mem::zeroed::<libc::sigevent>();
    event.sigev_notify = libc::SIGEV_SIGNAL;
    event.sigev_signo = libc::SIGKILL;
    let mut timer_id: libc::c_int = 0;
    if libc::syscall(
        libc::SYS_timer_create,
        libc::CLOCK_MONOTONIC,
        &event,
        &mut timer_id,
    ) != 0
    {
        child_report(report_fd, 12, *libc::__errno_location());
    }
    let deadline = libc::itimerspec {
        it_interval: libc::timespec {
            tv_sec: 0,
            tv_nsec: 0,
        },
        it_value: libc::timespec {
            tv_sec: 0,
            tv_nsec: nanoseconds,
        },
    };
    if libc::syscall(
        libc::SYS_timer_settime,
        timer_id,
        0,
        &deadline,
        std::ptr::null_mut::<libc::itimerspec>(),
    ) != 0
    {
        child_report(report_fd, 13, *libc::__errno_location());
    }
}

/// Retain only the pinned target pidfd and status writer in the child.
///
/// All other inherited descriptors, including root-side sockets, are closed with `close_range`
/// before account IDs are dropped. `report_fd` remains open for a stage and errno report if a
/// close operation fails; that failure exits the child.
unsafe fn restrict_child_fds(pidfd: i32, report_fd: i32) {
    let lower = pidfd.min(report_fd) as u32;
    let upper = pidfd.max(report_fd) as u32;
    let ranges = [
        (0, lower.checked_sub(1)),
        (lower + 1, upper.checked_sub(1)),
        (upper + 1, Some(u32::MAX)),
    ];
    for (first, last) in ranges {
        if let Some(last) = last {
            if first <= last && libc::syscall(libc::SYS_close_range, first, last, 0) != 0 {
                child_report(report_fd, 11, *libc::__errno_location());
            }
        }
    }
}

/// Write one fixed-size status record atomically, then exit without Rust cleanup.
pub(crate) unsafe fn child_report(fd: i32, stage: i32, errno: i32) -> ! {
    let report = [stage, errno];
    loop {
        let count = libc::write(fd, report.as_ptr().cast(), std::mem::size_of_val(&report));
        if count == std::mem::size_of_val(&report) as isize {
            libc::_exit(0);
        }
        if count < 0 && *libc::__errno_location() == libc::EINTR {
            continue;
        }
        libc::_exit(1);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::process::CommandExt;
    use std::process::{Child, Command};

    /// Select nonzero IDs from the current user-namespace mappings.
    ///
    /// `path` names `/proc/self/uid_map` or `/proc/self/gid_map`; `count` is the number of IDs to
    /// return. The result contains namespace-visible IDs above zero. The mapping must map namespace
    /// ID zero to a nonzero outer ID, which rejects execution as root in the initial user namespace.
    /// The ignored tests use these IDs for their disposable target and credential-drop worker.
    fn fixture_ids(path: &str, count: usize) -> Vec<u32> {
        assert_eq!(unsafe { libc::geteuid() }, 0);
        let mapping = std::fs::read_to_string(path).unwrap();
        let rows: Vec<Vec<u32>> = mapping
            .lines()
            .map(|line| {
                line.split_whitespace()
                    .map(|field| field.parse().unwrap())
                    .collect()
            })
            .collect();
        assert!(
            rows.iter()
                .any(|row| row.len() == 3 && row[0] == 0 && row[1] != 0 && row[2] > 0),
            "run as an unprivileged user in a mapped user namespace; host root is forbidden"
        );
        let mut ids = Vec::new();
        for row in rows {
            assert_eq!(row.len(), 3);
            let first = row[0].max(1);
            let end = u64::from(row[0]) + u64::from(row[2]);
            for id in u64::from(first)..end.min(u64::from(u32::MAX)) {
                ids.push(id as u32);
                if ids.len() == count {
                    return ids;
                }
            }
        }
        panic!("insufficient subordinate IDs for process signal fixture");
    }

    /// Spawn a disposable process with the mapped namespace UID and GID used by the fixture.
    ///
    /// The process runs `/bin/sleep` for up to 60 seconds so the integration checks can inspect its
    /// live identity and verify signal delivery.
    fn target(uid: u32, gid: u32) -> Child {
        Command::new("/bin/sleep")
            .arg("60")
            .uid(uid)
            .gid(gid)
            .spawn()
            .unwrap()
    }

    /// Return the live PID and start-time identity of the disposable process.
    ///
    /// The sampler returns an identity only while all four process UIDs match `uid` and the
    /// process is not a zombie.
    fn identity(child: &Child, uid: u32) -> ProcessIdentity {
        LinuxProcessSampler::system()
            .unwrap()
            .owned_live_identity(child.id(), uid)
            .unwrap()
    }

    /// An ordinary account is rejected before entering the privileged fork/credential path.
    #[test]
    fn nonroot_caller_fails_closed() {
        if unsafe { libc::geteuid() } == 0 {
            return;
        }
        let result = signal_owned_process(
            ProcessIdentity {
                pid: std::process::id(),
                start_time_ticks: 1,
            },
            unsafe { libc::getuid() },
            unsafe { libc::getgid() },
            ProcessSignal::Terminate,
        );
        assert_eq!(result.unwrap_err().kind(), io::ErrorKind::PermissionDenied);
    }

    /// Both supported signals reach a live target only through the account-credential child.
    ///
    /// This ignored integration check runs as root inside a user namespace whose namespace root
    /// maps to a nonzero outer ID. It needs nonzero mapped UID/GID values and permission to clear
    /// supplementary groups. It has no root-credential retry.
    #[test]
    #[ignore = "requires mapped user-namespace root, nonzero mapped IDs, and setgroups permission"]
    fn root_signals_same_account_target() {
        let uid = fixture_ids("/proc/self/uid_map", 1)[0];
        let gid = fixture_ids("/proc/self/gid_map", 1)[0];
        for signal in [ProcessSignal::Terminate, ProcessSignal::Kill] {
            let mut child = target(uid, gid);
            let result = signal_owned_process(identity(&child, uid), uid, gid, signal);
            if let Err(error) = result {
                let _ = child.kill();
                let _ = child.wait();
                panic!("signal failed: {error}");
            }
            use std::os::unix::process::ExitStatusExt;
            assert_eq!(child.wait().unwrap().signal(), Some(signal as i32));
        }
    }

    /// Forged lifetime, owner, and reserved account IDs leave a live target running.
    ///
    /// The ignored mapped-user-namespace fixture checks a stale start time, a different mapped
    /// owner, and reserved root or invalid IDs. It then leaves the target zombie unreaped with
    /// `WNOWAIT` to check that the live-state guard rejects it without releasing the PID.
    #[test]
    #[ignore = "requires mapped user-namespace root, nonzero mapped IDs, and setgroups permission"]
    fn root_rejects_stale_foreign_and_reserved_targets() {
        let uids = fixture_ids("/proc/self/uid_map", 2);
        let uid = uids[0];
        let foreign_uid = uids[1];
        let gid = fixture_ids("/proc/self/gid_map", 1)[0];
        let mut child = target(uid, gid);
        let actual = identity(&child, uid);
        let stale = ProcessIdentity {
            start_time_ticks: actual.start_time_ticks + 1,
            ..actual
        };
        for (requested, uid, gid) in [
            (stale, uid, gid),
            (actual, foreign_uid, gid),
            (actual, 0, gid),
            (actual, u32::MAX, gid),
            (actual, uid, 0),
            (actual, uid, u32::MAX),
        ] {
            assert!(signal_owned_process(requested, uid, gid, ProcessSignal::Kill).is_err());
            assert!(child.try_wait().unwrap().is_none());
        }
        child.kill().unwrap();
        // WNOWAIT observes the zombie without releasing its PID, exercising the live-state guard.
        let mut info = unsafe { std::mem::zeroed::<libc::siginfo_t>() };
        assert_eq!(
            unsafe {
                libc::waitid(
                    libc::P_PID,
                    child.id(),
                    &mut info,
                    libc::WEXITED | libc::WNOWAIT,
                )
            },
            0
        );
        assert!(signal_owned_process(actual, uid, gid, ProcessSignal::Kill).is_err());
        child.wait().unwrap();
    }

    /// A kernel timer kills a stopped child after it permanently drops its account IDs (PA-4).
    ///
    /// This mapped-user-namespace fixture arms the same timer helper used by the signal worker,
    /// drops the child to mapped nonzero UID/GID values, observes its stopped state, then verifies
    /// SIGKILL arrives within two seconds without a continue signal. It requires mapped
    /// user-namespace root and permission to clear supplementary groups.
    #[test]
    #[ignore = "requires mapped user-namespace root, nonzero mapped IDs, and setgroups permission"]
    fn root_deadline_kills_stopped_dropped_worker() {
        let uid = fixture_ids("/proc/self/uid_map", 1)[0];
        let gid = fixture_ids("/proc/self/gid_map", 1)[0];
        let started = std::time::Instant::now();
        let child = unsafe { libc::fork() };
        assert!(child >= 0);
        if child == 0 {
            unsafe {
                arm_child_deadline(-1, 250_000_000);
                if libc::setgroups(0, std::ptr::null()) != 0
                    || libc::setresgid(gid, gid, gid) != 0
                    || libc::setresuid(uid, uid, uid) != 0
                {
                    libc::_exit(2);
                }
                libc::raise(libc::SIGSTOP);
                libc::_exit(3);
            }
        }
        let mut status = 0;
        // Observe the actual stop before waiting for the timer; no race-based attack loop is needed.
        loop {
            let result = unsafe { libc::waitpid(child, &mut status, libc::WUNTRACED) };
            if result == child {
                break;
            }
            assert_eq!(
                io::Error::last_os_error().kind(),
                io::ErrorKind::Interrupted
            );
        }
        assert!(libc::WIFSTOPPED(status));
        loop {
            let result = unsafe { libc::waitpid(child, &mut status, 0) };
            if result == child {
                break;
            }
            assert_eq!(
                io::Error::last_os_error().kind(),
                io::ErrorKind::Interrupted
            );
        }
        assert!(libc::WIFSIGNALED(status));
        assert_eq!(libc::WTERMSIG(status), libc::SIGKILL);
        assert!(started.elapsed() < std::time::Duration::from_secs(2));
    }
}
