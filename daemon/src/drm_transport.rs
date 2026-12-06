//! Bounded typed DRM observations through a permanently dropped worker (PLL-STATUS-001).
//!
//! # Boundaries
//!
//! Owns the private request and reply codec, read-worker lifetime, and exact-PID fdinfo checks.
//! The authenticated socket dispatch resolves enrollment before calling collection.
use crate::drm_fdinfo::{parse_fdinfo, DrmClient, DrmEngine};
use crate::process_sampler::{LinuxProcessSampler, ProcessIdentity};
use crate::process_signal::{ensure_live, prepare_owned_child};
use std::fs::{self, File};
use std::io::{self, Read, Write};
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};

/// Maximum exact process lifetimes in one homogeneous account request (PLL-STATUS-001).
pub const MAX_DRM_BATCH: usize = 32;
pub(crate) const MAGIC: [u8; 4] = *b"PLD1";
const MAX_REPLY: usize = 262_144;
const MAX_CLIENTS: usize = 64;
const MAX_ENGINES: usize = 32;
const MAX_NAME: usize = 128;
const MAX_FDS: usize = 1024;
const MAX_FDINFO: u64 = 65_536;

/// One PID's typed clients and monotonic scan time in nanoseconds (PLL-STATUS-001).
/// `at_ns` is nonzero CLOCK_MONOTONIC time captured before the final lifetime verification.
pub struct DrmObservation {
    pub at_ns: u64,
    pub clients: Vec<DrmClient>,
}

/// Validate the homogeneous account and unique exact lifetimes before allocation or dispatch.
pub(crate) fn validate(uid: u32, ids: &[ProcessIdentity]) -> io::Result<()> {
    if uid == 0
        || uid == u32::MAX
        || ids.is_empty()
        || ids.len() > MAX_DRM_BATCH
        || ids.iter().enumerate().any(|(i, id)| {
            id.pid == 0
                || id.pid > i32::MAX as u32
                || id.start_time_ticks == 0
                || ids[..i].iter().any(|old| old.pid == id.pid)
        })
    {
        return Err(invalid());
    }
    Ok(())
}

/// Encode one bounded UID batch in caller order; no paths or descriptor metadata cross the socket.
pub(crate) fn request(uid: u32, ids: &[ProcessIdentity]) -> io::Result<Vec<u8>> {
    validate(uid, ids)?;
    let mut out = MAGIC.to_vec();
    out.extend(uid.to_le_bytes());
    out.extend((ids.len() as u32).to_le_bytes());
    for id in ids {
        out.extend(id.pid.to_le_bytes());
        out.extend(id.start_time_ticks.to_le_bytes());
    }
    Ok(out)
}

/// Decode a fixed-width request after its magic, rejecting counts before allocating identities.
pub(crate) fn read_request(
    stream: &mut impl Read,
    uid_bytes: [u8; 4],
) -> io::Result<(u32, Vec<ProcessIdentity>)> {
    let uid = u32::from_le_bytes(uid_bytes);
    let mut count = [0; 4];
    stream.read_exact(&mut count)?;
    let count = u32::from_le_bytes(count) as usize;
    if !(1..=MAX_DRM_BATCH).contains(&count) {
        return Err(invalid());
    }
    let mut ids = Vec::with_capacity(count);
    for _ in 0..count {
        let mut record = [0; 12];
        stream.read_exact(&mut record)?;
        ids.push(ProcessIdentity {
            pid: u32::from_le_bytes(record[..4].try_into().unwrap()),
            start_time_ticks: u64::from_le_bytes(record[4..].try_into().unwrap()),
        });
    }
    validate(uid, &ids)?;
    let mut trailing = [0];
    if stream.read(&mut trailing)? != 0 {
        return Err(invalid());
    }
    Ok((uid, ids))
}

