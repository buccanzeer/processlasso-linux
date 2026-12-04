//! Provides boot-scoped game membership recovery and public status for PLL-STATUS-001.
//!
//! Registrations retain private marker tokens and exact process lifetime identities. Public
//! projections contain only the session ID, owner UID, root PID, and launcher-supplied name.
//!
//! # Boundaries
//!
//! This module owns and persists private membership state. Callers authenticate the launcher,
//! supply complete process scans and bounded marker probes, and choose when to reconcile state.
use crate::process_sampler::{ProcessIdentity, ProcessSample};
use serde::{Deserialize, Serialize};
use std::collections::{HashMap, HashSet};
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Write};
use std::os::unix::fs::OpenOptionsExt;
use std::path::{Path, PathBuf};

const MAX_SESSIONS: usize = 256;
const MAX_MEMBERS: usize = 65_536;
const MAX_STATE_BYTES: u64 = 8 * 1024 * 1024;
pub const MAX_SESSION_NAME_BYTES: usize = 256;

/// Private launcher reply containing the public session ID and a 256-bit descendant marker token.
///
/// Keep the token within the launching account; it is absent from public session projections.
#[derive(Serialize)]
pub struct Registration {
    pub id: String,
    pub token: String,
}

/// Public status fields shared with enrolled clients: session ID, owner UID, root PID, and name.
#[derive(Clone, Debug, Serialize)]
pub struct PublicSession {
    pub id: String,
    pub owner_uid: u32,
    pub root_pid: u32,
    pub name: String,
}

/// Boot-local PID and start-time key retained in private session recovery state.
#[derive(Clone, Copy, Debug, Deserialize, Eq, Hash, PartialEq, Serialize)]
struct Identity {
    pid: u32,
    start_time_ticks: u64,
}

impl From<ProcessIdentity> for Identity {
    /// Copy the boot-local kernel lifetime key from a sampler record.
    fn from(value: ProcessIdentity) -> Self {
        Self {
            pid: value.pid,
            start_time_ticks: value.start_time_ticks,
        }
    }
}

/// Private recovery record containing the token, root identity, and verified member identities.
#[derive(Clone, Deserialize, Eq, PartialEq, Serialize)]
struct Session {
    id: String,
    token: String,
    owner_uid: u32,
    root: Identity,
    name: String,
    members: HashSet<Identity>,
}

/// Versioned recovery payload whose process identities are meaningful only for `boot_id`.
#[derive(Clone, Deserialize, Eq, PartialEq, Serialize)]
struct State {
    version: u32,
    boot_id: String,
    sessions: Vec<Session>,
}

/// Owns durable private membership; callers authenticate launches and serialize mutation.
pub struct SessionRegistry {
    path: PathBuf,
    state: State,
    uncertain: bool,
}

impl SessionRegistry {
    /// Load and validate bounded recovery state, retaining process membership only for this boot.
    pub fn open(path: PathBuf, boot_id: String) -> io::Result<Self> {
        if boot_id.is_empty() || boot_id.len() > 128 {
            return Err(invalid("invalid boot ID"));
        }
        let empty = State {
            version: 1,
            boot_id: boot_id.clone(),
            sessions: vec![],
        };
        let state = match File::open(&path) {
            Ok(file) => {
                let mut bytes = Vec::new();
                file.take(MAX_STATE_BYTES + 1).read_to_end(&mut bytes)?;
                if bytes.len() as u64 > MAX_STATE_BYTES {
                    return Err(invalid("session state too large"));
                }
                let saved: State = serde_json::from_slice(&bytes).map_err(invalid)?;
                validate(&saved)?;
                if saved.boot_id == boot_id {
                    saved
                } else {
                    empty
                }
            }
            Err(error) if error.kind() == io::ErrorKind::NotFound => empty,
            Err(error) => return Err(error),
        };
        Ok(Self {
            path,
            state,
            uncertain: false,
        })
    }

