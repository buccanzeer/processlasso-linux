//! Provides read-only CPU, RAM, and GPU device summaries for PLL-STATUS-001.
//!
//! CPU percentages come from Linux procfs counters, current CPU frequencies come from per-CPU
//! cpufreq `scaling_cur_freq` attributes, RAM usage comes from `MemAvailable`, and GPU device
//! readings come from DRM sysfs attributes and optional NVIDIA NVML. Each source and device
//! metric is optional so one unavailable reading does not erase other hardware results.
//!
//! # Boundaries
//!
//! The sampler reads `/proc/stat`, `/proc/meminfo`, `/sys/devices/system/cpu`, and
//! `/sys/class/drm` and keeps CPU counters in memory between calls. The sampler owns the optional
//! NVML client. Callers choose the cadence.

use crate::nvml::{Nvml, FALLBACK_NAME};
use serde::Serialize;
use std::cell::OnceCell;
use std::collections::{BTreeMap, HashSet};
use std::fs::{self, File};
use std::io::Read;
use std::path::{Path, PathBuf};

// Bounds cover large Linux hosts while limiting allocations from corrupt pseudo-files.
const MAX_CPU_ID: usize = 1_048_575;
const MAX_CPU_KHZ: u64 = 10_000_000;
const MAX_STAT_BYTES: usize = 32 * 1024 * 1024;
const MAX_MEMINFO_BYTES: usize = 1024 * 1024;
const MAX_ATTRIBUTE_BYTES: usize = 4096;
const MAX_DRM_ENTRIES: usize = 16384;

/// Detached PLL-STATUS-001 hardware readings; CPU vector indices are Linux CPU IDs.
#[derive(Debug, Serialize)]
pub struct HardwareSample {
    pub cpu_percent: Option<Vec<Option<f64>>>,
    /// Observed current CPU frequencies in MHz; null is unreadable, never a zero frequency.
    pub cpu_mhz: Option<Vec<Option<f64>>>,
    pub ram: Option<RamSample>,
    pub gpus: Option<Vec<GpuSample>>,
}

/// System memory usage in bytes, calculated from `MemTotal - MemAvailable`.
#[derive(Debug, Serialize)]
pub struct RamSample {
    pub used: u64,
    pub total: u64,
    pub percent: f64,
}

/// Device-level GPU metrics; absent driver attributes remain optional independently.
#[derive(Debug, Serialize)]
pub struct GpuSample {
    pub id: String,
    pub name: String,
    pub utilization: Option<f64>,
    pub memory_used: Option<u64>,
    pub memory_total: Option<u64>,
}

/// Optional GPU counters for one driver-reported PID before procfs lifetime verification.
#[derive(Clone, Copy, Debug, Default)]
pub struct GpuProcessSample {
    pub utilization: Option<f64>,
    pub memory_used: Option<u64>,
}

/// Own Linux source paths and CPU counters used to calculate per-call percentages.
pub struct LinuxHardwareSampler {
    stat: PathBuf,
    meminfo: PathBuf,
    cpufreq: PathBuf,
    drm: PathBuf,
    previous: BTreeMap<usize, [u64; 8]>,
    nvml: OnceCell<Option<Nvml>>,
}

impl LinuxHardwareSampler {
    /// Use the current Linux procfs and DRM mounts; defer all reads until sample().
    pub fn system() -> Self {
        Self {
            stat: "/proc/stat".into(),
            meminfo: "/proc/meminfo".into(),
            cpufreq: "/sys/devices/system/cpu".into(),
            drm: "/sys/class/drm".into(),
            previous: BTreeMap::new(),
            nvml: OnceCell::new(),
        }
    }

    /// Read independent samples and merge GPU metrics under stable PCI identities.
    pub fn sample(&mut self) -> HardwareSample {
        self.sample_with_process_metrics(None).0
    }

