//! Durable per-thread nice baselines and conditional transitions for PLL-STATUS-001.
//!
//! The caller supplies owner-verified thread observations. Reconciliation persists original,
//! expected, and target values before returning writes; pending writes remain retryable, observed
//! third-party changes rebase the active rule, and ten corrections suppress an unchanged rule.
//! Removing a rule restores only values that still match owned intent. The shared journal owns boot
//! and identity validation, atomic replacement, and uncertain-save handling.
use crate::probalance::{ProBalanceStatus, TemporaryNiceAdjustment};
use crate::process_nice::{ConditionalNiceWrite, MAX_CONDITIONAL_NICE_WRITES};
use crate::process_policy::NicePolicy;
use crate::process_sampler::{OwnedThreads, ProcessIdentity};
use crate::thread_journal::{identity, owner, ThreadJournal, ThreadRecord};
use serde::{Deserialize, Serialize};
use std::collections::{HashMap, HashSet};
use std::io;
use std::path::PathBuf;

const MAX_DRIFT_CORRECTIONS: u8 = 10;

/// One field's baseline, pending transition and bounded external-drift history.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
struct Record {
    uid: u32,
    leader: ProcessIdentity,
    thread: ProcessIdentity,
    original: i32,
    expected: i32,
    target: i32,
    rule: Option<NicePolicy>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    adjustment: Option<TemporaryNiceAdjustment>,
    /// Corroborated temporary target while its replacement is still pending.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    recovery_from: Option<i32>,
    attempts: u8,
    confirmed: bool,
    suppressed: bool,
}

impl ThreadRecord for Record {
    fn owner(&self) -> (u32, ProcessIdentity) {
        (self.uid, self.leader)
    }

    fn thread(&self) -> ProcessIdentity {
        self.thread
    }

    fn valid(&self) -> bool {
        nice(self.original)
            && nice(self.expected)
            && nice(self.target)
            && self.rule.as_ref().is_none_or(valid_policy)
            && self.adjustment.is_none_or(TemporaryNiceAdjustment::valid)
            && self.recovery_from.is_none_or(nice)
            && self.target == effective_target(self.rule.as_ref(), self.adjustment, self.original)
            && self.attempts <= MAX_DRIFT_CORRECTIONS
            && (!self.confirmed || self.expected == self.target)
            && (!self.suppressed || self.rule.is_some() || self.adjustment.is_some())
    }
}

/// Nice-specific transitions sharing boot-local persistence and lifetime cleanup.
pub struct NicePolicyLedger {
    journal: ThreadJournal<Record>,
}

impl NicePolicyLedger {
    /// Load baselines and pending writes for the selected boot.
    pub fn open(path: PathBuf, boot: &str) -> io::Result<Self> {
        Ok(Self {
            journal: ThreadJournal::open(path, boot, "nice-policy")?,
        })
    }

    /// Return process lifetimes with recovery or drift-suppression state.
    pub fn processes(&self) -> Vec<(u32, ProcessIdentity)> {
        self.journal.processes()
    }

    /// Project PLL-STATUS-001 leader status in one journal pass from exact owner/lifetime observations.
    /// Uncertain persistence, external values, suppressed rows, and untouched apply intents stay absent.
    pub fn observed_statuses(
        &self,
        observations: &HashMap<(u32, ProcessIdentity), i32>,
    ) -> HashMap<(u32, ProcessIdentity), ProBalanceStatus> {
        if self.journal.check_writable().is_err() {
            return HashMap::new();
        }
        self.journal
            .state
            .records
            .iter()
            .filter_map(|row| {
                if row.thread != row.leader || row.suppressed {
                    return None;
                }
                let scope = row.owner();
                let actual = *observations.get(&scope)?;
                let underlying = effective_target(row.rule.as_ref(), None, row.original);
                let status = if row.adjustment.is_some()
                    && row.target > underlying
                    && actual == row.target
                {
                    ProBalanceStatus::Throttled
                } else if row.adjustment.is_none()
                    && row.recovery_from == Some(actual)
                    && row.expected == actual
                    && actual != row.target
                {
                    ProBalanceStatus::Restoring
                } else {
                    return None;
                };
                Some((scope, status))
            })
            .collect()
    }

