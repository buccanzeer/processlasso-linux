//! Constrained Linux AMD X3D sysfs backend for PLL-STATUS-001.
//!
//! Public construction fixes discovery to kernel sysfs. Driver device links are expected;
//! control attributes must resolve to regular, nonsymlink files on that filesystem.

use crate::scheduler::{Preference, SchedulerBackend};
use std::collections::BTreeSet;
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Write};
use std::os::fd::AsRawFd;
use std::os::unix::fs::OpenOptionsExt;
use std::path::{Path, PathBuf};

const MAX_ENTRIES: usize = 4096;
const MAX_ATTRIBUTE: u64 = 128;

/// Own fixed discovery roots; PLL-STATUS-001 exposes no path supplied by clients or configuration.
pub struct LinuxSchedulerBackend {
    sysfs: PathBuf,
    require_sysfs: bool,
}

impl LinuxSchedulerBackend {
    /// Construct the PLL-STATUS-001 backend for the kernel's fixed `/sys` mount.
    pub fn system() -> Self {
        Self {
            sysfs: PathBuf::from("/sys"),
            require_sysfs: true,
        }
    }

    /// Resolve one existing attribute beneath devices and reject symlink control files.
    fn attribute(&self, path: &Path) -> io::Result<PathBuf> {
        if !fs::symlink_metadata(path)?.file_type().is_file() {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "sysfs attribute is not a regular file",
            ));
        }
        let canonical = fs::canonicalize(path)?;
        if !canonical.starts_with(self.sysfs.join("devices")) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "sysfs attribute escaped devices",
            ));
        }
        Ok(canonical)
    }

    /// Open an existing attribute without create/truncate/final symlink following; verify sysfs.
    fn open_attribute(&self, path: &Path, write: bool) -> io::Result<File> {
        let file = OpenOptions::new()
            .read(!write)
            .write(write)
            .custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC | libc::O_NONBLOCK)
            .open(path)?;
        if !file.metadata()?.is_file() {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "invalid sysfs attribute type",
            ));
        }
        if self.require_sysfs {
            let mut stat = std::mem::MaybeUninit::<libc::statfs>::uninit();
            // fstatfs initializes the output only on success and observes the already opened fd.
            if unsafe { libc::fstatfs(file.as_raw_fd(), stat.as_mut_ptr()) } != 0 {
                return Err(io::Error::last_os_error());
            }
            if unsafe { stat.assume_init() }.f_type != libc::SYSFS_MAGIC {
                return Err(io::Error::new(
                    io::ErrorKind::Unsupported,
                    "scheduler attribute is not kernel sysfs",
                ));
            }
        }
        Ok(file)
    }

    /// Read at most one small kernel attribute, rejecting oversize or invalid UTF-8 values.
    fn read_attribute(&self, path: &Path) -> io::Result<String> {
        let path = self.attribute(path)?;
        let mut bytes = Vec::new();
        self.open_attribute(&path, false)?
            .take(MAX_ATTRIBUTE + 1)
            .read_to_end(&mut bytes)?;
        if bytes.len() as u64 > MAX_ATTRIBUTE {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "sysfs attribute too large",
            ));
        }
        String::from_utf8(bytes).map_err(|error| io::Error::new(io::ErrorKind::InvalidData, error))
    }

    /// Require distinct positive normalized L3 sizes, equivalent to the legacy X3D topology gate.
    fn check_topology(&self) -> io::Result<()> {
        let mut sizes = BTreeSet::new();
        for (count, entry) in fs::read_dir(self.sysfs.join("devices/system/cpu"))?.enumerate() {
            if count >= MAX_ENTRIES {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    "too many CPU topology entries",
                ));
            }
            let entry = entry?;
            let name = entry.file_name();
            let Some(suffix) = name.to_str().and_then(|value| value.strip_prefix("cpu")) else {
                continue;
            };
            if suffix.is_empty() || !suffix.bytes().all(|byte| byte.is_ascii_digit()) {
                continue;
            }
            let value = match self.read_attribute(&entry.path().join("cache/index3/size")) {
                Ok(value) => value,
                Err(error) if error.kind() == io::ErrorKind::NotFound => continue,
                Err(error) => return Err(error),
            };
            let value = value.trim();
            let (number, multiplier) = match value.as_bytes().last() {
                Some(b'K') => (&value[..value.len() - 1], 1024),
                Some(b'M') => (&value[..value.len() - 1], 1024 * 1024),
                _ => (value, 1),
            };
            let size = number
                .parse::<u64>()
                .ok()
                .filter(|_| number.bytes().all(|b| b.is_ascii_digit()))
                .and_then(|value| value.checked_mul(multiplier))
                .filter(|value| *value > 0)
                .ok_or_else(|| {
                    io::Error::new(io::ErrorKind::InvalidData, "invalid L3 cache size")
                })?;
            sizes.insert(size);
        }
        if sizes.len() < 2 {
            return Err(io::Error::new(
                io::ErrorKind::Unsupported,
                "asymmetric L3 topology not found",
            ));
        }
        Ok(())
    }

    /// Discover exactly one mode control on a device bound to the fixed AMD driver.
    fn control(&self) -> io::Result<PathBuf> {
        self.check_topology()?;
        let driver = self.sysfs.join("bus/platform/drivers/amd_x3d_vcache");
        let driver_canonical = fs::canonicalize(&driver)?;
        if driver_canonical != driver {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "ambiguous AMD driver path",
            ));
        }
        let mut control = None;
        for (count, entry) in fs::read_dir(&driver)?.enumerate() {
            if count >= MAX_ENTRIES {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    "too many AMD driver entries",
                ));
            }
            let path = entry?.path().join("amd_x3d_mode");
            let candidate = match self.attribute(&path) {
                Ok(path) => path,
                Err(error)
                    if matches!(
                        error.kind(),
                        io::ErrorKind::NotFound | io::ErrorKind::NotADirectory
                    ) =>
                {
                    continue
                }
                Err(error) => return Err(error),
            };
            let device = candidate
                .parent()
                .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "missing AMD device"))?;
            if fs::canonicalize(device.join("driver"))? != driver_canonical {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    "AMD device driver mismatch",
                ));
            }
            if control.replace(candidate).is_some() {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    "multiple AMD mode controls",
                ));
            }
        }
        control.ok_or_else(|| {
            io::Error::new(io::ErrorKind::NotFound, "AMD X3D mode control not found")
        })
    }

    /// Parse only established typed kernel modes; unknown values remain observation errors.
    fn read_control(&self, control: &Path) -> io::Result<Preference> {
        self.read_attribute(control)?
            .parse()
            .map_err(|error| io::Error::new(io::ErrorKind::Unsupported, error))
    }
}

