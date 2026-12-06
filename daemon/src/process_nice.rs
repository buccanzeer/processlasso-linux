//! Per-thread nice, affinity, and I/O priority controls under caller credentials (PLL-STATUS-001).
//!
//! Each operation checks task ownership and start times before numeric TID syscalls and reads
//! back resulting values. Numeric TIDs leave a same-account reuse race between validation and syscall.
//! Nice and affinity operations make two task-directory passes, continuing after per-thread errors
//! so the second can catch threads created during the first; threads created later are outside the
//! scan. Conditional I/O batches use only the supplied TID lifetimes and discover no threads.
//! Kernel permissions can refuse nice, affinity, or I/O priority changes and restoration. An
//! incomplete result can follow successful writes, and a child deadline or other failure can leave
//! the final state unconfirmed.

use crate::cpu_list::canonical_cpu_ranges;
use crate::process_sampler::ProcessIdentity;
use crate::process_signal::{
    child_report, run_owned_process, ChildOperation, PARTIAL_AFFINITY_STAGE, PARTIAL_IONICE_STAGE,
    PARTIAL_NICE_STAGE,
};
use std::io;

/// Size the syscall mask for every representable CPU ID in native kernel words.
const CPU_MASK_WORDS: usize = (u16::MAX as usize + 1) / libc::c_ulong::BITS as usize;
pub(crate) type CpuMask = [libc::c_ulong; CPU_MASK_WORDS];

/// Set observed eligible threads to `nice` in -20..=19 (PLL-STATUS-001).
///
/// The single-threaded root helper supplies the authenticated UID and GID. The credential-dropped
/// child makes two bounded task passes, checking the leader and each thread's lifetime and four
/// UIDs around numeric writes, then reads back each written nice value. `WouldBlock` reports that
/// an error followed one or more successful writes, so application is incomplete. Other errors,
/// including the 250ms child deadline, can leave the final state unconfirmed. The operation does
/// not retain `CAP_SYS_NICE` or retry with root credentials.
pub fn set_owned_process_nice(
    identity: ProcessIdentity,
    uid: u32,
    gid: u32,
    nice: i32,
) -> io::Result<()> {
    if !(-20..=19).contains(&nice) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "nice must be in -20..=19",
        ));
    }
    run_owned_process(
        identity,
        uid,
        gid,
        ChildOperation::Threads(identity, ThreadControl::Nice(nice)),
    )
}

/// Set every observed thread to the exact supplied online CPU set (PLL-STATUS-001).
///
/// The caller filters configured CPUs against the current online set. An empty set or duplicate
/// CPU is invalid. Kernel cpuset restrictions or concurrent CPU changes that trim the mask produce
/// a partial result after a successful write; the worker never silently accepts a reduced mask.
pub fn set_owned_process_affinity(
    identity: ProcessIdentity,
    uid: u32,
    gid: u32,
    cpus: Vec<u16>,
) -> io::Result<()> {
    let mask = affinity_mask(&cpus)?;
    run_owned_process(
        identity,
        uid,
        gid,
        ChildOperation::Threads(identity, ThreadControl::Affinity(&mask)),
    )
}

/// Pack a nonempty unique u16 CPU set into the fixed Linux syscall mask before forking.
fn affinity_mask(cpus: &[u16]) -> io::Result<CpuMask> {
    if cpus.is_empty() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "CPU set must not be empty",
        ));
    }
    let mut mask: CpuMask = [0; CPU_MASK_WORDS];
    for &cpu in cpus {
        let bits = libc::c_ulong::BITS as usize;
        let word = &mut mask[usize::from(cpu) / bits];
        let bit = 1 << (usize::from(cpu) % bits);
        if *word & bit != 0 {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "CPU set contains duplicates",
            ));
        }
        *word |= bit;
    }
    Ok(mask)
}

/// Set each observed thread's Linux I/O class and level under account credentials.
///
/// Classes 0..=3 and levels 0..=7 are accepted; classes none (0) and idle (3) require
/// canonical level zero. Kernel permissions may reject real-time or priority restoration.
pub fn set_owned_process_ionice(
    identity: ProcessIdentity,
    uid: u32,
    gid: u32,
    class: u8,
    level: u8,
) -> io::Result<()> {
    if class > 3 || level > 7 || ((class == 0 || class == 3) && level != 0) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid I/O class or level",
        ));
    }
    let value = (i32::from(class) << 13) | i32::from(level);
    run_owned_process(
        identity,
        uid,
        gid,
        ChildOperation::Threads(identity, ThreadControl::IoNice(value)),
    )
}

/// Maximum exact nice writes per journal batch (PLL-STATUS-001).
pub const MAX_CONDITIONAL_NICE_WRITES: usize = 64;

/// Exact TID lifetime, captured original nice, expected current nice and requested target.
/// Values are signed Linux nice values in -20..=19 (PLL-STATUS-001).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ConditionalNiceWrite {
    pub thread: ProcessIdentity,
    pub original: i32,
    pub expected: i32,
    pub target: i32,
}

/// Reject unbounded batches, duplicate TIDs, invalid lifetimes and nice values before fork.
pub(crate) fn validate_conditional_nice(writes: &[ConditionalNiceWrite]) -> io::Result<()> {
    if writes.is_empty() || writes.len() > MAX_CONDITIONAL_NICE_WRITES {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid conditional nice count",
        ));
    }
    for (index, write) in writes.iter().enumerate() {
        if write.thread.pid == 0
            || write.thread.pid > i32::MAX as u32
            || write.thread.start_time_ticks == 0
            || [write.original, write.expected, write.target]
                .iter()
                .any(|v| !(-20..=19).contains(v))
            || writes[..index]
                .iter()
                .any(|prior| prior.thread.pid == write.thread.pid)
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "invalid conditional nice entry",
            ));
        }
    }
    Ok(())
}

/// Apply only journaled exact nice writes under account credentials (PLL-STATUS-001).
/// Non-restoration writes require the target task's soft RLIMIT_NICE to cover both original and
/// target; restoration relies on ordinary kernel permissions. Kernel comparisons are non-atomic.
pub fn set_owned_process_conditional_nice(
    identity: ProcessIdentity,
    uid: u32,
    gid: u32,
    writes: Vec<ConditionalNiceWrite>,
) -> io::Result<()> {
    validate_conditional_nice(&writes)?;
    run_owned_process(
        identity,
        uid,
        gid,
        ChildOperation::ConditionalNice(identity, &writes),
    )
}

/// Attempt listed lifetimes independently and report PartialNice after any successful write.
pub(crate) unsafe fn conditional_nice_child(
    pidfd: i32,
    report_fd: i32,
    identity: ProcessIdentity,
    uid: u32,
    writes: &[ConditionalNiceWrite],
) -> ! {
    let mut wrote = false;
    let mut error = None;
    for write in writes {
        if let Err(value) = apply_conditional_nice(pidfd, identity, uid, write, &mut wrote) {
            error.get_or_insert(value);
        }
    }
    if let Err(value) = verify_leader(pidfd, identity, uid) {
        error.get_or_insert(value);
    }
    if let Some(value) = error {
        child_report(
            report_fd,
            if wrote { PARTIAL_NICE_STAGE } else { 17 },
            value,
        );
    }
    child_report(report_fd, 0, 0)
}

