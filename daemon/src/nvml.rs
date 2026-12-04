//! Optional NVIDIA device summaries and per-process memory and utilization readings for
//! PLL-STATUS-001.
//!
//! # Boundaries
//!
//! NVML is accessed only through dynamically resolved C entry points. `Nvml` owns the loaded
//! library, successful initialization, and per-device utilization cursors; sampling returns owned
//! Rust values. Device enumeration and PCI identity determine whether a sample is available, while
//! each device and process metric remains independently optional. Process records are bounded and
//! queried with a fixed retry limit. The owner may move between threads because NVML is thread-safe,
//! but it is not shared concurrently.
//!
//! ABI: NVIDIA's `nvml.h` (verified against CUDA's installed header), with public contracts at
//! <https://docs.nvidia.com/deploy/nvml-api/api/group__nvmlDeviceQueries.html> and
//! <https://docs.nvidia.com/deploy/nvml-api/api/group__nvmlInitializationAndCleanup.html>.
//! The system loader resolves `libnvidia-ml.so.1`. Devices without a valid PCI identity are
//! skipped to keep identities stable across enumeration.

use crate::hardware::{GpuProcessSample, GpuSample};
use libc::{c_char, c_int, c_uint, c_void};
use std::cell::RefCell;
use std::collections::BTreeMap;
use std::ptr;

/// Display label when the driver does not return a device name.
pub(crate) const FALLBACK_NAME: &str = "NVIDIA GPU";
const SUCCESS: c_int = 0;
const INSUFFICIENT_SIZE: c_int = 7;
// PLL-STATUS-001: cap per-query allocations and bound retries when process lists grow during reads.
const MAX_PROCESS_RECORDS: c_uint = 65_536;
const PROCESS_QUERY_ATTEMPTS: usize = 3;
// Bound enumeration independently of the count reported by the driver.
const MAX_DEVICES: c_uint = 1024;
type Device = *mut c_void;
type Init = unsafe extern "C" fn() -> c_int;
type Shutdown = unsafe extern "C" fn() -> c_int;
type Count = unsafe extern "C" fn(*mut c_uint) -> c_int;
type Handle = unsafe extern "C" fn(c_uint, *mut Device) -> c_int;
type Name = unsafe extern "C" fn(Device, *mut c_char, c_uint) -> c_int;
type Pci = unsafe extern "C" fn(Device, *mut PciInfo) -> c_int;
type Utilization = unsafe extern "C" fn(Device, *mut UtilizationInfo) -> c_int;
type Memory = unsafe extern "C" fn(Device, *mut MemoryInfo) -> c_int;

type RunningProcesses = unsafe extern "C" fn(Device, *mut c_uint, *mut ProcessInfo) -> c_int;
type ProcessUtilization =
    unsafe extern "C" fn(Device, *mut ProcessUtilizationInfo, *mut c_uint, u64) -> c_int;

/// `nvmlProcessInfo_t` layout used by the explicit compute/graphics v3 entry points.
#[repr(C)]
#[derive(Clone, Copy, Default)]
struct ProcessInfo {
    pid: c_uint,
    used_gpu_memory: u64,
    gpu_instance_id: c_uint,
    compute_instance_id: c_uint,
}

/// `nvmlProcessUtilizationSample_t`; timestamps are host CPU microseconds per NVML.
#[repr(C)]
#[derive(Clone, Copy, Default)]
struct ProcessUtilizationInfo {
    pid: c_uint,
    timestamp: u64,
    sm_util: c_uint,
    mem_util: c_uint,
    enc_util: c_uint,
    dec_util: c_uint,
}

/// `nvmlPciInfo_t` output layout for the explicitly selected v3 PCI query.
#[repr(C)]
#[derive(Default)]
struct PciInfo {
    bus_id_legacy: [c_char; 16],
    domain: c_uint,
    bus: c_uint,
    device: c_uint,
    pci_device_id: c_uint,
    pci_subsystem_id: c_uint,
    bus_id: [c_char; 32],
}

