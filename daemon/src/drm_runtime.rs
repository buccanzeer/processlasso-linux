//! Project optional AMD and Intel per-process DRM counters into shared runtime frames.
//!
//! # Boundaries
//!
//! The polling owner selects exact enrolled lifetimes, keeps interval history, and publishes
//! only accepted current observations. One read worker executes the bounded helper requests.
//! Its rendezvous channel drops work when the helper is busy, so process policy never waits for
//! descriptor enumeration.

use processlasso_daemon::{
    drm_fdinfo::DrmClient,
    drm_transport::{DrmObservation, MAX_DRM_BATCH},
    hardware::GpuProcessSample,
    process_sampler::{ProcessIdentity, ProcessSample},
    scheduler_helper::request_drm_observations,
};
use std::{
    collections::{BTreeMap, HashMap, HashSet},
    io,
    sync::mpsc::{self, Receiver, SyncSender},
    thread,
    time::{Duration, Instant},
};

type ProcessScope = (u32, ProcessIdentity);
type EngineKey = (String, u64, String);
type ProcessKey = (u32, u64);

#[derive(Clone, Copy, Default)]
struct Cursor {
    discovery: Option<ProcessKey>,
    active: Option<ProcessKey>,
}

struct Request {
    uid: u32,
    identities: Vec<ProcessIdentity>,
}

struct Reply {
    request: Request,
    finished: Instant,
    observations: io::Result<Vec<Option<DrmObservation>>>,
}

#[derive(Clone, Copy)]
struct Counter {
    busy: u64,
    total: Option<u64>,
    capacity: u64,
    at_ns: u64,
}

#[derive(Default)]
struct ClientHistory {
    engines: HashMap<EngineKey, Counter>,
}

pub(crate) struct DrmRuntime {
    requests: SyncSender<Request>,
    replies: Receiver<Reply>,
    history: HashMap<ProcessScope, ClientHistory>,
    last_uid: Option<u32>,
    cursors: HashMap<u32, Cursor>,
}

impl DrmRuntime {
    pub(crate) fn start() -> io::Result<Self> {
        let (requests, jobs) = mpsc::sync_channel::<Request>(0);
        let (results, replies) = mpsc::sync_channel(1);
        thread::Builder::new()
            .name("pll-drm-reader".into())
            .spawn(move || {
                while let Ok(request) = jobs.recv() {
                    let observations = request_drm_observations(request.uid, &request.identities);
                    let reply = Reply {
                        request,
                        finished: Instant::now(),
                        observations,
                    };
                    if let Err(mpsc::TrySendError::Disconnected(_)) = results.try_send(reply) {
                        break;
                    }
                }
            })?;
        Ok(Self {
            requests,
            replies,
            history: HashMap::new(),
            last_uid: None,
            cursors: HashMap::new(),
        })
    }

    pub(crate) fn project(
        &mut self,
        processes: &mut [ProcessSample],
        enrolled: &HashSet<u32>,
        maximum_age: Duration,
    ) {
        let mut by_uid = BTreeMap::<_, Vec<_>>::new();
        let mut slots = HashMap::new();
        for (index, process) in processes.iter().enumerate() {
            let uid = process.uids[0];
            if uid != 0 && !process.is_zombie && process.uids == [uid; 4] && enrolled.contains(&uid)
            {
                by_uid.entry(uid).or_default().push(process.identity);
                slots.insert((uid, process.identity), index);
            }
        }
        self.history.retain(|scope, _| slots.contains_key(scope));
        self.cursors.retain(|uid, _| by_uid.contains_key(uid));
        if let Ok(reply) = self.replies.try_recv() {
            let observations = reply
                .observations
                .ok()
                .filter(|rows| rows.len() == reply.request.identities.len())
                .filter(|_| reply.finished.elapsed() <= maximum_age);
            let mut observations = observations.into_iter().flatten();
            for identity in reply.request.identities {
                let scope = (reply.request.uid, identity);
                let observation = observations.next().flatten();
                let Some(&index) = slots.get(&scope) else {
                    continue;
                };
                let Some(observation) = observation.filter(|row| !row.clients.is_empty()) else {
                    self.history.remove(&scope);
                    continue;
                };
                let history = self.history.entry(scope).or_default();
                let metrics = history.measure(observation.clients, observation.at_ns);
                merge(&mut processes[index], metrics);
            }
        }

        let Some((&uid, identities)) = by_uid
            .iter()
            .find(|&(&uid, _)| self.last_uid.is_none_or(|last| uid > last))
            .or_else(|| by_uid.first_key_value())
        else {
            return;
        };

        let (identities, cursor) = choose_batch(
            identities,
            self.cursors.get(&uid).copied().unwrap_or_default(),
            |identity| self.history.contains_key(&(uid, identity)),
        );
        if self.requests.try_send(Request { uid, identities }).is_ok() {
            self.last_uid = Some(uid);
            self.cursors.insert(uid, cursor);
        }
    }
}

