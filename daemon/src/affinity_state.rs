//! Durable per-thread automatic affinity intents and recovery (PLL-STATUS-001).
//!
//! Reconciliation consumes fresh owner-verified observations; it never dispatches writes.
//! Each returned conditional write has a durable original/expected/target record. Unknown
//! observations retain recovery debt. Default drift suppresses that rule for the thread, while
//! Always drift correction is capped at ten attempts per unchanged configured rule.
//!
//! # Boundaries
//!
//! The ledger validates bounded boot-local records and commits them through private atomic
//! replacement. Callers provide owner-verified thread observations and dispatch returned writes;
//! this module performs no process discovery or kernel operations.
use crate::cpu_list::canonical_cpu_ranges as value;
use crate::process_nice::{ConditionalAffinityWrite, MAX_CONDITIONAL_AFFINITY_WRITES};
use crate::process_sampler::{OwnedThreads, ProcessIdentity};
use serde::{Deserialize, Serialize};
use std::collections::{HashMap, HashSet};
use std::fs::File;
use std::io::{self, Read};
use std::path::{Path, PathBuf};

type Value = Vec<(u16, u16)>;

/// Effective affinity policy and the evidence available to apply it (PLL-STATUS-001).
#[derive(Clone, Copy, Debug)]
pub enum AffinityDemand<'a> {
    /// No active policy; restore recorded originals only while the observed masks remain owned.
    Absent,
    /// Default activity is unverified or Game Mode is active; preserve debt without Default writes.
    DeferredDefault,
    /// Enforce an online CPU boundary, preserving narrower in-bound masks and correcting drift
    /// up to ten times per unchanged configured rule.
    Always(&'a [(u16, u16)]),
    /// Set the exact online mask on discovery or target change; drift suppresses until rule edit.
    Default(&'a [(u16, u16)]),
}

/// Configured rule fingerprint remains independent of the current online CPU topology.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
struct Rule {
    always: bool,
    mask: Value,
}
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
    rule: Option<Rule>,
    attempts: u8,
    restore_always: bool,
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
pub struct AffinityLedger {
    path: PathBuf,
    state: State,
    uncertain: bool,
}

impl AffinityLedger {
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
                    return Err(invalid("affinity ledger too large"));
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

    /// Plan conditional PLL-STATUS-001 writes from one owner's fresh thread observations.
    ///
    /// Always rules constrain observed masks to the online boundary, while Default rules request
    /// the exact online mask. Configured masks fingerprint rule edits; originals retain offline
    /// bits, while online intersections are compared to observations and sent in helper writes.
    /// Returned writes have been durably recorded before dispatch.
    /// Deferred Default and missing observations retain recovery state without authorizing writes.
    pub fn reconcile(
        &mut self,
        uid: u32,
        leader: ProcessIdentity,
        threads: &OwnedThreads,
        demand: AffinityDemand<'_>,
        online: &[(u16, u16)],
    ) -> io::Result<Vec<ConditionalAffinityWrite>> {
        self.check_writable()?;
        let rule = match demand {
            AffinityDemand::Always(mask) => Some(Rule {
                always: true,
                mask: mask.to_vec(),
            }),
            AffinityDemand::Default(mask) => Some(Rule {
                always: false,
                mask: mask.to_vec(),
            }),
            _ => None,
        };
        if !owner(uid)
            || !identity(leader)
            || !value(online)
            || rule.as_ref().is_some_and(|r| !value(&r.mask))
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "invalid affinity owner, lifetime or mask",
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
                    "invalid or duplicate affinity thread lifetime",
                ));
            }
        }
        let mut next = self.state.clone();
        if threads.complete {
            next.records
                .retain(|r| r.uid != uid || r.leader != leader || observed.contains(&r.thread));
        }
        let mut owned = HashMap::new();
        next.records.retain(|r| {
            if r.uid == uid && r.leader == leader {
                owned.insert(r.thread, r.clone());
                false
            } else {
                true
            }
        });
        let effective = rule.as_ref().map(|rule| intersect(&rule.mask, online));
        let mut writes = vec![];
        for observation in &threads.observations {
            let Some(raw_actual) = observation.affinity.as_ref().filter(|mask| value(mask)) else {
                continue;
            };
            // /proc exposes the raw allowed mask; sched_getaffinity can hide offline bits.
            let current = intersect(raw_actual, online);
            if current.is_empty() {
                continue;
            }
            let actual = &current;
            let mut record = owned.remove(&observation.identity);
            // Game evidence gates all Default activity while explicit Always withdrawal still restores.
            if matches!(demand, AffinityDemand::DeferredDefault)
                && record
                    .as_ref()
                    .is_none_or(|r| r.rule.as_ref().map_or(!r.restore_always, |p| !p.always))
            {
                if let Some(r) = record {
                    next.records.push(r);
                }
                continue;
            }
            // An offline-only rule supplies no actionable boundary or evidence of external drift.
            if effective.as_ref().is_some_and(Vec::is_empty) {
                if let Some(r) = record {
                    next.records.push(r);
                }
                continue;
            }
            let changed = record.as_ref().is_some_and(|r| r.rule != rule);
            let mut drift = false;
            if let Some(r) = record.as_mut() {
                if r.suppressed {
                    if !changed {
                        next.records.push(r.clone());
                        continue;
                    }
                    record = None;
                } else {
                    let expected = intersect(&r.expected, online);
                    let target = intersect(&r.target, online);
                    if *actual == target {
                        r.confirmed = true;
                    } else if *actual != expected || r.confirmed {
                        drift = true;
                    }
                }
            }
            if drift {
                if rule.is_none() {
                    continue;
                }
                let r = record.as_mut().unwrap();
                if changed {
                    // An external value at an edit is a fresh baseline, with no ownership of the old value.
                    record = None;
                } else if !rule.as_ref().unwrap().always || r.attempts >= 10 {
                    r.suppressed = true;
                    next.records.push(r.clone());
                    continue;
                }
            }
            let target = match (&rule, effective.as_ref()) {
                (Some(r), Some(mask)) if !mask.is_empty() => {
                    if r.always {
                        boundary(actual, mask)
                    } else {
                        mask.clone()
                    }
                }
                (Some(_), _) => {
                    if let Some(r) = record {
                        next.records.push(r);
                    }
                    continue;
                }
                (None, _) => match record.as_ref() {
                    Some(r) => intersect(&r.original, online),
                    None => continue,
                },
            };
            if target.is_empty() {
                if let Some(r) = record {
                    next.records.push(r);
                }
                continue;
            }
            if rule.is_none() && *actual == target {
                if let Some(mut r) = record {
                    // Offline original CPUs remain recovery debt until they return online.
                    if r.original != target {
                        // Observation alone must not erase hidden offline mask bits.
                        r.target = observed_owned_mask(&r, actual, online);
                        r.expected = r.target.clone();
                        r.rule = None;
                        r.confirmed = true;
                        next.records.push(r);
                    }
                }
                continue;
            }
            if *actual != target && writes.len() == MAX_CONDITIONAL_AFFINITY_WRITES {
                if let Some(r) = record {
                    next.records.push(r);
                }
                continue;
            }
            let mut r = record.unwrap_or_else(|| Record {
                uid,
                leader,
                thread: observation.identity,
                original: raw_actual.clone(),
                expected: raw_actual.clone(),
                target: target.clone(),
                rule: rule.clone(),
                attempts: 0,
                restore_always: rule.as_ref().is_some_and(|p| p.always),
                confirmed: false,
                suppressed: false,
            });
            if changed {
                r.attempts = 0;
            }
            if let Some(p) = &rule {
                r.restore_always = p.always;
            }
            if drift {
                r.original = raw_actual.clone();
            }
            if drift && !changed && *actual != target {
                r.attempts += 1;
            }
            if *actual == target {
                r.target = if drift {
                    raw_actual.clone()
                } else {
                    observed_owned_mask(&r, actual, online)
                };
                r.expected = r.target.clone();
            } else {
                r.expected = if drift {
                    raw_actual.clone()
                } else {
                    observed_owned_mask(&r, actual, online)
                };
                r.target = target.clone();
            }
            r.rule = rule.clone();
            r.confirmed = *actual == target;
            if *actual != target {
                writes.push(ConditionalAffinityWrite {
                    thread: r.thread,
                    expected: actual.clone(),
                    target,
                });
            }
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
                "restart required after uncertain affinity ledger save",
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
/// Retain a known mask's offline bits on observation-only confirmation.
fn observed_owned_mask(record: &Record, actual: &Value, online: &[(u16, u16)]) -> Value {
    [&record.target, &record.expected]
        .into_iter()
        .find(|mask| intersect(mask, online) == *actual)
        .cloned()
        .unwrap_or_else(|| actual.clone())
}

/// Intersect sorted canonical masks in linear range time (PLL-STATUS-001).
fn intersect(left: &[(u16, u16)], right: &[(u16, u16)]) -> Value {
    let (mut a, mut b) = (0, 0);
    let mut out = vec![];
    while a < left.len() && b < right.len() {
        let first = left[a].0.max(right[b].0);
        let last = left[a].1.min(right[b].1);
        if first <= last {
            out.push((first, last));
        }
        if left[a].1 < right[b].1 {
            a += 1;
        } else {
            b += 1;
        }
    }
    out
}
/// Preserve narrower in-bound masks; constrain outsiders, falling back to the full boundary.
fn boundary(actual: &[(u16, u16)], allowed: &[(u16, u16)]) -> Value {
    let inside = intersect(actual, allowed);
    if inside.is_empty() {
        allowed.to_vec()
    } else {
        inside
    }
}
/// Reject malformed envelopes, unsupported values, duplicate lifetime keys and resource overflow.
fn validate(state: &State) -> io::Result<()> {
    if state.version != 1
        || state.boot.is_empty()
        || state.boot.len() > 128
        || state.boot.chars().any(char::is_control)
        || state.records.len() > MAX_RECORDS
    {
        return Err(invalid("invalid affinity ledger envelope"));
    }
    let mut seen = HashSet::new();
    for r in &state.records {
        if !owner(r.uid)
            || !identity(r.leader)
            || !identity(r.thread)
            || (r.thread.pid == r.leader.pid && r.thread != r.leader)
            || !value(&r.original)
            || !value(&r.expected)
            || !value(&r.target)
            || r.rule.as_ref().is_some_and(|v| !value(&v.mask))
            || r.attempts > 10
            || (r.suppressed && r.rule.is_none())
            || !seen.insert((r.uid, r.leader, r.thread))
        {
            return Err(invalid("invalid affinity ledger record"));
        }
    }
    Ok(())
}
/// Serialize bounded state and atomically replace its private recovery file.
fn persist(path: &Path, state: &State) -> Result<(), (io::Error, bool)> {
    let bytes = serde_json::to_vec(state).map_err(|e| (invalid(e), false))?;
    if bytes.len() as u64 > MAX_BYTES {
        return Err((invalid("affinity ledger too large"), false));
    }
    crate::private_state::replace(path, &bytes, "affinity-policy")
}
/// Convert validation and decoding failures into stable affinity errors.
fn invalid(error: impl std::fmt::Display) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, error.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::process_sampler::ThreadObservation;
    use std::sync::atomic::{AtomicUsize, Ordering};
    static NEXT: AtomicUsize = AtomicUsize::new(0);
    const ONLINE: &[(u16, u16)] = &[(0, 7)];
    /// Create an isolated boot-local journal and fixed process identity without kernel operations.
    fn fixture() -> (PathBuf, AffinityLedger, ProcessIdentity) {
        let dir = std::env::temp_dir().join(format!(
            "pll-affinity-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        std::fs::create_dir(&dir).unwrap();
        let ledger = AffinityLedger::open(dir.join("affinity.json"), "boot-a").unwrap();
        (
            dir,
            ledger,
            ProcessIdentity {
                pid: 11,
                start_time_ticks: 123,
            },
        )
    }
    /// Build one fresh same-owner observation for planner-only tests.
    fn threads(mask: &[(u16, u16)]) -> OwnedThreads {
        OwnedThreads {
            complete: true,
            observations: vec![ThreadObservation {
                identity: ProcessIdentity {
                    pid: 11,
                    start_time_ticks: 123,
                },
                nice: 0,
                affinity: Some(mask.to_vec()),
                ionice: None,
            }],
        }
    }
    /// Boundary semantics preserve subsets and intersect outsiders without expanding individual CPUs.
    #[test]
    fn range_boundary() {
        assert_eq!(boundary(&[(2, 3)], &[(0, 4)]), vec![(2, 3)]);
        assert_eq!(boundary(&[(2, 6)], &[(0, 4)]), vec![(2, 4)]);
        assert_eq!(boundary(&[(6, 7)], &[(0, 4)]), vec![(0, 4)]);
        assert_eq!(
            intersect(&[(0, 65535)], &[(1, 2), (4, 65535)]),
            vec![(1, 2), (4, 65535)]
        );
    }
    /// Default exact writes happen once per rule; unrelated external changes suppress its restoration.
    #[test]
    fn default_drift_and_edit() {
        let (dir, mut s, p) = fixture();
        let rule = AffinityDemand::Default(&[(0, 3)]);
        assert_eq!(
            s.reconcile(1000, p, &threads(&[(0, 7)]), rule, ONLINE)
                .unwrap()[0]
                .target,
            vec![(0, 3)]
        );
        assert!(s
            .reconcile(1000, p, &threads(&[(0, 3)]), rule, ONLINE)
            .unwrap()
            .is_empty());
        assert!(s
            .reconcile(1000, p, &threads(&[(1, 2)]), rule, ONLINE)
            .unwrap()
            .is_empty());
        assert!(s
            .reconcile(1000, p, &threads(&[(1, 2)]), AffinityDemand::Absent, ONLINE)
            .unwrap()
            .is_empty());
        assert!(s.processes().is_empty());
        let edit = s
            .reconcile(
                1000,
                p,
                &threads(&[(1, 2)]),
                AffinityDemand::Default(&[(0, 4)]),
                ONLINE,
            )
            .unwrap();
        assert_eq!(edit[0].target, vec![(0, 4)]);
        std::fs::remove_dir_all(dir).unwrap();
    }
    /// Retry observations consume no drift attempts; ten external corrections survive reopening.
    #[test]
    fn always_cap_and_pending_retry() {
        let (dir, mut s, p) = fixture();
        let rule = AffinityDemand::Always(&[(0, 3)]);
        for _ in 0..12 {
            assert_eq!(
                s.reconcile(1000, p, &threads(ONLINE), rule, ONLINE)
                    .unwrap()
                    .len(),
                1
            );
        }
        for attempt in 0..10 {
            assert!(s
                .reconcile(1000, p, &threads(&[(0, 3)]), rule, ONLINE)
                .unwrap()
                .is_empty());
            assert_eq!(
                s.reconcile(1000, p, &threads(ONLINE), rule, ONLINE)
                    .unwrap()
                    .len(),
                1
            );
            assert_eq!(s.state.records[0].attempts, attempt + 1);
            s = AffinityLedger::open(s.path.clone(), "boot-a").unwrap();
        }
        s.reconcile(1000, p, &threads(&[(0, 3)]), rule, ONLINE)
            .unwrap();
        assert!(s
            .reconcile(1000, p, &threads(ONLINE), rule, ONLINE)
            .unwrap()
            .is_empty());
        assert!(s.state.records[0].suppressed);
        std::fs::remove_dir_all(dir).unwrap();
    }
    /// Owned edits keep the full original through restart, offline restoration and CPU return.
    #[test]
    fn restart_edit_hotplug_restore() {
        let (dir, mut s, p) = fixture();
        s.reconcile(
            1000,
            p,
            &threads(ONLINE),
            AffinityDemand::Always(&[(0, 3)]),
            ONLINE,
        )
        .unwrap();
        let mut s = AffinityLedger::open(s.path.clone(), "boot-a").unwrap();
        s.reconcile(
            1000,
            p,
            &threads(&[(0, 3)]),
            AffinityDemand::Default(&[(0, 1)]),
            ONLINE,
        )
        .unwrap();
        assert_eq!(s.state.records[0].original, ONLINE);
        assert_eq!(
            s.reconcile(
                1000,
                p,
                &threads(&[(0, 1)]),
                AffinityDemand::Absent,
                &[(0, 3)]
            )
            .unwrap()[0]
                .target,
            vec![(0, 3)]
        );
        assert!(s
            .reconcile(
                1000,
                p,
                &threads(&[(0, 3)]),
                AffinityDemand::Absent,
                &[(0, 3)]
            )
            .unwrap()
            .is_empty());
        assert!(!s.processes().is_empty());
        assert_eq!(
            s.reconcile(1000, p, &threads(&[(0, 3)]), AffinityDemand::Absent, ONLINE)
                .unwrap()[0]
                .target,
            ONLINE
        );
        s.reconcile(1000, p, &threads(ONLINE), AffinityDemand::Absent, ONLINE)
            .unwrap();
        assert!(s.processes().is_empty());
        std::fs::remove_dir_all(dir).unwrap();
    }
    /// Default game deferral suspends writes and restoration, but explicit Always withdrawal restores.
    #[test]
    fn game_deferral() {
        let (dir, mut s, p) = fixture();
        s.reconcile(
            1000,
            p,
            &threads(ONLINE),
            AffinityDemand::Default(&[(0, 3)]),
            ONLINE,
        )
        .unwrap();
        assert!(s
            .reconcile(
                1000,
                p,
                &threads(&[(0, 3)]),
                AffinityDemand::DeferredDefault,
                ONLINE
            )
            .unwrap()
            .is_empty());
        s.relinquish(1000, p).unwrap();
        s.reconcile(
            1000,
            p,
            &threads(ONLINE),
            AffinityDemand::Always(&[(0, 3)]),
            ONLINE,
        )
        .unwrap();
        assert_eq!(
            s.reconcile(
                1000,
                p,
                &threads(&[(0, 3)]),
                AffinityDemand::DeferredDefault,
                &[(0, 5)]
            )
            .unwrap()[0]
                .target,
            vec![(0, 5)]
        );
        assert!(s
            .reconcile(
                1000,
                p,
                &threads(&[(0, 5)]),
                AffinityDemand::DeferredDefault,
                &[(0, 5)]
            )
            .unwrap()
            .is_empty());
        assert_eq!(
            s.reconcile(
                1000,
                p,
                &threads(&[(0, 5)]),
                AffinityDemand::DeferredDefault,
                ONLINE
            )
            .unwrap()[0]
                .target,
            ONLINE
        );
        std::fs::remove_dir_all(dir).unwrap();
    }
    /// Raw proc masks and online syscall masks can differ without external drift.
    #[test]
    fn hotplug_roundtrip_preserves_raw_ownership() {
        for default in [false, true] {
            let (directory, mut ledger, leader) = fixture();
            let online = [(0, 7)];
            let original = [(0, 7)];
            let boundary = [(0, 3)];
            let demand = if default {
                AffinityDemand::Default(&boundary)
            } else {
                AffinityDemand::Always(&boundary)
            };
            let writes = ledger
                .reconcile(1000, leader, &threads(&original), demand, &online)
                .unwrap();
            assert_eq!(writes[0].target, boundary);
            assert!(ledger
                .reconcile(1000, leader, &threads(&boundary), demand, &online)
                .unwrap()
                .is_empty());
            let offline = [(0, 2), (4, 7)];
            assert!(ledger
                .reconcile(1000, leader, &threads(&boundary), demand, &offline)
                .unwrap()
                .is_empty());
            assert!(ledger
                .reconcile(1000, leader, &threads(&[(0, 2)]), demand, &offline)
                .unwrap()
                .is_empty());
            drop(ledger);
            let mut ledger =
                AffinityLedger::open(directory.join("affinity.json"), "boot-a").unwrap();
            assert!(ledger
                .reconcile(1000, leader, &threads(&boundary), demand, &online)
                .unwrap()
                .is_empty());
            let writes = ledger
                .reconcile(
                    1000,
                    leader,
                    &threads(&boundary),
                    AffinityDemand::Absent,
                    &online,
                )
                .unwrap();
            assert_eq!(writes[0].target, original);
            std::fs::remove_dir_all(directory).unwrap();
        }
    }

    /// Offline-only rules defer before interpreting drift and preserve prior ownership.
    #[test]
    fn offline_only_rule_retains_ownership() {
        let (dir, mut s, p) = fixture();
        let rule = AffinityDemand::Always(&[(4, 7)]);
        s.reconcile(1000, p, &threads(ONLINE), rule, ONLINE)
            .unwrap();
        s.reconcile(1000, p, &threads(&[(4, 7)]), rule, ONLINE)
            .unwrap();
        let owned = s.state.clone();
        assert!(s
            .reconcile(1000, p, &threads(&[(0, 1)]), rule, &[(0, 3)])
            .unwrap()
            .is_empty());
        assert!(s.state == owned);
        assert_eq!(
            s.reconcile(1000, p, &threads(&[(4, 7)]), AffinityDemand::Absent, ONLINE)
                .unwrap()[0]
                .target,
            ONLINE
        );
        std::fs::remove_dir_all(dir).unwrap();
    }
    /// Failed persistence exposes no dispatch intent; ambiguous publication freezes subsequent mutations.
    #[test]
    fn failed_save_and_freeze() {
        let (dir, mut s, p) = fixture();
        s.path = dir.join("missing").join("affinity.json");
        assert!(s
            .reconcile(
                1000,
                p,
                &threads(ONLINE),
                AffinityDemand::Default(&[(0, 3)]),
                ONLINE
            )
            .is_err());
        assert!(s.state.records.is_empty());
        s.path = dir.join("affinity.json");
        s.reconcile(
            1000,
            p,
            &threads(ONLINE),
            AffinityDemand::Default(&[(0, 3)]),
            ONLINE,
        )
        .unwrap();
        let mut next = s.state.clone();
        next.records.clear();
        assert!(s
            .commit_with(next, |_, _| Err((io::Error::other("sync failed"), true)))
            .is_err());
        assert!(s.relinquish(1000, p).is_err());
        std::fs::remove_dir_all(dir).unwrap();
    }
}