    /// Sample device counters and capture one set of raw PID metrics for the polling owner.
    ///
    /// `utilization_since` is the previous successful process scan's completion time in UNIX
    /// microseconds. An absent reference excludes historical utilization records.
    pub fn sample_with_process_metrics(
        &mut self,
        utilization_since: Option<u64>,
    ) -> (HardwareSample, BTreeMap<u32, GpuProcessSample>) {
        let counters = read_text(&self.stat, MAX_STAT_BYTES).and_then(|text| parse_cpu(&text));
        let cpu_percent = self.cpu_percent(counters);
        let (nvml, gpu_processes) = match self
            .nvml
            .get_or_init(Nvml::open)
            .as_ref()
            .and_then(|source| source.sample(utilization_since))
        {
            Some((devices, processes)) => (Some(devices), processes),
            None => (None, BTreeMap::new()),
        };
        let hardware = HardwareSample {
            cpu_percent,
            cpu_mhz: sample_cpu_mhz(&self.cpufreq),
            ram: read_text(&self.meminfo, MAX_MEMINFO_BYTES).and_then(|text| parse_ram(&text)),
            gpus: merge_gpus(sample_drm(&self.drm), nvml),
        };
        (hardware, gpu_processes)
    }

    /// Convert counter deltas to percentages; absent/reset/new CPUs require a new baseline.
    fn cpu_percent(
        &mut self,
        current: Option<BTreeMap<usize, [u64; 8]>>,
    ) -> Option<Vec<Option<f64>>> {
        let Some(current) = current else {
            self.previous.clear();
            return None;
        };
        let mut percentages = vec![None; current.last_key_value()?.0 + 1];
        for (&id, counters) in &current {
            percentages[id] = self
                .previous
                .get(&id)
                .and_then(|old| cpu_delta(old, counters));
        }
        self.previous = current;
        Some(percentages)
    }
}

/// Read observed CPU frequencies in MHz from per-CPU `scaling_cur_freq` attributes (kHz).
///
/// Directory entries that are not CPU IDs are ignored; a missing, invalid, or oversized
/// attribute becomes a null for that CPU ID because absence is not zero (PLL-STATUS-001).
/// An unreadable root makes the whole source unavailable.
fn sample_cpu_mhz(root: &Path) -> Option<Vec<Option<f64>>> {
    let mut readings: BTreeMap<usize, Option<f64>> = BTreeMap::new();
    for (index, entry) in fs::read_dir(root).ok()?.enumerate() {
        if index > MAX_CPU_ID {
            return None;
        }
        let entry = entry.ok()?;
        let name = entry.file_name();
        let Some(id_text) = name.to_str().and_then(|text| text.strip_prefix("cpu")) else {
            continue;
        };
        if id_text.is_empty() || !id_text.bytes().all(|byte| byte.is_ascii_digit()) {
            continue;
        }
        let id = id_text.parse::<usize>().ok()?;
        if id > MAX_CPU_ID {
            return None;
        }
        readings.insert(
            id,
            read_number(&entry.path().join("cpufreq").join("scaling_cur_freq"))
                .filter(|khz| *khz <= MAX_CPU_KHZ)
                .map(|khz| khz as f64 / 1000.0),
        );
    }
    let highest = *readings.last_key_value()?.0;
    Some(
        (0..=highest)
            .map(|id| readings.get(&id).copied().flatten())
            .collect(),
    )
}

/// Prefer available NVIDIA readings on overlapping PCI devices, retaining DRM fallback fields.
fn merge_gpus(drm: Option<Vec<GpuSample>>, nvml: Option<Vec<GpuSample>>) -> Option<Vec<GpuSample>> {
    if drm.is_none() && nvml.is_none() {
        return None;
    }
    let mut devices: BTreeMap<_, _> = drm
        .unwrap_or_default()
        .into_iter()
        .map(|device| (device.id.clone(), device))
        .collect();
    for mut device in nvml.unwrap_or_default() {
        if let Some(drm) = devices.get(&device.id) {
            if device.name == FALLBACK_NAME {
                device.name.clone_from(&drm.name);
            }
            device.utilization = device.utilization.or(drm.utilization);
            device.memory_used = device.memory_used.or(drm.memory_used);
            device.memory_total = device.memory_total.or(drm.memory_total);
        }
        devices.insert(device.id.clone(), device);
    }
    Some(devices.into_values().collect())
}