/// Read a signed nice value, distinguishing valid -1 from errno (PLL-STATUS-001).
unsafe fn read_nice(tid: u32) -> Result<i32, i32> {
    *libc::__errno_location() = 0;
    let value = libc::getpriority(libc::PRIO_PROCESS, tid);
    match errno() {
        0 => Ok(value),
        error => Err(error),
    }
}

/// Return the soft-limit floor covering the original and target nice values (PLL-STATUS-001).
fn required_nice_limit(original: i32, target: i32) -> libc::rlim_t {
    (20 - original.min(target)) as libc::rlim_t
}

/// Check exact lifetimes around target-task limit queries and numeric nice syscalls.
unsafe fn apply_conditional_nice(
    pidfd: i32,
    identity: ProcessIdentity,
    uid: u32,
    write: &ConditionalNiceWrite,
    wrote: &mut bool,
) -> Result<(), i32> {
    apply_nice_values(
        write,
        wrote,
        || verify_exact_thread(pidfd, identity, uid, write.thread),
        || read_nice(write.thread.pid),
        || {
            let mut limit: libc::rlimit = std::mem::zeroed();
            if libc::prlimit(
                write.thread.pid as libc::pid_t,
                libc::RLIMIT_NICE,
                std::ptr::null(),
                &mut limit,
            ) != 0
            {
                return Err(errno());
            }
            Ok(limit.rlim_cur)
        },
        |target| {
            if libc::setpriority(libc::PRIO_PROCESS, write.thread.pid, target) != 0 {
                return Err(errno());
            }
            Ok(())
        },
    )
}

/// Compare expected nice, require reversible limits for new targets, and verify each write.
/// Exact restoration skips the prospective limit gate and retains kernel permission checks.
fn apply_nice_values(
    write: &ConditionalNiceWrite,
    wrote: &mut bool,
    mut check: impl FnMut() -> Result<(), i32>,
    mut read: impl FnMut() -> Result<i32, i32>,
    mut limit: impl FnMut() -> Result<libc::rlim_t, i32>,
    mut set: impl FnMut(i32) -> Result<(), i32>,
) -> Result<(), i32> {
    check()?;
    if read()? != write.expected {
        return Err(libc::EAGAIN);
    }
    check()?;
    if write.expected == write.target {
        return Ok(());
    }
    if write.target != write.original
        && limit()? < required_nice_limit(write.original, write.target)
    {
        return Err(libc::EPERM);
    }
    check()?;
    if read()? != write.expected {
        return Err(libc::EAGAIN);
    }
    check()?;
    set(write.target)?;
    *wrote = true;
    check()?;
    let actual = read()?;
    check()?;
    if actual != write.target {
        return Err(libc::EIO);
    }
    Ok(())
}

/// Maximum exact affinity writes per journal batch (PLL-STATUS-001).
pub const MAX_CONDITIONAL_AFFINITY_WRITES: usize = 64;
/// One exact conditional affinity update for a TID lifetime (PLL-STATUS-001).
///
/// `expected` is the current canonical CPU mask required before writing `target`. Both masks use
/// sorted, disjoint inclusive u16 ranges and are checked against the live value by the helper.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ConditionalAffinityWrite {
    pub thread: ProcessIdentity,
    pub expected: Vec<(u16, u16)>,
    pub target: Vec<(u16, u16)>,
}

/// Validate canonical nonempty ranges without expanding CPU IDs (PLL-STATUS-001).
pub(crate) fn validate_affinity_ranges(ranges: &[(u16, u16)]) -> io::Result<()> {
    if !canonical_cpu_ranges(ranges) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid affinity ranges",
        ));
    }
    Ok(())
}

/// Validate unique positive TIDs, lifetimes, count and canonical masks before fork.
pub(crate) fn validate_conditional_affinity(writes: &[ConditionalAffinityWrite]) -> io::Result<()> {
    if writes.is_empty() || writes.len() > MAX_CONDITIONAL_AFFINITY_WRITES {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid conditional affinity count",
        ));
    }
    for (index, write) in writes.iter().enumerate() {
        if write.thread.pid == 0
            || write.thread.pid > i32::MAX as u32
            || write.thread.start_time_ticks == 0
            || writes[..index]
                .iter()
                .any(|prior| prior.thread.pid == write.thread.pid)
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "invalid conditional affinity identity",
            ));
        }
        validate_affinity_ranges(&write.expected)?;
        validate_affinity_ranges(&write.target)?;
    }
    Ok(())
}

/// Borrowed preallocated masks for the allocation-free fork child (PLL-STATUS-001).
pub(crate) struct PreparedAffinityWrite {
    thread: ProcessIdentity,
    expected: CpuMask,
    target: CpuMask,
}

/// Pack validated inclusive ranges into the full kernel CPU domain before fork.
fn ranges_mask(ranges: &[(u16, u16)]) -> CpuMask {
    let mut mask = [0; CPU_MASK_WORDS];
    for &(start, end) in ranges {
        for cpu in start..=end {
            mask[usize::from(cpu) / libc::c_ulong::BITS as usize] |=
                1 << (usize::from(cpu) % libc::c_ulong::BITS as usize);
        }
    }
    mask
}

/// Apply exact conditional masks under the enrolled account's credentials.
///
/// The helper validates the pinned leader and each listed TID's lifetime and all four UIDs. It
/// writes a target only when the live full CPU mask equals `expected`, then verifies the result;
/// it performs no thread discovery (PLL-STATUS-001).
pub fn set_owned_process_conditional_affinity(
    identity: ProcessIdentity,
    uid: u32,
    gid: u32,
    writes: Vec<ConditionalAffinityWrite>,
) -> io::Result<()> {
    validate_conditional_affinity(&writes)?;
    if identity.start_time_ticks == 0 {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid leader lifetime",
        ));
    }
    let prepared: Vec<_> = writes
        .iter()
        .map(|write| PreparedAffinityWrite {
            thread: write.thread,
            expected: ranges_mask(&write.expected),
            target: ranges_mask(&write.target),
        })
        .collect();
    run_owned_process(
        identity,
        uid,
        gid,
        ChildOperation::ConditionalAffinity(identity, &prepared),
    )
}

/// Attempt only listed threads, retaining explicit partial status after any successful write.
pub(crate) unsafe fn conditional_affinity_child(
    pidfd: i32,
    report_fd: i32,
    identity: ProcessIdentity,
    uid: u32,
    writes: &[PreparedAffinityWrite],
) -> ! {
    let mut wrote = false;
    let mut error = None;
    for write in writes {
        if let Err(value) = apply_conditional_affinity(pidfd, identity, uid, write, &mut wrote) {
            error.get_or_insert(value);
        }
    }
    if let Err(value) = verify_leader(pidfd, identity, uid) {
        error.get_or_insert(value);
    }
    if let Some(value) = error {
        child_report(
            report_fd,
            if wrote { PARTIAL_AFFINITY_STAGE } else { 20 },
            value,
        );
    }
    child_report(report_fd, 0, 0)
}