impl SchedulerBackend for LinuxSchedulerBackend {
    /// Observe the one verified AMD control after independently checking topology.
    fn read(&mut self) -> io::Result<Preference> {
        self.read_control(&self.control()?)
    }

    /// Write only a typed mode to the existing kernel attribute, then verify established readback.
    fn apply(&mut self, preference: Preference) -> io::Result<()> {
        let control = self.control()?;
        // Validate the current ABI before writing even when apply is called without read.
        self.read_control(&control)?;
        let value: &[u8] = match preference {
            Preference::Cache => b"cache\n",
            Preference::Frequency => b"frequency\n",
        };
        self.open_attribute(&control, true)?.write_all(value)?;
        if self.read_control(&control)? != preference {
            return Err(io::Error::other(
                "AMD mode readback did not match requested preference",
            ));
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;
    use std::sync::atomic::{AtomicU64, Ordering};

    /// Private synthetic sysfs tree isolates all PLL-STATUS-001 reads and writes from host hardware.
    struct Fixture {
        root: PathBuf,
        backend: LinuxSchedulerBackend,
    }
    impl Fixture {
        /// Create asymmetric CPUs and one driver-bound device with an ordinary mode file.
        fn new() -> Self {
            static NEXT: AtomicU64 = AtomicU64::new(0);
            let root = std::env::temp_dir().join(format!(
                "pll-sysfs-test-{}-{}",
                std::process::id(),
                NEXT.fetch_add(1, Ordering::Relaxed)
            ));
            fs::create_dir(&root).unwrap();
            let backend = LinuxSchedulerBackend {
                sysfs: root.clone(),
                require_sysfs: false,
            };
            let fixture = Self { root, backend };
            fs::create_dir_all(fixture.driver()).unwrap();
            for (cpu, size) in [(0, "96M\n"), (1, "32768K\n")] {
                let path = fixture
                    .root
                    .join(format!("devices/system/cpu/cpu{cpu}/cache/index3"));
                fs::create_dir_all(&path).unwrap();
                fs::write(path.join("size"), size).unwrap();
            }
            fixture.device("AMDI0101:00", "cache\n");
            fixture
        }
        /// Return this fixture's fixed driver path.
        fn driver(&self) -> PathBuf {
            self.root.join("bus/platform/drivers/amd_x3d_vcache")
        }
        /// Return this fixture's first device control path.
        fn mode(&self) -> PathBuf {
            self.root.join("devices/platform/AMDI0101:00/amd_x3d_mode")
        }
        /// Add a kernel-like device and reciprocal driver symlinks, plus current mode contents.
        fn device(&self, name: &str, mode: &str) {
            let device = self.root.join("devices/platform").join(name);
            fs::create_dir_all(&device).unwrap();
            fs::write(device.join("amd_x3d_mode"), mode).unwrap();
            symlink(self.driver(), device.join("driver")).unwrap();
            symlink(&device, self.driver().join(name)).unwrap();
        }
    }
    impl Drop for Fixture {
        /// Remove only this synthetic tree after assertions.
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.root);
        }
    }

