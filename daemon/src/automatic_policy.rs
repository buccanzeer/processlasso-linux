//! Reconcile automatic process fields from one bounded observation page per scheduler pass.
//!
//! The runtime owns ordering and provides one process sample plus verified Game Mode evidence.
//! Each field keeps an independent private journal and sends typed writes through the same
//! credential-dropped helper. One bounded thread page is shared by affinity, I/O, and nice
//! reconciliation; a field's recovery failure leaves the other fields available.
//!
//! # Boundaries
//!
//! Each pass selects at most one enrolled process lifetime, obtains one targeted thread page, and
//! commits field intents before submitting helper batches. This module owns fair process/page
//! progress and reads the online CPU list; it does not sample the full process table or write kernel
//! policy directly.

use crate::process_control::ProcessControls;
use processlasso_daemon::{
    affinity_state::{AffinityDemand, AffinityLedger},
    cpu_list::parse_cpu_ranges,
    io_policy_state::IoPolicyLedger,
    manual_overrides::PolicyField,
    nice_policy_state::NicePolicyLedger,
    probalance::{ProBalanceSettings, ProBalanceTimers, TemporaryNiceAdjustment},
    process_nice::{
        MAX_CONDITIONAL_AFFINITY_WRITES, MAX_CONDITIONAL_IO_WRITES, MAX_CONDITIONAL_NICE_WRITES,
    },
    process_policy::{AffinityKind, NicePolicy},
    process_sampler::{
        LinuxProcessSampler, OwnedThreadCursor, OwnedThreads, ProcessIdentity, ProcessSample,
    },
    scheduler_helper::{request_process_action, ProcessOperation},
};
use std::{
    collections::{HashMap, HashSet},
    fs, io,
    path::PathBuf,
    time::{Duration, Instant},
};

const THREAD_OBSERVATION_BUDGET: usize = MAX_CONDITIONAL_NICE_WRITES;
const _: () = assert!(
    THREAD_OBSERVATION_BUDGET <= MAX_CONDITIONAL_AFFINITY_WRITES
        && THREAD_OBSERVATION_BUDGET <= MAX_CONDITIONAL_IO_WRITES
);
const ERROR_REPORT_INTERVAL: Duration = Duration::from_secs(30);

type Scope = (u32, ProcessIdentity);

/// Private boot-local state files for manual, affinity, nice, and I/O process controls.
pub(crate) struct ProcessStatePaths {
    pub manual: PathBuf,
    pub affinity: PathBuf,
    pub io: PathBuf,
    pub nice: PathBuf,
}

/// One coherent set of process, enrollment, Game Mode, and manual-ownership observations.
pub(crate) struct PolicyPass<'a> {
    pub sampler: &'a LinuxProcessSampler,
    pub samples: &'a [ProcessSample],
    pub owners: &'a HashMap<ProcessIdentity, u32>,
    pub allowed: &'a HashSet<u32>,
    pub game_members: &'a HashSet<ProcessIdentity>,
    pub games_verified: bool,
    pub controls: &'a ProcessControls,
    pub probalance: &'a ProBalanceSettings,
}

#[derive(Default)]
struct ThreadProgress {
    cursor: Option<OwnedThreadCursor>,
    io_reap: Option<(u32, u64)>,
    affinity_reap: Option<(u32, u64)>,
    nice_reap: Option<(u32, u64)>,
}

/// One selected lifetime and its independent effective automatic fields.
struct Candidate<'a> {
    scope: Scope,
    io: Option<(u8, u8)>,
    affinity: AffinityDemand<'a>,
    nice: Option<&'a NicePolicy>,
    adjustment: Option<TemporaryNiceAdjustment>,
    track_io: bool,
    track_affinity: bool,
    track_nice: bool,
}

impl Candidate<'_> {
    fn key(&self) -> (u32, u64) {
        let (_, process) = self.scope;
        (process.pid, process.start_time_ticks)
    }
}

/// Rotate through live matching processes and outstanding recovery work.
pub(crate) struct AutomaticPolicy {
    io: Option<IoPolicyLedger>,
    affinity: Option<AffinityLedger>,
    nice: Option<NicePolicyLedger>,
    last: Option<(u32, u64)>,
    progress: HashMap<Scope, ThreadProgress>,
    next_error_report: Instant,
    probalance: ProBalanceTimers,
}