/// Read bounded UTF-8 pseudo-file text; I/O, size and encoding failures are unavailable.
fn read_text(path: &Path, limit: usize) -> Option<String> {
    let mut bytes = Vec::new();
    File::open(path)
        .ok()?
        .take((limit + 1) as u64)
        .read_to_end(&mut bytes)
        .ok()?;
    if bytes.len() > limit {
        return None;
    }
    String::from_utf8(bytes)
        .ok()
        .map(|text| text.trim().to_owned())
}

/// Parse per-CPU Linux ticks, excluding guest fields already included in user/nice.
fn parse_cpu(text: &str) -> Option<BTreeMap<usize, [u64; 8]>> {
    let mut result = BTreeMap::new();
    for line in text.lines() {
        let mut fields = line.split_whitespace();
        let Some(label) = fields.next() else { continue };
        let Some(id_text) = label.strip_prefix("cpu") else {
            continue;
        };
        if id_text.is_empty() || !id_text.bytes().all(|b| b.is_ascii_digit()) {
            continue;
        }
        let id = id_text.parse::<usize>().ok()?;
        if id > MAX_CPU_ID || result.contains_key(&id) {
            return None;
        }
        let mut ticks = [0; 8];
        let mut count = 0;
        for (slot, field) in ticks.iter_mut().zip(fields) {
            *slot = field.parse().ok()?;
            count += 1;
        }
        if count < 4 {
            return None;
        }
        result.insert(id, ticks);
    }
    (!result.is_empty()).then_some(result)
}

/// Calculate busy/total from checked deltas; idle includes iowait and zero time is unknown.
fn cpu_delta(previous: &[u64; 8], current: &[u64; 8]) -> Option<f64> {
    let mut deltas = [0_u64; 8];
    for ((delta, old), new) in deltas.iter_mut().zip(previous).zip(current) {
        *delta = new.checked_sub(*old)?;
    }
    let total = deltas
        .iter()
        .try_fold(0_u64, |sum, value| sum.checked_add(*value))?;
    let idle = deltas[3].checked_add(deltas[4])?;
    (total != 0).then(|| 100.0 * (total - idle) as f64 / total as f64)
}

/// Parse required kB memory counters; invalid/missing values leave RAM unavailable.
fn parse_ram(text: &str) -> Option<RamSample> {
    let mut total = None;
    let mut available = None;
    for line in text.lines() {
        let mut fields = line.split_whitespace();
        let target = match fields.next() {
            Some("MemTotal:") => &mut total,
            Some("MemAvailable:") => &mut available,
            _ => continue,
        };
        if target.is_some() {
            return None;
        }
        let value = fields.next()?.parse::<u64>().ok()?.checked_mul(1024)?;
        if fields.next() != Some("kB") || fields.next().is_some() {
            return None;
        }
        *target = Some(value);
    }
    let total = total?;
    let used = total.saturating_sub(available?);
    Some(RamSample {
        used,
        total,
        percent: if total == 0 {
            0.0
        } else {
            100.0 * used as f64 / total as f64
        },
    })
}

/// Read a nonnegative integer DRM attribute in its native unit, preserving failures.
fn read_number(path: &Path) -> Option<u64> {
    read_text(path, MAX_ATTRIBUTE_BYTES)?.parse().ok()
}