/// Read the exact full-domain kernel mask into zeroed stack storage (PLL-STATUS-001).
unsafe fn read_affinity(tid: u32) -> Result<CpuMask, i32> {
    let mut mask = [0; CPU_MASK_WORDS];
    if libc::syscall(
        libc::SYS_sched_getaffinity,
        tid,
        std::mem::size_of::<CpuMask>(),
        mask.as_mut_ptr(),
    ) < 0
    {
        return Err(errno());
    }
    Ok(mask)
}

/// Verify exact listed same-account lifetimes around conditional numeric-TID writes.
/// A narrowed readback is restored only while unchanged and the lifetime remains verified;
/// concurrent setters can still race the non-atomic kernel comparison (PLL-STATUS-001).
unsafe fn apply_conditional_affinity(
    pidfd: i32,
    identity: ProcessIdentity,
    uid: u32,
    write: &PreparedAffinityWrite,
    wrote: &mut bool,
) -> Result<(), i32> {
    apply_affinity_values(
        &write.expected,
        &write.target,
        wrote,
        || verify_exact_thread(pidfd, identity, uid, write.thread),
        || read_affinity(write.thread.pid),
        |mask| {
            if libc::syscall(
                libc::SYS_sched_setaffinity,
                write.thread.pid,
                std::mem::size_of::<CpuMask>(),
                mask.as_ptr(),
            ) != 0
            {
                return Err(errno());
            }
            Ok(())
        },
    )
}

/// Compare the full current mask, conditionally set the target, and read it back.
///
/// A narrowed subset is restored to `expected` only when the same subset is still present and the
/// exact lifetimes remain valid. Unexpected values are left untouched. A successful set marks the
/// result incomplete even when restoration succeeds, because a kernel write occurred (PLL-STATUS-001).
fn apply_affinity_values(
    expected: &CpuMask,
    target: &CpuMask,
    wrote: &mut bool,
    mut check: impl FnMut() -> Result<(), i32>,
    mut read: impl FnMut() -> Result<CpuMask, i32>,
    mut set: impl FnMut(&CpuMask) -> Result<(), i32>,
) -> Result<(), i32> {
    check()?;
    if read()? != *expected {
        return Err(libc::EAGAIN);
    }
    check()?;
    if expected == target {
        return Ok(());
    }
    set(target)?;
    *wrote = true;
    check()?;
    let actual = read()?;
    check()?;
    if actual != *target {
        let narrowed = actual.iter().zip(target).all(|(a, t)| a & !t == 0);
        if narrowed && read()? == actual {
            check()?;
            set(expected)?;
            check()?;
            let restored = read()?;
            check()?;
            if restored != *expected {
                return Err(libc::EIO);
            }
        }
        return Err(libc::EIO);
    }
    Ok(())
}

/// Validate the pinned leader plus one exact task lifetime and its four UIDs.
unsafe fn verify_exact_thread(
    pidfd: i32,
    identity: ProcessIdentity,
    uid: u32,
    thread: ProcessIdentity,
) -> Result<(), i32> {
    verify_leader(pidfd, identity, uid)?;
    if task_identity(identity.pid, thread.pid, uid)? != thread.start_time_ticks {
        return Err(libc::ESRCH);
    }
    Ok(())
}

/// Maximum exact journal entries accepted per automatic I/O batch (PLL-STATUS-001).
pub const MAX_CONDITIONAL_IO_WRITES: usize = 64;

/// One exact conditional I/O change for a journaled thread lifetime (PLL-STATUS-001).
///
/// `thread` identifies the TID and its start time. `expected` is the raw class and level that must
/// still be present immediately before writing; `target` is the canonical class and level to apply.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ConditionalIoWrite {
    pub thread: ProcessIdentity,
    pub expected: (u8, u8),
    pub target: (u8, u8),
}

/// Reject empty, oversized, duplicate-TID, invalid-lifetime, or noncanonical entries before fork.
///
/// The wire decoder separately checks count and byte bounds before building this vector.
pub(crate) fn validate_conditional_io(writes: &[ConditionalIoWrite]) -> io::Result<()> {
    if writes.is_empty() || writes.len() > MAX_CONDITIONAL_IO_WRITES {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid conditional I/O count",
        ));
    }
    for (index, write) in writes.iter().enumerate() {
        let valid = |value| matches!(value, (0 | 3, 0) | (2, 0..=7));
        if write.thread.pid == 0
            || write.thread.pid > i32::MAX as u32
            || write.thread.start_time_ticks == 0
            || !valid(write.expected)
            || !valid(write.target)
            || writes[..index]
                .iter()
                .any(|prior| prior.thread.pid == write.thread.pid)
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "invalid conditional I/O entry",
            ));
        }
    }
    Ok(())
}

/// Apply only the supplied journaled thread lifetimes under the enrolled account's credentials.
///
/// The helper verifies the pinned leader and each listed thread's identity and all four UIDs. It
/// compares the expected raw priority immediately before each TID write and reads the target back;
/// this operation performs no task-directory discovery (PLL-STATUS-001).
pub fn set_owned_process_conditional_io(
    identity: ProcessIdentity,
    uid: u32,
    gid: u32,
    writes: Vec<ConditionalIoWrite>,
) -> io::Result<()> {
    validate_conditional_io(&writes)?;
    if identity.start_time_ticks == 0 {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid leader lifetime",
        ));
    }
    run_owned_process(
        identity,
        uid,
        gid,
        ChildOperation::ConditionalIo(identity, &writes),
    )
}

/// Attempt each exact entry and report aggregate partial application after any successful write.
///
/// The first entry error is retained while later entries are still attempted. Any failure after one
/// or more successful writes returns the dedicated partial stage so the ledger can reconcile fresh
/// observations on a later pass (PLL-STATUS-001).
pub(crate) unsafe fn conditional_io_child(
    pidfd: i32,
    report_fd: i32,
    identity: ProcessIdentity,
    uid: u32,
    writes: &[ConditionalIoWrite],
) -> ! {
    let mut wrote = false;
    let mut error = if writes.is_empty() {
        Some(libc::EINVAL)
    } else {
        None
    };
    for write in writes {
        if let Err(value) = apply_conditional_io(pidfd, identity, uid, write, &mut wrote) {
            error.get_or_insert(value);
        }
    }
    if let Err(value) = verify_leader(pidfd, identity, uid) {
        error.get_or_insert(value);
    }
    if let Some(value) = error {
        child_report(
            report_fd,
            if wrote { PARTIAL_IONICE_STAGE } else { 21 },
            value,
        );
    }
    child_report(report_fd, 0, 0)
}

