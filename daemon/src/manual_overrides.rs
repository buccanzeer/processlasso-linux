//! Provides a durable boot-local ledger of manual policy claims keyed by owner, process lifetime,
//! and field.
//!
//! A committed claim suppresses automatic policy for that field on the same lifetime. Unconfirmed
//! outcomes retain the claim so an interrupted helper reply cannot restore automatic ownership.
//!
//! # Boundaries
//!
//! The store validates bounded records and publishes mutations only after private atomic replacement
//! succeeds. Callers serialize mutations and remove claims only after a fresh scan proves lifetimes
//! ended.
use crate::process_sampler::ProcessIdentity;
use serde::{Deserialize, Serialize};
use std::collections::{HashMap, HashSet};
use std::fs::File;
use std::io::{self, Read};
use std::path::{Path, PathBuf};

const MAX_MARKS: usize = 65_536;
const MAX_STATE_BYTES: u64 = 8 * 1024 * 1024;

/// Independently suppressed automatic policy fields for PLL-STATUS-001.
#[derive(Clone, Copy, Debug, Deserialize, Eq, Hash, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum PolicyField {
    Affinity,
    Nice,
    IoPriority,
}

/// One authenticated owner's intent for an exact kernel process lifetime and field.
#[derive(Clone, Copy, Debug, Deserialize, Eq, Hash, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
struct Mark {
    uid: u32,
    identity: ProcessIdentity,
    field: PolicyField,
}

/// Versioned, bounded recovery envelope scoped to a single kernel boot.
#[derive(Clone, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
struct State {
    version: u32,
    boot_id: String,
    marks: Vec<Mark>,
}

/// Owns durable manual intent; a failed directory sync freezes further changes until reopen.
pub struct ManualOverrides {
    path: PathBuf,
    state: State,
    marks: HashSet<Mark>,
    uncertain: bool,
}

impl ManualOverrides {
    /// Load bounded validated records, discarding lifetimes from another boot (PLL-STATUS-001).
    pub fn open(path: PathBuf, boot_id: &str) -> io::Result<Self> {
        let empty = State {
            version: 1,
            boot_id: boot_id.into(),
            marks: vec![],
        };
        validate(&empty)?;
        let state = match File::open(&path) {
            Ok(file) => {
                let mut bytes = Vec::new();
                file.take(MAX_STATE_BYTES + 1).read_to_end(&mut bytes)?;
                if bytes.len() as u64 > MAX_STATE_BYTES {
                    return Err(invalid("manual override state too large"));
                }
                let saved: State = serde_json::from_slice(&bytes).map_err(invalid)?;
                validate(&saved)?;
                if saved.boot_id == boot_id {
                    saved
                } else {
                    empty
                }
            }
            Err(err) if err.kind() == io::ErrorKind::NotFound => empty,
            Err(err) => return Err(err),
        };
        let marks = state.marks.iter().copied().collect();
        Ok(Self {
            path,
            state,
            marks,
            uncertain: false,
        })
    }

    /// Automatic policy must wait for reopen after an ambiguous state replacement.
    pub fn is_certain(&self) -> bool {
        !self.uncertain
    }

    /// Return whether this exact owner, lifetime and field has durable manual intent.
    pub fn contains(&self, uid: u32, identity: ProcessIdentity, field: PolicyField) -> bool {
        self.marks.contains(&Mark {
            uid,
            identity,
            field,
        })
    }

    /// Persist intent before helper dispatch; return true only when a new mark was committed.
    pub fn record(
        &mut self,
        uid: u32,
        identity: ProcessIdentity,
        field: PolicyField,
    ) -> io::Result<bool> {
        self.check_writable()?;
        if self.contains(uid, identity, field) {
            return Ok(false);
        }
        let mut next = self.state.clone();
        next.marks.push(Mark {
            uid,
            identity,
            field,
        });
        self.commit(next)?;
        Ok(true)
    }

    /// Persist removal of one newly rejected intent, preserving other owners and fields.
    pub fn remove(
        &mut self,
        uid: u32,
        identity: ProcessIdentity,
        field: PolicyField,
    ) -> io::Result<()> {
        self.check_writable()?;
        let removed = Mark {
            uid,
            identity,
            field,
        };
        if !self.marks.contains(&removed) {
            return Ok(());
        }
        let mut next = self.state.clone();
        next.marks.retain(|mark| *mark != removed);
        self.commit(next)
    }