/// Enumerate bounded DRM cards once per device; missing attributes remain independent nulls.
fn sample_drm(root: &Path) -> Option<Vec<GpuSample>> {
    let mut cards = Vec::new();
    for (index, entry) in fs::read_dir(root).ok()?.enumerate() {
        if index >= MAX_DRM_ENTRIES {
            return None;
        }
        let entry = entry.ok()?;
        let name = entry.file_name();
        let Some(name) = name.to_str() else { continue };
        let Some(number) = name.strip_prefix("card") else {
            continue;
        };
        if !number.is_empty() && number.bytes().all(|b| b.is_ascii_digit()) {
            cards.push(entry.path());
        }
    }
    cards.sort();
    let mut seen = HashSet::new();
    let mut devices = Vec::new();
    for card in cards {
        let device = card.join("device");
        let vendor = read_text(&device.join("vendor"), MAX_ATTRIBUTE_BYTES);
        let vendor_name = match vendor.as_deref() {
            Some("0x1002") => "AMD",
            Some("0x8086") => "Intel",
            Some("0x10de") => "NVIDIA",
            _ => continue,
        };
        let Ok(canonical) = fs::canonicalize(&device) else {
            continue;
        };
        if !seen.insert(canonical.clone()) {
            continue;
        }
        let Some(pci_id) = canonical.file_name().and_then(|value| value.to_str()) else {
            continue;
        };
        let model = read_text(&device.join("product_name"), MAX_ATTRIBUTE_BYTES)
            .filter(|text| !text.is_empty());
        let device_id =
            read_text(&device.join("device"), MAX_ATTRIBUTE_BYTES).filter(|text| !text.is_empty());
        devices.push(GpuSample {
            id: format!("pci:{pci_id}"),
            name: model.unwrap_or_else(|| {
                format!(
                    "{vendor_name} GPU {}",
                    device_id.as_deref().unwrap_or(pci_id)
                )
            }),
            utilization: read_number(&device.join("gpu_busy_percent"))
                .filter(|value| *value <= 100)
                .map(|value| value as f64),
            memory_used: read_number(&device.join("mem_info_vram_used")),
            memory_total: read_number(&device.join("mem_info_vram_total")),
        });
    }
    Some(devices)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;
    use std::sync::atomic::{AtomicU64, Ordering};

    /// Own and remove a distinct temporary fixture tree without extra dependencies.
    struct Fixture(PathBuf);
    impl Fixture {
        /// Create one process-unique fixture directory beneath the system temporary directory.
        fn new() -> Self {
            static NEXT: AtomicU64 = AtomicU64::new(0);
            let path = std::env::temp_dir().join(format!(
                "pll-hardware-{}-{}",
                std::process::id(),
                NEXT.fetch_add(1, Ordering::Relaxed)
            ));
            fs::create_dir(&path).unwrap();
            Self(path)
        }
    }
    impl Drop for Fixture {
        /// Remove only this fixture's owned directory after each test.
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    /// Sparse IDs preserve wire indices and guest ticks are excluded from total time.
    #[test]
    fn cpu_sparse_indices_and_guest_accounting() {
        let mut sampler = LinuxHardwareSampler::system();
        let first = parse_cpu("cpu 1 2 3 4\ncpu0 10 0 0 90 0 0 0 0 10 0\ncpu3 0 0 0 100\n");
        assert_eq!(sampler.cpu_percent(first), Some(vec![None; 4]));
        let next = parse_cpu("cpu0 20 0 0 90 10 0 0 0 20 0\ncpu3 10 0 0 110\n");
        assert_eq!(
            sampler.cpu_percent(next),
            Some(vec![Some(50.0), None, None, Some(50.0)])
        );
    }

    /// Counter resets, zero intervals, new cores and reappearing cores produce null baselines.
    #[test]
    fn cpu_reset_hotplug_and_read_failure() {
        let mut sampler = LinuxHardwareSampler::system();
        sampler.cpu_percent(parse_cpu("cpu0 10 0 0 20\ncpu2 10 0 0 20"));
        assert_eq!(
            sampler.cpu_percent(parse_cpu("cpu0 10 0 0 20\ncpu1 1 0 0 1")),
            Some(vec![None; 2])
        );
        assert_eq!(
            sampler.cpu_percent(parse_cpu("cpu0 9 0 0 30\ncpu2 20 0 0 20")),
            Some(vec![None; 3])
        );
        assert!(sampler.cpu_percent(None).is_none());
        assert_eq!(
            sampler.cpu_percent(parse_cpu("cpu0 30 0 0 40")),
            Some(vec![None])
        );
    }

    /// Malformed, duplicate, excessive and overflowing counter inputs are unavailable.
    #[test]
    fn cpu_invalid_inputs_are_bounded() {
        for text in [
            "cpu0 1 2 3",
            "cpu0 bad 2 3 4",
            "cpu1048576 1 2 3 4",
            "cpu0 1 2 3 4\ncpu0 1 2 3 4",
            "cpu 1 2 3 4",
        ] {
            assert!(parse_cpu(text).is_none(), "{text}");
        }
        assert!(cpu_delta(&[0; 8], &[u64::MAX; 8]).is_none());
    }

    /// Frequencies keep CPU ID indices; missing, invalid and oversized attributes stay null.
    #[test]
    fn cpu_speed_indices_and_bounds() {
        let fixture = Fixture::new();
        let root = fixture.0.join("cpufreq");
        fs::create_dir(&root).unwrap();
        for directory in ["cpufreq", "sched_cap"] {
            fs::create_dir(root.join(directory)).unwrap();
        }
        for (id, contents) in [
            ("cpu0", Some("3812000")),
            ("cpu1", None),
            ("cpu2", Some("bad")),
            ("cpu3", Some("10000001")),
            ("cpu4", Some("10000000")),
        ] {
            fs::create_dir(root.join(id)).unwrap();
            fs::create_dir(root.join(id).join("cpufreq")).unwrap();
            if let Some(contents) = contents {
                fs::write(
                    root.join(id).join("cpufreq").join("scaling_cur_freq"),
                    contents,
                )
                .unwrap();
            }
        }
        assert_eq!(
            sample_cpu_mhz(&root),
            Some(vec![Some(3812.0), None, None, None, Some(10000.0)])
        );
        assert!(sample_cpu_mhz(&fixture.0).is_none());
        assert!(sample_cpu_mhz(&fixture.0.join("missing")).is_none());
        let wire = serde_json::to_value(HardwareSample {
            cpu_percent: None,
            cpu_mhz: sample_cpu_mhz(&root),
            ram: None,
            gpus: None,
        })
        .unwrap();
        assert_eq!(wire["cpu_mhz"][0], 3812.0);
        assert!(wire["cpu_mhz"][1].is_null());
        assert!(wire["cpu_mhz"][3].is_null());
    }

    /// RAM uses available memory, byte units and finite percentages, with strict required fields.
    #[test]
    fn ram_accounting_and_invalid_inputs() {
        let ram = parse_ram("MemTotal: 1000 kB\nMemFree: 20 kB\nMemAvailable: 400 kB\n").unwrap();
        assert_eq!((ram.used, ram.total, ram.percent), (614400, 1024000, 60.0));
        assert_eq!(
            parse_ram("MemTotal: 0 kB\nMemAvailable: 0 kB")
                .unwrap()
                .percent,
            0.0
        );
        assert_eq!(
            parse_ram("MemTotal: 1 kB\nMemAvailable: 2 kB")
                .unwrap()
                .used,
            0
        );
        for text in [
            "MemTotal: 1 kB",
            "MemTotal: 1 B\nMemAvailable: 0 kB",
            "MemTotal: 18446744073709551615 kB\nMemAvailable: 0 kB",
        ] {
            assert!(parse_ram(text).is_none());
        }
    }

    /// DRM deduplicates symlinks and ignores connectors while preserving partial GPU failures.
    #[test]
    fn drm_devices_and_partial_metrics() {
        let fixture = Fixture::new();
        let root = fixture.0.join("drm");
        fs::create_dir(&root).unwrap();
        for (card, pci, vendor) in [
            ("card0", "0000:01:00.0", "0x1002"),
            ("card1", "0000:02:00.0", "0x10de"),
        ] {
            let device = fixture.0.join(pci);
            fs::create_dir(&device).unwrap();
            fs::write(device.join("vendor"), vendor).unwrap();
            fs::create_dir(root.join(card)).unwrap();
            symlink(device, root.join(card).join("device")).unwrap();
        }
        fs::write(fixture.0.join("0000:01:00.0/gpu_busy_percent"), "37").unwrap();
        fs::write(fixture.0.join("0000:01:00.0/mem_info_vram_used"), "100").unwrap();
        fs::write(fixture.0.join("0000:02:00.0/gpu_busy_percent"), "bad").unwrap();
        for card in ["card2", "card0-DP-1"] {
            fs::create_dir(root.join(card)).unwrap();
            symlink(
                fixture.0.join("0000:01:00.0"),
                root.join(card).join("device"),
            )
            .unwrap();
        }
        let devices = sample_drm(&root).unwrap();
        assert_eq!(devices.len(), 2);
        assert_eq!(devices[0].id, "pci:0000:01:00.0");
        assert_eq!(devices[0].utilization, Some(37.0));
        assert_eq!(devices[0].memory_used, Some(100));
        assert_eq!(devices[0].memory_total, None);
        assert_eq!(devices[1].name, "NVIDIA GPU 0000:02:00.0");
        assert_eq!(devices[1].utilization, None);
        assert!(sample_drm(&fixture.0.join("missing")).is_none());
    }

    /// NVML supplements matching NVIDIA cards and keeps other and unavailable sources independent.
    #[test]
    fn merge_device_backends_by_pci() {
        let make = |id: &str, name: &str, utilization, memory_used| GpuSample {
            id: id.to_owned(),
            name: name.to_owned(),
            utilization,
            memory_used,
            memory_total: None,
        };
        let devices = merge_gpus(
            Some(vec![
                make("pci:0000:03:00.0", "AMD", Some(10.0), None),
                make("pci:0000:02:00.0", "NVIDIA DRM", None, Some(100)),
            ]),
            Some(vec![
                make("pci:0000:02:00.0", "NVIDIA NVML", Some(0.0), None),
                make(
                    "pci:0000:04:00.0",
                    "NVIDIA headless",
                    Some(98.0),
                    Some(1000),
                ),
            ]),
        )
        .unwrap();
        assert_eq!(devices.len(), 3);
        assert_eq!(devices[0].name, "NVIDIA NVML");
        assert_eq!(devices[0].utilization, Some(0.0));
        assert_eq!(devices[0].memory_used, Some(100));
        assert_eq!(devices[1].name, "AMD");
        assert_eq!(devices[2].name, "NVIDIA headless");
        let named = merge_gpus(
            Some(vec![make(
                "pci:0000:02:00.0",
                "DRM product name",
                None,
                None,
            )]),
            Some(vec![make(
                "pci:0000:02:00.0",
                FALLBACK_NAME,
                Some(20.0),
                None,
            )]),
        )
        .unwrap();
        assert_eq!(named[0].name, "DRM product name");
        assert_eq!(named[0].utilization, Some(20.0));
        assert!(merge_gpus(None, None).is_none());
        assert!(merge_gpus(None, Some(vec![])).unwrap().is_empty());
    }

    /// Source failures remain independent and serialization preserves nullable wire fields.
    #[test]
    fn independent_sources_and_bounded_reads() {
        let fixture = Fixture::new();
        let meminfo = fixture.0.join("meminfo");
        fs::write(&meminfo, "MemTotal: 100 kB\nMemAvailable: 50 kB").unwrap();
        let mut sampler = LinuxHardwareSampler {
            stat: fixture.0.join("missing"),
            meminfo: meminfo.clone(),
            cpufreq: fixture.0.join("missing"),
            drm: fixture.0.join("missing"),
            previous: BTreeMap::new(),
            nvml: OnceCell::from(None),
        };
        let sample = serde_json::to_value(sampler.sample()).unwrap();
        assert!(sample["cpu_percent"].is_null());
        assert!(sample["cpu_mhz"].is_null());
        assert!(sample["gpus"].is_null());
        assert_eq!(sample["ram"]["percent"], 50.0);
        assert!(read_text(&meminfo, 2).is_none());
    }
}