    /// Relinquish all nice baselines for an authenticated manual takeover.
    pub fn relinquish(&mut self, uid: u32, leader: ProcessIdentity) -> io::Result<()> {
        self.journal.relinquish(uid, leader)
    }

    /// Retain recovery while the caller can still establish a possibly-live process lifetime.
    pub fn retain_processes(
        &mut self,
        keep: impl FnMut(u32, ProcessIdentity) -> bool,
    ) -> io::Result<()> {
        self.journal.retain_processes(keep)
    }

    /// Check a bounded page of exact thread lifetimes without inferring absence from partial scans.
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

    /// Save conditional writes from observed values and the current absolute or offset rule.
    ///
    /// Pending expected values retry without increasing drift counts. Observed targets confirm
    /// prior writes. Genuine external values rebase active rules; ten corrections release the
    /// unchanged rule. Removing a rule restores only a value still described by its owned intent.
    pub fn reconcile(
        &mut self,
        uid: u32,
        leader: ProcessIdentity,
        threads: &OwnedThreads,
        desired: Option<&NicePolicy>,
    ) -> io::Result<Vec<ConditionalNiceWrite>> {
        self.reconcile_with_adjustment(uid, leader, threads, desired, None)
    }

    /// Compose PLL-STATUS-001 temporary demand over the current saved rule and one baseline.
    /// Pending recovery remains journaled across denied helper writes and daemon restarts.
    pub fn reconcile_with_adjustment(
        &mut self,
        uid: u32,
        leader: ProcessIdentity,
        threads: &OwnedThreads,
        desired: Option<&NicePolicy>,
        adjustment: Option<TemporaryNiceAdjustment>,
    ) -> io::Result<Vec<ConditionalNiceWrite>> {
        self.journal.check_writable()?;
        validate_observations(uid, leader, threads, desired)?;
        if adjustment.is_some_and(|value| !value.valid()) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "invalid temporary nice adjustment",
            ));
        }
        let mut next = self.journal.state.clone();
        let observed: HashSet<_> = threads
            .observations
            .iter()
            .map(|row| row.identity)
            .collect();
        if threads.complete {
            next.records
                .retain(|row| row.owner() != (uid, leader) || observed.contains(&row.thread));
        }
        // Infer only from preexisting ownership, so new untouched rows cannot bootstrap each other.
        let inherited =
            inherited_baselines(&next.records, uid, leader, desired, adjustment, threads);
        let mut owned = HashMap::new();
        next.records.retain(|row| {
            if row.owner() == (uid, leader) {
                owned.insert(row.thread, row.clone());
                false
            } else {
                true
            }
        });
        let mut writes = Vec::new();
        for observation in &threads.observations {
            let actual = observation.nice;
            let mut record = owned.remove(&observation.identity);
            if record.is_none() {
                if let Some((values, temporary)) = inherited.get(&actual) {
                    if values.len() != 1 {
                        continue;
                    }
                    let original = *values.iter().next().unwrap();
                    record = Some(Record {
                        uid,
                        leader,
                        thread: observation.identity,
                        original,
                        expected: actual,
                        target: original,
                        rule: None,
                        adjustment: None,
                        recovery_from: temporary.then_some(actual),
                        attempts: 0,
                        confirmed: false,
                        suppressed: false,
                    });
                }
            }
            let rule_changed = record
                .as_ref()
                .is_some_and(|row| row.rule.as_ref() != desired);
            let mut drift = false;
            if let Some(row) = &mut record {
                if row.suppressed {
                    if !rule_changed {
                        if desired.is_some() || adjustment.is_some() {
                            next.records.push(row.clone());
                        }
                        continue;
                    }
                    // An edited suppressed saved rule acquires a fresh observed baseline.
                    record = None;
                } else if actual == row.target {
                    row.recovery_from = row.adjustment.map(|_| actual);
                    row.confirmed = true;
                    row.expected = actual;
                } else if actual != row.expected || row.confirmed {
                    drift = true;
                }
            }
            if desired.is_none() && adjustment.is_none() {
                let Some(row) = record else { continue };
                if actual == row.original || drift {
                    continue;
                }
                if writes.len() == MAX_CONDITIONAL_NICE_WRITES {
                    next.records.push(row);
                    continue;
                }
                let mut row = row;
                row.expected = actual;
                row.target = row.original;
                row.rule = None;
                row.adjustment = None;
                row.confirmed = false;
                writes.push(write(&row));
                next.records.push(row);
                continue;
            }

            if drift {
                let row = record.as_mut().unwrap();
                if !rule_changed && row.attempts >= MAX_DRIFT_CORRECTIONS {
                    row.suppressed = true;
                    next.records.push(row.clone());
                    continue;
                }
                // Returning to the recorded baseline is drift, but carries no new baseline.
                if actual != row.original {
                    row.original = actual;
                }
            }
            let original = match &record {
                Some(row) => row.original,
                None => actual,
            };
            let target = effective_target(desired, adjustment, original);
            if actual != target && writes.len() == MAX_CONDITIONAL_NICE_WRITES {
                if let Some(row) = record {
                    next.records.push(row);
                }
                continue;
            }
            let mut row = record.unwrap_or(Record {
                uid,
                leader,
                thread: observation.identity,
                original,
                expected: actual,
                target,
                rule: desired.cloned(),
                adjustment,
                recovery_from: None,
                attempts: 0,
                confirmed: false,
                suppressed: false,
            });
            if rule_changed {
                row.attempts = 0;
            }
            if drift && !rule_changed && actual != target {
                row.attempts += 1;
            }
            row.expected = actual;
            row.target = target;
            row.rule = desired.cloned();
            row.adjustment = adjustment;
            row.confirmed = actual == target;
            if actual != target {
                writes.push(write(&row));
            }
            next.records.push(row);
        }
        next.records.extend(owned.into_values());
        self.journal.commit(next)?;
        Ok(writes)
    }
}

