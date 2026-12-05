//! Durable per-thread automatic I/O intents and recovery (PLL-STATUS-001).
//!
//! Reconciliation consumes fresh owner-verified observations; it never dispatches writes.
//! Each returned conditional write has a durable original/expected/target record. Unknown
//! observations retain recovery debt, and external drift suppresses the same effective rule.
//!
//! # Boundaries
//!
//! The ledger validates bounded boot-local records and commits them through private atomic
//! replacement. Callers provide owner-verified thread observations and dispatch returned writes;
//! this module performs no process discovery or kernel operations.
use crate::process_nice::{ConditionalIoWrite, MAX_CONDITIONAL_IO_WRITES};
use crate::process_sampler::{OwnedThreads, ProcessIdentity};
use serde::{Deserialize, Serialize};
use std::collections::{HashMap, HashSet};
use std::fs::File;
use std::io::{self, Read};
use std::path::{Path, PathBuf};

type Value = (u8, u8);
const MAX_RECORDS: usize = 65_536;
const MAX_BYTES: u64 = 16 * 1024 * 1024;

/// Exact owner, process and thread lifetime plus recovery intent; suppression owns no value.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
struct Record {
    uid: u32,
    leader: ProcessIdentity,
    thread: ProcessIdentity,
    original: Value,
    expected: Value,
    target: Value,
    rule: Option<Value>,
    confirmed: bool,
    suppressed: bool,
}

/// Versioned boot-local envelope, with explicit byte and record bounds.
#[derive(Clone, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
struct State {
    version: u8,
    boot: String,
    records: Vec<Record>,
}

/// Owns serialized recovery state; ambiguous replacement freezes mutations until reopen.
pub struct IoPolicyLedger {
    path: PathBuf,
    state: State,
    uncertain: bool,
}

impl IoPolicyLedger {
    /// Load validated bounded state for this boot, retaining unreadable-file errors.
    pub fn open(path: PathBuf, boot: &str) -> io::Result<Self> {
        let empty = State {
            version: 1,
            boot: boot.into(),
            records: vec![],
        };
        validate(&empty)?;
        let mut state = match File::open(&path) {
            Ok(file) => {
                let mut bytes = vec![];
                file.take(MAX_BYTES + 1).read_to_end(&mut bytes)?;
                if bytes.len() as u64 > MAX_BYTES {
                    return Err(invalid("I/O ledger too large"));
                }
                let saved: State = serde_json::from_slice(&bytes).map_err(invalid)?;
                validate(&saved)?;
                if saved.boot == boot {
                    saved
                } else {
                    empty
                }
            }
            Err(error) if error.kind() == io::ErrorKind::NotFound => empty,
            Err(error) => return Err(error),
        };
        normalize(&mut state);
        Ok(Self {
            path,
            state,
            uncertain: false,
        })
    }

    /// Report debt or drift suppression for this exact owner and process lifetime.
    pub fn contains_process(&self, uid: u32, identity: ProcessIdentity) -> bool {
        self.state
            .records
            .iter()
            .any(|r| r.uid == uid && r.leader == identity)
    }

    /// Enumerate unique owner/process lifetimes requiring reconciliation or liveness checks.
    pub fn processes(&self) -> Vec<(u32, ProcessIdentity)> {
        let mut seen = HashSet::new();
        self.state
            .records
            .iter()
            .filter_map(|r| seen.insert((r.uid, r.leader)).then_some((r.uid, r.leader)))
            .collect()
    }

    /// Durably abandon ownership after authenticated manual takeover, without restoring.
    pub fn relinquish(&mut self, uid: u32, identity: ProcessIdentity) -> io::Result<()> {
        let mut next = self.state.clone();
        next.records
            .retain(|r| r.uid != uid || r.leader != identity);
        self.commit(next)
    }

    /// Remove confirmed dead owner/process lifetimes, evaluating the predicate once per key.
    pub fn retain_processes(
        &mut self,
        mut keep: impl FnMut(u32, ProcessIdentity) -> bool,
    ) -> io::Result<()> {
        self.check_writable()?;
        let mut decisions = HashMap::new();
        let mut all_live = true;
        for r in &self.state.records {
            all_live &= *decisions
                .entry((r.uid, r.leader))
                .or_insert_with(|| keep(r.uid, r.leader));
        }
        if all_live {
            return Ok(());
        }
        let mut next = self.state.clone();
        next.records.retain(|r| decisions[&(r.uid, r.leader)]);
        self.commit(next)
    }

