//! Provides same-directory atomic replacement for private boot-local recovery files (PLL-STATUS-001).
//!
//! # Boundaries
//!
//! Replacement creates a unique mode-0600 temporary file, syncs its contents before rename, then syncs
//! the parent directory before reporting success. Callers supply bounded serialized bytes and serialize
//! mutations to each state file.
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Write};
use std::os::unix::fs::OpenOptionsExt;
use std::path::Path;

/// Replace bounded, caller-serialized bytes and report whether a failed operation followed rename.
///
/// The temporary file is exclusive and private, and it is created beside the destination so rename
/// stays on the same filesystem. File contents are synced before replacement and the directory is
/// synced afterward. The caller validates payload bounds and freezes mutations after a post-rename
/// error because the durable state may already contain the replacement.
pub(crate) fn replace(path: &Path, bytes: &[u8], prefix: &str) -> Result<(), (io::Error, bool)> {
    let parent = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    let directory = File::open(parent).map_err(|err| (err, false))?;
    let mut nonce = [0; 32];
    File::open("/dev/urandom")
        .and_then(|mut file| file.read_exact(&mut nonce))
        .map_err(|err| (err, false))?;
    let nonce: String = nonce.iter().map(|byte| format!("{byte:02x}")).collect();
    let temporary = parent.join(format!(".{prefix}-{nonce}.tmp"));
    let mut created = false;
    let mut renamed = false;
    let result = (|| {
        let mut file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&temporary)?;
        created = true;
        file.write_all(bytes)?;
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