/// Compare raw priority before a numeric write, then verify the result and exact lifetimes.
///
/// The helper checks the leader, thread start time, and all four UIDs, reads the current value,
/// writes only when it matches `expected`, and verifies the written `target`. Concurrent setters
/// and tasks sharing an I/O context can race this sequence, so the comparison is not atomic
/// (PLL-STATUS-001).
unsafe fn apply_conditional_io(
    pidfd: i32,
    identity: ProcessIdentity,
    uid: u32,
    write: &ConditionalIoWrite,
    wrote: &mut bool,
) -> Result<(), i32> {
    let tid = write.thread.pid;
    let check = || verify_exact_thread(pidfd, identity, uid, write.thread);
    check()?;
    let packed = |(class, level): (u8, u8)| (i32::from(class) << 13) | i32::from(level);
    let actual = libc::syscall(libc::SYS_ioprio_get, 1, tid);
    if actual < 0 {
        return Err(errno());
    }
    if actual != libc::c_long::from(packed(write.expected)) {
        return Err(libc::EAGAIN);
    }
    if libc::syscall(libc::SYS_ioprio_set, 1, tid, packed(write.target)) != 0 {
        return Err(errno());
    }
    *wrote = true;
    check()?;
    let actual = libc::syscall(libc::SYS_ioprio_get, 1, tid);
    if actual < 0 {
        return Err(errno());
    }
    if actual != libc::c_long::from(packed(write.target)) {
        return Err(libc::EIO);
    }
    check()
}

/// Validated syscall input; the borrowed fixed CPU mask survives in the fork snapshot.
#[derive(Clone, Copy)]
pub(crate) enum ThreadControl<'a> {
    Nice(i32),
    Affinity(&'a CpuMask),
    IoNice(i32),
}

impl ThreadControl<'_> {
    /// Return the incomplete-write report code for this control (PLL-STATUS-001).
    fn partial_stage(&self) -> i32 {
        match self {
            Self::Nice(_) => PARTIAL_NICE_STAGE,
            Self::Affinity(_) => PARTIAL_AFFINITY_STAGE,
            Self::IoNice(_) => PARTIAL_IONICE_STAGE,
        }
    }

    /// Return the syscall failure stage when no write succeeded.
    fn failure_stage(&self) -> i32 {
        match self {
            Self::Nice(_) => 17,
            Self::Affinity(_) => 20,
            Self::IoNice(_) => 21,
        }
    }
}

/// Enumerate two bounded task-directory passes using only inherited inputs and stack buffers.
///
/// The first pass continues after per-thread failures. The second pass covers new threads
/// and retries remaining failures. Failed verification after a successful write has a distinct
/// partial result; a child deadline can leave the outcome unconfirmed.
pub(crate) unsafe fn threads_child(
    pidfd: i32,
    report_fd: i32,
    identity: ProcessIdentity,
    uid: u32,
    control: &ThreadControl<'_>,
) -> ! {
    let mut wrote = false;
    for pass in 0..2 {
        let error = match apply_pass(pidfd, identity, uid, control, &mut wrote) {
            Ok(error) => {
                if pass == 1 {
                    error
                } else {
                    None
                }
            }
            Err(error) => Some(error),
        };
        if let Some(error) = error {
            child_report(
                report_fd,
                if wrote {
                    control.partial_stage()
                } else {
                    control.failure_stage()
                },
                error,
            );
        }
    }
    if let Err(error) = verify_leader(pidfd, identity, uid) {
        child_report(
            report_fd,
            if wrote { control.partial_stage() } else { 15 },
            error,
        );
    }
    child_report(report_fd, 0, 0)
}

/// Apply one task-directory traversal, validating individual task identities before each write.
unsafe fn apply_pass(
    pidfd: i32,
    identity: ProcessIdentity,
    uid: u32,
    control: &ThreadControl<'_>,
    wrote: &mut bool,
) -> Result<Option<i32>, i32> {
    verify_leader(pidfd, identity, uid)?;
    let path = task_path(identity.pid, None, b"");
    let directory = libc::open(
        path.as_ptr().cast(),
        libc::O_RDONLY | libc::O_DIRECTORY | libc::O_CLOEXEC,
    );
    if directory < 0 {
        return Err(errno());
    }
    let result = walk_tasks(directory, pidfd, identity, uid, control, wrote);
    libc::close(directory);
    result
}

/// Consume Linux dirent64 records without allocator state inherited from the parent.
unsafe fn walk_tasks(
    directory: i32,
    pidfd: i32,
    identity: ProcessIdentity,
    uid: u32,
    control: &ThreadControl<'_>,
    wrote: &mut bool,
) -> Result<Option<i32>, i32> {
    let mut entries = [0u8; 8192];
    let mut first_error = None;
    loop {
        let count = libc::syscall(
            libc::SYS_getdents64,
            directory,
            entries.as_mut_ptr(),
            entries.len(),
        );
        if count < 0 {
            if errno() == libc::EINTR {
                continue;
            }
            return Err(errno());
        }
        if count == 0 {
            return Ok(first_error);
        }
        let mut offset = 0;
        while offset < count as usize {
            if offset + 19 > count as usize {
                return Err(libc::EIO);
            }
            let length = u16::from_ne_bytes([entries[offset + 16], entries[offset + 17]]) as usize;
            if length < 20 || offset + length > count as usize {
                return Err(libc::EIO);
            }
            let name = &entries[offset + 19..offset + length];
            let end = name.iter().position(|byte| *byte == 0).ok_or(libc::EIO)?;
            if let Some(tid) = decimal(&name[..end]).and_then(|value| u32::try_from(value).ok()) {
                if tid > 0 && tid <= i32::MAX as u32 {
                    match apply_thread(pidfd, identity, tid, uid, control, wrote) {
                        Err(libc::ENOENT | libc::ESRCH) => {}
                        Err(error) => {
                            if first_error.is_none() {
                                first_error = Some(error);
                            }
                        }
                        Ok(()) => {}
                    }
                }
            }
            offset += length;
        }
    }
}

/// Check one observed thread twice around its write and verify the resulting nice value.
unsafe fn apply_thread(
    pidfd: i32,
    identity: ProcessIdentity,
    tid: u32,
    uid: u32,
    control: &ThreadControl<'_>,
    wrote: &mut bool,
) -> Result<(), i32> {
    let start = task_identity(identity.pid, tid, uid)?;
    verify_leader(pidfd, identity, uid)?;
    if task_identity(identity.pid, tid, uid)? != start {
        return Err(libc::ESRCH);
    }
    // Numeric TID syscalls retain the documented same-account reuse window.
    match control {
        ThreadControl::Nice(nice) => {
            if libc::setpriority(libc::PRIO_PROCESS, tid, *nice) != 0 {
                return Err(errno());
            }
        }
        ThreadControl::Affinity(mask) => {
            if libc::syscall(
                libc::SYS_sched_setaffinity,
                tid,
                std::mem::size_of::<CpuMask>(),
                mask.as_ptr(),
            ) != 0
            {
                return Err(errno());
            }
        }
        ThreadControl::IoNice(value) => {
            if libc::syscall(libc::SYS_ioprio_set, 1, tid, *value) != 0 {
                return Err(errno());
            }
        }
    }
    *wrote = true;
    if task_identity(identity.pid, tid, uid)? != start {
        return Err(libc::ESRCH);
    }
    let matches = match control {
        ThreadControl::Nice(nice) => {
            *libc::__errno_location() = 0;
            let actual = libc::getpriority(libc::PRIO_PROCESS, tid);
            let error = errno();
            if error != 0 {
                return Err(error);
            }
            actual == *nice
        }
        ThreadControl::Affinity(mask) => {
            let mut actual: CpuMask = [0; CPU_MASK_WORDS];
            if libc::syscall(
                libc::SYS_sched_getaffinity,
                tid,
                std::mem::size_of::<CpuMask>(),
                actual.as_mut_ptr(),
            ) < 0
            {
                return Err(errno());
            }
            actual == **mask
        }
        ThreadControl::IoNice(value) => {
            let actual = libc::syscall(libc::SYS_ioprio_get, 1, tid);
            if actual < 0 {
                return Err(errno());
            }
            actual == libc::c_long::from(*value)
        }
    };
    if task_identity(identity.pid, tid, uid)? != start {
        return Err(libc::ESRCH);
    }
    if !matches {
        return Err(libc::EIO);
    }
    Ok(())
}

