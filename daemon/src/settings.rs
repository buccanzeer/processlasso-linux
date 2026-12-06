//! Provides the PLL-STATUS-001 shared/account settings stores and version-1 JSON frames.
//!
//! Each store validates its scope, commits monotonically increasing revisions, and publishes
//! each accepted revision to bounded subscriber queues.
//!
//! # Boundaries
//!
//! This module owns serialization and persistence of shared and private account settings. A failed write before rename
//! leaves the live revision unchanged; a failure after rename marks durability uncertain and
//! rejects further edits until restart.
use crate::MAX_JSON;

const MAX_ERROR_DETAIL_BYTES: usize = 1024;
use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};
use std::{
    fs::{self, File, OpenOptions},
    io::{self, Read},
    os::unix::fs::OpenOptionsExt,
    path::{Path, PathBuf},
    sync::{mpsc::SyncSender, Arc, Weak},
};
/// A bounded event queue and receiver-lifetime marker for removing stale registrations.
type Subscriber = (SyncSender<Arc<Vec<u8>>>, Weak<()>);
/// Persisted revision and sections, validated against the owning store scope.
#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Saved {
    version: u32,
    pub(crate) revision: u64,
    pub(crate) settings: Map<String, Value>,
}

/// Single writer state; full queues drop that subscriber so clients can fetch a fresh snapshot.
pub(crate) struct Store {
    pub(crate) saved: Saved,
    path: PathBuf,
    pub(crate) subscribers: Vec<Subscriber>,
    uncertain: bool,
    account: bool,
}
impl Store {
    /// Load shared durable state, redacting legacy launch fields; absent state starts at revision zero.
    pub(crate) fn open(path: PathBuf) -> Result<Self, String> {
        Self::open_scope(path, false)
    }

    /// Load only a UID account's launch settings; callers own UID authentication and serialization.
    pub(crate) fn open_account(path: PathBuf) -> Result<Self, String> {
        Self::open_scope(path, true)
    }

    /// Validate persisted scope and preserve legacy shared launch fields in a private recovery file.
    fn open_scope(path: PathBuf, account: bool) -> Result<Self, String> {
        let mut saved = match File::open(&path) {
            Ok(file) => {
                let mut bytes = Vec::new();
                file.take((MAX_JSON + 1) as u64)
                    .read_to_end(&mut bytes)
                    .map_err(|e| e.to_string())?;
                if bytes.len() > MAX_JSON {
                    return Err("state exceeds size limit".into());
                }
                serde_json::from_slice::<Saved>(&bytes).map_err(|e| e.to_string())?
            }
            Err(e) if e.kind() == io::ErrorKind::NotFound => Saved {
                version: 1,
                revision: 0,
                settings: Map::new(),
            },
            Err(e) => return Err(e.to_string()),
        };
        if saved.version != 1 {
            return Err("unsupported persisted version".into());
        }
        if account {
            saved
                .settings
                .entry("game_mode")
                .or_insert_with(|| json!({}));
        } else {
            // Legacy launch data stays recoverable locally but never enters shared wire frames.
            if let Some(game) = saved.settings.get("game_mode").and_then(Value::as_object) {
                if game.keys().any(|key| key != "ccd_preference") {
                    let mut recovery = path.as_os_str().to_owned();
                    recovery.push(".legacy-game-mode.json");
                    let recovery = PathBuf::from(recovery);
                    if !recovery.exists() {
                        persist(&recovery, &saved)
                            .map_err(|_| "cannot preserve legacy launch settings")?;
                    }
                    let shared = game
                        .iter()
                        .filter(|(key, _)| key.as_str() == "ccd_preference")
                        .map(|(key, value)| (key.clone(), value.clone()))
                        .collect();
                    saved
                        .settings
                        .insert("game_mode".into(), Value::Object(shared));
                }
            }
        }
        validate(&saved.settings, account)?;
        wire(&saved, "snapshot")?;
        Ok(Self {
            saved,
            path,
            subscribers: Vec::new(),
            uncertain: false,
            account,
        })
    }