    #[test]
    /// PLL-STATUS-001 accepts expected kernel device links and verifies a complete mode write.
    fn bound_device_read_and_verified_write() {
        let mut f = Fixture::new();
        assert_eq!(f.backend.read().unwrap(), Preference::Cache);
        // Growing a regular fixture file models the full resulting sysfs value without truncation.
        f.backend.apply(Preference::Frequency).unwrap();
        assert_eq!(fs::read_to_string(f.mode()).unwrap(), "frequency\n");
        assert_eq!(f.backend.read().unwrap(), Preference::Frequency);
    }

    #[test]
    /// PLL-STATUS-001 rejects uniform topology even when sizes use different units.
    fn normalized_uniform_topology_is_unsupported() {
        let mut f = Fixture::new();
        fs::write(
            f.root.join("devices/system/cpu/cpu1/cache/index3/size"),
            "98304K\n",
        )
        .unwrap();
        assert_eq!(
            f.backend.apply(Preference::Frequency).unwrap_err().kind(),
            io::ErrorKind::Unsupported
        );
        assert_eq!(fs::read_to_string(f.mode()).unwrap(), "cache\n");
    }

    #[test]
    /// PLL-STATUS-001 reports missing driver controls through standard NotFound.
    fn missing_driver_is_not_found() {
        let mut f = Fixture::new();
        fs::remove_dir_all(f.driver()).unwrap();
        assert_eq!(
            f.backend.read().unwrap_err().kind(),
            io::ErrorKind::NotFound
        );
    }

    #[test]
    /// PLL-STATUS-001 rejects duplicate eligible controls before writing either device.
    fn ambiguous_devices_are_rejected() {
        let mut f = Fixture::new();
        f.device("AMDI0101:01", "cache\n");
        assert_eq!(
            f.backend.apply(Preference::Frequency).unwrap_err().kind(),
            io::ErrorKind::InvalidData
        );
        assert_eq!(fs::read_to_string(f.mode()).unwrap(), "cache\n");
    }

