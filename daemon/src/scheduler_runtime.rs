//! Owns PLL-STATUS-001 runtime scheduler reconciliation and privacy-safe status.
//!
//! Only the polling worker supplies verified registry membership and committed settings. Backend
//! construction requires startup opt-in; unavailable membership leaves durable ownership intact.
use crate::settings::Store;
use processlasso_daemon::{
    scheduler::{Preference, Scheduler, SchedulerBackend},
    sessions::SessionRegistry,
};
use serde::Serialize;
use std::{
    io,
    path::PathBuf,
    time::{Duration, Instant},
};

const DRIFT_CHECK_INTERVAL: Duration = Duration::from_secs(10);

/// Validated committed scheduler inputs, copied atomically with runtime revision and cadence.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(crate) struct SchedulerSettings {
    pub(crate) enabled: bool,
    pub(crate) normal: Option<Preference>,
    pub(crate) game: Option<Preference>,
}
impl SchedulerSettings {
    /// Resolve absent settings to scheduler hints enabled, cache games, and no normal override.
    pub(crate) fn from_store(store: &Store) -> Self {
        let sections = &store.saved.settings;
        let preference = |section: &str, key: &str, default| match sections
            .get(section)
            .and_then(|v| v.get(key))
        {
            None => default,
            Some(value) => value.as_str().and_then(|s| s.parse().ok()),
        };
        Self {
            enabled: sections
                .get("features")
                .and_then(|v| v.get("scheduler_hints"))
                .and_then(|v| v.as_bool())
                .unwrap_or(true),
            normal: preference("scheduler", "normal_preference", None),
            game: preference("game_mode", "ccd_preference", Some(Preference::Cache)),
        }
    }
}

/// Wire states omit backend paths, device values, and private error diagnostics.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum SchedulerState {
    Disabled,
    WaitingForGames,
    Applied,
    Unavailable,
    Error,
}

/// Last successful committed revision remains visible while reconciliation waits or retries.
#[derive(Clone, Copy, Debug, Serialize)]
pub(crate) struct SchedulerStatus {
    pub(crate) state: SchedulerState,
    pub(crate) applied_revision: Option<u64>,
    pub(crate) observed_preference: Option<Preference>,
}

/// Worker-owned backend and retryable boot-scoped ledger; `None` backend performs no I/O.
pub(crate) struct SchedulerController<B> {
    backend: Option<B>,
    scheduler: Option<Scheduler>,
    path: PathBuf,
    boot_id: String,
    status: SchedulerStatus,
    last_reconciled: Option<(SchedulerSettings, bool, Instant)>,
}
impl<B: SchedulerBackend> SchedulerController<B> {
    /// Retain opt-in backend and ledger location without loading or mutating recovery state.
    pub(crate) fn new(backend: Option<B>, path: PathBuf, boot_id: String) -> Self {
        Self {
            backend,
            scheduler: None,
            path,
            boot_id,
            status: SchedulerStatus {
                state: SchedulerState::Disabled,
                applied_revision: None,
                observed_preference: None,
            },
            last_reconciled: None,
        }
    }

    /// Reconcile aggregate verified registry demand; uncertain scans preserve scheduler ownership.
    pub(crate) fn reconcile(
        &mut self,
        revision: u64,
        settings: SchedulerSettings,
        sessions: &SessionRegistry,
        verified: bool,
    ) -> SchedulerStatus {
        self.reconcile_at(revision, settings, sessions, verified, Instant::now())
    }