/// Write the typed bounded frame; failures carry no partial observations.
pub(crate) fn write_reply(
    stream: &mut impl Write,
    result: io::Result<Vec<Option<DrmObservation>>>,
) -> io::Result<()> {
    let payload = result.and_then(|rows| encode(&rows));
    let (status, bytes) = match payload {
        Ok(bytes) => (0, bytes),
        Err(_) => (1, Vec::new()),
    };
    stream.write_all(&MAGIC)?;
    stream.write_all(&[status, 0, 0, 0])?;
    stream.write_all(&(bytes.len() as u32).to_le_bytes())?;
    stream.write_all(&bytes)
}

/// Read a bounded reply and require exact row count, typed values and end of frame.
pub(crate) fn read_reply(
    stream: &mut impl Read,
    count: usize,
) -> io::Result<Vec<Option<DrmObservation>>> {
    let mut header = [0; 12];
    stream.read_exact(&mut header)?;
    let length = u32::from_le_bytes(header[8..12].try_into().unwrap()) as usize;
    if header[..4] != MAGIC
        || header[4..8] != [0; 4]
        || length > MAX_REPLY
        || !(1..=MAX_DRM_BATCH).contains(&count)
    {
        return Err(invalid());
    }
    let mut bytes = vec![0; length];
    stream.read_exact(&mut bytes)?;
    let mut trailing = [0];
    if stream.read(&mut trailing)? != 0 {
        return Err(invalid());
    }
    decode(&bytes, count)
}

/// Collect only after permanent credential drop; drain before waiting so large reports cannot deadlock.
/// The caller is the single-threaded helper; allocating read code starts after shared allocator-free setup.
pub(crate) fn collect(
    uid: u32,
    gid: u32,
    ids: &[ProcessIdentity],
) -> io::Result<Vec<Option<DrmObservation>>> {
    validate(uid, ids)?;
    if unsafe { libc::geteuid() } != 0 || gid == 0 || gid == u32::MAX {
        return Err(io::ErrorKind::PermissionDenied.into());
    }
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
        unsafe {
            prepare_owned_child(writer.as_raw_fd(), writer.as_raw_fd(), uid, gid);
        }
        let result = LinuxProcessSampler::system()
            .map(|sampler| ids.iter().map(|id| observe(&sampler, uid, *id)).collect());
        let mut file = File::from(writer);
        let succeeded = write_reply(&mut file, result).is_ok();
        unsafe {
            libc::_exit(if succeeded { 0 } else { 1 });
        }
    }
    drop(writer);
    let mut bytes = Vec::new();
    let read_result = File::from(reader)
        .take((MAX_REPLY + 13) as u64)
        .read_to_end(&mut bytes);
    if read_result.is_err() || bytes.len() > MAX_REPLY + 12 {
        unsafe {
            libc::kill(child, libc::SIGKILL);
        }
    }
    let mut status = 0;
    loop {
        let waited = unsafe { libc::waitpid(child, &mut status, 0) };
        if waited == child {
            break;
        }
        if waited < 0 && io::Error::last_os_error().kind() != io::ErrorKind::Interrupted {
            return Err(io::Error::last_os_error());
        }
    }
    read_result?;
    if !libc::WIFEXITED(status) || libc::WEXITSTATUS(status) != 0 {
        return Err(io::Error::new(
            io::ErrorKind::TimedOut,
            "DRM worker failed or exceeded deadline",
        ));
    }
    read_reply(&mut bytes.as_slice(), ids.len())
}