    #[test]
    /// PLL-STATUS-001 refuses symlink attributes even if their target is beneath devices.
    fn symlink_control_is_rejected() {
        let mut f = Fixture::new();
        let target = f.mode().with_file_name("other");
        fs::rename(f.mode(), &target).unwrap();
        symlink(&target, f.mode()).unwrap();
        assert_eq!(
            f.backend.apply(Preference::Frequency).unwrap_err().kind(),
            io::ErrorKind::InvalidData
        );
        assert_eq!(fs::read_to_string(target).unwrap(), "cache\n");
    }

    #[test]
    /// PLL-STATUS-001 rejects a driver device path escaping the expected devices subtree.
    fn escaping_device_is_rejected() {
        let mut f = Fixture::new();
        let device = f.root.join("elsewhere");
        fs::create_dir(&device).unwrap();
        fs::write(device.join("amd_x3d_mode"), "cache\n").unwrap();
        symlink(f.driver(), device.join("driver")).unwrap();
        fs::remove_file(f.driver().join("AMDI0101:00")).unwrap();
        symlink(&device, f.driver().join("AMDI0101:00")).unwrap();
        assert_eq!(
            f.backend.read().unwrap_err().kind(),
            io::ErrorKind::InvalidData
        );
    }

    #[test]
    /// PLL-STATUS-001 bounds attribute reads and refuses unknown or oversized ABI values.
    fn invalid_mode_and_oversized_attributes_are_rejected() {
        let mut f = Fixture::new();
        fs::write(f.mode(), "future\n").unwrap();
        assert_eq!(
            f.backend.apply(Preference::Cache).unwrap_err().kind(),
            io::ErrorKind::Unsupported
        );
        fs::write(f.mode(), vec![b'x'; 129]).unwrap();
        assert_eq!(
            f.backend.read().unwrap_err().kind(),
            io::ErrorKind::InvalidData
        );
        fs::write(f.mode(), "cache\n").unwrap();
        fs::write(
            f.root.join("devices/system/cpu/cpu0/cache/index3/size"),
            vec![b'1'; 129],
        )
        .unwrap();
        assert_eq!(
            f.backend.read().unwrap_err().kind(),
            io::ErrorKind::InvalidData
        );
    }

    #[test]
    /// PLL-STATUS-001 rejects an unbound device even if it exposes a plausible mode attribute.
    fn mismatched_device_driver_is_rejected() {
        let mut f = Fixture::new();
        let driver_link = f.mode().parent().unwrap().join("driver");
        fs::remove_file(&driver_link).unwrap();
        symlink(&f.root, driver_link).unwrap();
        assert_eq!(
            f.backend.read().unwrap_err().kind(),
            io::ErrorKind::InvalidData
        );
    }

    #[test]
    /// PLL-STATUS-001 verifies readback and never truncates an ordinary fixture file.
    fn incomplete_readback_is_not_success() {
        let mut f = Fixture::new();
        fs::write(f.mode(), "frequency\n").unwrap();
        assert!(f.backend.apply(Preference::Cache).is_err());
        assert_eq!(fs::read_to_string(f.mode()).unwrap(), "cache\nncy\n");
    }

    #[test]
    /// PLL-STATUS-001 checks filesystem identity before reading files through the system backend.
    fn system_filesystem_requirement_rejects_regular_files() {
        let mut f = Fixture::new();
        f.backend.require_sysfs = true;
        assert_eq!(
            f.backend.read().unwrap_err().kind(),
            io::ErrorKind::Unsupported
        );
    }

    #[test]
    /// PLL-STATUS-001 never creates a vanished control while opening for writes.
    fn vanished_attribute_is_not_created() {
        let f = Fixture::new();
        fs::remove_file(f.mode()).unwrap();
        assert_eq!(
            f.backend
                .open_attribute(&f.mode(), true)
                .unwrap_err()
                .kind(),
            io::ErrorKind::NotFound
        );
        assert!(!f.mode().exists());
    }
}
