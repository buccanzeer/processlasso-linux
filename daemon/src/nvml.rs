//! Optional device-level NVIDIA readings for PLL-STATUS-001.
//!
//! # Boundaries
//!
//! NVML is accessed only through dynamically resolved C entry points. The loaded library and its
//! initialization stay owned by `Nvml`; each sample returns owned Rust values, and unavailable
//! enumeration or device identity is represented as `None` while individual metrics stay optional.
//! The owner may move between threads because NVML is thread-safe, but it is not shared concurrently.
//!
//! ABI: NVIDIA's `nvml.h` (verified against CUDA's installed header), with public contracts at
//! <https://docs.nvidia.com/deploy/nvml-api/api/group__nvmlDeviceQueries.html> and
//! <https://docs.nvidia.com/deploy/nvml-api/api/group__nvmlInitializationAndCleanup.html>.
//! The system loader resolves only `libnvidia-ml.so.1`; no executable or subprocess is used.
//! Devices without a valid PCI identity are skipped to keep identities stable across enumeration.

use crate::hardware::GpuSample;
use libc::{c_char, c_int, c_uint, c_void};
use std::ptr;

/// Display label when the driver does not return a device name.
pub(crate) const FALLBACK_NAME: &str = "NVIDIA GPU";
const SUCCESS: c_int = 0;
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

/// Typed query entry points; absent metric symbols leave just that metric unavailable.
struct Api {
    shutdown: Shutdown,
    count: Count,
    handle: Handle,
    name: Option<Name>,
    pci: Option<Pci>,
    utilization: Option<Utilization>,
    memory: Option<Memory>,
}

/// Own initialized NVML and its loaded library for PLL-STATUS-001 device sampling.
pub(crate) struct Nvml {
    api: Api,
    _library: Library,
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
        })
    }

    /// Read bounded device summaries through the resolved NVML C functions.
    ///
    /// Returns `None` when enumeration fails or reports devices but none has a usable PCI
    /// identity. A zero-device enumeration returns an empty vector; metric query failures leave
    /// only their corresponding metric unavailable.
    pub(crate) fn sample(&self) -> Option<Vec<GpuSample>> {
        sample_devices(&self.api)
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

/// Query independent metrics through live NVML entry points, skipping inaccessible devices.
fn sample_devices(api: &Api) -> Option<Vec<GpuSample>> {
    let mut count = 0;
    // SAFETY: Entry points are live and all output pointers refer to initialized C layouts.
    if unsafe { (api.count)(&mut count) } != SUCCESS || count > MAX_DEVICES {
        return None;
    }
    let mut samples = Vec::new();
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
        Some(samples)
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
        }
    }

    /// Independent optional metrics preserve both devices when one query is unsupported.
    #[test]
    fn device_metrics_are_independent() {
        let samples = sample_devices(&api()).unwrap();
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
        assert!(sample_devices(&queries).is_none());
        queries.count = failed;
        assert!(sample_devices(&queries).is_none());
        queries.count = empty;
        assert!(sample_devices(&queries).unwrap().is_empty());
        queries.count = count;
        queries.pci = None;
        assert!(sample_devices(&queries).is_none());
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