/// `nvmlUtilization_t` percentages; only the GPU execution percentage is published.
#[repr(C)]
#[derive(Default)]
struct UtilizationInfo {
    gpu: c_uint,
    memory: c_uint,
}

/// Unversioned `nvmlMemory_t` byte counters for `nvmlDeviceGetMemoryInfo`.
#[repr(C)]
#[derive(Default)]
struct MemoryInfo {
    total: u64,
    free: u64,
    used: u64,
}

/// Own one successful dlopen; closing it invalidates all resolved function pointers.
struct Library(*mut c_void);

impl Drop for Library {
    /// Release the library reference after its owner's NVML shutdown.
    fn drop(&mut self) {
        // SAFETY: Library is constructed only from a successful dlopen and is never cloned.
        unsafe { libc::dlclose(self.0) };
    }
}

/// Typed query entry points; absent metric symbols leave their corresponding readings unavailable.
struct Api {
    shutdown: Shutdown,
    count: Count,
    handle: Handle,
    name: Option<Name>,
    pci: Option<Pci>,
    utilization: Option<Utilization>,
    memory: Option<Memory>,
    compute_processes: Option<RunningProcesses>,
    graphics_processes: Option<RunningProcesses>,
    process_utilization: Option<ProcessUtilization>,
}

/// Own initialized NVML, its loaded library, and process-utilization cursors for sampling.
pub(crate) struct Nvml {
    api: Api,
    _library: Library,
    utilization_cursors: RefCell<BTreeMap<String, u64>>,
}

// SAFETY: NVIDIA documents NVML as thread-safe. The dlopen reference and initialization move
// together, handles are obtained inside each sample, and shutdown runs only on the final owner.
// `Nvml` is `Send` so ownership may move between threads; it is not `Sync` and cannot be shared
// through `&Nvml` across threads.
unsafe impl Send for Nvml {}

impl Nvml {
    /// Load and initialize NVML through its system soname.
    ///
    /// Returns `None` when the library, required lifecycle/enumeration symbols, or initialization
    /// is unavailable. Optional metric symbols remain unavailable independently after opening.
    pub(crate) fn open() -> Option<Self> {
        // SAFETY: A fixed NUL-terminated soname is passed to the system dynamic loader.
        let raw = unsafe {
            libc::dlopen(
                c"libnvidia-ml.so.1".as_ptr(),
                libc::RTLD_NOW | libc::RTLD_LOCAL,
            )
        };
        if raw.is_null() {
            return None;
        }
        let library = Library(raw);
        // SAFETY: Each symbol is paired with its exact public C ABI function type. Library
        // remains alive on success; early returns close it before any pointer can escape.
        let (init, api) = unsafe {
            let init: Init = std::mem::transmute(symbol(&library, c"nvmlInit_v2")?);
            let api = Api {
                shutdown: std::mem::transmute::<*mut c_void, Shutdown>(symbol(
                    &library,
                    c"nvmlShutdown",
                )?),
                count: std::mem::transmute::<*mut c_void, Count>(symbol(
                    &library,
                    c"nvmlDeviceGetCount_v2",
                )?),
                handle: std::mem::transmute::<*mut c_void, Handle>(symbol(
                    &library,
                    c"nvmlDeviceGetHandleByIndex_v2",
                )?),
                name: symbol(&library, c"nvmlDeviceGetName")
                    .map(|p| std::mem::transmute::<*mut c_void, Name>(p)),
                pci: symbol(&library, c"nvmlDeviceGetPciInfo_v3")
                    .map(|p| std::mem::transmute::<*mut c_void, Pci>(p)),
                utilization: symbol(&library, c"nvmlDeviceGetUtilizationRates")
                    .map(|p| std::mem::transmute::<*mut c_void, Utilization>(p)),
                memory: symbol(&library, c"nvmlDeviceGetMemoryInfo")
                    .map(|p| std::mem::transmute::<*mut c_void, Memory>(p)),
                compute_processes: symbol(&library, c"nvmlDeviceGetComputeRunningProcesses_v3")
                    .map(|p| std::mem::transmute::<*mut c_void, RunningProcesses>(p)),
                graphics_processes: symbol(&library, c"nvmlDeviceGetGraphicsRunningProcesses_v3")
                    .map(|p| std::mem::transmute::<*mut c_void, RunningProcesses>(p)),
                process_utilization: symbol(&library, c"nvmlDeviceGetProcessUtilization")
                    .map(|p| std::mem::transmute::<*mut c_void, ProcessUtilization>(p)),
            };
            (init, api)
        };
        // SAFETY: The initialized entry point is valid while library is held.
        if unsafe { init() } != SUCCESS {
            return None;
        }
        Some(Self {
            api,
            _library: library,
            utilization_cursors: RefCell::new(BTreeMap::new()),
        })
    }