fn process_key(identity: ProcessIdentity) -> ProcessKey {
    (identity.pid, identity.start_time_ticks)
}

/// Rotate through both discovery and recently observed clients so neither can starve.
fn choose_batch(
    identities: &[ProcessIdentity],
    mut cursor: Cursor,
    active: impl Fn(ProcessIdentity) -> bool,
) -> (Vec<ProcessIdentity>, Cursor) {
    let (active, inactive): (Vec<_>, Vec<_>) =
        identities.iter().copied().partition(|&id| active(id));
    let mut discovery = rotate_after(inactive, cursor.discovery);
    let mut observed = rotate_after(active, cursor.active);
    let mut selected: Vec<_> = discovery
        .by_ref()
        .take(MAX_DRM_BATCH / 2)
        .inspect(|&id| cursor.discovery = Some(process_key(id)))
        .collect();
    let active_slots = MAX_DRM_BATCH - selected.len();
    selected.extend(
        observed
            .by_ref()
            .take(active_slots)
            .inspect(|&id| cursor.active = Some(process_key(id))),
    );
    let remaining = MAX_DRM_BATCH - selected.len();
    selected.extend(
        discovery
            .take(remaining)
            .inspect(|&id| cursor.discovery = Some(process_key(id))),
    );
    (selected, cursor)
}

fn rotate_after(
    mut identities: Vec<ProcessIdentity>,
    cursor: Option<ProcessKey>,
) -> impl Iterator<Item = ProcessIdentity> {
    identities.sort_unstable_by_key(|id| process_key(*id));
    let start = cursor.map_or(0, |cursor| {
        identities.partition_point(|id| process_key(*id) <= cursor)
    });
    identities.rotate_left(start);
    identities.into_iter()
}

impl ClientHistory {
    fn measure(&mut self, clients: Vec<DrmClient>, at_ns: u64) -> GpuProcessSample {
        let mut next = HashMap::new();
        let mut seen = HashSet::new();
        let mut memory = Some(0u64);
        let mut complete = true;
        let mut rates = HashMap::<_, HashMap<_, f64>>::new();
        for client in clients {
            if !seen.insert((client.device.clone(), client.client_id)) {
                continue;
            }
            memory = memory
                .zip(client.memory)
                .and_then(|(running, used)| running.checked_add(used));
            complete &= !client.utilization_incomplete;
            for engine in client.engines {
                let key = (client.device.clone(), client.client_id, engine.name.clone());
                let sample = Counter {
                    busy: engine.busy,
                    total: engine.total_cycles,
                    capacity: engine.capacity,
                    at_ns,
                };
                let (sample, rate) = self
                    .engines
                    .get(&key)
                    .map_or((sample, None), |old| sample.change(*old));
                next.insert(key, sample);
                if let Some(rate) = rate {
                    *rates
                        .entry(client.device.clone())
                        .or_default()
                        .entry(engine.name)
                        .or_default() += rate;
                } else {
                    complete = false;
                }
            }
        }
        self.engines = next;
        let utilization = (complete && !rates.is_empty()).then(|| {
            rates
                .values()
                .filter_map(|engines| engines.values().copied().reduce(f64::max))
                .sum::<f64>()
                .min(100.0)
        });
        GpuProcessSample {
            memory_used: memory,
            utilization,
        }
    }
}