/// Describe one persisted transition for the credential-dropped helper.
fn write(record: &Record) -> ConditionalNiceWrite {
    ConditionalNiceWrite {
        thread: record.thread,
        original: record.original,
        expected: record.expected,
        target: record.target,
    }
}

/// Collect same-rule baselines that could explain inherited applied offset targets.
fn inherited_baselines(
    records: &[Record],
    uid: u32,
    leader: ProcessIdentity,
    desired: Option<&NicePolicy>,
    adjustment: Option<TemporaryNiceAdjustment>,
    threads: &OwnedThreads,
) -> HashMap<i32, (HashSet<i32>, bool)> {
    let mut inherited: HashMap<i32, (HashSet<i32>, bool)> = HashMap::new();
    let observed: HashMap<_, _> = threads
        .observations
        .iter()
        .map(|row| (row.identity, row.nice))
        .collect();
    for record in records {
        if record.owner() == (uid, leader)
            && !record.suppressed
            && (record.adjustment.is_some()
                || record.recovery_from.is_some()
                || (matches!(desired, Some(NicePolicy::Offset { .. }))
                    && record.rule.as_ref() == desired
                    && record.adjustment == adjustment))
            && (record.confirmed
                || observed.get(&record.thread) == Some(&record.target)
                || record
                    .recovery_from
                    .is_some_and(|value| observed.get(&record.thread) == Some(&value)))
        {
            let inherited_value = record
                .recovery_from
                .filter(|value| observed.get(&record.thread) == Some(value))
                .unwrap_or(record.target);
            let (originals, temporary) = inherited.entry(inherited_value).or_default();
            originals.insert(record.original);
            *temporary |= record.adjustment.is_some() || record.recovery_from.is_some();
        }
    }
    inherited
}