    /// Read bounded device summaries and per-process metrics through resolved NVML functions.
    ///
    /// Returns `None` when enumeration fails or reports devices but none has a usable PCI
    /// identity. The returned process map is keyed by PID and combines readings across devices.
    /// `utilization_since` is the UNIX-epoch microsecond boundary from the preceding host process
    /// scan; `None` disables utilization attribution while process memory queries remain enabled.
    /// Driver query failures and unsupported symbols leave only their corresponding metrics
    /// unavailable.
    pub(crate) fn sample(
        &self,
        utilization_since: Option<u64>,
    ) -> Option<(Vec<GpuSample>, BTreeMap<u32, GpuProcessSample>)> {
        sample_devices(
            &self.api,
            &mut self.utilization_cursors.borrow_mut(),
            utilization_since,
        )
    }
}

impl Drop for Nvml {
    /// Balance the successful init before Library releases the code containing shutdown.
    fn drop(&mut self) {
        // SAFETY: This owner performed one successful init and still holds the loaded library.
        unsafe { (self.api.shutdown)() };
    }
}

/// Resolve a fixed symbol name while its library is held; null means unavailable.
fn symbol(library: &Library, name: &std::ffi::CStr) -> Option<*mut c_void> {
    // SAFETY: library owns a live dlopen handle and name is NUL terminated.
    let value = unsafe { libc::dlsym(library.0, name.as_ptr()) };
    (!value.is_null()).then_some(value)
}