    /// Persist a registration before returning its private ID and marker token.
    ///
    /// `caller_uid`, `root`, and `name` come from the authenticated live-peer check and request.
    pub fn register(
        &mut self,
        caller_uid: u32,
        root: ProcessIdentity,
        name: String,
    ) -> io::Result<Registration> {
        self.check_writable()?;
        if root.pid == 0
            || name.trim().is_empty()
            || name.len() > MAX_SESSION_NAME_BYTES
            || name.chars().any(char::is_control)
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "invalid session root or name",
            ));
        }
        let root = Identity::from(root);
        if let Some(existing) = self
            .state
            .sessions
            .iter()
            .find(|session| session.owner_uid == caller_uid && session.root == root)
        {
            return Ok(Registration {
                id: existing.id.clone(),
                token: existing.token.clone(),
            });
        }
        if self.state.sessions.len() >= MAX_SESSIONS {
            return Err(invalid("session limit reached"));
        }
        let reply = Registration {
            id: random_hex()?,
            token: random_hex()?,
        };
        let mut next = self.state.clone();
        next.sessions.push(Session {
            id: reply.id.clone(),
            token: reply.token.clone(),
            owner_uid: caller_uid,
            root,
            name,
            members: HashSet::from([root]),
        });
        self.commit(next)?;
        Ok(reply)
    }

    /// Reconcile a process scan without marker recovery or provisional missing-member retention.
    ///
    /// `None` preserves saved membership. A successful scan retains exact live roots and eligible
    /// descendants of recorded members; sessions with no resulting members are removed.
    pub fn reconcile(&mut self, processes: Option<&[ProcessSample]>) -> io::Result<()> {
        self.reconcile_with_probes(processes, |_, _| false, |_, _| false)
            .map(|_| ())
    }

    /// Reconcile process rows, probe private markers, and check unresolved known lifetimes.
    ///
    /// `processes` is a complete scan or `None` after enumeration failure. Marker probes receive
    /// non-zombie candidates whose four UIDs match the owner and the session's token; probes bound
    /// reads and recheck lifetime and UIDs around `/proc` access. A zombie can anchor traversal to
    /// its live children but never enters membership. Child start times must be at least the
    /// parent's to prevent PID reuse from adopting an older process. The result is true when every
    /// omitted known lifetime is resolved; unresolved members remain provisional and return false.
    pub fn reconcile_with_probes<F, G>(
        &mut self,
        processes: Option<&[ProcessSample]>,
        mut marker_matches: F,
        mut known_lifetime_unresolved: G,
    ) -> io::Result<bool>
    where
        F: FnMut(&ProcessSample, &str) -> bool,
        G: FnMut(ProcessIdentity, u32) -> bool,
    {
        let Some(processes) = processes else {
            return Ok(false);
        };
        self.check_writable()?;
        let observed_pids: HashSet<_> = processes.iter().map(|row| row.identity.pid).collect();
        let mut complete = true;
        let mut next = self.state.clone();
        for session in &mut next.sessions {
            let mut children: HashMap<u32, Vec<&ProcessSample>> = HashMap::new();
            let mut pending = Vec::new();
            for row in processes
                .iter()
                .filter(|row| row.uids == [session.owner_uid; 4])
            {
                children.entry(row.parent_pid).or_default().push(row);
                let identity = Identity::from(row.identity);
                if identity == session.root
                    || session.members.contains(&identity)
                    || (!row.is_zombie && marker_matches(row, &session.token))
                {
                    pending.push(row);
                }
            }
            let mut visited = HashSet::new();
            let mut live = HashSet::new();
            while let Some(parent) = pending.pop() {
                let identity = Identity::from(parent.identity);
                if !visited.insert(identity) {
                    continue;
                }
                if !parent.is_zombie {
                    live.insert(identity);
                }
                if let Some(rows) = children.get(&identity.pid) {
                    pending.extend(
                        rows.iter().copied().filter(|row| {
                            row.identity.start_time_ticks >= identity.start_time_ticks
                        }),
                    );
                }
            }
            for known in &session.members {
                if !observed_pids.contains(&known.pid)
                    && known_lifetime_unresolved(
                        ProcessIdentity {
                            pid: known.pid,
                            start_time_ticks: known.start_time_ticks,
                        },
                        session.owner_uid,
                    )
                {
                    complete = false;
                    live.insert(*known);
                }
            }
            if live.len() > MAX_MEMBERS {
                return Err(invalid("session member limit reached"));
            }
            session.members = live;
        }
        next.sessions.retain(|session| !session.members.is_empty());
        if next != self.state {
            self.commit(next)?;
        }
        Ok(complete)
    }

    /// Persist removal of sessions whose owner UID is no longer enrolled.
    pub fn retain_enrolled(&mut self, enrolled: &HashSet<u32>) -> io::Result<()> {
        let mut next = self.state.clone();
        next.sessions
            .retain(|session| enrolled.contains(&session.owner_uid));
        if next != self.state {
            self.commit(next)?;
        }
        Ok(())
    }

    /// Return public session fields without private marker tokens or member identities.
    pub fn public(&self) -> Vec<PublicSession> {
        self.state
            .sessions
            .iter()
            .map(|session| PublicSession {
                id: session.id.clone(),
                owner_uid: session.owner_uid,
                root_pid: session.root.pid,
                name: session.name.clone(),
            })
            .collect()
    }

    /// Return private process identities for in-daemon policy decisions.
    pub fn member_identities(&self) -> impl Iterator<Item = ProcessIdentity> + '_ {
        self.state
            .sessions
            .iter()
            .flat_map(|session| &session.members)
            .map(|member| ProcessIdentity {
                pid: member.pid,
                start_time_ticks: member.start_time_ticks,
            })
    }

    /// Report whether the current registry contains any public game session.
    pub fn is_active(&self) -> bool {
        !self.state.sessions.is_empty()
    }

    fn check_writable(&self) -> io::Result<()> {
        if self.uncertain {
            return Err(io::Error::other(
                "restart required after uncertain session save",
            ));
        }
        Ok(())
    }

    /// Persist and publish one validated registry replacement.
    fn commit(&mut self, next: State) -> io::Result<()> {
        self.commit_with(next, persist)
    }

    /// Apply one state transition and freeze later mutations after post-rename sync ambiguity.
    ///
    /// `persist` returns whether it renamed the replacement, which determines whether restart is
    /// required to resolve the on-disk state.
    fn commit_with(
        &mut self,
        next: State,
        persist: impl FnOnce(&Path, &State) -> Result<(), (io::Error, bool)>,
    ) -> io::Result<()> {
        self.check_writable()?;
        validate(&next)?;
        if let Err((err, renamed)) = persist(&self.path, &next) {
            self.uncertain = renamed;
            return Err(err);
        }
        self.state = next;
        Ok(())
    }
}