    /// Persist only identities accepted by the caller's owner/lifetime liveness predicate.
    /// The predicate runs once per owner/lifetime, retaining all its fields consistently.
    pub fn retain(&mut self, mut keep: impl FnMut(u32, ProcessIdentity) -> bool) -> io::Result<()> {
        self.check_writable()?;
        let mut decisions = HashMap::new();
        let mut accepted = |mark: &Mark| {
            *decisions
                .entry((mark.uid, mark.identity))
                .or_insert_with(|| keep(mark.uid, mark.identity))
        };
        if self.state.marks.iter().all(&mut accepted) {
            return Ok(());
        }
        let mut next = self.state.clone();
        next.marks.retain(accepted);
        self.commit(next)
    }

    /// Reject mutations after ambiguous persistence until disk state is reloaded.
    fn check_writable(&self) -> io::Result<()> {
        if self.uncertain {
            return Err(io::Error::other(
                "restart required after uncertain manual override save",
            ));
        }
        Ok(())
    }

    /// Validate and durably replace state before publishing the accepted in-memory marks.
    fn commit(&mut self, next: State) -> io::Result<()> {
        self.commit_with(next, persist)
    }

    /// Apply one replacement and freeze after errors that follow successful rename.
    fn commit_with(
        &mut self,
        next: State,
        persist: impl FnOnce(&Path, &State) -> Result<(), (io::Error, bool)>,
    ) -> io::Result<()> {
        self.check_writable()?;
        let marks = validate(&next)?;
        if let Err((err, renamed)) = persist(&self.path, &next) {
            self.uncertain = renamed;
            return Err(err);
        }
        self.state = next;
        self.marks = marks;
        Ok(())
    }
}

/// Enforce bounded records, valid Linux identities and unique owner/lifetime/field marks.
fn validate(state: &State) -> io::Result<HashSet<Mark>> {
    if state.version != 1
        || state.boot_id.is_empty()
        || state.boot_id.len() > 128
        || state.boot_id.chars().any(char::is_control)
        || state.marks.len() > MAX_MARKS
    {
        return Err(invalid("invalid manual override state"));
    }
    let mut seen = HashSet::new();
    for mark in &state.marks {
        if matches!(mark.uid, 0 | u32::MAX)
            || mark.identity.pid == 0
            || mark.identity.pid > i32::MAX as u32
            || mark.identity.start_time_ticks == 0
            || !seen.insert(*mark)
        {
            return Err(invalid("invalid manual override record"));
        }
    }
    Ok(seen)
}

/// Serialize within the recovery byte bound and use private atomic replacement.
fn persist(path: &Path, state: &State) -> Result<(), (io::Error, bool)> {
    let bytes = serde_json::to_vec(state).map_err(|err| (invalid(err), false))?;
    if bytes.len() as u64 > MAX_STATE_BYTES {
        return Err((invalid("manual override state too large"), false));
    }
    crate::private_state::replace(path, &bytes, "manual-overrides")
}