/// Query bounded device and process metrics through live NVML entry points.
///
/// Devices without a usable handle or PCI identity are skipped. Process rows from accessible
/// devices are combined by PID, and utilization cursor state is retained only for devices in a
/// successful enumeration.
fn sample_devices(
    api: &Api,
    utilization_cursors: &mut BTreeMap<String, u64>,
    utilization_since: Option<u64>,
) -> Option<(Vec<GpuSample>, BTreeMap<u32, GpuProcessSample>)> {
    let mut count = 0;
    // SAFETY: Entry points are live and all output pointers refer to initialized C layouts.
    if unsafe { (api.count)(&mut count) } != SUCCESS || count > MAX_DEVICES {
        return None;
    }
    let mut samples = Vec::new();
    let mut processes = BTreeMap::new();
    for index in 0..count {
        let mut device = ptr::null_mut();
        // SAFETY: handle writes one opaque device pointer; it is only passed back to NVML.
        if unsafe { (api.handle)(index, &mut device) } != SUCCESS || device.is_null() {
            continue;
        }
        let mut pci = PciInfo::default();
        let Some(get_pci) = api.pci else { continue };
        // SAFETY: pci has the full nvmlPciInfo_t layout required by the v3 query.
        if unsafe { get_pci(device, &mut pci) } != SUCCESS {
            continue;
        }
        let Some(id) = buffer_text(&pci.bus_id).and_then(|text| pci_identity(&text)) else {
            continue;
        };
        let mut name_buffer = [0; 96];
        let name = api
            .name
            .and_then(|get_name| {
                // SAFETY: NVML receives the actual writable buffer capacity including terminator.
                (unsafe {
                    get_name(
                        device,
                        name_buffer.as_mut_ptr(),
                        name_buffer.len() as c_uint,
                    )
                } == SUCCESS)
                    .then(|| buffer_text(&name_buffer))
                    .flatten()
                    .filter(|value| !value.is_empty())
            })
            .unwrap_or_else(|| FALLBACK_NAME.into());
        let mut utilization = UtilizationInfo::default();
        let utilization = api.utilization.and_then(|get_utilization| {
            // SAFETY: utilization has the output layout for this exact function.
            (unsafe { get_utilization(device, &mut utilization) } == SUCCESS
                && utilization.gpu <= 100)
                .then_some(f64::from(utilization.gpu))
        });
        let mut memory = MemoryInfo::default();
        let memory = api.memory.and_then(|get_memory| {
            // SAFETY: memory is the unversioned nvmlMemory_t output required by this function.
            (unsafe { get_memory(device, &mut memory) } == SUCCESS
                && memory.total > 0
                && memory.used <= memory.total)
                .then_some((memory.used, memory.total))
        });
        let process_metrics = sample_processes(
            api,
            device,
            utilization_cursors.entry(id.clone()).or_default(),
            utilization_since,
        );
        merge_processes(&mut processes, process_metrics);
        samples.push(GpuSample {
            id,
            name,
            utilization,
            memory_used: memory.map(|(used, _)| used),
            memory_total: memory.map(|(_, total)| total),
        });
    }
    if count > 0 && samples.is_empty() {
        None
    } else {
        // Drop cursor state for devices no longer present after a successful enumeration.
        utilization_cursors.retain(|id, _| samples.iter().any(|sample| &sample.id == id));
        Some((samples, processes))
    }
}

/// Fetch a caller-owned NVML array using a count probe and bounded growth retries (PLL-STATUS-001).
/// The closure supplies the exact typed entry point. The initial probe accepts success or
/// insufficient-size status; each allocation is capped at `MAX_PROCESS_RECORDS`. A changing
/// count can trigger at most `PROCESS_QUERY_ATTEMPTS` allocation attempts, after which the query
/// is unavailable. Returned lengths must fit the allocated capacity.
fn query_records<T: Default + Clone>(
    mut query: impl FnMut(*mut T, &mut c_uint) -> c_int,
) -> Option<Vec<T>> {
    let mut count = 0;
    let result = query(ptr::null_mut(), &mut count);
    if result != SUCCESS && result != INSUFFICIENT_SIZE {
        return None;
    }
    for _ in 0..PROCESS_QUERY_ATTEMPTS {
        if count > MAX_PROCESS_RECORDS {
            return None;
        }
        if count == 0 {
            return (result == SUCCESS).then(Vec::new);
        }
        let capacity = count;
        let mut records = vec![T::default(); capacity as usize];
        let result = query(records.as_mut_ptr(), &mut count);
        if result == SUCCESS && count <= capacity {
            records.truncate(count as usize);
            return Some(records);
        }
        if result != INSUFFICIENT_SIZE || count <= capacity {
            return None;
        }
    }
    None
}