/// Scan bounded numeric fdinfo entries under dropped IDs with pidfd and four-UID lifetime checks.
/// Any inaccessible, oversized or partial scan yields no observation for that lifetime.
fn observe(sampler: &LinuxProcessSampler, uid: u32, id: ProcessIdentity) -> Option<DrmObservation> {
    let raw = unsafe { libc::syscall(libc::SYS_pidfd_open, id.pid, 0) };
    if raw < 0 {
        return None;
    }
    let pidfd = unsafe { OwnedFd::from_raw_fd(raw as i32) };
    if ensure_live(pidfd.as_raw_fd()).is_err()
        || sampler.owned_live_identity(id.pid, uid) != Some(id)
    {
        return None;
    }
    let mut clients: Vec<DrmClient> = Vec::new();
    for (index, entry) in fs::read_dir(format!("/proc/{}/fdinfo", id.pid))
        .ok()?
        .enumerate()
    {
        if index >= MAX_FDS {
            return None;
        }
        let entry = entry.ok()?;
        let name = entry.file_name();
        let name = name.to_str()?;
        if name.is_empty() || !name.bytes().all(|c| c.is_ascii_digit()) {
            return None;
        }
        let mut bytes = Vec::new();
        File::open(entry.path())
            .ok()?
            .take(MAX_FDINFO + 1)
            .read_to_end(&mut bytes)
            .ok()?;
        if bytes.len() as u64 > MAX_FDINFO {
            return None;
        }
        if let Some(client) = parse_fdinfo(&bytes).ok()? {
            if !valid_client(&client) {
                return None;
            }
            if clients
                .iter()
                .any(|old| old.device == client.device && old.client_id == client.client_id)
            {
                continue;
            }
            if clients.len() >= MAX_CLIENTS {
                return None;
            }
            clients.push(client);
        }
    }
    let at_ns = monotonic_ns()?;
    if ensure_live(pidfd.as_raw_fd()).is_err()
        || sampler.owned_live_identity(id.pid, uid) != Some(id)
    {
        return None;
    }
    Some(DrmObservation { at_ns, clients })
}

/// Capture checked nonzero CLOCK_MONOTONIC nanoseconds immediately after a successful scan.
/// Failed clocks, invalid nanosecond fields and u64 conversion overflow leave the row unavailable.
fn monotonic_ns() -> Option<u64> {
    let mut time = libc::timespec {
        tv_sec: 0,
        tv_nsec: 0,
    };
    if unsafe { libc::clock_gettime(libc::CLOCK_MONOTONIC, &mut time) } != 0 {
        return None;
    }
    let seconds = u64::try_from(time.tv_sec).ok()?;
    let nanos = u64::try_from(time.tv_nsec).ok()?;
    if nanos >= 1_000_000_000 {
        return None;
    }
    let at_ns = seconds.checked_mul(1_000_000_000)?.checked_add(nanos)?;
    (at_ns != 0).then_some(at_ns)
}

/// Enforce compact typed identifiers and collection limits in both transport directions.
fn valid_client(client: &DrmClient) -> bool {
    client.valid()
        && !client.device.is_empty()
        && client.device.len() <= MAX_NAME
        && client.engines.len() <= MAX_ENGINES
        && client
            .engines
            .iter()
            .all(|e| !e.name.is_empty() && e.name.len() <= MAX_NAME)
}

/// Encode per-PID scan times, bounded typed clients, optional counters and missing rows (PLL-STATUS-001).
fn encode(rows: &[Option<DrmObservation>]) -> io::Result<Vec<u8>> {
    if rows.is_empty() || rows.len() > MAX_DRM_BATCH {
        return Err(invalid());
    }
    let mut out = Vec::new();
    out.push(rows.len() as u8);
    for row in rows {
        let Some(observation) = row else {
            out.push(0);
            continue;
        };
        let clients = &observation.clients;
        if observation.at_ns == 0 || clients.len() > MAX_CLIENTS {
            return Err(invalid());
        }
        out.push(1);
        out.extend(observation.at_ns.to_le_bytes());
        out.push(clients.len() as u8);
        for c in clients {
            if !valid_client(c) {
                return Err(invalid());
            }
            put_name(&mut out, &c.device);
            out.extend(c.client_id.to_le_bytes());
            put_optional(&mut out, c.memory);
            out.push(u8::from(c.utilization_incomplete));
            out.push(c.engines.len() as u8);
            for e in &c.engines {
                put_name(&mut out, &e.name);
                out.extend(e.busy.to_le_bytes());
                put_optional(&mut out, e.total_cycles);
                out.extend(e.capacity.to_le_bytes());
            }
        }
        if out.len() > MAX_REPLY {
            return Err(invalid());
        }
    }
    Ok(out)
}