    /// Check one bounded ordered page of tracked threads for independently verified exit.
    ///
    /// The returned cursor resumes the next page even when this page removed records.
    pub fn reap_thread_page(
        &mut self,
        uid: u32,
        leader: ProcessIdentity,
        after: Option<(u32, u64)>,
        budget: usize,
        mut keep: impl FnMut(ProcessIdentity) -> bool,
    ) -> io::Result<Option<(u32, u64)>> {
        self.check_writable()?;
        let group = (uid, leader.pid, leader.start_time_ticks);
        let group_key = |row: &Record| (row.uid, row.leader.pid, row.leader.start_time_ticks);
        let thread_key = |row: &Record| (row.thread.pid, row.thread.start_time_ticks);
        let start = self
            .state
            .records
            .partition_point(|row| group_key(row) < group);
        let end = self
            .state
            .records
            .partition_point(|row| group_key(row) <= group);
        let group_records = &self.state.records[start..end];
        let start =
            group_records.partition_point(|row| after.is_some_and(|key| thread_key(row) <= key));
        let end = start.saturating_add(budget).min(group_records.len());
        let page = &group_records[start..end];
        let next = if end < group_records.len() {
            page.last().map(thread_key)
        } else {
            None
        };
        let ended: HashSet<_> = page
            .iter()
            .map(|row| row.thread)
            .filter(|thread| !keep(*thread))
            .collect();
        if !ended.is_empty() {
            let mut successor = self.state.clone();
            successor
                .records
                .retain(|row| group_key(row) != group || !ended.contains(&row.thread));
            self.commit(successor)?;
        }
        Ok(next)
    }