/// Convert malformed recovery records into the store's explicit I/O error contract.
fn invalid(error: impl std::fmt::Display) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, error.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::os::unix::fs::PermissionsExt;
    use std::sync::atomic::{AtomicUsize, Ordering};
    static NEXT: AtomicUsize = AtomicUsize::new(0);

    /// Create an isolated boot-local store for persistence checks.
    fn fixture() -> (PathBuf, ManualOverrides, ProcessIdentity) {
        let directory = std::env::temp_dir().join(format!(
            "pll-manual-test-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir(&directory).unwrap();
        let store = ManualOverrides::open(directory.join("manual.json"), "boot-a").unwrap();
        (
            directory,
            store,
            ProcessIdentity {
                pid: 11,
                start_time_ticks: 123,
            },
        )
    }

    /// Recover this boot only, with exact owner/lifetime/field isolation and private permissions.
    #[test]
    fn recovery_isolation_and_mode() {
        let (directory, mut store, identity) = fixture();
        assert!(store.record(1000, identity, PolicyField::Nice).unwrap());
        assert!(!store.record(1000, identity, PolicyField::Nice).unwrap());
        assert_eq!(
            fs::metadata(&store.path).unwrap().permissions().mode() & 0o777,
            0o600
        );
        let recovered = ManualOverrides::open(store.path.clone(), "boot-a").unwrap();
        assert!(recovered.contains(1000, identity, PolicyField::Nice));
        assert!(!recovered.contains(1001, identity, PolicyField::Nice));
        assert!(!recovered.contains(
            1000,
            ProcessIdentity {
                start_time_ticks: 124,
                ..identity
            },
            PolicyField::Nice
        ));
        assert!(!recovered.contains(1000, identity, PolicyField::Affinity));
        assert!(!ManualOverrides::open(store.path.clone(), "boot-b")
            .unwrap()
            .contains(1000, identity, PolicyField::Nice));
        store.record(1000, identity, PolicyField::Affinity).unwrap();
        store.remove(1000, identity, PolicyField::Nice).unwrap();
        assert!(store.contains(1000, identity, PolicyField::Affinity));
        store
            .retain(|uid, id| uid != 1000 || id != identity)
            .unwrap();
        assert!(!ManualOverrides::open(store.path.clone(), "boot-a")
            .unwrap()
            .contains(1000, identity, PolicyField::Affinity));
        fs::remove_dir_all(directory).unwrap();
    }

    /// A failed rename preserves previously accepted marks and cleans the temporary file.
    #[test]
    fn failed_persistence_preserves_marks() {
        let (directory, mut store, identity) = fixture();
        store.record(1000, identity, PolicyField::Nice).unwrap();
        let accepted_path = store.path.clone();
        let accepted = fs::read(&accepted_path).unwrap();
        store.path = directory.join("obstruction");
        fs::create_dir(&store.path).unwrap();
        assert!(store.record(1000, identity, PolicyField::Affinity).is_err());
        assert!(store.contains(1000, identity, PolicyField::Nice));
        assert!(!store.contains(1000, identity, PolicyField::Affinity));
        assert_eq!(fs::read(&accepted_path).unwrap(), accepted);
        assert_eq!(fs::read_dir(&directory).unwrap().count(), 2);
        fs::remove_dir_all(directory).unwrap();
    }

    /// Post-rename errors freeze writes while a reopen resolves the durable replacement.
    #[test]
    fn post_rename_failure_freezes_mutations() {
        let (directory, mut store, identity) = fixture();
        store.record(1000, identity, PolicyField::Nice).unwrap();
        let mut next = store.state.clone();
        next.marks.clear();
        assert!(store
            .commit_with(next, |path, state| {
                persist(path, state).unwrap();
                Err((io::Error::other("injected sync failure"), true))
            })
            .is_err());
        assert!(store.contains(1000, identity, PolicyField::Nice));
        assert!(store.record(1000, identity, PolicyField::Nice).is_err());
        assert!(store.remove(1000, identity, PolicyField::Nice).is_err());
        assert!(store.retain(|_, _| true).is_err());
        assert!(!ManualOverrides::open(store.path.clone(), "boot-a")
            .unwrap()
            .contains(1000, identity, PolicyField::Nice));
        fs::remove_dir_all(directory).unwrap();
    }

    /// Reject duplicate, invalid and oversized recovery payloads before accepting records.
    #[test]
    fn malformed_recovery_is_rejected() {
        let (directory, mut store, identity) = fixture();
        store.record(1000, identity, PolicyField::Nice).unwrap();
        let mut invalid_state = store.state.clone();
        invalid_state.marks.push(invalid_state.marks[0]);
        fs::write(&store.path, serde_json::to_vec(&invalid_state).unwrap()).unwrap();
        assert!(ManualOverrides::open(store.path.clone(), "boot-a").is_err());
        invalid_state.marks.pop();
        invalid_state.marks[0].identity.start_time_ticks = 0;
        fs::write(&store.path, serde_json::to_vec(&invalid_state).unwrap()).unwrap();
        assert!(ManualOverrides::open(store.path.clone(), "boot-a").is_err());
        fs::write(&store.path, vec![b' '; MAX_STATE_BYTES as usize + 1]).unwrap();
        assert!(ManualOverrides::open(store.path.clone(), "boot-a").is_err());
        fs::remove_dir_all(directory).unwrap();
    }
}