/// Encode a validated short UTF-8 identifier with a single-byte length.
fn put_name(out: &mut Vec<u8>, name: &str) {
    out.push(name.len() as u8);
    out.extend(name.as_bytes());
}
/// Encode an optional unsigned counter with an explicit presence byte.
fn put_optional(out: &mut Vec<u8>, value: Option<u64>) {
    out.push(u8::from(value.is_some()));
    if let Some(value) = value {
        out.extend(value.to_le_bytes());
    }
}
/// Decode fixed-width bytes without unchecked lengths or trailing payload.
fn take<const N: usize>(input: &mut &[u8]) -> io::Result<[u8; N]> {
    let bytes = input.get(..N).ok_or_else(invalid)?;
    let result = bytes.try_into().unwrap();
    *input = &input[N..];
    Ok(result)
}
/// Decode a strict boolean tag.
fn flag(input: &mut &[u8]) -> io::Result<bool> {
    match take::<1>(input)?[0] {
        0 => Ok(false),
        1 => Ok(true),
        _ => Err(invalid()),
    }
}
/// Decode a bounded UTF-8 identifier after validating its byte count.
fn name(input: &mut &[u8]) -> io::Result<String> {
    let len = take::<1>(input)?[0] as usize;
    if !(1..=MAX_NAME).contains(&len) {
        return Err(invalid());
    }
    let bytes = input.get(..len).ok_or_else(invalid)?;
    let result = std::str::from_utf8(bytes)
        .map_err(|_| invalid())?
        .to_owned();
    *input = &input[len..];
    Ok(result)
}
/// Decode an optional unsigned counter.
fn optional(input: &mut &[u8]) -> io::Result<Option<u64>> {
    if flag(input)? {
        Ok(Some(u64::from_le_bytes(take(input)?)))
    } else {
        Ok(None)
    }
}
/// Decode typed rows with nonzero scan timestamps, per-level bounds and client validation.
fn decode(mut input: &[u8], count: usize) -> io::Result<Vec<Option<DrmObservation>>> {
    if take::<1>(&mut input)?[0] as usize != count {
        return Err(invalid());
    }
    let mut rows = Vec::with_capacity(count);
    for _ in 0..count {
        if !flag(&mut input)? {
            rows.push(None);
            continue;
        }
        let at_ns = u64::from_le_bytes(take(&mut input)?);
        if at_ns == 0 {
            return Err(invalid());
        }
        let n = take::<1>(&mut input)?[0] as usize;
        if n > MAX_CLIENTS {
            return Err(invalid());
        }
        let mut clients = Vec::with_capacity(n);
        for _ in 0..n {
            let device = name(&mut input)?;
            let client_id = u64::from_le_bytes(take(&mut input)?);
            let memory = optional(&mut input)?;
            let utilization_incomplete = flag(&mut input)?;
            let n = take::<1>(&mut input)?[0] as usize;
            if n > MAX_ENGINES {
                return Err(invalid());
            }
            let mut engines = Vec::with_capacity(n);
            for _ in 0..n {
                engines.push(DrmEngine {
                    name: name(&mut input)?,
                    busy: u64::from_le_bytes(take(&mut input)?),
                    total_cycles: optional(&mut input)?,
                    capacity: u64::from_le_bytes(take(&mut input)?),
                });
            }
            let client = DrmClient {
                device,
                client_id,
                memory,
                engines,
                utilization_incomplete,
            };
            if !valid_client(&client) {
                return Err(invalid());
            }
            clients.push(client);
        }
        rows.push(Some(DrmObservation { at_ns, clients }));
    }
    if !input.is_empty() {
        return Err(invalid());
    }
    Ok(rows)
}
/// Report malformed or out-of-budget typed observations without exposing private data.
fn invalid() -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, "invalid DRM observation frame")
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn request_bounds_and_duplicates() {
        let id = ProcessIdentity {
            pid: 123,
            start_time_ticks: 456,
        };
        assert!(request(0, &[id]).is_err());
        assert!(request(1000, &[id, id]).is_err());
        assert!(request(1000, &[]).is_err());
        let frame = request(1000, &[id]).unwrap();
        let (uid, ids) = read_request(&mut &frame[8..], frame[4..8].try_into().unwrap()).unwrap();
        assert_eq!(uid, 1000);
        assert_eq!(ids, vec![id]);
    }
    #[test]
    fn missing_empty_and_malformed_reply() {
        let mut frame = Vec::new();
        write_reply(
            &mut frame,
            Ok(vec![
                None,
                Some(DrmObservation {
                    at_ns: 123,
                    clients: vec![],
                }),
            ]),
        )
        .unwrap();
        let rows = read_reply(&mut frame.as_slice(), 2).unwrap();
        assert!(rows[0].is_none());
        assert!(rows[1].as_ref().unwrap().clients.is_empty());
        assert!(read_reply(&mut frame.as_slice(), 1).is_err());
        frame.push(0);
        assert!(read_reply(&mut frame.as_slice(), 2).is_err());
        frame[8..12].copy_from_slice(&u32::MAX.to_le_bytes());
        assert!(read_reply(&mut frame.as_slice(), 2).is_err());
    }
    #[test]
    fn typed_client_roundtrip_and_strict_tags() {
        let client = DrmClient {
            device: "0000:03:00.0".to_owned(),
            client_id: 9,
            memory: Some(4096),
            engines: vec![DrmEngine {
                name: "gfx".to_owned(),
                busy: 27,
                total_cycles: Some(99),
                capacity: 2,
            }],
            utilization_incomplete: false,
        };
        let payload = encode(&[Some(DrmObservation {
            at_ns: 456,
            clients: vec![client],
        })])
        .unwrap();
        let rows = decode(&payload, 1).unwrap();
        assert_eq!(rows[0].as_ref().unwrap().at_ns, 456);
        let client = &rows[0].as_ref().unwrap().clients[0];
        assert_eq!(client.device, "0000:03:00.0");
        assert_eq!(client.memory, Some(4096));
        assert_eq!(client.engines[0].total_cycles, Some(99));
        assert_eq!(client.engines[0].capacity, 2);
        for end in 0..payload.len() {
            assert!(decode(&payload[..end], 1).is_err());
        }
        let mut malformed = payload.clone();
        malformed[1] = 2;
        assert!(decode(&malformed, 1).is_err());
        assert!(read_request(
            &mut u32::MAX.to_le_bytes().as_slice(),
            1000u32.to_le_bytes()
        )
        .is_err());
    }

    #[test]
    fn row_timestamps_are_required_and_missing_wire_is_unchanged() {
        assert_eq!(encode(&[None]).unwrap(), vec![1, 0]);
        assert!(encode(&[Some(DrmObservation {
            at_ns: 0,
            clients: vec![]
        })])
        .is_err());
        let payload = encode(&[Some(DrmObservation {
            at_ns: u64::MAX,
            clients: vec![],
        })])
        .unwrap();
        assert_eq!(
            decode(&payload, 1).unwrap()[0].as_ref().unwrap().at_ns,
            u64::MAX
        );
        let mut invalid = payload.clone();
        invalid[2..10].fill(0);
        assert!(decode(&invalid, 1).is_err());
        let now = monotonic_ns().unwrap();
        assert!(now > 0);
        assert!(monotonic_ns().unwrap() >= now);
    }

    #[test]
    fn nonroot_collection_refused() {
        if unsafe { libc::geteuid() } == 0 {
            return;
        }
        assert!(collect(
            1000,
            1000,
            &[ProcessIdentity {
                pid: std::process::id(),
                start_time_ticks: 1
            }]
        )
        .is_err());
    }
}
