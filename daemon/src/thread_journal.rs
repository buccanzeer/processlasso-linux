//! Bounded boot-local per-thread recovery storage (PLL-STATUS-001).
//! Policy records own value validation; this journal owns durable snapshots and lifetime scope.
use crate::process_sampler::ProcessIdentity;
use serde::{de::DeserializeOwned, Deserialize, Serialize};
use std::collections::{HashMap, HashSet};
use std::fs::File;
use std::io::{self, Read};
use std::path::{Path, PathBuf};

const MAX_RECORDS: usize = 65_536;
const MAX_BYTES: u64 = 16 * 1024 * 1024;

/// Policy record contract: exact owner/thread lifetimes and policy-specific validity.
pub(crate) trait ThreadRecord: Clone + Eq + Serialize + DeserializeOwned {
    /// Return the owning account and process lifetime (PLL-STATUS-001).
    fn owner(&self) -> (u32, ProcessIdentity);
    /// Return the tracked thread lifetime (PLL-STATUS-001).
    fn thread(&self) -> ProcessIdentity;
    /// Check policy-specific recovery values (PLL-STATUS-001).
    fn valid(&self) -> bool;
}

/// Version-one wire envelope; field names preserve existing ledger files (PLL-STATUS-001).
#[derive(Clone, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Snapshot<R> {
    version: u8,
    boot: String,
    pub(crate) records: Vec<R>,
}

/// Own durable state; ambiguous replacement freezes mutation until reopen (PLL-STATUS-001).
pub(crate) struct ThreadJournal<R> {
    pub(crate) path: PathBuf,
    pub(crate) state: Snapshot<R>,
    pub(crate) uncertain: bool,
    prefix: &'static str,
}

impl<R: ThreadRecord> ThreadJournal<R> {
    /// Load bounded validated records for this boot; preserve malformed-file errors.
    pub(crate) fn open(path: PathBuf, boot: &str, prefix: &'static str) -> io::Result<Self> {
        let empty = Snapshot {
            version: 1,
            boot: boot.into(),
            records: vec![],
        };
        validate(&empty, prefix)?;
        let mut state = match File::open(&path) {
            Ok(file) => {
                let mut bytes = vec![];
                file.take(MAX_BYTES + 1).read_to_end(&mut bytes)?;
                if bytes.len() as u64 > MAX_BYTES {
                    return Err(invalid(format!("{} ledger too large", label(prefix))));
                }
                let saved: Snapshot<R> = serde_json::from_slice(&bytes).map_err(invalid)?;
                validate(&saved, prefix)?;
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
            prefix,
        })
    }
    /// Report debt or suppression for an exact owner/process lifetime (PLL-STATUS-001).
    pub(crate) fn contains_process(&self, uid: u32, identity: ProcessIdentity) -> bool {
        self.state
            .records
            .iter()
            .any(|r| r.owner().0 == uid && r.owner().1 == identity)
    }

    /// Enumerate unique owner/process lifetimes in canonical record order (PLL-STATUS-001).
    pub(crate) fn processes(&self) -> Vec<(u32, ProcessIdentity)> {
        let mut seen = HashSet::new();
        self.state
            .records
            .iter()
            .filter_map(|r| {
                seen.insert((r.owner().0, r.owner().1))
                    .then_some((r.owner().0, r.owner().1))
            })
            .collect()
    }

    /// Durably relinquish an exact owner/process lifetime after manual takeover (PLL-STATUS-001).
    pub(crate) fn relinquish(&mut self, uid: u32, identity: ProcessIdentity) -> io::Result<()> {
        let mut next = self.state.clone();
        next.records
            .retain(|r| r.owner().0 != uid || r.owner().1 != identity);
        self.commit(next)
    }

    /// Keep live owner/process lifetimes, evaluating each key once (PLL-STATUS-001).
    pub(crate) fn retain_processes(
        &mut self,
        mut keep: impl FnMut(u32, ProcessIdentity) -> bool,
    ) -> io::Result<()> {
        self.check_writable()?;
        let mut decisions = HashMap::new();
        let mut all_live = true;
        for r in &self.state.records {
            all_live &= *decisions
                .entry((r.owner().0, r.owner().1))
                .or_insert_with(|| keep(r.owner().0, r.owner().1));
        }
        if all_live {
            return Ok(());
        }
        let mut next = self.state.clone();
        next.records
            .retain(|r| decisions[&(r.owner().0, r.owner().1)]);
        self.commit(next)
    }