    /// Reconcile one owner's process lifetime and return a bounded batch of conditional writes.
    ///
    /// Fresh thread observations provide raw current values; missing values retain recovery debt.
    /// Each returned write is persisted with its original, expected, and target values before the
    /// caller can dispatch it. A pending expected value retries, and observing the target confirms
    /// the write. A third value suppresses the unchanged effective rule; after a rule change, that
    /// observed value becomes the new baseline. Removing a rule returns restoration work only while
    /// the observed value remains owned. Complete scans or separate exact-lifetime probes establish thread exit. Realtime class 1
    /// is excluded because the credential-dropped worker cannot reliably restore it (PLL-STATUS-001).
    pub fn reconcile(
        &mut self,
        uid: u32,
        leader: ProcessIdentity,
        threads: &OwnedThreads,
        desired: Option<Value>,
    ) -> io::Result<Vec<ConditionalIoWrite>> {
        self.check_writable()?;
        if !owner(uid) || !identity(leader) || desired.is_some_and(|v| !value(v)) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "invalid automatic I/O owner, lifetime or target",
            ));
        }
        let mut observed = HashSet::new();
        let mut tids = HashSet::new();
        for t in &threads.observations {
            if !identity(t.identity)
                || (t.identity.pid == leader.pid && t.identity != leader)
                || !observed.insert(t.identity)
                || !tids.insert(t.identity.pid)
            {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidInput,
                    "invalid or duplicate I/O thread lifetime",
                ));
            }
        }
        let mut next = self.state.clone();
        if threads.complete {
            next.records
                .retain(|r| r.uid != uid || r.leader != leader || observed.contains(&r.thread));
        }
        // Suppression carries no recovery debt and ends even when its last value is unreadable.
        next.records
            .retain(|r| !(r.uid == uid && r.leader == leader && r.suppressed && r.rule != desired));
        // Index this process once; unrelated process rows never participate in thread lookup.
        let mut owned = HashMap::new();
        next.records.retain(|r| {
            if r.uid == uid && r.leader == leader {
                owned.insert(r.thread, r.clone());
                false
            } else {
                true
            }
        });
        let mut writes = vec![];
        for observation in &threads.observations {
            let Some(actual) = observation.ionice else {
                continue;
            };
            let mut record = owned.remove(&observation.identity);
            if let Some(r) = record.as_mut() {
                if r.suppressed {
                    next.records.push(r.clone());
                    continue;
                }
                if actual == r.original && desired.is_none() {
                    continue;
                }
                if actual == r.target {
                    r.confirmed = true;
                    r.expected = actual;
                } else if actual != r.expected || r.confirmed {
                    // A verified target changed, or an unconfirmed write encountered a third value.
                    if r.rule == desired {
                        r.suppressed = true;
                        if desired.is_some() {
                            next.records.push(r.clone());
                        }
                        continue;
                    }
                    // A changed effective rule starts from the fresh external value.
                    record = None;
                }
            }
            if !value(actual) {
                // Unsupported observations retain debt but never authorize a write.
                if let Some(r) = record {
                    next.records.push(r);
                }
                continue;
            }
            let target = match desired {
                Some(target) => target,
                None => match &record {
                    Some(r) => r.original,
                    None => continue,
                },
            };
            if actual == target {
                if let Some(mut r) = record {
                    if desired.is_some() {
                        r.expected = actual;
                        r.target = actual;
                        r.rule = desired;
                        r.confirmed = true;
                        next.records.push(r);
                    }
                }
                continue;
            }
            if writes.len() == MAX_CONDITIONAL_IO_WRITES {
                if let Some(r) = record {
                    next.records.push(r);
                }
                continue;
            }
            let mut r = record.unwrap_or(Record {
                uid,
                leader,
                thread: observation.identity,
                original: actual,
                expected: actual,
                target,
                rule: desired,
                confirmed: false,
                suppressed: false,
            });
            r.expected = actual;
            r.target = target;
            r.rule = desired;
            r.confirmed = false;
            writes.push(ConditionalIoWrite {
                thread: r.thread,
                expected: actual,
                target,
            });
            next.records.push(r);
        }
        next.records.extend(owned.into_values());
        self.commit(next)?;
        Ok(writes)
    }

    /// Refuse all mutation after a possibly committed replacement error.
    fn check_writable(&self) -> io::Result<()> {
        if self.uncertain {
            Err(io::Error::other(
                "restart required after uncertain I/O ledger save",
            ))
        } else {
            Ok(())
        }
    }

    /// Validate and publish a changed snapshot only after successful durable replacement.
    fn commit(&mut self, next: State) -> io::Result<()> {
        self.commit_with(next, persist)
    }

    /// Inject replacement for focused failure tests; post-rename errors freeze further actions.
    fn commit_with(
        &mut self,
        mut next: State,
        save: impl FnOnce(&Path, &State) -> Result<(), (io::Error, bool)>,
    ) -> io::Result<()> {
        self.check_writable()?;
        normalize(&mut next);
        validate(&next)?;
        if next == self.state {
            return Ok(());
        }
        if let Err((error, renamed)) = save(&self.path, &next) {
            self.uncertain = renamed;
            return Err(error);
        }
        self.state = next;
        Ok(())
    }
}

/// Canonicalize row order so identical recovery state avoids redundant durable replacement.
fn normalize(state: &mut State) {
    state.records.sort_unstable_by_key(|r| {
        (
            r.uid,
            r.leader.pid,
            r.leader.start_time_ticks,
            r.thread.pid,
            r.thread.start_time_ticks,
        )
    });
}