/// Require a live pinned leader with the original start ticks and all four authenticated UIDs.
unsafe fn verify_leader(pidfd: i32, identity: ProcessIdentity, uid: u32) -> Result<(), i32> {
    let mut descriptor = libc::pollfd {
        fd: pidfd,
        events: libc::POLLIN,
        revents: 0,
    };
    loop {
        match libc::poll(&mut descriptor, 1, 0) {
            0 => break,
            result if result > 0 => return Err(libc::ESRCH),
            _ if errno() == libc::EINTR => continue,
            _ => return Err(errno()),
        }
    }
    if task_identity(identity.pid, identity.pid, uid)? != identity.start_time_ticks {
        return Err(libc::ESRCH);
    }
    Ok(())
}

/// Read a task's stat/start ticks and status UIDs, rejecting zombies and mixed credentials.
unsafe fn task_identity(pid: u32, tid: u32, uid: u32) -> Result<u64, i32> {
    let start = task_start(pid, tid)?;
    let mut data = [0u8; 8192];
    let count = read_proc(&task_path(pid, Some(tid), b"/status"), &mut data)?;
    let line = data[..count]
        .split(|byte| *byte == b'\n')
        .find(|line| line.starts_with(b"Uid:"))
        .ok_or(libc::EIO)?;
    let mut ids = line[4..]
        .split(|byte| byte.is_ascii_whitespace())
        .filter(|field| !field.is_empty());
    for _ in 0..4 {
        if decimal(ids.next().ok_or(libc::EIO)?) != Some(u64::from(uid)) {
            return Err(libc::EPERM);
        }
    }
    if ids.next().is_some() {
        return Err(libc::EIO);
    }
    if task_start(pid, tid)? != start {
        return Err(libc::ESRCH);
    }
    Ok(start)
}

/// Read numeric task ID, live state and start ticks without allocating.
unsafe fn task_start(pid: u32, tid: u32) -> Result<u64, i32> {
    let mut data = [0u8; 8192];
    let count = read_proc(&task_path(pid, Some(tid), b"/stat"), &mut data)?;
    let pid_end = data[..count]
        .iter()
        .position(|byte| *byte == b' ')
        .ok_or(libc::EIO)?;
    if decimal(&data[..pid_end]) != Some(u64::from(tid)) {
        return Err(libc::ESRCH);
    }
    let closing = data[..count]
        .iter()
        .rposition(|byte| *byte == b')')
        .ok_or(libc::EIO)?;
    let fields = &data[closing + 1..count];
    let mut fields = fields
        .split(|byte| byte.is_ascii_whitespace())
        .filter(|field| !field.is_empty());
    let state = fields.next().ok_or(libc::EIO)?;
    if state == b"Z" || state == b"X" || state == b"x" {
        return Err(libc::ESRCH);
    }
    let start = decimal(fields.nth(18).ok_or(libc::EIO)?).ok_or(libc::EIO)?;
    Ok(start)
}

/// Read a bounded proc record with EINTR retries and an explicit truncation error.
unsafe fn read_proc(path: &[u8; 96], data: &mut [u8]) -> Result<usize, i32> {
    let fd = libc::open(path.as_ptr().cast(), libc::O_RDONLY | libc::O_CLOEXEC);
    if fd < 0 {
        return Err(errno());
    }
    let mut used = 0;
    let result = loop {
        if used == data.len() {
            break Err(libc::EOVERFLOW);
        }
        let count = libc::read(fd, data[used..].as_mut_ptr().cast(), data.len() - used);
        if count == 0 {
            break Ok(used);
        }
        if count < 0 {
            if errno() == libc::EINTR {
                continue;
            }
            break Err(errno());
        }
        used += count as usize;
    };
    libc::close(fd);
    result
}

/// Build a NUL-terminated proc task path from bounded numeric IDs and a constant suffix.
fn task_path(pid: u32, tid: Option<u32>, suffix: &[u8]) -> [u8; 96] {
    let mut path = [0; 96];
    let mut used = 0;
    let pid_text = number(pid);
    for part in [
        b"/proc/".as_slice(),
        pid_text.as_slice(),
        b"/task".as_slice(),
    ] {
        // Zero padding terminates the fixed-size decimal text.
        for byte in part.iter().copied().take_while(|byte| *byte != 0) {
            path[used] = byte;
            used += 1;
        }
    }
    if let Some(tid) = tid {
        path[used] = b'/';
        used += 1;
        for byte in number(tid).into_iter().take_while(|byte| *byte != 0) {
            path[used] = byte;
            used += 1;
        }
    }
    for byte in suffix {
        path[used] = *byte;
        used += 1;
    }
    path
}

/// Render one u32 without allocation; trailing zero bytes terminate the decimal text.
fn number(value: u32) -> [u8; 11] {
    let mut reversed = [0; 10];
    let mut value = value;
    let mut length = 0;
    loop {
        reversed[length] = b'0' + (value % 10) as u8;
        length += 1;
        value /= 10;
        if value == 0 {
            break;
        }
    }
    let mut result = [0; 11];
    for index in 0..length {
        result[index] = reversed[length - index - 1];
    }
    result
}

/// Parse a nonempty ASCII decimal field with checked overflow.
fn decimal(bytes: &[u8]) -> Option<u64> {
    if bytes.is_empty() {
        return None;
    }
    bytes.iter().try_fold(0u64, |value, byte| {
        if !byte.is_ascii_digit() {
            return None;
        }
        value.checked_mul(10)?.checked_add(u64::from(*byte - b'0'))
    })
}

