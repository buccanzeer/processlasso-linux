"""Install and verify the pinned MFG runtime for the current user (MFGUI01).

Boundaries: setup writes only the versioned runtime directory under the user's
XDG data home. A persistent lock serializes installs; the archive and extracted
DLL are size-bounded and hash-verified before atomic replacement.
"""
from __future__ import annotations
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import struct
import tempfile
import urllib.request
import zipfile

VERSION = 'v1.7.1'
URL = f'https://github.com/dashdogy/MFG-Unlocker/releases/download/{VERSION}/MFGUnlocker-{VERSION}.zip'
ARCHIVE_SHA256 = 'c85cb2a9e74f39be744fada4a1a75d72c606f73315114f334ad7755a3a13005d'
DLL_SHA256 = '5a389e6cad23b2b607e1dc224e9e86ee32d6ef46f0557b6c6f8137feadf0aa74'
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_DLL_BYTES = 64 * 1024 * 1024
DEFAULT_DLL = Path(os.environ.get('XDG_DATA_HOME', Path.home()/'.local/share'))/'processlasso-linux/mfg'/VERSION/'MFGUnlocker.dll'


def _validate_dll(data):
    """Require the pinned DLL digest and an AMD64 PE32+ header (MFGUI01).

    Raises ``ValueError`` when the bytes exceed the configured size bound, do
    not match the release digest, or have an invalid PE machine/header.
    """
    if len(data) > MAX_DLL_BYTES or hashlib.sha256(data).hexdigest() != DLL_SHA256:
        raise ValueError('MFG DLL SHA-256 mismatch or size limit exceeded')
    if len(data) < 64 or data[:2] != b'MZ':
        raise ValueError('Invalid MFG DLL executable header')
    offset, = struct.unpack_from('<I',data,0x3c)
    if offset+26 > len(data) or data[offset:offset+4] != b'PE\0\0' or struct.unpack_from('<H',data,offset+4)[0] != 0x8664 or struct.unpack_from('<H',data,offset+24)[0] != 0x20b:
        raise ValueError('MFG DLL must be AMD64 PE32+')


def runtime_ready(path=None):
    """Return whether ``path`` or the default runtime passes pinned validation.

    Reads at most one byte beyond the DLL size limit and returns ``False`` for
    missing, unreadable, oversized, corrupt, or non-AMD64 runtime files.
    """
    try:
        with Path(path or DEFAULT_DLL).open('rb') as source:
            data = source.read(MAX_DLL_BYTES+1)
        _validate_dll(data)
        return True
    except (OSError,ValueError):
        return False


def _atomic_write(path,data):
    """Write bytes to a same-directory temporary file and atomically replace ``path``.

    The temporary file is flushed and fsynced before replacement, then removed
    if an error interrupts the write.
    """
    fd,temporary = tempfile.mkstemp(prefix='.mfg-runtime-',dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary,path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def ensure_runtime(*,data_home=None,opener=None):
    """Return the verified DLL path, downloading only when cache checks fail.

    ``data_home`` selects the XDG data root; ``opener`` supplies the archive
    response for testing or integration. A persistent version-directory lock
    serializes setup. Archive and DLL reads are bounded and hash-checked; exactly
    one DLL basename is accepted. Invalid downloads do not install a DLL.
    """
    destination = (Path(data_home)/'processlasso-linux/mfg'/VERSION/'MFGUnlocker.dll') if data_home is not None else DEFAULT_DLL
    destination.parent.mkdir(parents=True,exist_ok=True)
    with (destination.parent/'.install.lock').open('a+b') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        if runtime_ready(destination):
            return destination
        with (opener or urllib.request.urlopen)(URL,timeout=60) as response:
            archive = response.read(MAX_ARCHIVE_BYTES+1)
        if len(archive) > MAX_ARCHIVE_BYTES:
            raise ValueError('MFG archive size limit exceeded')
        if hashlib.sha256(archive).hexdigest() != ARCHIVE_SHA256:
            raise ValueError('MFG archive SHA-256 mismatch')
        with zipfile.ZipFile(io.BytesIO(archive)) as package:
            members = [item for item in package.infolist() if Path(item.filename.replace('\\','/')).name.casefold() == 'mfgunlocker.dll']
            if len(members) != 1 or members[0].is_dir() or members[0].file_size > MAX_DLL_BYTES:
                raise ValueError('Unexpected MFG DLL archive layout or size')
            with package.open(members[0]) as source:
                data = source.read(MAX_DLL_BYTES+1)
        _validate_dll(data)
        provenance = (json.dumps({'version':VERSION,'url':URL,'archive_sha256':ARCHIVE_SHA256,'dll_sha256':DLL_SHA256},indent=2)+'\n').encode()
        _atomic_write(destination.parent/'provenance.json',provenance)
        _atomic_write(destination,data)
        return destination
