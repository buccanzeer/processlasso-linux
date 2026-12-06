//! Provides typed scheduler preference reconciliation and durable restoration state for PLL-STATUS-001.
//!
//! The core accepts normal and game preferences, aggregate game activity, and a caller-supplied
//! backend. It persists write intent before applying a target and retains ownership for retries.
//!
//! # Boundaries
//!
//! This module owns boot-scoped reconciliation state and calls only the `SchedulerBackend` supplied
//! by its caller. Post-rename durability uncertainty freezes mutations until the ledger is reopened.
//! Tests use fixture backends to check preference transitions and restoration.

use serde::{Deserialize, Serialize};
use std::fs::{self, OpenOptions};
use std::io::{self, Read, Write};
use std::os::unix::fs::OpenOptionsExt;
use std::path::{Path, PathBuf};
use std::str::FromStr;
use std::sync::atomic::{AtomicU64, Ordering};

/// Typed AMD X3D scheduler preferences accepted by the PLL-STATUS-001 reconciliation core.
#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Preference {
    Cache,
    Frequency,
}

impl FromStr for Preference {
    type Err = io::Error;

    /// Parse a kernel value; reject unknown modes before any backend operation.
    fn from_str(value: &str) -> io::Result<Self> {
        match value.trim() {
            "cache" => Ok(Self::Cache),
            "frequency" => Ok(Self::Frequency),
            _ => Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "unsupported scheduler preference",
            )),
        }
    }
}

/// Typed boundary through which a caller observes or changes the selected scheduler preference.
pub trait SchedulerBackend {
    /// Return the current established preference or an observation error.
    fn read(&mut self) -> io::Result<Preference>;
    /// Apply one allowed preference, returning errors for reconciliation retry.
    fn apply(&mut self, preference: Preference) -> io::Result<()>;
}

/// Boot-local original preference and the last target recorded for safe retry.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
struct Ownership {
    original: Preference,
    target: Preference,
    normal: Option<Preference>,
}

/// Versioned recovery envelope; `None` ownership records that restoration completed.
#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Ledger {
    version: u32,
    boot_id: String,
    ownership: Option<Ownership>,
}

/// Reconcile committed preferences and aggregate game activity through a typed backend.
pub struct Scheduler {
    path: PathBuf,
    boot_id: String,
    ownership: Option<Ownership>,
    recovery_required: bool,
    #[cfg(test)]
    fail_directory_sync: bool,
}

