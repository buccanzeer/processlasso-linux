//! Checks the PLL-STATUS-001 daemon's versioned local settings protocol over Unix sockets.
//!
//! These tests launch an explicitly UID-enrolled daemon with temporary state and exercise
//! snapshots, bounded subscriptions, revision conflicts, and request validation.
use serde_json::{json, Value};
use std::{
    fs,
    io::{BufRead, BufReader, Write},
    os::unix::net::UnixStream,
    path::PathBuf,
    process::{Child, Command, Stdio},
    thread,
    time::{Duration, Instant},
};

/// Own a disposable daemon, its socket, and state; shutdown precedes cleanup.
struct Daemon {
    child: Child,
    dir: PathBuf,
}
impl Daemon {
    /// Start an explicitly enrolled current-UID service under transient storage.
    fn start() -> Self {
        let dir = std::env::temp_dir().join(format!("pll-protocol-test-{}", std::process::id()));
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