/// Validate observed identities and values before any recovery transition.
fn validate_observations(
    uid: u32,
    leader: ProcessIdentity,
    threads: &OwnedThreads,
    desired: Option<&NicePolicy>,
) -> io::Result<()> {
    let mut tids = HashSet::new();
    if !owner(uid)
        || !identity(leader)
        || desired.is_some_and(|rule| !valid_policy(rule))
        || threads.observations.iter().any(|row| {
            !identity(row.identity)
                || !nice(row.nice)
                || !tids.insert(row.identity.pid)
                || (row.identity.pid == leader.pid && row.identity != leader)
        })
    {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid nice policy observation",
        ));
    }
    Ok(())
}

fn nice(value: i32) -> bool {
    (-20..=19).contains(&value)
}

/// Validate Linux nice bounds and ordered offset clamp parameters.
fn valid_policy(policy: &NicePolicy) -> bool {
    match policy {
        NicePolicy::Absolute { value } => nice(*value),
        NicePolicy::Offset { floor, ceiling, .. } => {
            nice(*floor) && nice(*ceiling) && floor <= ceiling
        }
    }
}

/// Compose the optional temporary cap over the underlying saved target (PLL-STATUS-001).
fn effective_target(
    rule: Option<&NicePolicy>,
    adjustment: Option<TemporaryNiceAdjustment>,
    original: i32,
) -> i32 {
    let base = rule.map_or(original, |rule| target(rule, original));
    adjustment.map_or(base, |value| value.target(base))
}