impl Counter {
    fn change(mut self, old: Self) -> (Self, Option<f64>) {
        if self.capacity != old.capacity || self.total.is_some() != old.total.is_some() {
            return (self, None);
        }
        self.busy = self.busy.max(old.busy);
        let elapsed = if let Some((total, previous)) = self.total.zip(old.total) {
            let total = total.max(previous);
            self.total = Some(total);
            (total - previous) as f64
        } else {
            self.at_ns.saturating_sub(old.at_ns) as f64
        };
        let rate = (elapsed > 0.0).then(|| {
            (100.0 * (self.busy - old.busy) as f64 / elapsed / self.capacity as f64).min(100.0)
        });
        (self, rate)
    }
}

/// The supported DRM and NVML driver sets are disjoint.
fn merge(process: &mut ProcessSample, drm: GpuProcessSample) {
    if let Some(utilization) = drm.utilization {
        process.gpu_percent =
            Some((process.gpu_percent.unwrap_or_default() + utilization).min(100.0));
    }
    if let Some(memory) = drm.memory_used {
        process.gpu_memory_used = process
            .gpu_memory_used
            .unwrap_or_default()
            .checked_add(memory);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use processlasso_daemon::drm_fdinfo::DrmEngine;

    fn id(pid: u32) -> ProcessIdentity {
        ProcessIdentity {
            pid,
            start_time_ticks: u64::from(pid),
        }
    }

    #[test]
    fn recently_observed_clients_share_capacity_with_discovery() {
        let ids: Vec<_> = (1..=100).map(id).collect();
        let (first, cursor) = choose_batch(&ids, Cursor::default(), |id| id.pid == 2);
        let (second, _) = choose_batch(&ids, cursor, |id| id.pid == 2);
        assert_eq!(first.len(), MAX_DRM_BATCH);
        assert_eq!(second.len(), MAX_DRM_BATCH);
        assert!(first.contains(&id(2)) && second.contains(&id(2)));
        assert!(!second.contains(&id(1)));
        assert!(second.contains(&id(MAX_DRM_BATCH as u32 + 1)));
    }

    #[test]
    fn one_unknown_process_does_not_pin_the_known_client_rotation() {
        let ids: Vec<_> = (1..=100).map(id).collect();
        let (first, cursor) = choose_batch(&ids, Cursor::default(), |id| id.pid != 100);
        let (second, _) = choose_batch(&ids, cursor, |id| id.pid != 100);
        assert!(first.contains(&id(100)) && second.contains(&id(100)));
        assert!(!second.contains(&id(1)));
        assert!(second.contains(&id(MAX_DRM_BATCH as u32)));
    }

    fn client(busy: u64, total: u64, memory: Option<u64>) -> DrmClient {
        DrmClient {
            device: "0000:81:00.0".into(),
            client_id: 1,
            memory,
            engines: vec![DrmEngine {
                name: "render".into(),
                busy,
                total_cycles: Some(total),
                capacity: 2,
            }],
            utilization_incomplete: false,
        }
    }

    #[test]
    fn engine_time_uses_process_observations_and_capacity() {
        let first = Counter {
            busy: 100,
            total: None,
            capacity: 2,
            at_ns: 1000,
        };
        let second = Counter {
            busy: 300,
            total: None,
            capacity: 2,
            at_ns: 1400,
        };
        assert_eq!(second.change(first).1, Some(25.0));
    }

    #[test]
    fn duplicate_clients_do_not_inflate_metrics_and_rollbacks_keep_high_water() {
        let at = 1_000_000;
        let mut history = ClientHistory::default();
        let row = client(100, 1000, Some(12));
        let first = history.measure(vec![row.clone(), row], at);
        assert_eq!((first.memory_used, first.utilization), (Some(12), None));
        let second = history.measure(vec![client(150, 1100, Some(0))], at);
        assert_eq!(
            (second.memory_used, second.utilization),
            (Some(0), Some(25.0))
        );
        let stale = history.measure(vec![client(135, 1050, None)], at);
        assert_eq!((stale.memory_used, stale.utilization), (None, None));
        let third = history.measure(vec![client(200, 1200, Some(1))], at);
        assert_eq!(
            (third.memory_used, third.utilization),
            (Some(1), Some(25.0))
        );
    }
}