/// Read the current thread-local syscall errno without allocating.
unsafe fn errno() -> i32 {
    *libc::__errno_location()
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Exact readback, expected mismatch and stale lifetime require no thread mutation.
    #[test]
    fn conditional_affinity_readback_without_writes() {
        use std::os::fd::{AsRawFd, FromRawFd};
        let pid = std::process::id();
        let uid = unsafe { libc::getuid() };
        let tid = unsafe { libc::syscall(libc::SYS_gettid) as u32 };
        let leader = ProcessIdentity {
            pid,
            start_time_ticks: unsafe { task_identity(pid, pid, uid) }.unwrap(),
        };
        let thread = ProcessIdentity {
            pid: tid,
            start_time_ticks: unsafe { task_identity(pid, tid, uid) }.unwrap(),
        };
        let raw = unsafe { libc::syscall(libc::SYS_pidfd_open, pid, 0) };
        assert!(raw >= 0);
        let pidfd = unsafe { std::os::fd::OwnedFd::from_raw_fd(raw as i32) };
        let actual = unsafe { read_affinity(tid) }.unwrap();
        let mut write = PreparedAffinityWrite {
            thread,
            expected: actual,
            target: actual,
        };
        let mut wrote = false;
        unsafe { apply_conditional_affinity(pidfd.as_raw_fd(), leader, uid, &write, &mut wrote) }
            .unwrap();
        assert!(!wrote);
        write.expected[0] ^= 1;
        assert_eq!(
            unsafe {
                apply_conditional_affinity(pidfd.as_raw_fd(), leader, uid, &write, &mut wrote)
            },
            Err(libc::EAGAIN)
        );
        write.expected = actual;
        write.thread.start_time_ticks += 1;
        assert_eq!(
            unsafe {
                apply_conditional_affinity(pidfd.as_raw_fd(), leader, uid, &write, &mut wrote)
            },
            Err(libc::ESRCH)
        );
        assert!(!wrote);
        assert_eq!(unsafe { read_affinity(tid) }.unwrap(), actual);
    }

    /// Kernel adapter fixtures cover exact readback, narrowed restoration and external takeover.
    #[test]
    fn conditional_affinity_partial_readback() {
        use std::cell::{Cell, RefCell};
        use std::collections::VecDeque;
        let expected = ranges_mask(&[(0, 0)]);
        let target = ranges_mask(&[(1, 2)]);
        let narrowed = ranges_mask(&[(1, 1)]);
        let external = ranges_mask(&[(3, 3)]);
        for (reads, stale_check, expected_sets, result) in [
            (vec![expected, target], 0, vec![target], Ok(())),
            (
                vec![expected, narrowed, narrowed, expected],
                0,
                vec![target, expected],
                Err(libc::EIO),
            ),
            (
                vec![expected, narrowed, external],
                0,
                vec![target],
                Err(libc::EIO),
            ),
            (vec![expected, external], 0, vec![target], Err(libc::EIO)),
            (vec![expected], 3, vec![target], Err(libc::ESRCH)),
            (
                vec![expected, narrowed, narrowed],
                5,
                vec![target],
                Err(libc::ESRCH),
            ),
        ] {
            let reads = RefCell::new(VecDeque::from(reads));
            let sets = RefCell::new(Vec::new());
            let checks = Cell::new(0);
            let mut wrote = false;
            assert_eq!(
                apply_affinity_values(
                    &expected,
                    &target,
                    &mut wrote,
                    || {
                        checks.set(checks.get() + 1);
                        if checks.get() == stale_check {
                            Err(libc::ESRCH)
                        } else {
                            Ok(())
                        }
                    },
                    || Ok(reads.borrow_mut().pop_front().expect("unexpected read")),
                    |mask| {
                        sets.borrow_mut().push(*mask);
                        Ok(())
                    }
                ),
                result
            );
            assert!(wrote);
            assert_eq!(*sets.borrow(), expected_sets);
            assert!(reads.borrow().is_empty());
        }
    }

    /// Inclusive masks span u16 CPUs; overlapping, adjacent, empty and duplicate entries fail.
    #[test]
    fn conditional_affinity_validation() {
        let write = ConditionalAffinityWrite {
            thread: ProcessIdentity {
                pid: 42,
                start_time_ticks: 8,
            },
            expected: vec![(0, u16::MAX)],
            target: vec![(0, 0), (2, u16::MAX)],
        };
        validate_conditional_affinity(std::slice::from_ref(&write)).unwrap();
        assert!(ranges_mask(&write.expected)
            .iter()
            .all(|word| *word == libc::c_ulong::MAX));
        for ranges in [
            vec![],
            vec![(2, 1)],
            vec![(0, 1), (1, 2)],
            vec![(0, 1), (2, 3)],
            vec![(3, 4), (0, 1)],
        ] {
            assert!(validate_affinity_ranges(&ranges).is_err());
        }
        assert!(validate_conditional_affinity(&[write.clone(), write.clone()]).is_err());
        assert!(validate_conditional_affinity(&vec![write; 65]).is_err());
    }

    /// Conditional comparison preserves a mismatched value and checks exact thread lifetime.
    #[test]
    fn conditional_io_own_readback_and_no_write() {
        use std::os::fd::{AsRawFd, FromRawFd};
        let pid = std::process::id();
        let uid = unsafe { libc::getuid() };
        let tid = unsafe { libc::syscall(libc::SYS_gettid) as u32 };
        let leader = ProcessIdentity {
            pid,
            start_time_ticks: unsafe { task_identity(pid, pid, uid) }.unwrap(),
        };
        let thread = ProcessIdentity {
            pid: tid,
            start_time_ticks: unsafe { task_identity(pid, tid, uid) }.unwrap(),
        };
        let raw = unsafe { libc::syscall(libc::SYS_pidfd_open, pid, 0) };
        assert!(raw >= 0);
        let pidfd = unsafe { std::os::fd::OwnedFd::from_raw_fd(raw as i32) };
        let priority = unsafe { libc::syscall(libc::SYS_ioprio_get, 1, tid) };
        assert!(priority >= 0);
        let value = ((priority >> 13) as u8, (priority & 8191) as u8);
        let write = ConditionalIoWrite {
            thread,
            expected: value,
            target: value,
        };
        validate_conditional_io(&[write]).unwrap();
        let mut wrote = false;
        unsafe { apply_conditional_io(pidfd.as_raw_fd(), leader, uid, &write, &mut wrote) }
            .unwrap();
        assert!(wrote);
        for bad in [
            ConditionalIoWrite {
                expected: if value == (2, 7) { (2, 6) } else { (2, 7) },
                ..write
            },
            ConditionalIoWrite {
                thread: ProcessIdentity {
                    start_time_ticks: thread.start_time_ticks + 1,
                    ..thread
                },
                ..write
            },
        ] {
            let mut wrote = false;
            assert!(unsafe {
                apply_conditional_io(pidfd.as_raw_fd(), leader, uid, &bad, &mut wrote)
            }
            .is_err());
            assert!(!wrote);
            assert_eq!(
                unsafe { libc::syscall(libc::SYS_ioprio_get, 1, tid) },
                priority
            );
        }
    }

    /// Automatic batches reject unbounded, duplicate and unrestorable transitions before dispatch.
    #[test]
    fn conditional_io_validation() {
        let write = ConditionalIoWrite {
            thread: ProcessIdentity {
                pid: 4,
                start_time_ticks: 9,
            },
            expected: (0, 0),
            target: (2, 4),
        };
        for writes in [
            vec![],
            vec![write; 65],
            vec![write; 2],
            vec![ConditionalIoWrite {
                expected: (1, 0),
                ..write
            }],
            vec![ConditionalIoWrite {
                target: (1, 0),
                ..write
            }],
            vec![ConditionalIoWrite {
                target: (3, 1),
                ..write
            }],
            vec![ConditionalIoWrite {
                thread: ProcessIdentity {
                    pid: 0,
                    start_time_ticks: 9,
                },
                ..write
            }],
            vec![ConditionalIoWrite {
                thread: ProcessIdentity {
                    pid: 4,
                    start_time_ticks: 0,
                },
                ..write
            }],
        ] {
            assert!(validate_conditional_io(&writes).is_err());
        }
        validate_conditional_io(&[write]).unwrap();
    }

    /// Proc parsers identify this live thread and reject another account (PLL-STATUS-001).
    #[test]
    fn current_thread_identity_and_owner() {
        let pid = std::process::id();
        let tid = unsafe { libc::syscall(libc::SYS_gettid) as u32 };
        let uid = unsafe { libc::getuid() };
        assert!(unsafe { task_identity(pid, tid, uid) }.unwrap() > 0);
        assert_eq!(
            unsafe { task_identity(pid, tid, uid.wrapping_add(1)) },
            Err(libc::EPERM)
        );
        assert_eq!(
            &task_path(123, Some(456), b"/stat")[..24],
            b"/proc/123/task/456/stat\0"
        );
    }

    /// Range validation precedes forking or account operations.
    #[test]
    fn rejects_invalid_nice() {
        let identity = ProcessIdentity {
            pid: std::process::id(),
            start_time_ticks: 1,
        };
        for nice in [-21, 20] {
            assert_eq!(
                set_owned_process_nice(identity, 1, 1, nice)
                    .unwrap_err()
                    .kind(),
                io::ErrorKind::InvalidInput
            );
        }
    }

    /// Typed input validation runs before account validation or worker creation.
    #[test]
    fn rejects_invalid_affinity_and_ionice() {
        let identity = ProcessIdentity {
            pid: std::process::id(),
            start_time_ticks: 1,
        };
        for cpus in [vec![], vec![1, 1]] {
            assert_eq!(
                set_owned_process_affinity(identity, 1, 1, cpus)
                    .unwrap_err()
                    .kind(),
                io::ErrorKind::InvalidInput
            );
        }
        for (class, level) in [(4, 0), (0, 1), (3, 1), (1, 8), (2, 255)] {
            assert_eq!(
                set_owned_process_ionice(identity, 1, 1, class, level)
                    .unwrap_err()
                    .kind(),
                io::ErrorKind::InvalidInput
            );
        }
        let mask = affinity_mask(&[0, 7, 8, u16::MAX]).unwrap();
        assert_eq!(mask[0], 385);
        assert_eq!(mask[mask.len() - 1], 1 << (libc::c_ulong::BITS - 1));
    }

    /// Same-value per-thread writes exercise exact kernel readback without changing policy.
    #[test]
    fn current_thread_affinity_and_ionice_readback() {
        let pid = std::process::id();
        let tid = unsafe { libc::syscall(libc::SYS_gettid) as u32 };
        let uid = unsafe { libc::getuid() };
        let identity = ProcessIdentity {
            pid,
            start_time_ticks: unsafe { task_identity(pid, pid, uid) }.unwrap(),
        };
        let raw = unsafe { libc::syscall(libc::SYS_pidfd_open, pid, 0) };
        assert!(raw >= 0);
        use std::os::fd::{AsRawFd, FromRawFd};
        let pidfd = unsafe { std::os::fd::OwnedFd::from_raw_fd(raw as i32) };
        let mut mask: CpuMask = [0; CPU_MASK_WORDS];
        assert!(
            unsafe {
                libc::syscall(
                    libc::SYS_sched_getaffinity,
                    tid,
                    std::mem::size_of::<CpuMask>(),
                    mask.as_mut_ptr(),
                )
            } > 0
        );
        let priority = unsafe { libc::syscall(libc::SYS_ioprio_get, 1, tid) };
        assert!(priority >= 0);
        for control in [
            ThreadControl::Affinity(&mask),
            ThreadControl::IoNice(priority as i32),
        ] {
            let mut wrote = false;
            unsafe { apply_thread(pidfd.as_raw_fd(), identity, tid, uid, &control, &mut wrote) }
                .unwrap();
            assert!(wrote);
        }
    }

    /// Exercise multi-thread writes under explicitly mapped namespace root, never host root.
    ///
    /// Requires nonzero UID/GID mappings, allowed setgroups, and /usr/bin/python3; each target
    /// thread remains live while the credential-dropped helper applies and verifies nice 5.
    #[test]
    #[ignore = "requires mapped user-namespace root, nonzero IDs, setgroups permission, python3"]
    fn mapped_root_sets_all_threads() {
        use std::os::unix::process::CommandExt;
        fn mapped_id(path: &str) -> u32 {
            let text = std::fs::read_to_string(path).unwrap();
            let rows: Vec<Vec<u32>> = text
                .lines()
                .map(|line| {
                    line.split_whitespace()
                        .map(|word| word.parse().unwrap())
                        .collect()
                })
                .collect();
            assert!(rows.iter().any(|row| row[0] == 0 && row[1] != 0));
            rows.iter()
                .find_map(|row| {
                    let id = row[0].max(1);
                    (u64::from(id) < u64::from(row[0]) + u64::from(row[2])).then_some(id)
                })
                .expect("nonzero mapped account ID")
        }
        assert_eq!(unsafe { libc::geteuid() }, 0);
        let uid = mapped_id("/proc/self/uid_map");
        let gid = mapped_id("/proc/self/gid_map");
        let mut child = std::process::Command::new("/usr/bin/python3")
            .args(["-c", "import os,resource,threading,time; os.setpriority(os.PRIO_PROCESS,0,0); resource.setrlimit(resource.RLIMIT_NICE,(0,0)); [threading.Thread(target=time.sleep,args=(60,),daemon=True).start() for _ in range(3)]; time.sleep(60)"])
            .uid(uid).gid(gid).spawn().unwrap();
        let result = (|| {
            let deadline = std::time::Instant::now() + std::time::Duration::from_secs(3);
            let path = format!("/proc/{}/task", child.id());
            loop {
                if std::fs::read_dir(&path).unwrap().count() >= 4 {
                    break;
                }
                assert!(
                    std::time::Instant::now() < deadline,
                    "target did not create threads"
                );
                std::thread::yield_now();
            }
            let identity = crate::process_sampler::LinuxProcessSampler::system()
                .unwrap()
                .owned_live_identity(child.id(), uid)
                .unwrap();
            set_owned_process_nice(identity, uid, gid, 5)?;
            for task in std::fs::read_dir(&path).unwrap() {
                let tid: u32 = task.unwrap().file_name().to_str().unwrap().parse().unwrap();
                assert_eq!(unsafe { libc::getpriority(libc::PRIO_PROCESS, tid) }, 5);
            }
            // The directory leader precedes its siblings: its denied priority increase must
            // still permit later siblings to be written and produce a typed partial result.
            assert_eq!(
                unsafe { libc::setpriority(libc::PRIO_PROCESS, child.id(), 10) },
                0
            );
            assert_eq!(
                set_owned_process_nice(identity, uid, gid, 8)
                    .unwrap_err()
                    .kind(),
                io::ErrorKind::WouldBlock
            );
            assert_eq!(
                unsafe { libc::getpriority(libc::PRIO_PROCESS, child.id()) },
                10
            );
            for task in std::fs::read_dir(&path).unwrap() {
                let tid: u32 = task.unwrap().file_name().to_str().unwrap().parse().unwrap();
                if tid != child.id() {
                    assert_eq!(unsafe { libc::getpriority(libc::PRIO_PROCESS, tid) }, 8);
                }
            }
            Ok::<(), io::Error>(())
        })();
        let _ = child.kill();
        let _ = child.wait();
        result.unwrap();
    }
}