/// Collect optional PID memory and fresh SM percentages for one device (PLL-STATUS-001).
/// Compute and graphics queries are independent; duplicate per-device memory uses the greater
/// reported value. Utilization records use the later of the caller's host-scan boundary and this
/// device's cursor, discard future timestamps, and keep the latest eligible record per PID.
/// Unknown memory sentinels and out-of-range percentages are omitted; a valid zero is retained.
fn sample_processes(
    api: &Api,
    device: Device,
    cursor: &mut u64,
    utilization_since: Option<u64>,
) -> BTreeMap<u32, GpuProcessSample> {
    let mut samples: BTreeMap<u32, GpuProcessSample> = BTreeMap::new();
    for query in [api.compute_processes, api.graphics_processes]
        .into_iter()
        .flatten()
    {
        let records = query_records(|records, count| {
            // SAFETY: the typed query receives initialized nvmlProcessInfo_t output capacity.
            unsafe { query(device, count, records) }
        });
        for record in records.into_iter().flatten() {
            if record.pid == 0 || record.used_gpu_memory == u64::MAX {
                continue;
            }
            let sample = samples.entry(record.pid).or_default();
            sample.memory_used = Some(sample.memory_used.unwrap_or(0).max(record.used_gpu_memory));
        }
    }
    if let (Some(query), Some(since)) = (api.process_utilization, utilization_since) {
        let cutoff = (*cursor).max(since);
        let records = query_records(|records, count| {
            // SAFETY: the typed query receives initialized utilization outputs and capacity.
            unsafe { query(device, records, count, cutoff) }
        });
        // NVML host CPU timestamps must fit the same UNIX-microsecond clock as the scan bound.
        let now = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .ok()
            .and_then(|duration| u64::try_from(duration.as_micros()).ok());
        let mut latest: BTreeMap<u32, ProcessUtilizationInfo> = BTreeMap::new();
        for record in records.into_iter().flatten() {
            if now.is_none_or(|now| record.timestamp > now) {
                continue;
            }
            *cursor = (*cursor).max(record.timestamp);
            if record.pid == 0 || record.timestamp <= cutoff {
                continue;
            }
            let sample = latest.entry(record.pid).or_insert(record);
            if record.timestamp > sample.timestamp {
                *sample = record;
            }
        }
        for (pid, record) in latest {
            if record.sm_util <= 100 {
                samples.entry(pid).or_default().utilization = Some(f64::from(record.sm_util));
            }
        }
    }
    samples
}

/// Combine per-device metrics by PID with capped utilization and saturating byte totals.
/// PLL-STATUS-001 keeps unavailable metrics optional while preserving real zero readings.
/// Memory is added only when a device supplied it, byte overflow saturates at `u64::MAX`, and
/// utilization is added only when supplied and capped at 100 percent.
fn merge_processes(
    combined: &mut BTreeMap<u32, GpuProcessSample>,
    device: BTreeMap<u32, GpuProcessSample>,
) {
    for (pid, sample) in device {
        let target = combined.entry(pid).or_default();
        if let Some(used) = sample.memory_used {
            target.memory_used = Some(target.memory_used.unwrap_or(0).saturating_add(used));
        }
        if let Some(utilization) = sample.utilization {
            target.utilization = Some((target.utilization.unwrap_or(0.0) + utilization).min(100.0));
        }
    }
}

/// Decode UTF-8 inside a fixed C buffer only when a terminator lies within its bounds.
fn buffer_text(buffer: &[c_char]) -> Option<String> {
    let length = buffer.iter().position(|&byte| byte == 0)?;
    let bytes: Vec<u8> = buffer[..length].iter().map(|&byte| byte as u8).collect();
    String::from_utf8(bytes).ok()
}