/// Offset arithmetic saturates before the configured Linux bounds are applied.
fn target(policy: &NicePolicy, original: i32) -> i32 {
    match policy {
        NicePolicy::Absolute { value } => *value,
        NicePolicy::Offset {
            offset,
            floor,
            ceiling,
        } => original.saturating_add(*offset).clamp(*floor, *ceiling),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::process_sampler::ThreadObservation;
    use std::sync::atomic::{AtomicUsize, Ordering};
    static NEXT: AtomicUsize = AtomicUsize::new(0);

    struct Fixture {
        directory: PathBuf,
        leader: ProcessIdentity,
        ledger: NicePolicyLedger,
    }

    impl Fixture {
        fn new() -> Self {
            let directory = std::env::temp_dir().join(format!(
                "pll-nice-{}-{}",
                std::process::id(),
                NEXT.fetch_add(1, Ordering::Relaxed)
            ));
            std::fs::create_dir(&directory).unwrap();
            Self {
                ledger: NicePolicyLedger::open(directory.join("nice.json"), "boot-a").unwrap(),
                directory,
                leader: ProcessIdentity {
                    pid: 11,
                    start_time_ticks: 100,
                },
            }
        }

        fn reconcile(
            &mut self,
            values: &[i32],
            rule: Option<&NicePolicy>,
        ) -> Vec<ConditionalNiceWrite> {
            self.ledger
                .reconcile(1000, self.leader, &threads(values, true), rule)
                .unwrap()
        }

        fn reopen(&mut self) {
            self.ledger =
                NicePolicyLedger::open(self.directory.join("nice.json"), "boot-a").unwrap();
        }
    }

    impl Drop for Fixture {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.directory);
        }
    }

    fn threads(values: &[i32], complete: bool) -> OwnedThreads {
        OwnedThreads {
            complete,
            observations: values
                .iter()
                .enumerate()
                .map(|(index, &nice)| ThreadObservation {
                    identity: ProcessIdentity {
                        pid: 11 + index as u32,
                        start_time_ticks: 100 + index as u64,
                    },
                    nice,
                    affinity: None,
                    ionice: None,
                })
                .collect(),
        }
    }

    fn offset(value: i32) -> NicePolicy {
        NicePolicy::Offset {
            offset: value,
            floor: -20,
            ceiling: 19,
        }
    }

    /// Observed leader values corroborate applied targets; denied and foreign scopes stay absent.
    #[test]
    fn probalance_status_requires_owned_observed_leader_target() {
        let mut f = Fixture::new();
        let overlay = Some(TemporaryNiceAdjustment {
            adjustment: 10,
            floor: 15,
        });
        f.ledger
            .reconcile_with_adjustment(1000, f.leader, &threads(&[0, 0], true), None, overlay)
            .unwrap();
        let status = |f: &Fixture, uid, leader, value| {
            f.ledger
                .observed_statuses(&HashMap::from([((uid, leader), value)]))
                .get(&(uid, leader))
                .copied()
        };
        // The helper has only a pending intent; the leader observation still shows no adjustment.
        assert_eq!(status(&f, 1000, f.leader, 0), None);
        assert_eq!(status(&f, 1000, f.leader, 7), None);
        assert_eq!(status(&f, 1001, f.leader, 10), None);
        let replacement = ProcessIdentity {
            start_time_ticks: 999,
            ..f.leader
        };
        assert_eq!(status(&f, 1000, replacement, 10), None);
        let worker = ProcessIdentity {
            pid: 12,
            start_time_ticks: 101,
        };
        assert_eq!(status(&f, 1000, worker, 10), None);
        // A fresh exact leader observation is sufficient corroboration, even before its next page.
        assert_eq!(
            status(&f, 1000, f.leader, 10),
            Some(ProBalanceStatus::Throttled)
        );
        f.ledger.journal.state.records[0].suppressed = true;
        assert_eq!(status(&f, 1000, f.leader, 10), None);
        f.ledger.journal.state.records[0].suppressed = false;
        f.ledger.journal.uncertain = true;
        assert_eq!(status(&f, 1000, f.leader, 10), None);
    }

    /// Corroborated held values report restoration until the underlying target is observed.
    #[test]
    fn probalance_status_reports_pending_release_and_reopen_without_claiming_demand() {
        let mut f = Fixture::new();
        let overlay = Some(TemporaryNiceAdjustment {
            adjustment: 10,
            floor: 15,
        });
        f.ledger
            .reconcile_with_adjustment(1000, f.leader, &threads(&[0], true), None, overlay)
            .unwrap();
        f.ledger
            .reconcile_with_adjustment(1000, f.leader, &threads(&[10], true), None, overlay)
            .unwrap();
        f.reconcile(&[10], Some(&offset(3)));
        f.reopen();
        let statuses = |f: &Fixture, value| {
            f.ledger
                .observed_statuses(&HashMap::from([((1000, f.leader), value)]))
        };
        assert_eq!(
            statuses(&f, 10).get(&(1000, f.leader)),
            Some(&ProBalanceStatus::Restoring)
        );
        assert!(statuses(&f, 3).is_empty());
        assert!(statuses(&f, 7).is_empty());
        f.reconcile(&[3], Some(&offset(3)));
        assert!(statuses(&f, 3).is_empty());
        f.ledger.relinquish(1000, f.leader).unwrap();
        f.ledger
            .reconcile_with_adjustment(1000, f.leader, &threads(&[19], true), None, overlay)
            .unwrap();
        assert!(statuses(&f, 19).is_empty());
        assert_eq!(
            serde_json::to_value(ProBalanceStatus::Throttled).unwrap(),
            "throttled"
        );
        assert_eq!(
            serde_json::to_value(ProBalanceStatus::Restoring).unwrap(),
            "restoring"
        );
    }

    /// Overlay edits and denied recovery preserve a single original through restart.
    #[test]
    fn temporary_adjustment_composes_and_retries_current_saved_target() {
        let mut f = Fixture::new();
        let overlay = Some(TemporaryNiceAdjustment {
            adjustment: 10,
            floor: 15,
        });
        let apply = |f: &mut Fixture, values: &[i32], rule: Option<&NicePolicy>, adj| {
            f.ledger
                .reconcile_with_adjustment(1000, f.leader, &threads(values, true), rule, adj)
                .unwrap()
        };
        assert_eq!(
            apply(&mut f, &[0, 19], Some(&offset(3)), overlay)
                .iter()
                .map(|w| w.target)
                .collect::<Vec<_>>(),
            [13]
        );
        assert!(apply(&mut f, &[13, 19], Some(&offset(3)), overlay).is_empty());
        // Fresh restart has no runtime timer demand; a changed saved rule wins recovery.
        f.reopen();
        let writes = apply(&mut f, &[13, 19], Some(&offset(4)), None);
        assert_eq!(
            (writes[0].original, writes[0].expected, writes[0].target),
            (0, 13, 4)
        );
        f.reopen();
        assert_eq!(
            apply(&mut f, &[13, 19], Some(&offset(4)), None)[0].target,
            4
        );
        assert!(apply(&mut f, &[4, 19], Some(&offset(4)), None).is_empty());
        assert_eq!(apply(&mut f, &[4, 19], None, None)[0].target, 0);
    }

    /// Corroborated overlay targets carry unique originals across cooldown and rule edits.
    #[test]
    fn inherited_overlay_recovery_and_ambiguity_survive_restart() {
        let mut f = Fixture::new();
        let overlay = Some(TemporaryNiceAdjustment {
            adjustment: 10,
            floor: 15,
        });
        f.ledger
            .reconcile_with_adjustment(1000, f.leader, &threads(&[0], true), None, overlay)
            .unwrap();
        f.ledger
            .reconcile_with_adjustment(1000, f.leader, &threads(&[10], true), None, overlay)
            .unwrap();
        f.reopen();
        let writes = f.reconcile(&[10, 10], None);
        assert_eq!(
            writes
                .iter()
                .map(|w| (w.original, w.target))
                .collect::<Vec<_>>(),
            [(0, 0), (0, 0)]
        );
        f.reopen();
        assert_eq!(f.reconcile(&[10, 10, 10], None).len(), 3);
        assert!(f.reconcile(&[0, 0, 0], None).is_empty());
        f.ledger
            .reconcile_with_adjustment(1000, f.leader, &threads(&[5, 7], true), None, overlay)
            .unwrap();
        f.ledger
            .reconcile_with_adjustment(1000, f.leader, &threads(&[15, 15], true), None, overlay)
            .unwrap();
        let writes = f.reconcile(&[15, 15, 15], Some(&NicePolicy::Absolute { value: 2 }));
        assert_eq!(writes.len(), 2);
        assert_eq!(f.ledger.journal.state.records.len(), 2);
    }

    /// Saved suppression survives temporary churn; editing the saved rule starts from actual.
    #[test]
    fn overlay_churn_preserves_saved_drift_suppression_and_edit_rebases() {
        let mut f = Fixture::new();
        let saved = NicePolicy::Absolute { value: 4 };
        let overlay = Some(TemporaryNiceAdjustment {
            adjustment: 10,
            floor: 15,
        });
        f.reconcile(&[0], Some(&saved));
        f.reconcile(&[4], Some(&saved));
        for _ in 0..MAX_DRIFT_CORRECTIONS {
            f.reconcile(&[1], Some(&saved));
            f.reconcile(&[4], Some(&saved));
        }
        assert!(f.reconcile(&[7], Some(&saved)).is_empty());
        assert!(f.ledger.journal.state.records[0].suppressed);
        for adjustment in [
            overlay,
            None,
            Some(TemporaryNiceAdjustment {
                adjustment: 3,
                floor: 19,
            }),
        ] {
            assert!(f
                .ledger
                .reconcile_with_adjustment(
                    1000,
                    f.leader,
                    &threads(&[7], true),
                    Some(&saved),
                    adjustment
                )
                .unwrap()
                .is_empty());
            f.reopen();
            assert!(f.ledger.journal.state.records[0].suppressed);
        }
        let writes = f
            .ledger
            .reconcile_with_adjustment(
                1000,
                f.leader,
                &threads(&[7], true),
                Some(&offset(2)),
                overlay,
            )
            .unwrap();
        assert_eq!((writes[0].original, writes[0].target), (7, 15));
        f.reopen();
        f.ledger
            .reconcile_with_adjustment(
                1000,
                f.leader,
                &threads(&[15], true),
                Some(&offset(2)),
                overlay,
            )
            .unwrap();
        assert_eq!(f.reconcile(&[15], None)[0].target, 7);
    }

    /// Optional overlay fields keep old journals readable and exact lifetimes isolated.
    #[test]
    fn old_journal_without_overlay_and_reused_thread_are_compatible() {
        let mut f = Fixture::new();
        f.reconcile(&[0], Some(&offset(3)));
        let raw = std::fs::read_to_string(f.directory.join("nice.json")).unwrap();
        assert!(!raw.contains("adjustment"));
        f.reopen();
        let mut new_threads = threads(&[3], true);
        new_threads.observations[0].identity.start_time_ticks += 1;
        let leader = new_threads.observations[0].identity;
        assert!(f
            .ledger
            .reconcile(1000, leader, &new_threads, None)
            .unwrap()
            .is_empty());
        assert_eq!(f.ledger.processes(), [(1000, f.leader)]);
    }

    #[test]
    fn offset_restart_edit_and_restore_keep_distinct_originals() {
        let mut fixture = Fixture::new();
        let writes = fixture.reconcile(&[0, 5], Some(&offset(3)));
        assert_eq!(
            writes.iter().map(|write| write.target).collect::<Vec<_>>(),
            [3, 8]
        );
        fixture.reopen();
        assert!(fixture.reconcile(&[3, 8], Some(&offset(3))).is_empty());
        let writes = fixture.reconcile(&[3, 8], Some(&offset(4)));
        assert_eq!(
            writes.iter().map(|write| write.target).collect::<Vec<_>>(),
            [4, 9]
        );
        fixture.reopen();
        let restore = fixture.reconcile(&[4, 9], None);
        assert_eq!(
            restore.iter().map(|write| write.target).collect::<Vec<_>>(),
            [0, 5]
        );
        assert!(fixture.reconcile(&[0, 5], None).is_empty());
        assert!(fixture.ledger.processes().is_empty());
    }

    #[test]
    fn pending_retry_and_external_rebase_are_distinct() {
        let mut fixture = Fixture::new();
        fixture.reconcile(&[0], Some(&offset(3)));
        assert_eq!(fixture.reconcile(&[0], Some(&offset(3)))[0].target, 3);
        assert_eq!(fixture.ledger.journal.state.records[0].attempts, 0);
        fixture.reconcile(&[3], Some(&offset(3)));
        let correction = fixture.reconcile(&[5], Some(&offset(3)));
        assert_eq!(
            (
                correction[0].original,
                correction[0].expected,
                correction[0].target
            ),
            (5, 5, 8)
        );
        assert_eq!(fixture.ledger.journal.state.records[0].attempts, 1);
        fixture.reconcile(&[8], Some(&offset(3)));
        assert_eq!(fixture.reconcile(&[8], None)[0].target, 5);
    }

    #[test]
    fn inherited_offset_targets_use_unique_same_process_baseline() {
        let mut fixture = Fixture::new();
        fixture.reconcile(&[0], Some(&offset(3)));
        fixture.reconcile(&[3], Some(&offset(3)));
        assert!(fixture.reconcile(&[3, 3], Some(&offset(3))).is_empty());
        fixture.reopen();
        let restore = fixture.reconcile(&[3, 3], None);
        assert_eq!(
            restore.iter().map(|write| write.target).collect::<Vec<_>>(),
            [0, 0]
        );
    }

    #[test]
    fn denied_pending_intent_cannot_supply_an_inherited_baseline() {
        let mut fixture = Fixture::new();
        fixture.reconcile(&[0], Some(&offset(3)));
        let writes = fixture.reconcile(&[0, 3], Some(&offset(3)));
        assert_eq!(writes.len(), 2);
        assert_eq!((writes[1].original, writes[1].target), (3, 6));
        fixture.ledger.relinquish(1000, fixture.leader).unwrap();
        fixture.reconcile(&[0], Some(&offset(3)));
        let mut unseen_parent = threads(&[3], false);
        unseen_parent.observations[0].identity = ProcessIdentity {
            pid: 12,
            start_time_ticks: 101,
        };
        let writes = fixture
            .ledger
            .reconcile(1000, fixture.leader, &unseen_parent, Some(&offset(3)))
            .unwrap();
        assert_eq!((writes[0].original, writes[0].target), (3, 6));
    }

    #[test]
    fn ambiguous_inherited_baseline_waits_instead_of_compounding() {
        let mut fixture = Fixture::new();
        fixture.reconcile(&[15, 17], Some(&offset(10)));
        fixture.reconcile(&[19, 19], Some(&offset(10)));
        assert!(fixture
            .reconcile(&[19, 19, 19], Some(&offset(10)))
            .is_empty());
        assert_eq!(fixture.ledger.journal.state.records.len(), 2);
    }

    #[test]
    fn correction_cap_persists_and_relevant_rule_edit_releases_it() {
        let mut fixture = Fixture::new();
        let rule = NicePolicy::Absolute { value: 10 };
        fixture.reconcile(&[0], Some(&rule));
        fixture.reconcile(&[10], Some(&rule));
        for _ in 0..MAX_DRIFT_CORRECTIONS {
            assert_eq!(fixture.reconcile(&[0], Some(&rule)).len(), 1);
            fixture.reconcile(&[10], Some(&rule));
        }
        fixture.reopen();
        assert!(fixture.reconcile(&[0], Some(&rule)).is_empty());
        assert!(fixture.ledger.journal.state.records[0].suppressed);
        assert_eq!(
            fixture.reconcile(&[0], Some(&NicePolicy::Absolute { value: 11 }))[0].target,
            11
        );
        fixture.ledger.relinquish(1000, fixture.leader).unwrap();
        assert!(fixture.ledger.processes().is_empty());
    }

    #[test]
    fn withdrawal_preserves_external_value_and_unknown_thread_debt() {
        let mut fixture = Fixture::new();
        let rule = NicePolicy::Absolute { value: 10 };
        fixture.reconcile(&[0, 5], Some(&rule));
        fixture.reconcile(&[10, 10], Some(&rule));
        let missing = threads(&[], false);
        assert!(fixture
            .ledger
            .reconcile(1000, fixture.leader, &missing, None)
            .unwrap()
            .is_empty());
        assert_eq!(fixture.ledger.journal.state.records.len(), 2);
        assert!(fixture.reconcile(&[6, 7], None).is_empty());
        assert!(fixture.ledger.processes().is_empty());
    }

    #[test]
    fn failed_persistence_prevents_dispatch_and_uncertainty_freezes() {
        let mut fixture = Fixture::new();
        fixture.ledger.journal.path = fixture.directory.join("missing").join("nice.json");
        assert!(fixture
            .ledger
            .reconcile(1000, fixture.leader, &threads(&[0], true), Some(&offset(3)))
            .is_err());
        assert!(fixture.ledger.processes().is_empty());
        fixture.ledger.journal.path = fixture.directory.join("nice.json");
        fixture.reconcile(&[0], Some(&offset(3)));
        let mut successor = fixture.ledger.journal.state.clone();
        successor.records.clear();
        assert!(fixture
            .ledger
            .journal
            .commit_with(successor, |_, _| Err((io::Error::other("dir sync"), true)))
            .is_err());
        assert!(fixture
            .ledger
            .reconcile(1000, fixture.leader, &threads(&[3], true), None)
            .is_err());
        fixture.reopen();
        assert_eq!(fixture.reconcile(&[3], None)[0].target, 0);
    }

    #[test]
    fn bounded_batch_and_saturating_targets_preserve_linux_ranges() {
        assert_eq!(target(&offset(i32::MAX), 19), 19);
        assert_eq!(target(&offset(i32::MIN), -20), -20);
        let mut fixture = Fixture::new();
        let rows = vec![0; MAX_CONDITIONAL_NICE_WRITES + 2];
        assert_eq!(
            fixture.reconcile(&rows, Some(&offset(3))).len(),
            MAX_CONDITIONAL_NICE_WRITES
        );
        assert_eq!(
            fixture.ledger.journal.state.records.len(),
            MAX_CONDITIONAL_NICE_WRITES
        );
    }
}