/// Validate Linux same-account owner IDs used by the helper contract.
fn owner(uid: u32) -> bool {
    uid != 0 && uid != u32::MAX
}
/// Validate boot-local numeric process/thread lifetime keys.
fn identity(id: ProcessIdentity) -> bool {
    id.pid > 0 && id.pid <= i32::MAX as u32 && id.start_time_ticks > 0
}
/// Accept exactly restorable canonical Linux none, best-effort, and idle values.
fn value(v: Value) -> bool {
    matches!(v, (0 | 3, 0) | (2, 0..=7))
}
/// Reject malformed envelopes, unsupported values, duplicate lifetime keys and resource overflow.
fn validate(state: &State) -> io::Result<()> {
    if state.version != 1
        || state.boot.is_empty()
        || state.boot.len() > 128
        || state.boot.chars().any(char::is_control)
        || state.records.len() > MAX_RECORDS
    {
        return Err(invalid("invalid I/O ledger envelope"));
    }
    let mut seen = HashSet::new();
    for r in &state.records {
        if !owner(r.uid)
            || !identity(r.leader)
            || !identity(r.thread)
            || (r.thread.pid == r.leader.pid && r.thread != r.leader)
            || !value(r.original)
            || !value(r.expected)
            || !value(r.target)
            || r.rule.is_some_and(|v| !value(v))
            || r.target != r.rule.unwrap_or(r.original)
            || (r.confirmed && r.expected != r.target)
            || (r.suppressed && r.rule.is_none())
            || !seen.insert((r.uid, r.leader, r.thread))
        {
            return Err(invalid("invalid I/O ledger record"));
        }
    }
    Ok(())
}
/// Serialize bounded state and atomically replace its private recovery file.
fn persist(path: &Path, state: &State) -> Result<(), (io::Error, bool)> {
    let bytes = serde_json::to_vec(state).map_err(|e| (invalid(e), false))?;
    if bytes.len() as u64 > MAX_BYTES {
        return Err((invalid("I/O ledger too large"), false));
    }
    crate::private_state::replace(path, &bytes, "io-policy")
}
/// Convert validation and decoding failures into stable I/O errors.
fn invalid(error: impl std::fmt::Display) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, error.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::process_sampler::ThreadObservation;
    use std::sync::atomic::{AtomicUsize, Ordering};
    static NEXT: AtomicUsize = AtomicUsize::new(0);
    /// Isolate durable state in a disposable directory and provide a fixed leader lifetime.
    fn fixture() -> (PathBuf, IoPolicyLedger, ProcessIdentity) {
        let dir = std::env::temp_dir().join(format!(
            "pll-io-test-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        std::fs::create_dir(&dir).unwrap();
        let ledger = IoPolicyLedger::open(dir.join("io.json"), "boot-a").unwrap();
        (
            dir,
            ledger,
            ProcessIdentity {
                pid: 11,
                start_time_ticks: 123,
            },
        )
    }
    /// Build explicit complete or partial same-owner thread observations without kernel writes.
    fn threads(values: &[Option<Value>], complete: bool) -> OwnedThreads {
        OwnedThreads {
            complete,
            observations: values
                .iter()
                .enumerate()
                .map(|(i, v)| ThreadObservation {
                    identity: ProcessIdentity {
                        pid: 11 + i as u32,
                        start_time_ticks: 123,
                    },
                    nice: 0,
                    affinity: None,
                    ionice: *v,
                })
                .collect(),
        }
    }
    /// Restart retries intent, confirms fresh targets and preserves heterogeneous originals on edits.
    /// Rotate cleanup past still-live entries even without a complete observation page.
    #[test]
    fn partial_group_reaps_ended_threads_in_later_pages() {
        let (path, mut ledger, leader) = fixture();
        let observed = threads(&[Some((0, 0)); 4], false);
        ledger
            .reconcile(1000, leader, &observed, Some((2, 4)))
            .unwrap();
        let target = observed.observations[3].identity;
        let mut probes = Vec::new();
        let mut keep = |thread| {
            probes.push(thread);
            thread != target
        };
        let after = ledger
            .reap_thread_page(1000, leader, None, 2, &mut keep)
            .unwrap();
        assert!(after.is_some());
        assert_eq!(
            ledger
                .reap_thread_page(1000, leader, after, 2, &mut keep)
                .unwrap(),
            None
        );
        assert_eq!(probes.len(), 4);
        assert_eq!(ledger.state.records.len(), 3);
        assert!(ledger
            .state
            .records
            .iter()
            .all(|record| record.thread != target));
        let _ = std::fs::remove_dir_all(path);
    }

    #[test]
    fn restart_edit_and_restore() {
        let (dir, mut s, p) = fixture();
        let original = threads(&[Some((0, 0)), Some((2, 7))], true);
        assert_eq!(
            s.reconcile(1000, p, &original, Some((2, 4))).unwrap().len(),
            2
        );
        let mut s = IoPolicyLedger::open(s.path.clone(), "boot-a").unwrap();
        assert_eq!(
            s.reconcile(1000, p, &original, Some((2, 4))).unwrap().len(),
            2
        );
        let applied = threads(&[Some((2, 4)), Some((2, 4))], true);
        assert!(s
            .reconcile(1000, p, &applied, Some((2, 4)))
            .unwrap()
            .is_empty());
        let edit = s.reconcile(1000, p, &applied, Some((3, 0))).unwrap();
        assert_eq!(edit.len(), 2);
        let mut s = IoPolicyLedger::open(s.path.clone(), "boot-a").unwrap();
        let restored = s
            .reconcile(1000, p, &threads(&[Some((3, 0)), Some((3, 0))], true), None)
            .unwrap();
        assert_eq!(restored[0].target, (0, 0));
        assert_eq!(restored[1].target, (2, 7));
        let mut s = IoPolicyLedger::open(s.path.clone(), "boot-a").unwrap();
        assert!(s.reconcile(1000, p, &original, None).unwrap().is_empty());
        assert!(!s.contains_process(1000, p));
        std::fs::remove_dir_all(dir).unwrap();
    }
    /// Third-party changes suppress this rule across restart and release on edit or manual takeover.
    #[test]
    fn drift_and_manual_relinquish() {
        let (dir, mut s, p) = fixture();
        s.reconcile(1000, p, &threads(&[Some((0, 0))], true), Some((2, 4)))
            .unwrap();
        s.reconcile(1000, p, &threads(&[Some((2, 4))], true), Some((2, 4)))
            .unwrap();
        let drift = threads(&[Some((2, 6))], true);
        assert!(s
            .reconcile(1000, p, &drift, Some((2, 4)))
            .unwrap()
            .is_empty());
        let mut s = IoPolicyLedger::open(s.path.clone(), "boot-a").unwrap();
        assert!(s
            .reconcile(1000, p, &drift, Some((2, 4)))
            .unwrap()
            .is_empty());
        let writes = s.reconcile(1000, p, &drift, Some((3, 0))).unwrap();
        assert_eq!(writes[0].expected, (2, 6));
        assert_eq!(s.state.records[0].original, (2, 6));
        s.relinquish(1000, p).unwrap();
        assert!(!IoPolicyLedger::open(s.path.clone(), "boot-a")
            .unwrap()
            .contains_process(1000, p));
        std::fs::remove_dir_all(dir).unwrap();
    }
    /// Unconfirmed third values lose restoration; original observations clear debt after removal.
    #[test]
    fn unconfirmed_drift_and_original_return() {
        let (dir, mut s, p) = fixture();
        s.reconcile(1000, p, &threads(&[Some((0, 0))], true), Some((2, 4)))
            .unwrap();
        assert!(s
            .reconcile(1000, p, &threads(&[Some((2, 5))], true), None)
            .unwrap()
            .is_empty());
        assert!(!s.contains_process(1000, p));
        s.reconcile(1000, p, &threads(&[Some((0, 0))], true), Some((2, 4)))
            .unwrap();
        s.reconcile(1000, p, &threads(&[Some((2, 4))], true), Some((2, 4)))
            .unwrap();
        assert!(s
            .reconcile(1000, p, &threads(&[Some((0, 0))], true), None)
            .unwrap()
            .is_empty());
        assert!(!s.contains_process(1000, p));
        std::fs::remove_dir_all(dir).unwrap();
    }
    /// Unknown fields and incomplete scans retain recovery; complete disappearance and liveness clear it.
    #[test]
    fn partial_observations_and_boot() {
        let (dir, mut s, p) = fixture();
        s.reconcile(
            1000,
            p,
            &threads(&[Some((0, 0)), Some((2, 7))], true),
            Some((2, 4)),
        )
        .unwrap();
        assert!(s
            .reconcile(1000, p, &threads(&[None], false), None)
            .unwrap()
            .is_empty());
        assert_eq!(s.state.records.len(), 2);
        s.reconcile(1000, p, &threads(&[None], true), None).unwrap();
        assert_eq!(s.state.records.len(), 1);
        assert!(IoPolicyLedger::open(s.path.clone(), "boot-b")
            .unwrap()
            .processes()
            .is_empty());
        s.retain_processes(|uid, id| uid != 1000 || id != p)
            .unwrap();
        assert!(s.processes().is_empty());
        std::fs::remove_dir_all(dir).unwrap();
    }
    /// A failed pre-rename save publishes no intent; ambiguous save freezes even no-op reconciliation.
    #[test]
    fn persistence_failure_and_freeze() {
        let (dir, mut s, p) = fixture();
        s.path = dir.join("missing").join("io.json");
        assert!(s
            .reconcile(1000, p, &threads(&[Some((0, 0))], true), Some((2, 4)))
            .is_err());
        assert!(s.state.records.is_empty());
        s.path = dir.join("io.json");
        s.reconcile(1000, p, &threads(&[Some((0, 0))], true), Some((2, 4)))
            .unwrap();
        let mut next = s.state.clone();
        next.records.clear();
        assert!(s
            .commit_with(next, |_, _| Err((io::Error::other("sync failure"), true)))
            .is_err());
        assert!(s
            .reconcile(1000, p, &threads(&[None], false), None)
            .is_err());
        assert!(s.relinquish(1000, p).is_err());
        assert!(s.contains_process(1000, p));
        std::fs::remove_dir_all(dir).unwrap();
    }
    /// First-seen external drift on a changed rule begins a fresh original instead of suppressing it.
    #[test]
    fn simultaneous_drift_and_rule_edit() {
        let (dir, mut s, p) = fixture();
        s.reconcile(1000, p, &threads(&[Some((0, 0))], true), Some((2, 4)))
            .unwrap();
        let writes = s
            .reconcile(1000, p, &threads(&[Some((2, 6))], true), Some((3, 0)))
            .unwrap();
        assert_eq!(writes.len(), 1);
        assert_eq!(writes[0].expected, (2, 6));
        assert_eq!(s.state.records[0].original, (2, 6));
        assert!(!s.state.records[0].suppressed);
        std::fs::remove_dir_all(dir).unwrap();
    }

    /// Canonical order prevents no-op replacement and all-live retention needs no writable directory.
    #[test]
    fn stable_order_and_live_retention() {
        let (dir, mut s, p) = fixture();
        s.reconcile(
            1000,
            p,
            &threads(&[Some((0, 0)), Some((2, 7))], true),
            Some((2, 4)),
        )
        .unwrap();
        let mut reversed = s.state.clone();
        reversed.records.reverse();
        s.commit_with(reversed, |_, _| panic!("unchanged state must not persist"))
            .unwrap();
        // Removing the directory makes unintended persistence fail deterministically.
        std::fs::remove_dir_all(dir).unwrap();
        let mut calls = 0;
        s.retain_processes(|_, _| {
            calls += 1;
            true
        })
        .unwrap();
        assert_eq!(calls, 1);
        let mut unknown = threads(&[None, None], false);
        unknown.observations.reverse();
        assert!(s.reconcile(1000, p, &unknown, None).unwrap().is_empty());
    }

    /// Invalid owner, duplicate keys and unsupported realtime values never produce mutation intents.
    #[test]
    fn validation_and_batch_bound() {
        let (dir, mut s, p) = fixture();
        assert!(s
            .reconcile(0, p, &threads(&[Some((0, 0))], true), Some((2, 4)))
            .is_err());
        assert!(s
            .reconcile(1000, p, &threads(&[Some((0, 0))], true), Some((1, 4)))
            .is_err());
        assert!(s
            .reconcile(1000, p, &threads(&[Some((1, 4))], true), Some((2, 4)))
            .unwrap()
            .is_empty());
        let many = threads(&[Some((0, 0)); MAX_CONDITIONAL_IO_WRITES + 2], true);
        assert_eq!(
            s.reconcile(1000, p, &many, Some((2, 4))).unwrap().len(),
            MAX_CONDITIONAL_IO_WRITES
        );
        let mut duplicates = threads(&[Some((0, 0)), Some((0, 0))], true);
        duplicates.observations[1].identity.pid = duplicates.observations[0].identity.pid;
        duplicates.observations[1].identity.start_time_ticks += 1;
        assert!(s.reconcile(1000, p, &duplicates, Some((2, 4))).is_err());
        let mut malformed = s.state.clone();
        malformed.records.push(malformed.records[0].clone());
        assert!(validate(&malformed).is_err());
        std::fs::remove_dir_all(dir).unwrap();
    }
}