/// Validate private-file bounds and format before accepting recovery or mutations.
fn validate(state: &State) -> io::Result<()> {
    if state.version != 1
        || state.boot_id.is_empty()
        || state.boot_id.len() > 128
        || state.sessions.len() > MAX_SESSIONS
    {
        return Err(invalid("invalid session state"));
    }
    let mut ids = HashSet::new();
    for session in &state.sessions {
        if !ids.insert(&session.id)
            || !is_hex(&session.id)
            || !is_hex(&session.token)
            || session.root.pid == 0
            || session.name.trim().is_empty()
            || session.name.len() > MAX_SESSION_NAME_BYTES
            || session.name.chars().any(char::is_control)
            || session.members.len() > MAX_MEMBERS
        {
            return Err(invalid("invalid session record"));
        }
    }
    Ok(())
}

/// Recognize fixed-size random identifiers without retaining arbitrary recovery text.
fn is_hex(value: &str) -> bool {
    value.len() == 64 && value.bytes().all(|byte| byte.is_ascii_hexdigit())
}

/// Generate 256-bit launch identifiers and marker secrets from the kernel RNG.
fn random_hex() -> io::Result<String> {
    let mut bytes = [0; 32];
    File::open("/dev/urandom")?.read_exact(&mut bytes)?;
    Ok(bytes.iter().map(|byte| format!("{byte:02x}")).collect())
}

/// Replace state through a same-directory exclusive private file and report whether rename occurred.
fn persist(path: &Path, state: &State) -> Result<(), (io::Error, bool)> {
    let parent = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    let bytes = serde_json::to_vec(state).map_err(|err| (invalid(err), false))?;
    if bytes.len() as u64 > MAX_STATE_BYTES {
        return Err((invalid("session state too large"), false));
    }
    let directory = File::open(parent).map_err(|err| (err, false))?;
    let nonce = random_hex().map_err(|err| (err, false))?;
    let temporary = parent.join(format!(".sessions-{nonce}.tmp"));
    let mut created = false;
    let mut renamed = false;
    let result = (|| {
        let mut file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&temporary)?;
        created = true;
        file.write_all(&bytes)?;
        file.sync_all()?;
        fs::rename(&temporary, path)?;
        renamed = true;
        directory.sync_all()
    })();
    if result.is_err() && created && !renamed {
        let _ = fs::remove_file(&temporary);
    }
    result.map_err(|err| (err, renamed))
}