#[cfg(test)]
mod conditional_nice_tests {
    use super::*;
    use std::cell::Cell;

    /// Supply one valid exact nice entry for validation and actuator checks.
    fn write() -> ConditionalNiceWrite {
        ConditionalNiceWrite {
            thread: ProcessIdentity {
                pid: 42,
                start_time_ticks: 1,
            },
            original: 0,
            expected: 0,
            target: 5,
        }
    }

    /// Validate signed ranges, unique task lifetimes and the hard batch cap.
    #[test]
    fn nice_entry_validation() {
        let good = write();
        assert!(validate_conditional_nice(&[good]).is_ok());
        assert!(validate_conditional_nice(&[]).is_err());
        assert!(validate_conditional_nice(&[good, good]).is_err());
        assert!(validate_conditional_nice(&vec![good; 65]).is_err());
        for bad in [
            ConditionalNiceWrite {
                original: -21,
                ..good
            },
            ConditionalNiceWrite {
                expected: 20,
                ..good
            },
            ConditionalNiceWrite {
                target: -21,
                ..good
            },
            ConditionalNiceWrite {
                thread: ProcessIdentity {
                    pid: 0,
                    start_time_ticks: 1,
                },
                ..good
            },
            ConditionalNiceWrite {
                thread: ProcessIdentity {
                    pid: u32::MAX,
                    start_time_ticks: 1,
                },
                ..good
            },
            ConditionalNiceWrite {
                thread: ProcessIdentity {
                    pid: 42,
                    start_time_ticks: 0,
                },
                ..good
            },
        ] {
            assert!(validate_conditional_nice(&[bad]).is_err());
        }
    }