impl AutomaticPolicy {
    /// Load boot-local ledgers independently and create manual ownership controls.
    ///
    /// A field whose recovery file cannot be opened or validated stays unavailable for automatic
    /// writes; other valid field ledgers remain usable.
    pub(crate) fn open(paths: Option<ProcessStatePaths>, boot: &str) -> (ProcessControls, Self) {
        let (manual, io, affinity, nice) = paths.map_or((None, None, None, None), |paths| {
            let io = open_ledger(IoPolicyLedger::open(paths.io, boot), "I/O priority");
            let affinity = open_ledger(AffinityLedger::open(paths.affinity, boot), "affinity");
            let nice = open_ledger(NicePolicyLedger::open(paths.nice, boot), "nice");
            (Some(paths.manual), io, affinity, nice)
        });
        let controls = ProcessControls::open(manual, boot);
        let automatic = Self {
            io,
            affinity,
            nice,
            last: None,
            progress: HashMap::new(),
            next_error_report: Instant::now(),
            probalance: ProBalanceTimers::default(),
        };
        (controls, automatic)
    }

    /// Select one process, observe one bounded thread page, then reconcile each relevant field.
    ///
    /// The same page feeds affinity and I/O intents. Separate page cursors let large groups and
    /// tracked-thread liveness checks progress fairly across later passes.
    pub(crate) fn reconcile(&mut self, pass: PolicyPass<'_>) {
        if let Err(err) = self.reconcile_once(&pass) {
            let now = Instant::now();
            if now >= self.next_error_report {
                eprintln!("processlasso-daemon: automatic process policy pass incomplete: {err}");
                self.next_error_report = now + ERROR_REPORT_INTERVAL;
            }
        }
    }

    /// Publish only observed leader status for enrolled, verified owners without manual nice claims.
    /// PLL-STATUS-001 uses one journal traversal regardless of process or tracked-thread count.
    pub(crate) fn project_probalance_status(
        &self,
        samples: &mut [ProcessSample],
        owners: &HashMap<ProcessIdentity, u32>,
        allowed: &HashSet<u32>,
        controls: &ProcessControls,
    ) {
        let observations: HashMap<_, _> = samples
            .iter()
            .filter_map(|sample| {
                let uid = *owners.get(&sample.identity)?;
                (allowed.contains(&uid)
                    && controls.can_reconcile_automatic()
                    && !controls.has_override(uid, sample.identity, PolicyField::Nice))
                .then_some(((uid, sample.identity), sample.nice))
            })
            .collect();
        let statuses = self
            .nice
            .as_ref()
            .map(|ledger| ledger.observed_statuses(&observations))
            .unwrap_or_default();
        for sample in samples {
            sample.probalance_status = owners
                .get(&sample.identity)
                .and_then(|uid| statuses.get(&(*uid, sample.identity)))
                .copied();
        }
    }

