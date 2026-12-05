//! Orders manual process controls and keeps their field ownership for the current boot.
//!
//! The runtime calls this module on its owner thread. The privileged helper still
//! authenticates the daemon, rechecks enrollment and lifetime, and writes as the
//! target account. A journaled manual claim survives a lost reply or daemon restart
//! so an automatic policy cannot reclaim that field on the same process lifetime.

use processlasso_daemon::{
    cpu_list::parse_cpu_list,
    manual_overrides::{ManualOverrides, PolicyField},
    process_policy::EffectivePolicy,
    process_sampler::{LinuxProcessSampler, ProcessIdentity},
    process_signal::ProcessSignal,
    scheduler_helper::{process_action_was_rejected, request_process_action, ProcessOperation},
};
use std::{collections::HashMap, fs, io, path::PathBuf, time::Instant};

/// Public protocol actions after the socket has authenticated the requester.
pub(crate) enum ProcessAction {
    Signal(ProcessSignal),
    Nice(i32),
    Affinity(String),
    IoPriority { class: u8, level: u8 },
}

impl ProcessAction {
    /// Validate a manual action and get the corresponding automatic-policy field.
    fn prepare(self) -> io::Result<(ProcessOperation, Option<PolicyField>)> {
        let (operation, field) = match self {
            Self::Signal(signal) => (ProcessOperation::Signal(signal), None),
            Self::Nice(nice) if (-20..=19).contains(&nice) => {
                (ProcessOperation::Nice(nice), Some(PolicyField::Nice))
            }
            Self::Affinity(cpulist) => (
                ProcessOperation::Affinity(online_affinity(
                    &cpulist,
                    &fs::read_to_string("/sys/devices/system/cpu/online")?,
                )?),
                Some(PolicyField::Affinity),
            ),
            Self::IoPriority { class, level }
                if class <= 3 && level <= 7 && (!matches!(class, 0 | 3) || level == 0) =>
            {
                (
                    ProcessOperation::Ionice { class, level },
                    Some(PolicyField::IoPriority),
                )
            }
            _ => {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidInput,
                    "invalid process action",
                ))
            }
        };
        Ok((operation, field))
    }
}

/// Match the manual mask to the online CPUs just before dispatch.
fn online_affinity(cpulist: &str, online: &str) -> io::Result<Vec<u16>> {
    let mut requested = parse_cpu_list(cpulist)
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "invalid CPU list"))?;
    let online =
        parse_cpu_list(online).ok_or_else(|| io::Error::other("online CPU list unavailable"))?;
    requested.retain(|cpu| online.binary_search(cpu).is_ok());
    if requested.is_empty() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "no selected CPUs are online",
        ));
    }
    Ok(requested)
}

/// Runtime-owned manual claims, separate from user settings and sampler frames.
pub(crate) struct ProcessControls {
    overrides: Option<ManualOverrides>,
}

impl ProcessControls {
    /// A ledger failure disables field changes while leaving observation and signals usable.
    pub(crate) fn open(path: Option<PathBuf>, boot: &str) -> Self {
        let overrides = path.and_then(|path| match ManualOverrides::open(path, boot) {
            Ok(overrides) => Some(overrides),
            Err(err) => {
                eprintln!("processlasso-daemon: could not open manual process state: {err}");
                None
            }
        });
        Self { overrides }
    }

    /// Retire claims only after a successful scan and a verified end to the ownership lifetime.
    pub(crate) fn prune(
        &mut self,
        owners: &HashMap<ProcessIdentity, u32>,
        sampler: &LinuxProcessSampler,
    ) {
        if let Some(overrides) = &mut self.overrides {
            if let Err(err) = overrides.retain(|uid, identity| {
                owners.get(&identity) == Some(&uid) || sampler.may_still_be_live(identity, uid)
            }) {
                eprintln!("processlasso-daemon: could not prune manual process state: {err}");
            }
        }
    }

    /// Automatic apply and restore depend on certainty about all manual overrides.
    pub(crate) fn can_reconcile_automatic(&self) -> bool {
        self.overrides
            .as_ref()
            .is_some_and(ManualOverrides::is_certain)
    }

    /// A persisted manual claim wins over both automatic application and restoration.
    pub(crate) fn has_override(
        &self,
        uid: u32,
        identity: ProcessIdentity,
        field: PolicyField,
    ) -> bool {
        self.overrides
            .as_ref()
            .is_some_and(|overrides| overrides.contains(uid, identity, field))
    }