    /// The required soft limit covers both original restoration and requested priority.
    #[test]
    fn nice_limit_math() {
        for original in -20..=19 {
            for target in -20..=19 {
                assert_eq!(
                    required_nice_limit(original, target),
                    (20 - original.min(target)) as libc::rlim_t
                );
            }
        }
        assert_eq!(required_nice_limit(0, 5), 20);
        assert_eq!(required_nice_limit(5, -10), 30);
        assert_eq!(required_nice_limit(19, 19), 1);
    }

    /// Missing restoration headroom and unexpected values refuse all writes.
    #[test]
    fn nice_refusal_before_write() {
        let mut wrote = false;
        assert_eq!(
            apply_nice_values(
                &write(),
                &mut wrote,
                || Ok(()),
                || Ok(1),
                || panic!("mismatch reads no limit"),
                |_| panic!("mismatch writes")
            ),
            Err(libc::EAGAIN)
        );
        assert_eq!(
            apply_nice_values(
                &write(),
                &mut wrote,
                || Ok(()),
                || Ok(0),
                || Ok(19),
                |_| panic!("insufficient headroom writes")
            ),
            Err(libc::EPERM)
        );
        assert_eq!(
            apply_nice_values(
                &write(),
                &mut wrote,
                || Err(libc::ESRCH),
                || panic!("stale reads"),
                || panic!("stale limit"),
                |_| panic!("stale writes")
            ),
            Err(libc::ESRCH)
        );
        assert!(!wrote);
    }

    /// Sufficient target-task limit permits a verified write; restoration bypasses its limit.
    #[test]
    fn nice_write_and_restore() {
        for entry in [
            write(),
            ConditionalNiceWrite {
                original: 0,
                expected: 5,
                target: 0,
                ..write()
            },
        ] {
            let current = Cell::new(entry.expected);
            let mut wrote = false;
            apply_nice_values(
                &entry,
                &mut wrote,
                || Ok(()),
                || Ok(current.get()),
                || {
                    assert_ne!(entry.target, entry.original);
                    Ok(20)
                },
                |target| {
                    current.set(target);
                    Ok(())
                },
            )
            .unwrap();
            assert!(wrote);
            assert_eq!(current.get(), entry.target);
        }
    }

    /// Successful writes retain partial status on readback failure and permission errors propagate.
    #[test]
    fn nice_failed_readback_and_restoration_permission() {
        let mut wrote = false;
        assert_eq!(
            apply_nice_values(
                &write(),
                &mut wrote,
                || Ok(()),
                || Ok(0),
                || Ok(20),
                |_| Ok(())
            ),
            Err(libc::EIO)
        );
        assert!(wrote);
        let restore = ConditionalNiceWrite {
            expected: 5,
            target: 0,
            ..write()
        };
        wrote = false;
        assert_eq!(
            apply_nice_values(
                &restore,
                &mut wrote,
                || Ok(()),
                || Ok(5),
                || panic!("restoration queries limit"),
                |_| Err(libc::EACCES)
            ),
            Err(libc::EACCES)
        );
        assert!(!wrote);
    }

    /// A live calling thread accepts an exact no-op without changing priority or querying limits.
    #[test]
    fn same_thread_noop_and_stale_refusal() {
        unsafe {
            let pid = libc::getpid() as u32;
            let tid = libc::syscall(libc::SYS_gettid) as u32;
            let uid = libc::getuid();
            let identity = ProcessIdentity {
                pid,
                start_time_ticks: task_identity(pid, pid, uid).unwrap(),
            };
            let thread = ProcessIdentity {
                pid: tid,
                start_time_ticks: task_identity(pid, tid, uid).unwrap(),
            };
            let fd = libc::syscall(libc::SYS_pidfd_open, pid, 0) as i32;
            assert!(fd >= 0);
            let value = read_nice(tid).unwrap();
            let entry = ConditionalNiceWrite {
                thread,
                original: value,
                expected: value,
                target: value,
            };
            let mut wrote = false;
            assert_eq!(
                apply_conditional_nice(fd, identity, uid, &entry, &mut wrote),
                Ok(())
            );
            let stale = ConditionalNiceWrite {
                thread: ProcessIdentity {
                    start_time_ticks: thread.start_time_ticks + 1,
                    ..thread
                },
                ..entry
            };
            assert_eq!(
                apply_conditional_nice(fd, identity, uid, &stale, &mut wrote),
                Err(libc::ESRCH)
            );
            assert!(!wrote);
            assert_eq!(read_nice(tid).unwrap(), value);
            libc::close(fd);
        }
    }
}