    fn reconcile_once(&mut self, pass: &PolicyPass<'_>) -> io::Result<()> {
        // Timers advance for every successful sample page, independently of process rotation.
        self.probalance.begin_scan();
        let adjustments: HashMap<_, _> = pass
            .samples
            .iter()
            .filter_map(|sample| {
                let uid = *pass.owners.get(&sample.identity)?;
                let eligible = pass.allowed.contains(&uid)
                    && pass.games_verified
                    && !pass.game_members.contains(&sample.identity)
                    && !pass
                        .controls
                        .has_override(uid, sample.identity, PolicyField::Nice)
                    && sample.identity.pid != std::process::id()
                    && !pass
                        .probalance
                        .exempt(sample.name.as_deref().unwrap_or(&sample.comm));
                self.probalance
                    .tick(
                        uid,
                        sample.identity,
                        sample.cpu_percent,
                        pass.sampler.cpu_sample_seconds(sample.identity),
                        eligible,
                        pass.probalance,
                    )
                    .map(|value| ((uid, sample.identity), value))
            })
            .collect();
        self.probalance.finish_scan(|uid, identity| {
            pass.allowed.contains(&uid)
                && (pass.owners.get(&identity) == Some(&uid)
                    || pass.sampler.may_still_be_live(identity, uid))
        });
        if !pass.controls.can_reconcile_automatic()
            || (self.io.is_none() && self.affinity.is_none() && self.nice.is_none())
        {
            self.progress.clear();
            return Ok(());
        }
        let still_owned = |uid, identity| {
            pass.owners.get(&identity) == Some(&uid)
                || pass.sampler.may_still_be_live(identity, uid)
        };
        let mut io = self.io.as_mut();
        let mut affinity = self.affinity.as_mut();
        let mut nice = self.nice.as_mut();
        let io_pruning = io
            .as_deref_mut()
            .map(|ledger| ledger.retain_processes(still_owned))
            .transpose();
        let affinity_pruning = affinity
            .as_deref_mut()
            .map(|ledger| ledger.retain_processes(still_owned))
            .transpose();
        let nice_pruning = nice
            .as_deref_mut()
            .map(|ledger| ledger.retain_processes(still_owned))
            .transpose();
        if nice_pruning.is_err() {
            nice = None;
        }
        if io_pruning.is_err() {
            io = None;
        }
        if affinity_pruning.is_err() {
            affinity = None;
        }
        let tracked_io: HashSet<_> = io
            .as_ref()
            .map_or_else(Vec::new, |ledger| ledger.processes())
            .into_iter()
            .collect();
        let tracked_affinity: HashSet<_> = affinity
            .as_ref()
            .map_or_else(Vec::new, |ledger| ledger.processes())
            .into_iter()
            .collect();
        let tracked_nice: HashSet<_> = nice
            .as_ref()
            .map_or_else(Vec::new, |ledger| ledger.processes())
            .into_iter()
            .collect();
        let candidates = pass.samples.iter().filter_map(|sample| {
            let identity = sample.identity;
            let uid = *pass.owners.get(&identity)?;
            if !pass.allowed.contains(&uid) {
                return None;
            }
            let scope = (uid, identity);
            let policy = sample.planned_policy.as_ref();
            let io_target = if io.is_some() {
                policy
                    .and_then(|policy| policy.ionice.as_ref())
                    .and_then(|io| io.automatic_value())
            } else {
                None
            };
            let affinity_demand = if affinity.is_some() {
                match policy.and_then(|policy| policy.affinity.as_ref()) {
                    Some(policy) if policy.kind == AffinityKind::Always => {
                        AffinityDemand::Always(&policy.ranges)
                    }
                    _ if !pass.games_verified || pass.game_members.contains(&identity) => {
                        AffinityDemand::DeferredDefault
                    }
                    Some(policy) => AffinityDemand::Default(&policy.ranges),
                    None => AffinityDemand::Absent,
                }
            } else {
                AffinityDemand::Absent
            };
            let nice_target = if nice.is_some() {
                policy.and_then(|policy| policy.nice.as_ref())
            } else {
                None
            };
            let adjustment = nice.as_ref().and_then(|_| adjustments.get(&scope).copied());
            let track_nice = tracked_nice.contains(&scope);
            let track_io = tracked_io.contains(&scope);
            let track_affinity = tracked_affinity.contains(&scope);
            let needs_visit = io_target.is_some()
                || nice_target.is_some()
                || adjustment.is_some()
                || track_nice
                || track_io
                || track_affinity
                || matches!(
                    affinity_demand,
                    AffinityDemand::Always(_) | AffinityDemand::Default(_)
                );
            needs_visit.then_some(Candidate {
                scope,
                io: io_target,
                affinity: affinity_demand,
                nice: nice_target,
                adjustment,
                track_nice,
                track_io,
                track_affinity,
            })
        });
        if !self.progress.is_empty() {
            let needed: HashSet<_> = candidates
                .clone()
                .map(|candidate| candidate.scope)
                .collect();
            self.progress.retain(|key, _| needed.contains(key));
        }
        let candidate = candidates
            .clone()
            .filter(|candidate| self.last.is_none_or(|last| candidate.key() > last))
            .min_by_key(Candidate::key)
            .or_else(|| candidates.min_by_key(Candidate::key));
        let Some(candidate) = candidate else {
            self.last = None;
            return io_pruning
                .and(affinity_pruning)
                .and(nice_pruning)
                .map(|_| ());
        };
        self.last = Some(candidate.key());
        let scope = candidate.scope;
        let (uid, identity) = scope;
        let mut progress = self.progress.remove(&scope).unwrap_or_default();
        let manual_io = pass
            .controls
            .has_override(uid, identity, PolicyField::IoPriority);
        let manual_affinity = pass
            .controls
            .has_override(uid, identity, PolicyField::Affinity);
        let manual_nice = pass.controls.has_override(uid, identity, PolicyField::Nice);
        let nice_active =
            candidate.nice.is_some() || candidate.adjustment.is_some() || candidate.track_nice;
        let io_active = candidate.io.is_some() || candidate.track_io;
        let affinity_active = candidate.track_affinity
            || matches!(
                candidate.affinity,
                AffinityDemand::Always(_) | AffinityDemand::Default(_)
            );
        let mut finish_io = Ok(());
        let mut finish_affinity = Ok(());
        let mut finish_nice = Ok(());
        if manual_nice && candidate.track_nice {
            finish_nice = nice.as_deref_mut().unwrap().relinquish(uid, identity);
        }
        if manual_io && candidate.track_io {
            finish_io = io.as_deref_mut().unwrap().relinquish(uid, identity);
        }
        if manual_affinity && candidate.track_affinity {
            finish_affinity = affinity.as_deref_mut().unwrap().relinquish(uid, identity);
        }
        if (io_active && !manual_io)
            || (affinity_active && !manual_affinity)
            || (nice_active && !manual_nice)
        {
            let threads = pass.sampler.owned_thread_page(
                identity,
                uid,
                THREAD_OBSERVATION_BUDGET,
                &mut progress.cursor,
            )?;
            let observed: HashSet<_> = threads
                .observations
                .iter()
                .map(|row| row.identity)
                .collect();
            let still_owned = |thread| {
                observed.contains(&thread)
                    || pass.sampler.thread_may_still_be_live(identity, thread, uid)
            };
            if nice_active && !manual_nice {
                finish_nice = reconcile_nice(
                    nice.unwrap(),
                    &candidate,
                    &threads,
                    &mut progress.nice_reap,
                    still_owned,
                );
            }
            if io_active && !manual_io {
                finish_io = reconcile_io(
                    io.unwrap(),
                    &candidate,
                    &threads,
                    &mut progress.io_reap,
                    still_owned,
                );
            }
            if affinity_active && !manual_affinity {
                finish_affinity = reconcile_affinity(
                    affinity.unwrap(),
                    &candidate,
                    &threads,
                    &mut progress.affinity_reap,
                    still_owned,
                );
            }
        }
        if progress.cursor.is_some()
            || progress.io_reap.is_some()
            || progress.affinity_reap.is_some()
            || progress.nice_reap.is_some()
        {
            self.progress.insert(scope, progress);
        }
        io_pruning
            .and(affinity_pruning)
            .and(nice_pruning)
            .map(|_| ())
            .and(finish_io)
            .and(finish_affinity)
            .and(finish_nice)
    }
}