    /// Reap one ordered thread page; the cursor survives removal of page records (PLL-STATUS-001).
    pub(crate) fn reap_thread_page(
        &mut self,
        uid: u32,
        leader: ProcessIdentity,
        after: Option<(u32, u64)>,
        budget: usize,
        mut keep: impl FnMut(ProcessIdentity) -> bool,
    ) -> io::Result<Option<(u32, u64)>> {
        self.check_writable()?;
        let group = (uid, leader.pid, leader.start_time_ticks);
        let group_key = |row: &R| {
            (
                row.owner().0,
                row.owner().1.pid,
                row.owner().1.start_time_ticks,
            )
        };
        let thread_key = |row: &R| (row.thread().pid, row.thread().start_time_ticks);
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
            .map(|row| row.thread())
            .filter(|thread| !keep(*thread))
            .collect();
        if !ended.is_empty() {
            let mut successor = self.state.clone();
            successor
                .records
                .retain(|row| group_key(row) != group || !ended.contains(&row.thread()));
            self.commit(successor)?;
        }
        Ok(next)
    }

    /// Refuse mutation after a replacement may have reached disk (PLL-STATUS-001).
    pub(crate) fn check_writable(&self) -> io::Result<()> {
        if self.uncertain {
            Err(io::Error::other(format!(
                "restart required after uncertain {} ledger save",
                label(self.prefix)
            )))
        } else {
            Ok(())
        }
    }
    /// Persist a changed validated snapshot before publishing it (PLL-STATUS-001).
    pub(crate) fn commit(&mut self, next: Snapshot<R>) -> io::Result<()> {
        let prefix = self.prefix;
        self.commit_with(next, |path, state| persist(path, state, prefix))
    }
    /// Inject replacement; post-rename failures freeze further mutation (PLL-STATUS-001).
    pub(crate) fn commit_with(
        &mut self,
        mut next: Snapshot<R>,
        save: impl FnOnce(&Path, &Snapshot<R>) -> Result<(), (io::Error, bool)>,
    ) -> io::Result<()> {
        self.check_writable()?;
        normalize(&mut next);
        validate(&next, self.prefix)?;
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

/// Order exact owner/process/thread keys to avoid redundant saves (PLL-STATUS-001).
fn normalize<R: ThreadRecord>(state: &mut Snapshot<R>) {
    state.records.sort_unstable_by_key(|r| {
        let (uid, leader) = r.owner();
        let thread = r.thread();
        (
            uid,
            leader.pid,
            leader.start_time_ticks,
            thread.pid,
            thread.start_time_ticks,
        )
    });
}
/// Accept non-root same-account helper owners (PLL-STATUS-001).
pub(crate) fn owner(uid: u32) -> bool {
    uid != 0 && uid != u32::MAX
}
/// Accept boot-local numeric lifetime keys (PLL-STATUS-001).
pub(crate) fn identity(id: ProcessIdentity) -> bool {
    id.pid > 0 && id.pid <= i32::MAX as u32 && id.start_time_ticks > 0
}
/// Validate bounded envelopes, unique lifetime tuples and policy values (PLL-STATUS-001).
pub(crate) fn validate<R: ThreadRecord>(state: &Snapshot<R>, prefix: &str) -> io::Result<()> {
    if state.version != 1
        || state.boot.is_empty()
        || state.boot.len() > 128
        || state.boot.chars().any(char::is_control)
        || state.records.len() > MAX_RECORDS
    {
        return Err(invalid(format!(
            "invalid {} ledger envelope",
            label(prefix)
        )));
    }
    let mut seen = HashSet::new();
    for r in &state.records {
        let (uid, leader) = r.owner();
        let thread = r.thread();
        if !owner(uid)
            || !identity(leader)
            || !identity(thread)
            || (thread.pid == leader.pid && thread != leader)
            || !r.valid()
            || !seen.insert((uid, leader, thread))
        {
            return Err(invalid(format!("invalid {} ledger record", label(prefix))));
        }
    }
    Ok(())
}
/// Serialize within the load bound and atomically replace the private file (PLL-STATUS-001).
fn persist<R: ThreadRecord>(
    path: &Path,
    state: &Snapshot<R>,
    prefix: &str,
) -> Result<(), (io::Error, bool)> {
    let bytes = serde_json::to_vec(state).map_err(|e| (invalid(e), false))?;
    if bytes.len() as u64 > MAX_BYTES {
        return Err((
            invalid(format!("{} ledger too large", label(prefix))),
            false,
        ));
    }
    crate::private_state::replace(path, &bytes, prefix)
}
/// Preserve legacy ledger error labels while accepting new policy prefixes (PLL-STATUS-001).
fn label(prefix: &str) -> &str {
    match prefix {
        "io-policy" => "I/O",
        "affinity-policy" => "affinity",
        "nice-policy" => "nice",
        other => other,
    }
}
/// Preserve InvalidData errors for decoding and validation (PLL-STATUS-001).
fn invalid(error: impl std::fmt::Display) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, error.to_string())
}