/// Normalize an NVML four/eight-digit PCI domain to Linux's bounded PCI identity.
fn pci_identity(text: &str) -> Option<String> {
    let mut fields = text.split(':');
    let domain = fields.next()?;
    let bus = fields.next()?;
    let slot = fields.next()?;
    if fields.next().is_some()
        || !matches!(domain.len(), 4 | 8)
        || bus.len() != 2
        || slot.len() != 4
    {
        return None;
    }
    let (device, function) = slot.split_once('.')?;
    if device.len() != 2
        || function.len() != 1
        || ![domain, bus, device, function]
            .iter()
            .all(|part| part.bytes().all(|b| b.is_ascii_hexdigit()))
    {
        return None;
    }
    let domain = u32::from_str_radix(domain, 16).ok()?;
    let bus = u8::from_str_radix(bus, 16).ok()?;
    let device = u8::from_str_radix(device, 16).ok()?;
    let function = u8::from_str_radix(function, 16).ok()?;
    if domain > 0xffff || device > 31 || function > 7 {
        return None;
    }
    Some(format!(
        "pci:{domain:04x}:{bus:02x}:{device:02x}.{function:x}"
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Fixture enumeration exposes two opaque handles without a driver or dynamic library.
    unsafe extern "C" fn count(output: *mut c_uint) -> c_int {
        unsafe { *output = 2 };
        SUCCESS
    }
    /// Fixture indices become nonnull handles; no fixture dereferences them.
    unsafe extern "C" fn handle(index: c_uint, output: *mut Device) -> c_int {
        unsafe { *output = (index as usize + 1) as Device };
        SUCCESS
    }
    /// Fixture PCI identities use the full NVML domain width.
    unsafe extern "C" fn pci(device: Device, output: *mut PciInfo) -> c_int {
        let text = if device as usize == 1 {
            b"00000000:01:00.0\0"
        } else {
            b"00000000:02:00.0\0"
        };
        for (destination, source) in unsafe { &mut (*output).bus_id }.iter_mut().zip(text) {
            *destination = *source as c_char;
        }
        SUCCESS
    }
    /// Fixture utilization succeeds for one device and reports unsupported for the other.
    unsafe extern "C" fn utilization(device: Device, output: *mut UtilizationInfo) -> c_int {
        if device as usize == 2 {
            return 3;
        }
        unsafe { (*output).gpu = 42 };
        SUCCESS
    }
    /// Fixture memory remains readable independently of utilization support.
    unsafe extern "C" fn memory(_: Device, output: *mut MemoryInfo) -> c_int {
        unsafe {
            *output = MemoryInfo {
                total: 4096,
                used: 1024,
                free: 3072,
            }
        };
        SUCCESS
    }
    /// Fixture shutdown satisfies the query-table contract without external state.
    unsafe extern "C" fn shutdown() -> c_int {
        SUCCESS
    }
    /// Build the injected fixture query table with an unavailable name symbol.
    fn api() -> Api {
        Api {
            shutdown,
            count,
            handle,
            name: None,
            pci: Some(pci),
            utilization: Some(utilization),
            memory: Some(memory),
            compute_processes: None,
            graphics_processes: None,
            process_utilization: None,
        }
    }

    /// Independent optional metrics preserve both devices when one query is unsupported.
    #[test]
    fn device_metrics_are_independent() {
        let samples = sample_devices(&api(), &mut BTreeMap::new(), None)
            .unwrap()
            .0;
        assert_eq!(samples.len(), 2);
        assert_eq!(samples[0].id, "pci:0000:01:00.0");
        assert_eq!(samples[0].name, "NVIDIA GPU");
        assert_eq!(samples[0].utilization, Some(42.0));
        assert_eq!(samples[1].utilization, None);
        assert_eq!(samples[1].memory_used, Some(1024));
        assert_eq!(samples[1].memory_total, Some(4096));
    }

    /// Bounds, count failure and unusable identity remain unavailable; zero count is empty.
    #[test]
    fn enumeration_failures_and_missing_identity() {
        // Return a driver count beyond the configured enumeration bound.
        unsafe extern "C" fn excessive(output: *mut c_uint) -> c_int {
            unsafe { *output = MAX_DEVICES + 1 };
            SUCCESS
        }
        // Simulate an unavailable count query.
        unsafe extern "C" fn failed(_: *mut c_uint) -> c_int {
            1
        }
        // Report a successful enumeration with no devices.
        unsafe extern "C" fn empty(output: *mut c_uint) -> c_int {
            unsafe { *output = 0 };
            SUCCESS
        }
        let mut queries = api();
        queries.count = excessive;
        assert!(sample_devices(&queries, &mut BTreeMap::new(), None).is_none());
        queries.count = failed;
        assert!(sample_devices(&queries, &mut BTreeMap::new(), None).is_none());
        queries.count = empty;
        assert!(sample_devices(&queries, &mut BTreeMap::new(), None)
            .unwrap()
            .0
            .is_empty());
        queries.count = count;
        queries.pci = None;
        assert!(sample_devices(&queries, &mut BTreeMap::new(), None).is_none());
    }

    /// Injected C arrays obey NVML count/probe semantics without device access.
    unsafe fn write_records<T: Copy>(records: &[T], output: *mut T, count: *mut c_uint) -> c_int {
        let capacity = unsafe { *count };
        unsafe { *count = records.len() as c_uint };
        if output.is_null() || capacity < records.len() as c_uint {
            return INSUFFICIENT_SIZE;
        }
        // SAFETY: callers supply initialized writable arrays of the reported capacity.
        unsafe { ptr::copy_nonoverlapping(records.as_ptr(), output, records.len()) };
        SUCCESS
    }

    /// Compute fixture includes a zero PID and unavailable memory sentinel.
    unsafe extern "C" fn compute_processes(
        _: Device,
        count: *mut c_uint,
        output: *mut ProcessInfo,
    ) -> c_int {
        let records = [
            ProcessInfo {
                pid: 42,
                used_gpu_memory: 100,
                ..Default::default()
            },
            ProcessInfo {
                pid: 0,
                used_gpu_memory: 100,
                ..Default::default()
            },
            ProcessInfo {
                pid: 43,
                used_gpu_memory: u64::MAX,
                ..Default::default()
            },
        ];
        unsafe { write_records(&records, output, count) }
    }

    /// Graphics fixture overlaps compute ownership with a larger byte count.
    unsafe extern "C" fn graphics_processes(
        _: Device,
        count: *mut c_uint,
        output: *mut ProcessInfo,
    ) -> c_int {
        let records = [ProcessInfo {
            pid: 42,
            used_gpu_memory: 200,
            ..Default::default()
        }];
        unsafe { write_records(&records, output, count) }
    }

    /// Unsorted utilization fixture covers historical, latest, invalid, and zero samples.
    unsafe extern "C" fn process_utilization(
        _: Device,
        output: *mut ProcessUtilizationInfo,
        count: *mut c_uint,
        _: u64,
    ) -> c_int {
        let records = [
            ProcessUtilizationInfo {
                pid: 42,
                timestamp: 300,
                sm_util: 60,
                ..Default::default()
            },
            ProcessUtilizationInfo {
                pid: 42,
                timestamp: 200,
                sm_util: 20,
                ..Default::default()
            },
            ProcessUtilizationInfo {
                pid: 44,
                timestamp: 100,
                sm_util: 80,
                ..Default::default()
            },
            ProcessUtilizationInfo {
                pid: 45,
                timestamp: 300,
                sm_util: 101,
                ..Default::default()
            },
            ProcessUtilizationInfo {
                pid: 46,
                timestamp: 300,
                sm_util: 0,
                ..Default::default()
            },
            ProcessUtilizationInfo {
                pid: 47,
                timestamp: u64::MAX,
                sm_util: 10,
                ..Default::default()
            },
            ProcessUtilizationInfo {
                pid: 0,
                timestamp: 300,
                sm_util: 10,
                ..Default::default()
            },
        ];
        unsafe { write_records(&records, output, count) }
    }

    /// Check per-device PID normalization and the lifetime of utilization readings.
    /// Overlapping compute and graphics memory uses the greater per-device value before device
    /// totals are added. The host boundary admits only newer utilization samples; a later stale
    /// scan retains memory readings while omitting expired utilization.
    #[test]
    fn process_metrics_normalize_and_expire() {
        let mut queries = api();
        queries.compute_processes = Some(compute_processes);
        queries.graphics_processes = Some(graphics_processes);
        queries.process_utilization = Some(process_utilization);
        let mut cursors = BTreeMap::new();
        let (_, first) = sample_devices(&queries, &mut cursors, None).unwrap();
        assert_eq!(first.len(), 1);
        assert_eq!(first[&42].memory_used, Some(400));
        assert_eq!(first[&42].utilization, None);
        assert!(cursors.values().all(|value| *value == 0));
        let (_, current) = sample_devices(&queries, &mut cursors, Some(100)).unwrap();
        assert_eq!(current.len(), 2);
        assert_eq!(current[&42].utilization, Some(100.0));
        assert_eq!(current[&46].utilization, Some(0.0));
        assert_eq!(current[&46].memory_used, None);
        assert!(cursors.values().all(|value| *value == 300));
        let (_, stale) = sample_devices(&queries, &mut cursors, Some(100)).unwrap();
        assert_eq!(stale.len(), 1);
        assert_eq!(stale[&42].utilization, None);
        assert_eq!(stale[&42].memory_used, Some(400));
    }

    /// Check process-list allocation bounds, growth retries, and returned-length validation.
    /// The injected query reports oversized or growing lists, then a successful list whose count
    /// fits its allocation. The test verifies the record cap and retry limit before accepting data.
    #[test]
    fn process_queries_bound_allocations_and_retries() {
        let mut calls = 0;
        let oversized = query_records::<ProcessInfo>(|_, count| {
            calls += 1;
            *count = MAX_PROCESS_RECORDS + 1;
            INSUFFICIENT_SIZE
        });
        assert!(oversized.is_none());
        assert_eq!(calls, 1);
        calls = 0;
        let growing = query_records::<ProcessInfo>(|_, count| {
            calls += 1;
            *count += 1;
            INSUFFICIENT_SIZE
        });
        assert!(growing.is_none());
        assert_eq!(calls, PROCESS_QUERY_ATTEMPTS + 1);
        let invalid_length = query_records::<ProcessInfo>(|output, count| {
            *count = if output.is_null() { 1 } else { 2 };
            SUCCESS
        });
        assert!(invalid_length.is_none());
        let mut calls = 0;
        let records = query_records::<ProcessInfo>(|output, count| {
            calls += 1;
            *count = if calls <= 2 { calls } else { 2 };
            if calls < 3 {
                return INSUFFICIENT_SIZE;
            }
            assert!(!output.is_null());
            SUCCESS
        })
        .unwrap();
        assert_eq!(records.len(), 2);
    }

    /// Check multi-device memory overflow saturation and preservation of measured zero values.
    /// The merged PID totals saturate at the byte limit, while zero memory and utilization remain
    /// `Some(0)` to distinguish measured zeros from unavailable metrics.
    #[test]
    fn process_byte_totals_saturate() {
        let mut total = BTreeMap::from([(
            42,
            GpuProcessSample {
                utilization: None,
                memory_used: Some(u64::MAX - 1),
            },
        )]);
        merge_processes(
            &mut total,
            BTreeMap::from([
                (
                    42,
                    GpuProcessSample {
                        utilization: None,
                        memory_used: Some(2),
                    },
                ),
                (
                    43,
                    GpuProcessSample {
                        utilization: Some(0.0),
                        memory_used: Some(0),
                    },
                ),
            ]),
        );
        assert_eq!(total[&42].memory_used, Some(u64::MAX));
        assert_eq!(total[&43].memory_used, Some(0));
        assert_eq!(total[&43].utilization, Some(0.0));
    }

    /// PCI parsing normalizes domains and rejects malformed or out-of-range coordinates.
    #[test]
    fn validates_pci_identities_and_bounded_strings() {
        assert_eq!(
            pci_identity("00000000:AB:1F.7").as_deref(),
            Some("pci:0000:ab:1f.7")
        );
        assert_eq!(
            pci_identity("0001:02:00.0").as_deref(),
            Some("pci:0001:02:00.0")
        );
        for invalid in [
            "00010000:01:00.0",
            "0000:01:20.0",
            "0000:01:00.8",
            "0000:01:00.0:1",
            "0000:1:00.0",
            "+000:01:00.0",
        ] {
            assert!(pci_identity(invalid).is_none(), "{invalid}");
        }
        assert!(buffer_text(&[65; 32]).is_none());
        assert!(buffer_text(&[-1, 0]).is_none());
    }
}