    fn reconcile_at(
        &mut self,
        revision: u64,
        settings: SchedulerSettings,
        sessions: &SessionRegistry,
        verified: bool,
        now: Instant,
    ) -> SchedulerStatus {
        if self.backend.is_none() {
            self.status.state = SchedulerState::Disabled;
            return self.status;
        }
        if !verified {
            self.status.state = SchedulerState::Unavailable;
            self.last_reconciled = None;
            return self.status;
        }
        let game_active = sessions.is_active();
        // Known changes reconcile immediately. Unchanged, successful demand needs only a slower
        // machine-wide drift check, independent of how often process clients receive samples.
        if self
            .last_reconciled
            .is_some_and(|(previous, active, checked)| {
                previous == settings
                    && active == game_active
                    && now.saturating_duration_since(checked) < DRIFT_CHECK_INTERVAL
            })
        {
            self.status.applied_revision = Some(revision);
            return self.status;
        }
        let result = (|| {
            if self.scheduler.is_none() {
                self.scheduler = Some(Scheduler::open(self.path.clone(), &self.boot_id)?);
            }
            let scheduler = self.scheduler.as_mut().unwrap();
            scheduler.recover_if_required()?;
            scheduler.reconcile(
                self.backend.as_mut().unwrap(),
                settings.enabled,
                game_active,
                settings.normal,
                settings.game,
            )
        })();
        match result {
            Ok(observed) => {
                self.last_reconciled = Some((settings, game_active, now));
                self.status.observed_preference = observed.or(self.status.observed_preference);
                self.status.applied_revision = Some(revision);
                self.status.state = if !settings.enabled {
                    SchedulerState::Disabled
                } else if settings.normal.is_none() && (!game_active || settings.game.is_none()) {
                    SchedulerState::WaitingForGames
                } else {
                    SchedulerState::Applied
                };
            }
            Err(error) => {
                self.last_reconciled = None;
                self.status.state = match error.kind() {
                    io::ErrorKind::NotFound
                    | io::ErrorKind::Unsupported
                    | io::ErrorKind::PermissionDenied => SchedulerState::Unavailable,
                    _ => SchedulerState::Error,
                };
            }
        }
        self.status
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use processlasso_daemon::process_sampler::{ProcessIdentity, ProcessSample};
    use std::{
        fs,
        sync::atomic::{AtomicU64, Ordering},
    };

    /// Memory-only backend records writes and injects one retryable failure.
    struct Backend {
        current: Preference,
        writes: Vec<Preference>,
        fail: bool,
    }
    impl SchedulerBackend for Backend {
        /// Observe the fixture preference without accessing host controls.
        fn read(&mut self) -> io::Result<Preference> {
            Ok(self.current)
        }
        /// Apply typed fixture state or consume a single injected failure.
        fn apply(&mut self, value: Preference) -> io::Result<()> {
            if std::mem::take(&mut self.fail) {
                return Err(io::Error::other("fixture"));
            }
            self.current = value;
            self.writes.push(value);
            Ok(())
        }
    }
    /// Own isolated session, scheduler, and settings paths for one controller test.
    struct Fixture {
        dir: PathBuf,
        registry: SessionRegistry,
    }
    impl Fixture {
        /// Allocate real private registry persistence on tmpfs.
        fn new() -> Self {
            static NEXT: AtomicU64 = AtomicU64::new(0);
            let dir = std::env::temp_dir().join(format!(
                "pll-controller-{}-{}",
                std::process::id(),
                NEXT.fetch_add(1, Ordering::Relaxed)
            ));
            fs::create_dir(&dir).unwrap();
            let registry = SessionRegistry::open(dir.join("sessions"), "boot".into()).unwrap();
            Self { dir, registry }
        }
        /// Create a controller with an in-memory backend and persistent boot ledger.
        fn controller(&self) -> SchedulerController<Backend> {
            SchedulerController::new(
                Some(Backend {
                    current: Preference::Frequency,
                    writes: vec![],
                    fail: false,
                }),
                self.dir.join("scheduler"),
                "boot".into(),
            )
        }
        /// Resolve complete process membership through the actual registry probes.
        fn verify(&mut self, rows: Option<&[ProcessSample]>, unresolved: bool) -> bool {
            self.registry
                .reconcile_with_probes(rows, |_, _| false, |_, _| unresolved)
                .unwrap()
        }
    }
    impl Drop for Fixture {
        /// Remove only this test's isolated private records.
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.dir);
        }
    }
    /// Construct a live exact-lifetime process row belonging to one enrolled user.
    fn row(pid: u32, uid: u32) -> ProcessSample {
        ProcessSample {
            identity: ProcessIdentity {
                pid,
                start_time_ticks: pid as u64,
            },
            parent_pid: 0,
            comm: "fixture".into(),
            name: None,
            planned_policy: None,
            current_affinity: None,
            affinity_variants: None,
            current_ionice: None,
            always_affinity: None,
            always_nice: None,
            always_ionice: None,
            in_game: false,
            uids: [uid; 4],
            is_zombie: false,
            nice: 0,
            probalance_status: None,
            mem_rss: 0,
            cpu_percent: 0.0,
            gpu_percent: None,
            gpu_memory_used: None,
        }
    }
    /// Default committed hints use cache games with no permanent normal override.
    fn settings() -> SchedulerSettings {
        SchedulerSettings {
            enabled: true,
            normal: None,
            game: Some(Preference::Cache),
        }
    }

    #[test]
    /// Cross-user overlap and uncertain scans preserve ownership until a verified last exit.
    fn registry_overlap_and_uncertainty() {
        let mut f = Fixture::new();
        let a = row(101, 1000);
        let b = row(102, 1001);
        f.registry.register(1000, a.identity, "a".into()).unwrap();
        f.registry.register(1001, b.identity, "b".into()).unwrap();
        let mut c = f.controller();
        let verified = f.verify(Some(&[a.clone(), b.clone()]), false);
        assert_eq!(
            c.reconcile(1, settings(), &f.registry, verified).state,
            SchedulerState::Applied
        );
        let verified = f.verify(None, false);
        let status = c.reconcile(2, settings(), &f.registry, verified);
        assert_eq!(status.state, SchedulerState::Unavailable);
        assert_eq!(status.applied_revision, Some(1));
        let verified = f.verify(Some(std::slice::from_ref(&b)), false);
        c.reconcile(2, settings(), &f.registry, verified);
        assert_eq!(c.backend.as_ref().unwrap().writes, vec![Preference::Cache]);
        let verified = f.verify(Some(&[]), true);
        assert!(!verified);
        c.reconcile(3, settings(), &f.registry, verified);
        assert_eq!(c.backend.as_ref().unwrap().current, Preference::Cache);
        let verified = f.verify(Some(&[]), false);
        assert_eq!(
            c.reconcile(3, settings(), &f.registry, verified).state,
            SchedulerState::WaitingForGames
        );
        assert_eq!(
            c.backend.as_ref().unwrap().writes,
            vec![Preference::Cache, Preference::Frequency]
        );
    }

    #[test]
    fn unchanged_demand_checks_drift_on_its_own_cadence() {
        let mut f = Fixture::new();
        let game = row(155, 1000);
        f.registry
            .register(1000, game.identity, "game".into())
            .unwrap();
        let verified = f.verify(Some(&[game]), false);
        let mut c = f.controller();
        let start = Instant::now();
        let status = c.reconcile_at(1, settings(), &f.registry, verified, start);
        assert_eq!(status.observed_preference, Some(Preference::Cache));
        c.backend.as_mut().unwrap().current = Preference::Frequency;
        c.reconcile_at(
            2,
            settings(),
            &f.registry,
            verified,
            start + Duration::from_secs(1),
        );
        assert_eq!(c.backend.as_ref().unwrap().current, Preference::Frequency);
        c.reconcile_at(
            2,
            settings(),
            &f.registry,
            verified,
            start + DRIFT_CHECK_INTERVAL,
        );
        assert_eq!(c.backend.as_ref().unwrap().current, Preference::Cache);
    }

    #[test]
    /// Activation retry and live preferences retain saved restoration target through restart.
    fn retries_live_settings_and_restart() {
        let mut f = Fixture::new();
        let a = row(111, 1000);
        f.registry
            .register(1000, a.identity, "game".into())
            .unwrap();
        let verified = f.verify(Some(&[a]), false);
        let mut c = f.controller();
        c.backend.as_mut().unwrap().fail = true;
        assert_eq!(
            c.reconcile(1, settings(), &f.registry, verified).state,
            SchedulerState::Error
        );
        assert_eq!(c.status.applied_revision, None);
        assert_eq!(
            c.reconcile(1, settings(), &f.registry, verified).state,
            SchedulerState::Applied
        );
        let mut live = settings();
        live.normal = Some(Preference::Cache);
        live.game = Some(Preference::Frequency);
        c.reconcile(2, live, &f.registry, verified);
        assert_eq!(c.backend.as_ref().unwrap().current, Preference::Frequency);
        let backend = c.backend.take();
        let mut c = SchedulerController::new(backend, f.dir.join("scheduler"), "boot".into());
        let verified = f.verify(Some(&[]), false);
        c.backend.as_mut().unwrap().fail = true;
        assert_eq!(
            c.reconcile(2, live, &f.registry, verified).state,
            SchedulerState::Error
        );
        assert_eq!(
            c.reconcile(2, live, &f.registry, verified).state,
            SchedulerState::Applied
        );
        assert_eq!(c.backend.as_ref().unwrap().current, Preference::Cache);
        live.normal = None;
        c.reconcile(3, live, &f.registry, verified);
        assert_eq!(c.backend.as_ref().unwrap().current, Preference::Frequency);
    }

    #[test]
    /// Default startup avoids ledger I/O, while corrupt startup state retries after repair.
    fn opt_in_and_recoverable_startup_error() {
        let f = Fixture::new();
        let mut disabled =
            SchedulerController::<Backend>::new(None, f.dir.join("missing/ledger"), "boot".into());
        assert_eq!(
            disabled.reconcile(1, settings(), &f.registry, true).state,
            SchedulerState::Disabled
        );
        assert!(!f.dir.join("missing").exists());
        fs::write(f.dir.join("scheduler"), b"{}").unwrap();
        let mut c = f.controller();
        assert_eq!(
            c.reconcile(1, settings(), &f.registry, true).state,
            SchedulerState::Error
        );
        assert!(c.backend.as_ref().unwrap().writes.is_empty());
        fs::remove_file(f.dir.join("scheduler")).unwrap();
        assert_eq!(
            c.reconcile(1, settings(), &f.registry, true).state,
            SchedulerState::WaitingForGames
        );
    }

    #[test]
    /// Missing, explicit-null, and accepted preference values produce typed runtime inputs.
    fn committed_defaults_and_null() {
        let f = Fixture::new();
        let mut store = Store::open(f.dir.join("settings")).unwrap();
        assert_eq!(SchedulerSettings::from_store(&store), settings());
        let changes = serde_json::json!({"features":{"scheduler_hints":false}, "game_mode":{"ccd_preference":null}, "scheduler":{"normal_preference":"frequency"}});
        store.patch(0, changes.as_object().unwrap());
        assert_eq!(
            SchedulerSettings::from_store(&store),
            SchedulerSettings {
                enabled: false,
                normal: Some(Preference::Frequency),
                game: None
            }
        );
    }
}
