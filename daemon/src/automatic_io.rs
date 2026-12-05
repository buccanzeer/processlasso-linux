//! Select and reconcile one bounded automatic I/O batch on the shared runtime thread (PLL-STATUS-001).
//!
//! The existing process sample supplies ownership and resolved settings. Targeted thread reads
//! observe candidates and pending restoration. The ledger saves intent before the helper receives
//! a batch; the next observation resolves writes even when the reply never arrived.
//!
//! # Boundaries
//!
//! This coordinator visits at most one process lifetime per monitor pass, reads one bounded page of
//! owned threads, checks tracked thread lifetimes separately when a page is incomplete, and submits
//! only journaled writes through the helper. It leaves sampling, policy projection, and process/thread
//! discovery to the existing runtime and sampler interfaces.

use crate::process_control::ProcessControls;
use processlasso_daemon::{
    io_policy_state::IoPolicyLedger,
    manual_overrides::PolicyField,
    process_nice::MAX_CONDITIONAL_IO_WRITES,
    process_sampler::{LinuxProcessSampler, OwnedThreadCursor, ProcessIdentity, ProcessSample},
    scheduler_helper::{request_process_action, ProcessOperation},
};
use std::{
    collections::{HashMap, HashSet},
    io,
    path::PathBuf,
    time::{Duration, Instant},
};

const THREAD_OBSERVATION_BUDGET: usize = MAX_CONDITIONAL_IO_WRITES;
const THREAD_REAP_BUDGET: usize = MAX_CONDITIONAL_IO_WRITES;
const ERROR_REPORT_INTERVAL: Duration = Duration::from_secs(30);

/// Schedule at most one candidate per pass, rotating by process lifetime.
pub(crate) struct AutomaticIo {
    ledger: Option<IoPolicyLedger>,
    last: Option<(u32, u64)>,
    cursors: HashMap<(u32, ProcessIdentity), OwnedThreadCursor>,
    reap_positions: HashMap<(u32, ProcessIdentity), (u32, u64)>,
    next_error_report: Instant,
}

impl AutomaticIo {
    /// An unavailable ledger leaves the runtime readable and prevents automatic I/O mutations.
    pub(crate) fn open(path: Option<PathBuf>, boot: &str) -> Self {
        let ledger = path.and_then(|path| match IoPolicyLedger::open(path, boot) {
            Ok(ledger) => Some(ledger),
            Err(err) => {
                eprintln!("processlasso-daemon: could not open automatic I/O state: {err}");
                None
            }
        });
        Self {
            ledger,
            last: None,
            cursors: HashMap::new(),
            reap_positions: HashMap::new(),
            next_error_report: Instant::now(),
        }
    }

    /// Run after process policy projection and after any manual command handled this pass.
    pub(crate) fn reconcile(
        &mut self,
        sampler: &LinuxProcessSampler,
        samples: &[ProcessSample],
        owners: &HashMap<ProcessIdentity, u32>,
        allowed: &HashSet<u32>,
        controls: &ProcessControls,
    ) {
        if let Err(err) = self.reconcile_once(sampler, samples, owners, allowed, controls) {
            let now = Instant::now();
            if now >= self.next_error_report {
                eprintln!("processlasso-daemon: automatic I/O priority pass incomplete: {err}");
                self.next_error_report = now + ERROR_REPORT_INTERVAL;
            }
        }
    }

    /// Reconcile one candidate using the latest process sample and bounded observation/liveness pages.
    fn reconcile_once(
        &mut self,
        sampler: &LinuxProcessSampler,
        samples: &[ProcessSample],
        owners: &HashMap<ProcessIdentity, u32>,
        allowed: &HashSet<u32>,
        controls: &ProcessControls,
    ) -> io::Result<()> {
        let Some(ledger) = &mut self.ledger else {
            return Ok(());
        };
        if !controls.can_reconcile_automatic() {
            self.cursors.clear();
            self.reap_positions.clear();
            return Ok(());
        }
        ledger.retain_processes(|uid, identity| {
            owners.get(&identity) == Some(&uid) || sampler.may_still_be_live(identity, uid)
        })?;
        let tracked: HashSet<_> = ledger.processes().into_iter().collect();
        let candidates = samples.iter().filter_map(|sample| {
            let uid = *owners.get(&sample.identity)?;
            if !allowed.contains(&uid) {
                return None;
            }
            // A row with only recovery debt remains eligible after its plan is removed.
            let desired = sample
                .planned_policy
                .as_ref()
                .and_then(|policy| policy.ionice.as_ref())
                .and_then(|io| io.automatic_value());
            let needs_visit = desired.is_some() || tracked.contains(&(uid, sample.identity));
            needs_visit.then_some((sample.identity, uid, desired))
        });
        if !self.cursors.is_empty() || !self.reap_positions.is_empty() {
            let needed: HashSet<_> = candidates
                .clone()
                .map(|(identity, uid, _)| (uid, identity))
                .collect();
            self.cursors.retain(|key, _| needed.contains(key));
            self.reap_positions.retain(|key, _| needed.contains(key));
        }
        let key = |identity: ProcessIdentity| (identity.pid, identity.start_time_ticks);
        let candidate = candidates
            .clone()
            .filter(|(identity, ..)| self.last.is_none_or(|last| key(*identity) > last))
            .min_by_key(|(identity, ..)| key(*identity))
            .or_else(|| candidates.min_by_key(|(identity, ..)| key(*identity)));
        let Some((identity, uid, desired)) = candidate else {
            self.last = None;
            return Ok(());
        };
        self.last = Some(key(identity));
        let scope = (uid, identity);
        let mut cursor = self.cursors.remove(&scope);
        let reap_position = self.reap_positions.remove(&scope);
        if controls.has_override(uid, identity, PolicyField::IoPriority) {
            return ledger.relinquish(uid, identity);
        }
        let threads =
            sampler.owned_thread_page(identity, uid, THREAD_OBSERVATION_BUDGET, &mut cursor)?;
        if let Some(cursor) = cursor {
            self.cursors.insert(scope, cursor);
        }
        if !threads.complete && tracked.contains(&scope) {
            let observed: HashSet<_> = threads
                .observations
                .iter()
                .map(|thread| thread.identity)
                .collect();
            let next = ledger.reap_thread_page(
                uid,
                identity,
                reap_position,
                THREAD_REAP_BUDGET,
                |thread| {
                    observed.contains(&thread)
                        || sampler.thread_may_still_be_live(identity, thread, uid)
                },
            )?;
            if let Some(next) = next {
                self.reap_positions.insert(scope, next);
            }
        }
        let writes = ledger.reconcile(uid, identity, &threads, desired)?;
        if !writes.is_empty() {
            request_process_action(uid, identity, ProcessOperation::ConditionalIo(writes))?;
        }
        Ok(())
    }
}
