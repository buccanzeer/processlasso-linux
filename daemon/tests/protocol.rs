//! Checks the PLL-STATUS-001 settings and latest-value runtime protocols over Unix sockets.
//!
//! These tests launch an explicitly UID-enrolled daemon with temporary state and exercise
//! settings snapshots, shared subscription admission, revision conflicts, runtime generations,
//! client-independent polling, live game registration, and public/private session projection.
use serde_json::{json, Value};
use std::{
    fs,
    io::{BufRead, BufReader, Write},
    os::unix::net::UnixStream,
    path::PathBuf,
    process::{Child, Command, Stdio},
    sync::atomic::{AtomicUsize, Ordering},
    thread,
    time::{Duration, Instant},
};

static NEXT: AtomicUsize = AtomicUsize::new(0);

/// Own a disposable daemon, its socket, and state; shutdown precedes cleanup.
struct Daemon {
    child: Child,
    dir: PathBuf,
}
impl Daemon {
    /// Start an explicitly enrolled current-UID service under transient storage.
    fn start() -> Self {
        let dir = std::env::temp_dir().join(format!(
            "pll-protocol-test-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir(&dir).unwrap();
        let mut child = Command::new(env!("CARGO_BIN_EXE_processlasso-daemon"))
            .args([
                "--socket",
                dir.join("daemon.sock").to_str().unwrap(),
                "--state",
                dir.join("state.json").to_str().unwrap(),
                "--allow-uid",
                &unsafe { libc::getuid() }.to_string(),
            ])
            .stdout(Stdio::null())
            .spawn()
            .unwrap();
        let deadline = Instant::now() + Duration::from_secs(5);
        while !dir.join("daemon.sock").exists() {
            if let Some(status) = child.try_wait().unwrap() {
                panic!("daemon exited: {status}");
            }
            assert!(Instant::now() < deadline, "daemon startup timed out");
            thread::sleep(Duration::from_millis(10));
        }
        Self { child, dir }
    }
    /// Open a timeout-bounded protocol client.
    fn client(&self) -> BufReader<UnixStream> {
        let stream = UnixStream::connect(self.dir.join("daemon.sock")).unwrap();
        stream
            .set_read_timeout(Some(Duration::from_secs(5)))
            .unwrap();
        BufReader::new(stream)
    }
}
impl Drop for Daemon {
    /// Reap even on failed assertions, then remove only this test's artifacts.
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
        let _ = fs::remove_dir_all(&self.dir);
    }
}

/// Write one bounded JSON frame and read its corresponding response.
fn request(client: &mut BufReader<UnixStream>, value: Value) -> Value {
    serde_json::to_writer(client.get_mut(), &value).unwrap();
    client.get_mut().write_all(b"\n").unwrap();
    receive(client)
}

/// Decode one protocol frame with a timeout inherited from the client socket.
fn receive(client: &mut BufReader<UnixStream>) -> Value {
    let mut line = String::new();
    assert!(client.read_line(&mut line).unwrap() > 0);
    serde_json::from_str(&line).unwrap()
}

/// Check that the subscriber cap preserves editor capacity and active subscribers receive commits.
#[test]
fn subscriber_capacity_and_commits() {
    let daemon = Daemon::start();
    let mut subscribers = Vec::new();
    for _ in 0..24 {
        let mut client = daemon.client();
        assert_eq!(
            request(&mut client, json!({"version":1,"type":"subscribe"}))["revision"],
            0
        );
        subscribers.push(client);
    }
    let mut extra = daemon.client();
    assert_eq!(
        request(&mut extra, json!({"version":1,"type":"subscribe"}))["code"],
        "busy"
    );
    let mut editor = daemon.client();
    let update = request(
        &mut editor,
        json!({"version":1,"type":"patch","base_revision":0,"changes":{"monitor":{"interval_ms":750}}}),
    );
    assert_eq!(update["type"], "committed");
    assert_eq!(update["revision"], 1);
    for client in &mut subscribers {
        assert_eq!(receive(client), update);
    }
    assert_eq!(
        request(
            &mut editor,
            json!({"version":1,"type":"patch","base_revision":0,"changes":{}})
        )["type"],
        "conflict"
    );
    let mut late = daemon.client();
    assert_eq!(
        request(&mut late, json!({"version":1,"type":"get"}))["revision"],
        1
    );
    assert_eq!(
        request(&mut editor, json!({"version":2,"type":"get"}))["code"],
        "unsupported_version"
    );
    assert_eq!(
        request(&mut editor, json!({"version":1,"type":"get","extra":true}))["code"],
        "invalid_request"
    );
}

/// Check that all clients read shared generations and polling continues while every client is away.
#[test]
fn runtime_is_shared_and_survives_client_lifetimes() {
    let daemon = Daemon::start();
    let mut editor = daemon.client();
    assert_eq!(
        request(
            &mut editor,
            json!({"version":1,"type":"patch","base_revision":0,"changes":{"monitor":{"interval_ms":500}}})
        )["type"],
        "committed"
    );
    let mut clients: Vec<_> = (0..3).map(|_| daemon.client()).collect();
    let first: Vec<_> = clients
        .iter_mut()
        .map(|client| request(client, json!({"version":1,"type":"subscribe_runtime"})))
        .collect();
    let instance = first[0]["instance"].clone();
    let mut frames = first;
    // Compare only an owner publication that includes the settings revision accepted by the edit.
    for (client, frame) in clients.iter_mut().zip(&mut frames) {
        while frame["settings_revision"].as_u64().unwrap() < 1 {
            *frame = receive(client);
        }
    }
    // Wait until every stream reaches the same latest generation, regardless of its connect time.
    let deadline = Instant::now() + Duration::from_secs(5);
    loop {
        let target = frames
            .iter()
            .map(|frame| frame["generation"].as_u64().unwrap())
            .max()
            .unwrap();
        for (client, frame) in clients.iter_mut().zip(&mut frames) {
            while frame["generation"].as_u64().unwrap() < target {
                *frame = receive(client);
            }
        }
        if frames
            .iter()
            .all(|frame| frame["generation"] == frames[0]["generation"])
        {
            break;
        }
        assert!(Instant::now() < deadline, "runtime streams failed to align");
    }
    for frame in &frames {
        assert_eq!(frame["type"], "runtime");
        assert_eq!(frame["instance"], instance);
        assert_eq!(frame["settings_revision"], 1);
        assert!(frame["processes"].is_array());
        if let Some(speed) = frame["hardware"]["cpu_mhz"].as_array() {
            assert!(speed.iter().all(|value| {
                value.is_null()
                    || value
                        .as_f64()
                        .is_some_and(|mhz| (0.0..=10_000.0).contains(&mhz))
            }));
        }
    }
    let generation = frames[0]["generation"].as_u64().unwrap();
    drop(clients);
    drop(editor);
    thread::sleep(Duration::from_millis(1250));
    let mut reconnected = daemon.client();
    let current = request(&mut reconnected, json!({"version":1,"type":"get_runtime"}));
    assert_eq!(current["instance"], instance);
    assert!(current["generation"].as_u64().unwrap() > generation);
}

/// Check that 24 shared subscriptions leave eight of the 32 connection slots for ordinary requests.
#[test]
fn runtime_and_settings_share_subscription_budget() {
    let daemon = Daemon::start();
    let mut subscribers = Vec::new();
    for i in 0..24 {
        let mut client = daemon.client();
        let kind = if i % 2 == 0 {
            "subscribe"
        } else {
            "subscribe_runtime"
        };
        assert_ne!(
            request(&mut client, json!({"version":1,"type":kind}))["type"],
            "error"
        );
        subscribers.push(client);
    }
    let mut editors: Vec<_> = (0..8).map(|_| daemon.client()).collect();
    for editor in &mut editors {
        assert_eq!(
            request(editor, json!({"version":1,"type":"subscribe_runtime"}))["code"],
            "busy"
        );
    }
    // Release rejected subscription connections before occupying the remaining slots with reads.
    drop(editors);
    thread::sleep(Duration::from_millis(100));
    let mut editors: Vec<_> = (0..8).map(|_| daemon.client()).collect();
    for editor in &mut editors {
        assert_eq!(
            request(editor, json!({"version":1,"type":"get"}))["type"],
            "snapshot"
        );
    }
}

/// The monitor follows a committed interval change and reads leave cadence alone.
#[test]
fn runtime_cadence_changes_only_from_committed_settings() {
    let daemon = Daemon::start();
    let mut client = daemon.client();
    let edit = |base, millis| {
        json!({"version":1,"type":"patch","base_revision":base,
               "changes":{"monitor":{"interval_ms":millis}}})
    };
    assert_eq!(request(&mut client, edit(0, 10000))["revision"], 1);

    let mut subscriber = daemon.client();
    let mut latest = request(
        &mut subscriber,
        json!({"version":1,"type":"subscribe_runtime"}),
    );
    while latest["settings_revision"] == 0 {
        latest = receive(&mut subscriber);
    }
    assert_eq!(latest["settings_revision"], 1);

    assert_eq!(request(&mut client, edit(0, 500))["type"], "conflict");
    for _ in 0..12 {
        let snapshot = request(&mut client, json!({"version":1,"type":"get_runtime"}));
        assert_eq!(snapshot["generation"], latest["generation"]);
    }

    assert_eq!(request(&mut client, edit(1, 500))["revision"], 2);
    let updated = receive(&mut subscriber);
    assert_eq!(updated["settings_revision"], 2);
    assert!(updated["generation"].as_u64().unwrap() > latest["generation"].as_u64().unwrap());
}

#[test]
/// Verify registration authenticates the live launcher and keeps its token out of shared frames.
fn game_registration_uses_the_live_peer_and_publishes_only_public_fields() {
    let daemon = Daemon::start();
    let mut launcher = daemon.client();
    assert_eq!(
        request(
            &mut launcher,
            json!({"version":1,"type":"register_game","name":"Game","pid":1})
        )["code"],
        "invalid_request"
    );
    let registration = request(
        &mut launcher,
        json!({"version":1,"type":"register_game","name":"Game"}),
    );
    assert_eq!(registration["type"], "game_registered");
    let token = registration["token"].as_str().unwrap();
    assert_eq!(token.len(), 64);
    assert_eq!(
        request(
            &mut launcher,
            json!({"version":1,"type":"register_game","name":"Game"})
        ),
        registration,
    );
    drop(launcher);

    let mut observer = daemon.client();
    let mut frame = request(
        &mut observer,
        json!({"version":1,"type":"subscribe_runtime"}),
    );
    let deadline = Instant::now() + Duration::from_secs(4);
    while frame["games"].as_array().unwrap().is_empty() {
        assert!(Instant::now() < deadline, "registered game did not appear");
        frame = receive(&mut observer);
    }
    assert_eq!(
        frame["games"][0],
        json!({
            "id": registration["id"], "owner_uid": unsafe { libc::getuid() },
            "root_pid": std::process::id(), "name": "Game"
        })
    );
    assert!(!frame.to_string().contains(token));
}

/// Account snapshots, conflicts and events retain a private revision without changing runtime policy.
#[test]
fn account_settings_are_separate_from_shared_policy() {
    let daemon = Daemon::start();
    let mut editor = daemon.client();
    let mut subscriber = daemon.client();
    let initial = request(
        &mut subscriber,
        json!({"version":1,"type":"subscribe","scope":"account"}),
    );
    assert_eq!(initial["settings"], json!({"game_mode":{}}));
    let changes = json!({"game_mode":{"environment":["ACCOUNT_MARKER=one"],
        "games":[{"id":"one","name":"Private Game","affinity":"0","nice":4}],"nice":3}});
    let committed = request(
        &mut editor,
        json!({"version":1,"type":"patch","scope":"account","base_revision":0,"changes":changes}),
    );
    assert_eq!(committed["type"], "committed");
    assert_eq!(committed["revision"], 1);
    assert_eq!(receive(&mut subscriber), committed);
    let conflict = request(
        &mut editor,
        json!({"version":1,"type":"patch","scope":"account","base_revision":0,"changes":{}}),
    );
    assert_eq!(conflict["type"], "conflict");
    assert_eq!(conflict["settings"], changes);
    let shared = request(&mut editor, json!({"version":1,"type":"get"}));
    assert_eq!(shared["settings"], json!({}));
    assert_eq!(shared["revision"], 0);
    let runtime = request(&mut editor, json!({"version":1,"type":"get_runtime"}));
    assert_eq!(runtime["settings_revision"], 0);
    for invalid in [
        json!({"version":1,"type":"get","scope":"another"}),
        json!({"version":1,"type":"get","scope":"account","uid":123}),
    ] {
        assert_eq!(request(&mut editor, invalid)["code"], "invalid_request");
    }
    for (scope, changes) in [
        ("shared", json!({"game_mode":{"games":[{"id":"secret"}]}})),
        ("account", json!({"game_mode":{"ccd_preference":"cache"}})),
        (
            "account",
            json!({"scheduler":{"normal_preference":"cache"}}),
        ),
    ] {
        let revision = if scope == "account" { 1 } else { 0 };
        assert_eq!(
            request(
                &mut editor,
                json!({"version":1,"type":"patch","scope":scope,
            "base_revision":revision,"changes":changes})
            )["code"],
            "invalid_settings"
        );
    }
    // Placement matches the account revision even while the shared revision remains zero.
    assert_eq!(
        request(
            &mut editor,
            json!({"version":1,"type":"register_game","name":"Private Game",
        "placement":{"settings_revision":0,"profile_id":"one"}})
        )["code"],
        "launch_settings_changed"
    );
    let registered = request(
        &mut editor,
        json!({"version":1,"type":"register_game","name":"Private Game",
        "placement":{"settings_revision":1,"profile_id":"one"}}),
    );
    assert_eq!(registered["type"], "game_registered");
    assert_eq!(registered["placement"]["affinity"], json!([0]));
    assert_eq!(
        registered["placement"]["nice"],
        json!({"type":"absolute","value":4})
    );
    let uid = unsafe { libc::getuid() };
    let private = daemon.dir.join(format!("state.json.account-{uid}.json"));
    assert!(fs::read_to_string(private)
        .unwrap()
        .contains("ACCOUNT_MARKER=one"));
}

#[test]
fn thread_query_is_read_only_and_bound_to_the_selected_lifetime() {
    let daemon = Daemon::start();
    let mut client = daemon.client();
    let frame = request(&mut client, json!({"version":1,"type":"get_runtime"}));
    let pid = std::process::id();
    let process = frame["processes"]
        .as_array()
        .unwrap()
        .iter()
        .find(|r| r["pid"] == pid)
        .unwrap();
    let mut query = json!({"version":1,"type":"get_threads","instance":frame["instance"],
        "pid":pid,"start_time_ticks":process["start_time_ticks"]});
    let response = request(&mut client, query.clone());
    assert_eq!(response["type"], "threads");
    let rows = response["threads"].as_array().unwrap();
    let tid = unsafe { libc::gettid() } as u32;
    assert!(rows.iter().any(|r| r["tid"] == pid));
    assert!(rows
        .iter()
        .any(|r| r["tid"] == tid && r["cpu_seconds"].is_number()));

    // The process row reports the union across the group, so it covers every thread's own set.
    let union = process["current_affinity"]
        .as_str()
        .expect("own process CPU set");
    let ranges = |mask: &str| -> Vec<(u32, u32)> {
        mask.split(',')
            .map(|part| {
                let (first, last) = part.split_once('-').unwrap_or((part, part));
                (first.parse().unwrap(), last.parse().unwrap())
            })
            .collect()
    };
    let union = ranges(union);
    assert!(rows.iter().all(|row| {
        let Some(mask) = row["affinity"].as_str() else {
            return true;
        };
        ranges(mask)
            .iter()
            .all(|(first, last)| union.iter().any(|(low, high)| low <= first && last <= high))
    }));
    if let Some(variants) = process.get("affinity_variants") {
        assert!(variants.as_u64().expect("variant count") >= 2);
    }

    // The live leader read reports this process's own I/O priority in canonical class/level form.
    let ionice = process["current_ionice"]
        .as_array()
        .expect("own process I/O priority");
    let class = ionice[0].as_u64().expect("I/O class");
    let level = ionice[1].as_u64().expect("I/O level");
    assert!(
        class <= 3 && level <= 7,
        "unreported I/O priority: {ionice:?}"
    );
    if class == 0 || class == 3 {
        assert_eq!(level, 0, "default and idle classes carry no level");
    }
    query["instance"] = json!("previous");
    assert_eq!(
        request(&mut client, query.clone())["code"],
        "threads_unavailable"
    );
    query["instance"] = frame["instance"].clone();
    query["start_time_ticks"] = json!(process["start_time_ticks"].as_u64().unwrap() + 1);
    assert_eq!(request(&mut client, query)["code"], "threads_unavailable");
}