    /// Replace supplied sections after scope, revision and durability checks; publish only after persistence.
    pub(crate) fn patch(&mut self, base: u64, changes: &Map<String, Value>) -> Arc<Vec<u8>> {
        if self.uncertain {
            return error(
                "persistence_uncertain",
                "restart required after ambiguous persistence failure",
            );
        }
        if base != self.saved.revision {
            return wire(&self.saved, "conflict").unwrap();
        }
        if let Err(e) = validate(changes, self.account) {
            return error("invalid_settings", &e);
        }
        let mut next = self.saved.clone();
        let Some(revision) = next.revision.checked_add(1) else {
            return error("revision_exhausted", "revision exhausted");
        };
        next.revision = revision;
        next.settings.extend(changes.clone());
        let committed = match wire(&next, "committed") {
            Ok(v) => v,
            Err(e) => return error("invalid_settings", &e),
        };
        match persist(&self.path, &next) {
            Ok(()) => {}
            Err((e, renamed)) => {
                // A directory fsync failure after rename makes crash durability ambiguous.
                // Freeze commits; retain last acknowledged live revision until restart.
                self.uncertain = renamed;
                return error(
                    if renamed {
                        "persistence_uncertain"
                    } else {
                        "persistence_failed"
                    },
                    &e.to_string(),
                );
            }
        }
        self.saved = next;
        self.subscribers
            .retain(|(s, alive)| alive.strong_count() > 0 && s.try_send(committed.clone()).is_ok());
        committed
    }
}

/// Validate scope ownership and known launch/scheduler field types before persistence (PLL-STATUS-001).
fn validate(sections: &Map<String, Value>, account: bool) -> Result<(), String> {
    for (name, value) in sections {
        if account && name != "game_mode" {
            return Err("account settings accept only game_mode".into());
        }
        if name == "process_policies" {
            if !value
                .as_array()
                .is_some_and(|a| a.iter().all(Value::is_object))
            {
                return Err("process_policies must be an array of objects".into());
            }
            continue;
        }
        if !matches!(
            name.as_str(),
            "features" | "cpu" | "probalance" | "monitor" | "game_mode" | "scheduler"
        ) {
            return Err(format!("unknown shared section {name}"));
        }
        let obj = value
            .as_object()
            .ok_or_else(|| format!("{name} must be an object"))?;
        for (key, val) in obj {
            if name == "game_mode" && (account == (key == "ccd_preference")) {
                return Err("game_mode field belongs to another scope".into());
            }
            let valid = match (name.as_str(), key.as_str()) {
                ("features", _) => val.is_boolean(),
                ("cpu", "default_affinity") | ("game_mode", "affinity") => {
                    val.is_null() || val.is_string()
                }
                ("probalance", "enabled")
                | ("game_mode", "defaults_initialized" | "focus_game" | "mfg_auto") => {
                    val.is_boolean()
                }
                ("probalance", "cpu_threshold_percent" | "restore_threshold_percent") => {
                    val.is_number()
                }
                (
                    "probalance",
                    "consecutive_seconds"
                    | "nice_adjustment"
                    | "nice_floor"
                    | "restore_hysteresis_seconds",
                )
                | ("monitor", "interval_ms") => val.is_i64() || val.is_u64(),
                ("probalance", "exempt_patterns") | ("game_mode", "wrappers" | "environment") => {
                    val.as_array()
                        .is_some_and(|a| a.iter().all(Value::is_string))
                }
                ("game_mode", "games") => val
                    .as_array()
                    .is_some_and(|a| a.iter().all(Value::is_object)),
                ("game_mode", "nice") => {
                    val.is_null()
                        || val.is_object()
                        || val.as_i64().is_some_and(|nice| (-20..=19).contains(&nice))
                }
                ("game_mode", "ccd_preference") | ("scheduler", "normal_preference") => {
                    val.is_null() || matches!(val.as_str(), Some("cache" | "frequency"))
                }
                _ => true,
            };
            if !valid {
                return Err(format!("invalid type for {name}.{key}"));
            }
        }
    }
    Ok(())
}