/// Convert validation and serialization failures to the registry's I/O error contract.
fn invalid(error: impl std::fmt::Display) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, error.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Isolate private registry fixtures without adding external test dependencies.
    fn fixture() -> (PathBuf, SessionRegistry) {
        let directory =
            std::env::temp_dir().join(format!("pll-session-test-{}", random_hex().unwrap()));
        fs::create_dir(&directory).unwrap();
        let path = directory.join("sessions.json");
        let registry = SessionRegistry::open(path, "boot-a".into()).unwrap();
        (directory, registry)
    }

    /// Build a complete same-owner sample with an explicit lifetime and parent.
    fn sample(pid: u32, ticks: u64, parent_pid: u32, uid: u32) -> ProcessSample {
        ProcessSample {
            identity: ProcessIdentity {
                pid,
                start_time_ticks: ticks,
            },
            parent_pid,
            comm: "game".into(),
            name: None,
            planned_policy: None,
            uids: [uid; 4],
            nice: 0,
            mem_rss: 0,
            cpu_percent: 0.0,
            gpu_percent: None,
            gpu_memory_used: None,
            is_zombie: false,
        }
    }

    /// Register two owners and keep Game Mode while either verified lifetime remains.
    #[test]
    fn overlapping_owners_and_private_projection() {
        let (directory, mut registry) = fixture();
        let a = sample(11, 1, 1, 1000);
        let b = sample(22, 2, 1, 1001);
        let reply = registry.register(1000, a.identity, "first".into()).unwrap();
        registry
            .register(1001, b.identity, "second".into())
            .unwrap();
        let public = serde_json::to_string(&registry.public()).unwrap();
        assert!(!public.contains(&reply.token));
        assert!(!public.contains("token"));
        registry.reconcile(Some(&[b])).unwrap();
        assert!(registry.is_active());
        assert_eq!(registry.public()[0].owner_uid, 1001);
        registry.reconcile(Some(&[])).unwrap();
        assert!(!registry.is_active());
        fs::remove_dir_all(directory).unwrap();
    }

    /// Preserve surviving descendants through reparenting and reject reused or changed-owner PIDs.
    #[test]
    fn descendants_reparenting_reuse_and_owner_changes() {
        let (directory, mut registry) = fixture();
        let root = sample(11, 1, 1, 1000);
        registry
            .register(1000, root.identity, "game".into())
            .unwrap();
        let child = sample(12, 2, 11, 1000);
        let grandchild = sample(13, 3, 12, 1000);
        registry
            .reconcile(Some(&[grandchild.clone(), child.clone(), root]))
            .unwrap();
        let mut detached = grandchild.clone();
        detached.parent_pid = 1;
        registry.reconcile(Some(&[detached.clone()])).unwrap();
        assert!(registry.is_active());
        // A credential transition makes even a known lifetime ineligible.
        detached.uids[3] = 1001;
        registry
            .reconcile(Some(&[detached, sample(13, 999, 1, 1000)]))
            .unwrap();
        assert!(!registry.is_active());
        fs::remove_dir_all(directory).unwrap();
    }

    /// Missing scans preserve sessions; restart uses exact boot and process lifetime keys.
    #[test]
    fn unavailable_restart_boot_and_reused_root() {
        let (directory, mut registry) = fixture();
        registry
            .register(1000, sample(11, 1, 1, 1000).identity, "game".into())
            .unwrap();
        registry.reconcile(None).unwrap();
        let mut recovered = SessionRegistry::open(registry.path.clone(), "boot-a".into()).unwrap();
        assert!(recovered.is_active());
        let other_boot = SessionRegistry::open(registry.path.clone(), "boot-b".into()).unwrap();
        assert!(!other_boot.is_active());
        recovered
            .reconcile(Some(&[sample(11, 2, 1, 1000), sample(12, 3, 11, 1000)]))
            .unwrap();
        assert!(!recovered.is_active());
        fs::remove_dir_all(directory).unwrap();
    }

    /// Probe detached same-owner children using a private token while rejecting other owners.
    #[test]
    fn marker_recovery_scopes_owner_and_zombies() {
        let (directory, mut registry) = fixture();
        let reply = registry
            .register(1000, sample(11, 1, 1, 1000).identity, "game".into())
            .unwrap();
        let mut zombie = sample(14, 4, 1, 1000);
        zombie.is_zombie = true;
        let mut probed = vec![];
        registry
            .reconcile_with_probes(
                Some(&[sample(12, 2, 1, 1000), sample(13, 3, 1, 1001), zombie]),
                |sample, token| {
                    probed.push(sample.identity.pid);
                    token == reply.token
                },
                |_, _| false,
            )
            .unwrap();
        assert_eq!(probed, vec![12]);
        assert!(registry.is_active());
        registry.retain_enrolled(&HashSet::from([1001])).unwrap();
        assert!(!registry.is_active());
        fs::remove_dir_all(directory).unwrap();
    }

    /// Failed replacement keeps accepted in-memory state, and truncated recovery fails explicitly.
    #[test]
    fn failed_save_and_partial_state() {
        let (directory, mut registry) = fixture();
        registry
            .register(1000, sample(11, 1, 1, 1000).identity, "game".into())
            .unwrap();
        let old_path = registry.path.clone();
        let accepted = fs::read(&old_path).unwrap();
        // Renaming a regular temporary file over a directory fails after its contents were synced.
        let obstructed = directory.join("obstructed");
        fs::create_dir(&obstructed).unwrap();
        registry.path = obstructed;
        assert!(registry
            .register(1001, sample(22, 2, 1, 1001).identity, "other".into())
            .is_err());
        assert_eq!(registry.public().len(), 1);
        assert_eq!(fs::read(&old_path).unwrap(), accepted);
        assert_eq!(fs::read_dir(&directory).unwrap().count(), 2);
        fs::write(&old_path, b"{\"version\":1").unwrap();
        assert!(SessionRegistry::open(old_path, "boot-a".into()).is_err());
        fs::remove_dir_all(directory).unwrap();
    }

    /// Check that unresolved missing members remain provisional and a later scan resolves them.
    #[test]
    fn preserves_temporarily_unreadable_member_and_recovers() {
        let (directory, mut registry) = fixture();
        let root = sample(11, 4, 1, 1000);
        registry
            .register(1000, root.identity, "game".into())
            .unwrap();
        let complete = registry
            .reconcile_with_probes(
                Some(&[]),
                |_, _| false,
                |identity, uid| identity == root.identity && uid == 1000,
            )
            .unwrap();
        assert!(!complete);
        assert!(registry.is_active());
        assert!(registry
            .reconcile_with_probes(Some(&[root]), |_, _| false, |_, _| false)
            .unwrap());
        assert!(registry.is_active());
        registry.reconcile(Some(&[])).unwrap();
        assert!(!registry.is_active());
        fs::remove_dir_all(directory).unwrap();
    }

    /// Check that zombie ancestry preserves live children while PID reuse cannot adopt older rows.
    #[test]
    fn zombie_can_anchor_a_live_child_but_reused_parent_cannot_adopt_older_child() {
        let (directory, mut registry) = fixture();
        let mut root = sample(11, 4, 1, 1000);
        registry
            .register(1000, root.identity, "game".into())
            .unwrap();
        root.is_zombie = true;
        registry
            .reconcile(Some(&[
                root.clone(),
                sample(12, 2, 11, 1000),
                sample(13, 5, 11, 1000),
            ]))
            .unwrap();
        assert_eq!(registry.state.sessions[0].members.len(), 1);
        assert!(registry.state.sessions[0]
            .members
            .contains(&sample(13, 5, 1, 1000).identity.into()));
        registry.reconcile(Some(&[root])).unwrap();
        assert!(!registry.is_active());
        fs::remove_dir_all(directory).unwrap();
    }

    /// Check that directory-sync ambiguity freezes mutations until restart reloads the replacement.
    #[test]
    fn directory_sync_failure_freezes_mutations_until_reopen() {
        let (directory, mut registry) = fixture();
        let root = sample(11, 4, 1, 1000);
        registry
            .register(1000, root.identity, "game".into())
            .unwrap();
        let mut next = registry.state.clone();
        next.sessions.clear();
        let result = registry.commit_with(next, |path, value| {
            persist(path, value).unwrap();
            Err((
                io::Error::other("injected directory sync failure after rename"),
                true,
            ))
        });
        assert!(result.is_err());
        assert!(registry.is_active());
        assert!(registry.reconcile(Some(&[])).is_err());
        assert!(registry
            .register(1000, root.identity, "game".into())
            .is_err());
        let recovered = SessionRegistry::open(registry.path.clone(), "boot-a".into()).unwrap();
        assert!(!recovered.is_active());
        fs::remove_dir_all(directory).unwrap();
    }
}