/// Start a field only when its recovery file can be read and validated.
fn open_ledger<T>(result: io::Result<T>, field: &str) -> Option<T> {
    result
        .map_err(|err| {
            eprintln!("processlasso-daemon: could not open automatic {field} state: {err}")
        })
        .ok()
}

fn reconcile_io(
    ledger: &mut IoPolicyLedger,
    candidate: &Candidate<'_>,
    threads: &OwnedThreads,
    reap: &mut Option<(u32, u64)>,
    still_owned: impl FnMut(ProcessIdentity) -> bool,
) -> io::Result<()> {
    let (uid, identity) = candidate.scope;
    *reap = if !threads.complete && candidate.track_io {
        ledger.reap_thread_page(uid, identity, *reap, THREAD_OBSERVATION_BUDGET, still_owned)?
    } else {
        None
    };
    let writes = ledger.reconcile(uid, identity, threads, candidate.io)?;
    if !writes.is_empty() {
        request_process_action(uid, identity, ProcessOperation::ConditionalIo(writes))?;
    }
    Ok(())
}

fn reconcile_affinity(
    ledger: &mut AffinityLedger,
    candidate: &Candidate<'_>,
    threads: &OwnedThreads,
    reap: &mut Option<(u32, u64)>,
    still_owned: impl FnMut(ProcessIdentity) -> bool,
) -> io::Result<()> {
    let (uid, identity) = candidate.scope;
    *reap = if !threads.complete && candidate.track_affinity {
        ledger.reap_thread_page(uid, identity, *reap, THREAD_OBSERVATION_BUDGET, still_owned)?
    } else {
        None
    };
    let raw = fs::read_to_string("/sys/devices/system/cpu/online")?;
    let online =
        parse_cpu_ranges(&raw).ok_or_else(|| io::Error::other("online CPU list unavailable"))?;
    let writes = ledger.reconcile(uid, identity, threads, candidate.affinity, &online)?;
    if !writes.is_empty() {
        request_process_action(uid, identity, ProcessOperation::ConditionalAffinity(writes))?;
    }
    Ok(())
}

/// Reconcile saved nice using the shared observed page and exact conditional helper.
fn reconcile_nice(
    ledger: &mut NicePolicyLedger,
    candidate: &Candidate<'_>,
    threads: &OwnedThreads,
    reap: &mut Option<(u32, u64)>,
    still_owned: impl FnMut(ProcessIdentity) -> bool,
) -> io::Result<()> {
    let (uid, identity) = candidate.scope;
    *reap = if !threads.complete && candidate.track_nice {
        ledger.reap_thread_page(uid, identity, *reap, THREAD_OBSERVATION_BUDGET, still_owned)?
    } else {
        None
    };
    let writes = ledger.reconcile_with_adjustment(
        uid,
        identity,
        threads,
        candidate.nice,
        candidate.adjustment,
    )?;
    if !writes.is_empty() {
        request_process_action(uid, identity, ProcessOperation::ConditionalNice(writes))?;
    }
    Ok(())
}