/// Encode bounded protocol frames, reserving space for the largest response type.
pub(crate) fn wire(saved: &Saved, kind: &str) -> Result<Arc<Vec<u8>>, String> {
    let mut bytes = serde_json::to_vec(
        &json!({"version":1,"type":kind,"revision":saved.revision,"settings":saved.settings}),
    )
    .map_err(|e| e.to_string())?;
    if bytes.len() + "committed".len().saturating_sub(kind.len()) > MAX_JSON {
        return Err("settings exceed wire size limit".into());
    }
    bytes.push(b'\n');
    Ok(Arc::new(bytes))
}

/// Encode a small protocol failure without exposing private persistence paths.
pub(crate) fn error(code: &str, message: &str) -> Arc<Vec<u8>> {
    // A settings key can nearly fill a request. Keep the reply bounded even
    // if validation includes that key in the diagnostic.
    let message = if message.len() <= MAX_ERROR_DETAIL_BYTES {
        message
    } else {
        "Error details exceed the response limit"
    };
    let mut bytes =
        serde_json::to_vec(&json!({"version":1,"type":"error","code":code,"message":message}))
            .unwrap();
    bytes.push(b'\n');
    Arc::new(bytes)
}

/// Atomically replace same-directory state, returning whether rename succeeded.
fn persist(path: &Path, saved: &Saved) -> Result<(), (io::Error, bool)> {
    let tmp = path.with_extension(format!("tmp.{}", std::process::id()));
    let mut renamed = false;
    let mut created = false;
    let result = (|| {
        let mut file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&tmp)?;
        created = true;
        serde_json::to_writer(&mut file, saved)?;
        file.sync_all()?;
        fs::rename(&tmp, path)?;
        renamed = true;
        File::open(
            path.parent()
                .filter(|p| !p.as_os_str().is_empty())
                .unwrap_or(Path::new(".")),
        )?
        .sync_all()
    })();
    if created && !renamed {
        let _ = fs::remove_file(tmp);
    }
    result.map_err(|e| (e, renamed))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::lock_state;
    use std::sync::{
        atomic::{AtomicUsize, Ordering},
        mpsc,
    };
    static NEXT: AtomicUsize = AtomicUsize::new(0);

    /// Allocate isolated transient state paths for storage contract checks.
    fn directory() -> PathBuf {
        let p = std::env::temp_dir().join(format!(
            "pll-store-test-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::SeqCst)
        ));
        fs::create_dir(&p).unwrap();
        p
    }

    /// Check that a commit persists one revision and stale edits return accepted values.
    #[test]
    fn revision_conflict_and_restart() {
        let dir = directory();
        let path = dir.join("state.json");
        let mut store = Store::open(path.clone()).unwrap();
        let changes = json!({"monitor":{"interval_ms":750}})
            .as_object()
            .unwrap()
            .clone();
        let committed: Value = serde_json::from_slice(&store.patch(0, &changes)).unwrap();
        assert_eq!(committed["type"], "committed");
        assert_eq!(committed["revision"], 1);
        let conflict: Value = serde_json::from_slice(&store.patch(0, &Map::new())).unwrap();
        assert_eq!(conflict["type"], "conflict");
        assert_eq!(conflict["settings"]["monitor"]["interval_ms"], 750);
        let reloaded = Store::open(path).unwrap();
        assert_eq!(reloaded.saved.revision, 1);
        assert_eq!(reloaded.saved.settings, changes);
        fs::remove_dir_all(dir).unwrap();
    }

    /// Check that failed storage and invalid patches publish no settings or revision.
    #[test]
    fn rejected_updates_leave_live_state() {
        let dir = directory();
        let mut store = Store::open(dir.join("missing").join("state.json")).unwrap();
        let changes = json!({"features":{"nvidia_mfg":true}})
            .as_object()
            .unwrap()
            .clone();
        let response: Value = serde_json::from_slice(&store.patch(0, &changes)).unwrap();
        assert_eq!(response["code"], "persistence_failed");
        assert_eq!(store.saved.revision, 0);
        assert!(store.saved.settings.is_empty());
        for invalid in [
            json!({"ui":{}}),
            json!({"features":{"nvidia_mfg":"yes"}}),
            json!({"process_policies":[1]}),
            json!({"monitor":{"interval_ms":1.5}}),
            json!({"game_mode":{"ccd_preference":"unknown"}}),
            json!({"scheduler":{"normal_preference":"unknown"}}),
            json!({"scheduler":{"normal_preference":false}}),
        ] {
            let response: Value =
                serde_json::from_slice(&store.patch(0, invalid.as_object().unwrap())).unwrap();
            assert_eq!(response["code"], "invalid_settings");
        }
        fs::remove_dir_all(dir).unwrap();
    }

    /// Oversized settings fail before any write; existing temporary files survive.
    #[test]
    fn size_limit_and_temp_collision() {
        let dir = directory();
        let path = dir.join("state.json");
        let mut store = Store::open(path.clone()).unwrap();
        let huge = json!({"scheduler":{"extension":"x".repeat(MAX_JSON)}});
        let response: Value =
            serde_json::from_slice(&store.patch(0, huge.as_object().unwrap())).unwrap();
        assert_eq!(response["code"], "invalid_settings");
        assert!(!path.exists());
        let temp = path.with_extension(format!("tmp.{}", std::process::id()));
        fs::write(&temp, "owned by someone else").unwrap();
        let response: Value = serde_json::from_slice(&store.patch(0, &Map::new())).unwrap();
        assert_eq!(response["code"], "persistence_failed");
        assert_eq!(fs::read_to_string(temp).unwrap(), "owned by someone else");
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn an_oversized_invalid_key_still_returns_a_bounded_error() {
        let dir = directory();
        let mut store = Store::open(dir.join("state.json")).unwrap();
        let changes = Map::from_iter([("x".repeat(MAX_JSON - 80), json!({}))]);
        let response = store.patch(0, &changes);
        assert!(response.len() <= MAX_JSON + 1);
        let response: Value = serde_json::from_slice(&response).unwrap();
        assert_eq!(response["code"], "invalid_settings");
        assert_eq!(store.saved.revision, 0);
        fs::remove_dir_all(dir).unwrap();
    }

    /// Check that a stalled subscriber is removed without blocking commits or growing its queue.
    #[test]
    fn slow_subscriber_is_dropped() {
        let dir = directory();
        let mut store = Store::open(dir.join("state.json")).unwrap();
        let (tx, rx) = mpsc::sync_channel(1);
        let alive = Arc::new(());
        store.subscribers.push((tx, Arc::downgrade(&alive)));
        store.patch(0, &Map::new());
        store.patch(1, &Map::new());
        assert!(store.subscribers.is_empty());
        assert!(rx.recv().is_ok());
        assert!(rx.recv().is_err());
        fs::remove_dir_all(dir).unwrap();
    }

    /// Private documents reject machine sections and shared stores reject account launch fields.
    #[test]
    fn account_scope_persists_and_shared_legacy_is_redacted() {
        let dir = directory();
        let path = dir.join("state.json");
        let legacy = json!({"version":1,"revision":5,"settings":{"game_mode":{
            "ccd_preference":"cache","environment":["PRIVATE_MARKER=legacy"],
            "games":[{"id":"legacy","name":"secret"}]}}});
        fs::write(&path, serde_json::to_vec(&legacy).unwrap()).unwrap();
        let mut shared = Store::open(path.clone()).unwrap();
        assert_eq!(
            shared.saved.settings["game_mode"],
            json!({"ccd_preference":"cache"})
        );
        let recovery = path.with_file_name("state.json.legacy-game-mode.json");
        assert_eq!(
            serde_json::from_slice::<Value>(&fs::read(recovery).unwrap()).unwrap(),
            legacy
        );
        assert_eq!(
            serde_json::from_slice::<Value>(
                &shared.patch(
                    5,
                    json!({"game_mode":{"environment":["PRIVATE_MARKER=blocked"]}})
                        .as_object()
                        .unwrap()
                )
            )
            .unwrap()["code"],
            "invalid_settings"
        );
        assert_eq!(
            serde_json::from_slice::<Value>(
                &shared.patch(
                    5,
                    json!({"game_mode":{"ccd_preference":"frequency"}})
                        .as_object()
                        .unwrap()
                )
            )
            .unwrap()["type"],
            "committed"
        );
        assert!(!fs::read_to_string(&path)
            .unwrap()
            .contains("PRIVATE_MARKER"));
        let private = dir.join("account.json");
        let mut account = Store::open_account(private.clone()).unwrap();
        assert_eq!(
            account.saved.settings,
            json!({"game_mode":{}}).as_object().unwrap().clone()
        );
        for invalid in [
            json!({"monitor":{}}),
            json!({"game_mode":{"ccd_preference":"cache"}}),
        ] {
            assert_eq!(
                serde_json::from_slice::<Value>(&account.patch(0, invalid.as_object().unwrap()))
                    .unwrap()["code"],
                "invalid_settings"
            );
        }
        let changes =
            json!({"game_mode":{"environment":["PRIVATE_MARKER=account"],"affinity":"0","nice":3}});
        assert_eq!(
            serde_json::from_slice::<Value>(&account.patch(0, changes.as_object().unwrap()))
                .unwrap()["type"],
            "committed"
        );
        assert_eq!(
            Store::open_account(private).unwrap().saved.settings,
            changes.as_object().unwrap().clone()
        );
        fs::remove_dir_all(dir).unwrap();
    }

    /// Different UID files isolate identical profile IDs, private environment values, events and revisions.
    #[test]
    fn account_uids_keep_distinct_wire_profiles_and_revisions() {
        let dir = directory();
        let mut first = Store::open_account(dir.join("state.account-1001.json")).unwrap();
        let mut second = Store::open_account(dir.join("state.account-1002.json")).unwrap();
        let (tx, rx) = mpsc::sync_channel(1);
        let alive = Arc::new(());
        second.subscribers.push((tx, Arc::downgrade(&alive)));
        for (store, marker, nice) in [(&mut first, "ALICE", 3), (&mut second, "BOB", 7)] {
            let changes = json!({"game_mode":{"environment":[format!("PRIVATE_MARKER={marker}")],
                "games":[{"id":"same-id","nice":nice}]}});
            let response = store.patch(0, changes.as_object().unwrap());
            assert_eq!(
                serde_json::from_slice::<Value>(&response).unwrap()["type"],
                "committed"
            );
            let placement = crate::launch_placement::prepare(
                &store.saved,
                &serde_json::from_value(json!({"settings_revision":1,"profile_id":"same-id"}))
                    .unwrap(),
            )
            .unwrap();
            assert_eq!(
                serde_json::to_value(placement).unwrap()["nice"]["value"],
                nice
            );
        }
        let second_event = String::from_utf8(rx.try_recv().unwrap().as_ref().clone()).unwrap();
        assert!(second_event.contains("BOB"));
        assert!(!second_event.contains("ALICE"));
        first.patch(1, &Map::new());
        assert_eq!(second.saved.revision, 1);
        assert_eq!(first.saved.revision, 2);
        assert!(rx.try_recv().is_err());
        assert!(
            !String::from_utf8(wire(&first.saved, "snapshot").unwrap().as_ref().clone())
                .unwrap()
                .contains("BOB")
        );
        fs::remove_dir_all(dir).unwrap();
    }

    /// Startup refuses corrupt or unknown durable state rather than resetting it.
    #[test]
    fn corrupt_state_and_exclusive_lock() {
        let dir = directory();
        let path = dir.join("state.json");
        fs::write(&path, "bad json").unwrap();
        assert!(Store::open(path.clone()).is_err());
        let lock = lock_state(&path).unwrap();
        assert!(lock_state(&path).is_err());
        drop(lock);
        assert!(lock_state(&path).is_ok());
        fs::remove_dir_all(dir).unwrap();
    }
}