impl Scheduler {
    /// Load bounded recovery state for `boot_id`; ownership from another boot is discarded.
    pub fn open(path: impl Into<PathBuf>, boot_id: &str) -> io::Result<Self> {
        if boot_id.is_empty() || boot_id.len() > 128 {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "invalid boot identity",
            ));
        }
        let path = path.into();
        let ownership = match fs::File::open(&path) {
            Ok(file) => {
                let mut bytes = Vec::new();
                file.take(16_385).read_to_end(&mut bytes)?;
                if bytes.len() > 16_384 {
                    return Err(io::Error::new(
                        io::ErrorKind::InvalidData,
                        "scheduler ledger too large",
                    ));
                }
                let ledger: Ledger = serde_json::from_slice(&bytes)
                    .map_err(|error| io::Error::new(io::ErrorKind::InvalidData, error))?;
                if ledger.version != 1 {
                    return Err(io::Error::new(
                        io::ErrorKind::InvalidData,
                        "unsupported scheduler ledger",
                    ));
                }
                if ledger.boot_id == boot_id {
                    ledger.ownership
                } else {
                    None
                }
            }
            Err(error) if error.kind() == io::ErrorKind::NotFound => None,
            Err(error) => return Err(error),
        };
        Ok(Self {
            path,
            boot_id: boot_id.to_owned(),
            ownership,
            recovery_required: false,
            #[cfg(test)]
            fail_directory_sync: false,
        })
    }

    /// Report PLL-STATUS-001 durability uncertainty requiring a fresh ledger open.
    pub fn recovery_required(&self) -> bool {
        self.recovery_required
    }

    /// Resolve an uncertain rename by successfully syncing and reopening the private ledger.
    pub fn recover_if_required(&mut self) -> io::Result<()> {
        if self.recovery_required {
            fs::File::open(self.ledger_directory())?.sync_all()?;
            fs::metadata(&self.path)?;
            *self = Self::open(self.path.clone(), &self.boot_id)?;
        }
        Ok(())
    }

    /// Reconcile enabled state, aggregate game activity, normal and game targets through `backend`.
    ///
    /// Game activity is independent of connected clients. The first active game captures the
    /// original preference, game targets apply while active, and the latest normal target is used
    /// for last-game restoration. Missing targets fall back to the captured original as needed.
    /// Durable intent is saved before each backend mutation so failures can be retried. A returned
    /// preference was observed or verified by the backend. An idle no-op returns `None`.
    pub fn reconcile(
        &mut self,
        backend: &mut impl SchedulerBackend,
        enabled: bool,
        game_active: bool,
        normal: Option<Preference>,
        game: Option<Preference>,
    ) -> io::Result<Option<Preference>> {
        if self.recovery_required {
            return Err(io::Error::other(
                "scheduler ledger requires reopen after directory sync failure",
            ));
        }
        let selected = if enabled && game_active {
            game.or(normal)
        } else {
            normal
        };
        if self.ownership.is_none() && (!enabled || selected.is_none()) {
            return Ok(None);
        }
        let original = match self.ownership.as_ref() {
            Some(owned) => owned.original,
            None => backend.read()?,
        };
        let target = if enabled {
            selected.unwrap_or(original)
        } else {
            normal.unwrap_or(original)
        };
        let release = !enabled || selected.is_none();
        let intent = Ownership {
            original,
            target,
            normal,
        };
        // Keep durable intent on backend failure, including failed last-game restoration.
        if self.ownership.as_ref() != Some(&intent) {
            self.persist(Some(intent.clone()))?;
            self.ownership = Some(intent);
        }
        if backend.read()? != target {
            backend.apply(target)?;
        }
        if release {
            // A failed completion save retains ownership so a later tick can retry safely.
            self.persist(None)?;
            self.ownership = None;
        }
        Ok(Some(target))
    }

    fn ledger_directory(&self) -> &Path {
        self.path
            .parent()
            .filter(|path| !path.as_os_str().is_empty())
            .unwrap_or(Path::new("."))
    }

    /// Atomically sync a private ledger and its directory before exposing new ownership.
    fn persist(&mut self, ownership: Option<Ownership>) -> io::Result<()> {
        static NEXT: AtomicU64 = AtomicU64::new(0);
        let parent = self.ledger_directory().to_path_buf();
        let temporary = parent.join(format!(
            ".scheduler-{}-{}.tmp",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        let mut owns_temporary = false;
        let result = (|| {
            let mut file = OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .open(&temporary)?;
            owns_temporary = true;
            let ledger = Ledger {
                version: 1,
                boot_id: self.boot_id.clone(),
                ownership,
            };
            serde_json::to_writer(&mut file, &ledger).map_err(io::Error::other)?;
            file.write_all(b"\n")?;
            file.sync_all()?;
            fs::rename(&temporary, &self.path)?;
            owns_temporary = false;
            // Rename already changed visible state; any following failure requires reload.
            #[cfg(test)]
            let directory_sync = if std::mem::take(&mut self.fail_directory_sync) {
                Err(io::Error::other("injected directory sync failure"))
            } else {
                fs::File::open(&parent).and_then(|file| file.sync_all())
            };
            #[cfg(not(test))]
            let directory_sync = fs::File::open(&parent).and_then(|file| file.sync_all());
            if directory_sync.is_err() {
                self.recovery_required = true;
            }
            directory_sync
        })();
        if result.is_err() && owns_temporary {
            let _ = fs::remove_file(&temporary);
        }
        result
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Fixture backend records typed mutations and injects one write failure.
    struct Backend {
        current: Preference,
        writes: Vec<Preference>,
        fail: bool,
    }
    impl SchedulerBackend for Backend {
        /// Return fixture mode without host access.
        fn read(&mut self) -> io::Result<Preference> {
            Ok(self.current)
        }
        /// Record allowed writes, optionally returning a retryable fixture error.
        fn apply(&mut self, preference: Preference) -> io::Result<()> {
            if self.fail {
                self.fail = false;
                return Err(io::Error::other("injected failure"));
            }
            self.current = preference;
            self.writes.push(preference);
            Ok(())
        }
    }

    /// Each test owns an isolated directory and removes only its own ledger fixture.
    struct Fixture {
        directory: PathBuf,
        backend: Backend,
    }
    impl Fixture {
        /// Allocate a unique temporary ledger and frequency-mode backend.
        fn new() -> Self {
            static NEXT: AtomicU64 = AtomicU64::new(0);
            let directory = std::env::temp_dir().join(format!(
                "pll-scheduler-test-{}-{}",
                std::process::id(),
                NEXT.fetch_add(1, Ordering::Relaxed)
            ));
            fs::create_dir(&directory).unwrap();
            Self {
                directory,
                backend: Backend {
                    current: Preference::Frequency,
                    writes: vec![],
                    fail: false,
                },
            }
        }
        /// Open the fixture's persistent state for the chosen boot.
        fn open(&self, boot: &str) -> Scheduler {
            Scheduler::open(self.directory.join("ledger.json"), boot).unwrap()
        }
    }
    impl Drop for Fixture {
        /// Remove this test's fixture artifacts after all assertions.
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.directory);
        }
    }

    #[test]
    /// Overlapping eligible games keep game mode until the aggregate last exit.
    fn overlapping_sessions_restore_after_last_exit() {
        let mut f = Fixture::new();
        let mut scheduler = f.open("boot");
        for _live_games in [1, 2, 1] {
            scheduler
                .reconcile(&mut f.backend, true, true, None, Some(Preference::Cache))
                .unwrap();
            assert_eq!(f.backend.current, Preference::Cache);
        }
        assert_eq!(f.backend.writes, vec![Preference::Cache]);
        scheduler
            .reconcile(&mut f.backend, true, false, None, Some(Preference::Cache))
            .unwrap();
        assert_eq!(
            f.backend.writes,
            vec![Preference::Cache, Preference::Frequency]
        );
        assert!(f.open("boot").ownership.is_none());
    }

    #[test]
    /// A normal edit during games survives restart and becomes the last-exit target.
    fn normal_edit_survives_restart() {
        let mut f = Fixture::new();
        let mut scheduler = f.open("boot");
        scheduler
            .reconcile(&mut f.backend, true, true, None, Some(Preference::Cache))
            .unwrap();
        scheduler
            .reconcile(
                &mut f.backend,
                true,
                true,
                Some(Preference::Cache),
                Some(Preference::Cache),
            )
            .unwrap();
        assert_eq!(
            f.open("boot").ownership.unwrap().normal,
            Some(Preference::Cache)
        );
        let mut scheduler = f.open("boot");
        scheduler
            .reconcile(
                &mut f.backend,
                true,
                false,
                Some(Preference::Cache),
                Some(Preference::Cache),
            )
            .unwrap();
        assert_eq!(f.backend.current, Preference::Cache);
        scheduler
            .reconcile(&mut f.backend, true, false, None, None)
            .unwrap();
        assert_eq!(f.backend.current, Preference::Frequency);
    }

    #[test]
    /// Game preference edits apply immediately while normal edits remain deferred.
    fn live_preference_edits() {
        let mut f = Fixture::new();
        let mut scheduler = f.open("boot");
        scheduler
            .reconcile(&mut f.backend, true, true, None, Some(Preference::Cache))
            .unwrap();
        scheduler
            .reconcile(
                &mut f.backend,
                true,
                true,
                Some(Preference::Cache),
                Some(Preference::Frequency),
            )
            .unwrap();
        assert_eq!(f.backend.current, Preference::Frequency);
        scheduler
            .reconcile(&mut f.backend, true, false, Some(Preference::Cache), None)
            .unwrap();
        assert_eq!(f.backend.current, Preference::Cache);
    }

    #[test]
    /// Failed last-exit restoration retains intent across daemon restart for retry.
    fn failed_restore_retries_after_restart() {
        let mut f = Fixture::new();
        let mut scheduler = f.open("boot");
        scheduler
            .reconcile(&mut f.backend, true, true, None, Some(Preference::Cache))
            .unwrap();
        f.backend.fail = true;
        assert!(scheduler
            .reconcile(&mut f.backend, true, false, None, None)
            .is_err());
        assert_eq!(
            f.open("boot").ownership.unwrap().target,
            Preference::Frequency
        );
        let mut scheduler = f.open("boot");
        scheduler
            .reconcile(&mut f.backend, true, false, None, None)
            .unwrap();
        assert_eq!(f.backend.current, Preference::Frequency);
        assert!(f.open("boot").ownership.is_none());
    }

    #[test]
    /// A persisted activation intent also restores correctly after an interrupted write.
    fn failed_activation_preserves_original() {
        let mut f = Fixture::new();
        let mut scheduler = f.open("boot");
        f.backend.fail = true;
        assert!(scheduler
            .reconcile(&mut f.backend, true, true, None, Some(Preference::Cache))
            .is_err());
        let mut scheduler = f.open("boot");
        scheduler
            .reconcile(&mut f.backend, true, true, None, Some(Preference::Cache))
            .unwrap();
        scheduler
            .reconcile(&mut f.backend, true, false, None, None)
            .unwrap();
        assert_eq!(f.backend.current, Preference::Frequency);
    }

    #[test]
    /// Prior-boot state never causes restoration against a new boot's hardware state.
    fn boot_mismatch_discards_ownership() {
        let mut f = Fixture::new();
        f.open("old")
            .reconcile(&mut f.backend, true, true, None, Some(Preference::Cache))
            .unwrap();
        let mut scheduler = f.open("new");
        scheduler
            .reconcile(&mut f.backend, true, false, None, None)
            .unwrap();
        assert_eq!(f.backend.current, Preference::Cache);
        assert_eq!(f.backend.writes.len(), 1);
    }

    #[test]
    /// Ledger persistence failure prevents the scheduler mutation.
    fn intent_failure_prevents_write() {
        let mut f = Fixture::new();
        let mut scheduler = Scheduler::open(f.directory.join("missing/ledger"), "boot").unwrap();
        assert!(scheduler
            .reconcile(&mut f.backend, true, true, None, Some(Preference::Cache))
            .is_err());
        assert!(f.backend.writes.is_empty());
    }

    #[test]
    /// Disabling or removing the game preference releases to the committed normal mode.
    fn disable_and_remove_game_preference() {
        let mut f = Fixture::new();
        let mut scheduler = f.open("boot");
        scheduler
            .reconcile(
                &mut f.backend,
                true,
                true,
                Some(Preference::Frequency),
                Some(Preference::Cache),
            )
            .unwrap();
        scheduler
            .reconcile(
                &mut f.backend,
                true,
                true,
                Some(Preference::Frequency),
                None,
            )
            .unwrap();
        assert_eq!(f.backend.current, Preference::Frequency);
        scheduler
            .reconcile(&mut f.backend, true, true, None, Some(Preference::Cache))
            .unwrap();
        scheduler
            .reconcile(
                &mut f.backend,
                false,
                true,
                Some(Preference::Frequency),
                Some(Preference::Cache),
            )
            .unwrap();
        assert_eq!(f.backend.current, Preference::Frequency);
        assert!(f.open("boot").ownership.is_none());
    }

    #[test]
    /// Unsupported values and corrupt ledgers fail closed before backend writes.
    fn invalid_inputs_rejected() {
        assert_eq!("cache\n".parse::<Preference>().unwrap(), Preference::Cache);
        assert!("future-mode".parse::<Preference>().is_err());
        let f = Fixture::new();
        fs::write(f.directory.join("ledger.json"), b"{}").unwrap();
        assert!(Scheduler::open(f.directory.join("ledger.json"), "boot").is_err());
        assert!(Scheduler::open(f.directory.join("other"), "").is_err());
    }

    #[test]
    /// PLL-STATUS-001 freezes an uncertain activation before hardware writes until reopen.
    fn post_rename_failure_requires_reopen() {
        let mut f = Fixture::new();
        let mut scheduler = f.open("boot");
        scheduler.fail_directory_sync = true;
        assert!(scheduler
            .reconcile(&mut f.backend, true, true, None, Some(Preference::Cache))
            .is_err());
        assert!(scheduler.recovery_required());
        assert!(f.backend.writes.is_empty());
        assert!(scheduler
            .reconcile(&mut f.backend, true, true, None, Some(Preference::Cache))
            .is_err());
        assert!(f.backend.writes.is_empty());
        scheduler.recover_if_required().unwrap();
        assert!(!scheduler.recovery_required());
        scheduler
            .reconcile(&mut f.backend, false, false, None, None)
            .unwrap();
        assert_eq!(f.backend.current, Preference::Frequency);
        assert!(f.open("boot").ownership.is_none());
    }

    #[test]
    /// PLL-STATUS-001 freezes uncertain release and reloads the visible completion record.
    fn post_rename_release_failure_requires_reopen() {
        let mut f = Fixture::new();
        let mut scheduler = f.open("boot");
        scheduler
            .reconcile(&mut f.backend, true, true, None, Some(Preference::Cache))
            .unwrap();
        // Keep intent identical so the injected failure targets completion, after restoration.
        scheduler
            .reconcile(
                &mut f.backend,
                true,
                false,
                Some(Preference::Frequency),
                None,
            )
            .unwrap();
        scheduler.fail_directory_sync = true;
        assert!(scheduler
            .reconcile(
                &mut f.backend,
                false,
                false,
                Some(Preference::Frequency),
                None
            )
            .is_err());
        assert!(scheduler.recovery_required());
        let writes = f.backend.writes.len();
        assert!(scheduler
            .reconcile(&mut f.backend, true, true, None, Some(Preference::Cache))
            .is_err());
        assert_eq!(f.backend.writes.len(), writes);
        scheduler.recover_if_required().unwrap();
        assert!(!scheduler.recovery_required());
        assert!(f.open("boot").ownership.is_none());
    }

    #[test]
    /// PLL-STATUS-001 permits retry after a failure before the visible ledger rename.
    fn pre_rename_failure_remains_retryable() {
        let mut f = Fixture::new();
        let parent = f.directory.join("missing");
        let mut scheduler = Scheduler::open(parent.join("ledger"), "boot").unwrap();
        assert!(scheduler
            .reconcile(&mut f.backend, true, true, None, Some(Preference::Cache))
            .is_err());
        assert!(!scheduler.recovery_required());
        fs::create_dir(parent).unwrap();
        scheduler
            .reconcile(&mut f.backend, true, true, None, Some(Preference::Cache))
            .unwrap();
        assert_eq!(f.backend.writes, vec![Preference::Cache]);
    }
}