    /// Suppress only the field claimed by the account for this process lifetime.
    pub(crate) fn planned(
        &self,
        uid: u32,
        identity: ProcessIdentity,
        mut policy: EffectivePolicy,
    ) -> Option<EffectivePolicy> {
        if let Some(overrides) = &self.overrides {
            if overrides.contains(uid, identity, PolicyField::Affinity) {
                policy.affinity = None;
            }
            if overrides.contains(uid, identity, PolicyField::Nice) {
                policy.nice = None;
            }
            if overrides.contains(uid, identity, PolicyField::IoPriority) {
                policy.ionice = None;
            }
        }
        (policy.affinity.is_some() || policy.nice.is_some() || policy.ionice.is_some())
            .then_some(policy)
    }

    /// Prepare and dispatch only after the runtime verifies the live selected lifetime.
    pub(crate) fn apply(
        &mut self,
        uid: u32,
        identity: ProcessIdentity,
        action: ProcessAction,
        deadline: Instant,
    ) -> io::Result<()> {
        if Instant::now() >= deadline {
            return Err(queue_timeout());
        }
        let (operation, field) = action.prepare()?;
        self.apply_prepared(uid, identity, field, deadline, || {
            request_process_action(uid, identity, operation)
        })
    }

    /// Save the manual claim before dispatch, retaining it if the outcome is ambiguous.
    fn apply_prepared(
        &mut self,
        uid: u32,
        identity: ProcessIdentity,
        field: Option<PolicyField>,
        deadline: Instant,
        dispatch: impl FnOnce() -> io::Result<()>,
    ) -> io::Result<()> {
        if Instant::now() >= deadline {
            return Err(queue_timeout());
        }
        let Some(field) = field else {
            return dispatch();
        };
        let overrides = self
            .overrides
            .as_mut()
            .ok_or_else(|| io::Error::other("manual process state is unavailable"))?;
        let added = overrides
            .record(uid, identity, field)
            .map_err(io::Error::other)?;
        let expired = Instant::now() >= deadline;
        let result = if expired {
            Err(queue_timeout())
        } else {
            dispatch()
        };
        // Transport errors after dispatch may follow a write; only a confirmed no-write
        // result releases the new claim.
        let denied = result.as_ref().is_err_and(process_action_was_rejected);
        if added && (expired || denied) {
            if let Err(err) = overrides.remove(uid, identity, field) {
                eprintln!(
                    "processlasso-daemon: could not release a rejected manual process claim: {err}"
                );
            }
        }
        result
    }
}

fn queue_timeout() -> io::Error {
    io::Error::new(
        io::ErrorKind::TimedOut,
        "process action expired before dispatch",
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{cell::Cell, time::Duration};

    #[test]
    fn manual_affinity_uses_online_intersection() {
        assert_eq!(
            online_affinity("0-5,9", "1-3,8-9\n").unwrap(),
            vec![1, 2, 3, 9]
        );
        assert_eq!(
            online_affinity("7", "0-3").unwrap_err().kind(),
            io::ErrorKind::InvalidInput
        );
        assert_eq!(
            online_affinity("invalid", "0-3").unwrap_err().kind(),
            io::ErrorKind::InvalidInput
        );
        assert_eq!(
            online_affinity("0", "").unwrap_err().kind(),
            io::ErrorKind::Other
        );
    }

    #[test]
    fn expired_and_missing_state_do_not_dispatch_field_actions() {
        let dispatched = Cell::new(false);
        let mut control = ProcessControls { overrides: None };
        let identity = ProcessIdentity {
            pid: 100,
            start_time_ticks: 20,
        };
        let dispatch = || {
            dispatched.set(true);
            Ok(())
        };
        let late = control.apply_prepared(1000, identity, None, Instant::now(), dispatch);
        assert_eq!(late.unwrap_err().kind(), io::ErrorKind::TimedOut);
        let missing = control.apply_prepared(
            1000,
            identity,
            Some(PolicyField::Nice),
            Instant::now() + Duration::from_secs(1),
            dispatch,
        );
        assert_eq!(missing.unwrap_err().kind(), io::ErrorKind::Other);
        assert!(!dispatched.get());
        control
            .apply_prepared(
                1000,
                identity,
                None,
                Instant::now() + Duration::from_secs(1),
                dispatch,
            )
            .unwrap();
        assert!(dispatched.get());
    }
}
