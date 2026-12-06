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
use crate::thread_journal::{identity, owner, ThreadJournal, ThreadRecord};
#[cfg(test)]
use crate::thread_journal::{validate as validate_snapshot, Snapshot};
use serde::{Deserialize, Serialize};
use std::collections::{HashMap, HashSet};
use std::io;
use std::path::PathBuf;

type Value = (u8, u8);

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

/// Owns policy reconciliation and delegates durable recovery storage (PLL-STATUS-001).
pub struct IoPolicyLedger {
    journal: ThreadJournal<Record>,
}

impl IoPolicyLedger {
    /// Load validated bounded state for this boot, retaining unreadable-file errors.
    pub fn open(path: PathBuf, boot: &str) -> io::Result<Self> {
        Ok(Self {
            journal: ThreadJournal::open(path, boot, "io-policy")?,
        })
    }

    /// Report debt or drift suppression for this exact owner and process lifetime.
    pub fn contains_process(&self, uid: u32, identity: ProcessIdentity) -> bool {
        self.journal.contains_process(uid, identity)
    }

    /// Enumerate unique owner/process lifetimes requiring reconciliation or liveness checks.
    pub fn processes(&self) -> Vec<(u32, ProcessIdentity)> {
        self.journal.processes()
    }

    /// Durably abandon ownership after authenticated manual takeover, without restoring.
    pub fn relinquish(&mut self, uid: u32, identity: ProcessIdentity) -> io::Result<()> {
        self.journal.relinquish(uid, identity)
    }

    /// Remove confirmed dead owner/process lifetimes, evaluating the predicate once per key.
    pub fn retain_processes(
        &mut self,
        keep: impl FnMut(u32, ProcessIdentity) -> bool,
    ) -> io::Result<()> {
        self.journal.retain_processes(keep)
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
        keep: impl FnMut(ProcessIdentity) -> bool,
    ) -> io::Result<Option<(u32, u64)>> {
        self.journal
            .reap_thread_page(uid, leader, after, budget, keep)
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
        self.journal.check_writable()?;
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
        let mut next = self.journal.state.clone();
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
        self.journal.commit(next)?;
        Ok(writes)
    }
}

/// Accept exactly restorable canonical Linux none, best-effort, and idle values.
fn value(v: Value) -> bool {
    matches!(v, (0 | 3, 0) | (2, 0..=7))
}
/// Expose lifetime keys and policy-specific validity to storage (PLL-STATUS-001).
impl ThreadRecord for Record {
    /// Return the record's exact owner/process key (PLL-STATUS-001).
    fn owner(&self) -> (u32, ProcessIdentity) {
        (self.uid, self.leader)
    }
    /// Return the record's exact thread key (PLL-STATUS-001).
    fn thread(&self) -> ProcessIdentity {
        self.thread
    }
    /// Validate restorable policy values and recovery invariants (PLL-STATUS-001).
    fn valid(&self) -> bool {
        value(self.original)
            && value(self.expected)
            && value(self.target)
            && !self.rule.is_some_and(|v| !value(v))
            && self.target == self.rule.unwrap_or(self.original)
            && (!self.confirmed || self.expected == self.target)
            && (!self.suppressed || self.rule.is_some())
    }
}

/// Validate test snapshots through the shared envelope contract (PLL-STATUS-001).
#[cfg(test)]
fn validate(state: &Snapshot<Record>) -> io::Result<()> {
    validate_snapshot(state, "io-policy")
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
        assert_eq!(ledger.journal.state.records.len(), 3);
        assert!(ledger
            .journal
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
        let mut s = IoPolicyLedger::open(s.journal.path.clone(), "boot-a").unwrap();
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
        let mut s = IoPolicyLedger::open(s.journal.path.clone(), "boot-a").unwrap();
        let restored = s
            .reconcile(1000, p, &threads(&[Some((3, 0)), Some((3, 0))], true), None)
            .unwrap();
        assert_eq!(restored[0].target, (0, 0));
        assert_eq!(restored[1].target, (2, 7));
        let mut s = IoPolicyLedger::open(s.journal.path.clone(), "boot-a").unwrap();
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
        let mut s = IoPolicyLedger::open(s.journal.path.clone(), "boot-a").unwrap();
        assert!(s
            .reconcile(1000, p, &drift, Some((2, 4)))
            .unwrap()
            .is_empty());
        let writes = s.reconcile(1000, p, &drift, Some((3, 0))).unwrap();
        assert_eq!(writes[0].expected, (2, 6));
        assert_eq!(s.journal.state.records[0].original, (2, 6));
        s.relinquish(1000, p).unwrap();
        assert!(!IoPolicyLedger::open(s.journal.path.clone(), "boot-a")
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
        assert_eq!(s.journal.state.records.len(), 2);
        s.reconcile(1000, p, &threads(&[None], true), None).unwrap();
        assert_eq!(s.journal.state.records.len(), 1);
        assert!(IoPolicyLedger::open(s.journal.path.clone(), "boot-b")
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
        s.journal.path = dir.join("missing").join("io.json");
        assert!(s
            .reconcile(1000, p, &threads(&[Some((0, 0))], true), Some((2, 4)))
            .is_err());
        assert!(s.journal.state.records.is_empty());
        s.journal.path = dir.join("io.json");
        s.reconcile(1000, p, &threads(&[Some((0, 0))], true), Some((2, 4)))
            .unwrap();
        let mut next = s.journal.state.clone();
        next.records.clear();
        assert!(s
            .journal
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
        assert_eq!(s.journal.state.records[0].original, (2, 6));
        assert!(!s.journal.state.records[0].suppressed);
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
        let mut reversed = s.journal.state.clone();
        reversed.records.reverse();
        s.journal
            .commit_with(reversed, |_, _| panic!("unchanged state must not persist"))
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
        let mut malformed = s.journal.state.clone();
        malformed.records.push(malformed.records[0].clone());
        assert!(validate(&malformed).is_err());
        std::fs::remove_dir_all(dir).unwrap();
    }
}
