"""Plan MFG proxy names and manage their owned filesystem transactions.

Boundaries: planning reads executable imports and directory entries. A
deployment transaction creates and removes only its unchanged owned proxy and
copy receipt, and keeps a persistent lock file under the configured per-user
state directory (MFG01, PLL-MFG-010).
"""
from __future__ import annotations
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
from mfg_pe import SUPPORTED_NAMES, imported_dlls, validate_x64_pe


DEPLOYMENT_METHODS = ('symlink', 'copy')
COPY_RECEIPT = '.processlasso-mfg-copy.json'


def validate_deployment_method(method):
    """Return a supported deployment method or raise ValueError (PLL-MFG-010)."""
    if method not in DEPLOYMENT_METHODS:
        raise ValueError('deployment_method must be symlink or copy')
    return method


def check_copy_receipt(directory):
    """Reject any retained directory receipt before proxy selection (PLL-MFG-010).

    Any receipt requires recovery, including malformed receipts and missing
    destinations, because a previous attempt's completion is unproven.
    """
    if os.path.lexists(directory / COPY_RECEIPT):
        raise MfgRecoveryRequired(f'MFG copy receipt requires manual recovery: {directory / COPY_RECEIPT}; inspect the recorded destination after all game processes finish')


class MfgRecoveryRequired(RuntimeError):
    """Require manual recovery before reusing a recognizable MFG proxy alias (GLOBAL07).

    This error remains distinct from ordinary name collisions so automatic launch
    cannot continue by choosing a second DLL name.
    """


def check_mfg_proxy_links(directory):
    """Reject supported proxy aliases that point to an MFG runtime filename.

    Inspects entries in ``directory`` case-insensitively and reads symlink text
    without requiring its target to exist. Raises ``MfgRecoveryRequired`` for
    links ending in ``MFGUnlocker.dll`` or ``RTXMFG.dll`` (GLOBAL07).
    """
    for entry in directory.iterdir():
        if entry.name.casefold() in SUPPORTED_NAMES and entry.is_symlink():
            target = os.readlink(entry)
            basename = target.replace('\\','/').rsplit('/',1)[-1].casefold()
            if basename in {'mfgunlocker.dll','rtxmfg.dll'}:
                raise MfgRecoveryRequired(f'MFG proxy link requires manual recovery: {entry} -> {target}; inspect and remove it only after all game processes finish')


@dataclass(frozen=True)
class DeploymentPlan:
    """Validated paths, proxy basename, and symlink/copy method (MFG03, PLL-MFG-010)."""
    executable: Path
    dll: Path
    dll_name: str
    deployment_method: str = 'symlink'

    @property
    def destination(self):
        """Return the selected proxy path in the executable's directory."""
        return self.executable.parent / self.dll_name


def occupied_names(directory):
    """Return case-folded names for every entry, including dangling links."""
    return {entry.name.casefold() for entry in directory.iterdir()}


def plan_deployment(executable, dll, dll_name=None, deployment_method='symlink'):
    """Validate paths and select an available supported proxy DLL name.

    Automatic selection considers supported imported names. An explicit
    override must be supported, and neither mode replaces existing entries.
    Raises ``ValueError`` when paths, PE format, imports, or collisions fail
    validation (MFG03). The method defaults to symlink (PLL-MFG-010).
    """
    validate_deployment_method(deployment_method)
    executable, dll = Path(executable), Path(dll)
    if not executable.is_absolute() or not dll.is_absolute():
        raise ValueError('executable and DLL paths must be absolute')
    dll = dll.resolve(strict=True)
    if not dll.is_file():
        raise ValueError('executable and DLL must be regular files')
    executable, chosen = select_dll_name(executable,dll_name)
    return DeploymentPlan(executable,dll,chosen,deployment_method)


def select_dll_name(executable,dll_name=None):
    """Validate an executable and return its canonical path and free proxy name.

    ``dll_name`` may request a supported override; otherwise imported names are
    considered. Reads the executable and adjacent directory without creating a
    deployment link. Raises ``ValueError`` for invalid PE, unsupported names, or
    existing case-insensitive collisions (GLOBAL-MFG02). Returns the canonical
    executable path and selected basename. Recognizable MFG proxy symlinks raise
    ``MfgRecoveryRequired`` before alternate-name selection (GLOBAL07).
    """
    executable = Path(executable)
    if not executable.is_absolute():
        raise ValueError('executable and DLL paths must be absolute')
    executable = executable.resolve(strict=True)
    if not executable.is_file():
        raise ValueError('executable and DLL must be regular files')
    validate_x64_pe(executable)
    check_copy_receipt(executable.parent)
    check_mfg_proxy_links(executable.parent)
    occupied = occupied_names(executable.parent)
    if occupied & {'mfgunlocker.dll','rtxmfg.dll'}:
        raise ValueError('existing MFGUnlocker.dll or RTXMFG.dll requires manual inspection')
    if dll_name and dll_name != 'auto':
        dll_name = dll_name.casefold()
        if dll_name not in SUPPORTED_NAMES:
            raise ValueError('unsupported DLL override; choose: '+', '.join(SUPPORTED_NAMES))
        candidates = [dll_name]
    else:
        imports = imported_dlls(executable)
        candidates = [name for name in SUPPORTED_NAMES if name in imports]
    chosen = next((name for name in candidates if name not in occupied),None)
    if chosen is None:
        raise ValueError('no free supported imported DLL name; inspect loading behavior and configure --dll-name NAME; never overwrite an existing DLL')
    return executable,chosen


def merge_wine_overrides(value,dll_name):
    """Add the Wine native/builtin rule while preserving unrelated rules.

    An existing compatible rule is retained. A conflicting selected-name or
    wildcard rule raises ``ValueError`` rather than changing caller policy.
    """
    selected = dll_name.removesuffix('.dll').casefold()
    matched = False
    for entry in value.split(';'):
        if not entry.strip():
            continue
        names, separator, mode = entry.partition('=')
        aliases = {name.strip().casefold().removesuffix('.dll') for name in names.split(',')}
        if aliases & {selected,'*'+selected,'*'}:
            if not separator or mode.replace(' ','').casefold() != 'n,b':
                raise ValueError(f'conflicting WINEDLLOVERRIDES entry: {entry}')
            matched = matched or bool(aliases & {selected,'*'+selected})
    return value if matched else value+(';' if value and not value.endswith(';') else '')+selected+'=n,b'


def merge_launch_environment(environment,dll_name):
    """Return copied MFG launch policy for an inherited mapping and proxy name.

    ``environment`` supplies inherited launch variables and ``dll_name`` selects
    the Wine override. MFG launches default ``PROTON_NVIDIA_NVCUDA`` to ``1``
    (PLL-MFG-011). Explicit values, including empty strings and ``0``, remain
    caller policy; copying leaves the input mapping unchanged. Wine override
    conflicts continue to raise the existing ``ValueError`` before a launch environment is returned.
    """
    merged = dict(environment)
    merged['WINEDLLOVERRIDES'] = merge_wine_overrides(merged.get('WINEDLLOVERRIDES',''),dll_name)
    merged.setdefault('PROTON_NVIDIA_NVCUDA','1')
    return merged


class OwnedDeployment:
    """Own one temporary proxy while holding its directory lock (MFG01, PLL-MFG-010).

    Cleanup verifies the inode and link target or copied content before unlinking.
    Persistent lock files serialize launches that target the same directory.
    """
    def __init__(self,plan,state_dir=None):
        """Accept a validated plan and optional private lock-root path.

        ``safe_to_fallback`` starts true and becomes false before link creation.
        Cleanup restores it only after proven unlink or proven link absence
        (GLOBAL04).
        """
        validate_deployment_method(plan.deployment_method)
        self.plan = plan
        self.state_dir = Path(state_dir) if state_dir else Path(os.environ.get('XDG_STATE_HOME',Path.home()/'.local/state'))/'processlasso-linux/mfg/locks'
        self.lock = None
        self.owned = None
        self.directory_fd = None
        self.preserve = False
        self.safe_to_fallback = True
        self.receipt_fd = None
        self.copy_hash = hashlib.sha256()
        self.copy_size = 0
        self.receipt_owned = None

    def _write_receipt(self):
        """Durably record this attempt and captured ownership (PLL-MFG-010)."""
        record = {'destination': self.plan.dll_name, 'source': str(self.plan.dll),
                  'identity': self.owned, 'sha256': self.copy_hash.hexdigest() if self.owned else None}
        os.lseek(self.receipt_fd, 0, os.SEEK_SET)
        data = json.dumps(record).encode()
        offset = 0
        while offset < len(data):
            count = os.write(self.receipt_fd, data[offset:])
            if count <= 0:
                raise OSError('short copy receipt write')
            offset += count
        os.ftruncate(self.receipt_fd, len(data))
        os.fsync(self.receipt_fd)
        os.fsync(self.directory_fd)

    def _create_copy(self):
        """Create a receipted exclusive copy, tracking each proven byte (PLL-MFG-010)."""
        self.receipt_fd = os.open(COPY_RECEIPT, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600, dir_fd=self.directory_fd)
        receipt = os.fstat(self.receipt_fd)
        self.receipt_owned = (receipt.st_dev, receipt.st_ino)
        self._write_receipt()
        fd = os.open(self.plan.dll_name, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600, dir_fd=self.directory_fd)
        try:
            info = os.fstat(fd)
            self.owned = (info.st_dev, info.st_ino)
            self._write_receipt()
            with self.plan.dll.open('rb') as source:
                while chunk := source.read(1024 * 1024):
                    offset = 0
                    while offset < len(chunk):
                        count = os.write(fd, chunk[offset:])
                        if count <= 0:
                            raise OSError('short DLL copy write')
                        self.copy_hash.update(chunk[offset:offset+count])
                        self.copy_size += count
                        offset += count
            os.fsync(fd)
            self._write_receipt()
        finally:
            os.close(fd)

    def _copy_unchanged(self, info):
        """Compare the opened regular file with captured inode and bytes (PLL-MFG-010)."""
        if not stat.S_ISREG(info.st_mode):
            return False
        fd = os.open(self.plan.dll_name, os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK, dir_fd=self.directory_fd)
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != self.owned:
                return False
            with os.fdopen(fd, 'rb', closefd=False) as stream:
                digest = hashlib.sha256()
                while chunk := stream.read(1024 * 1024):
                    digest.update(chunk)
                return opened.st_size == self.copy_size and digest.digest() == self.copy_hash.digest()
        finally:
            os.close(fd)

    def preserve_for_recovery(self):
        """Keep the owned proxy and receipt for unproven descendants (MFG04, PLL-MFG-010)."""
        self.preserve = True

    def __enter__(self):
        """Acquire the lock, recheck names/receipts, and create the selected proxy.

        A collision discovered under the lock aborts without replacing that
        entry. Before attempting link creation, clears ``safe_to_fallback``; a
        failed creation is safe to skip only if cleanup proves the link absent.
        GLOBAL07 rechecks retained MFG aliases under the lock before mutation.
        On success, records the link inode for ownership-checked cleanup.
        """
        self.state_dir.mkdir(parents=True,exist_ok=True,mode=0o700)
        key = hashlib.sha256(os.fsencode(self.plan.executable.parent)).hexdigest()
        self.lock = (self.state_dir/(key+'.lock')).open('a+b')
        try:
            try:
                fcntl.flock(self.lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError('another MFG session owns this executable directory') from None
            check_copy_receipt(self.plan.executable.parent)
            check_mfg_proxy_links(self.plan.executable.parent)
            occupied = occupied_names(self.plan.executable.parent)
            if occupied & {self.plan.dll_name.casefold(),'mfgunlocker.dll','rtxmfg.dll'}:
                raise ValueError('DLL collision under lock; inspect existing files or stale links manually')
            self.directory_fd = os.open(self.plan.executable.parent,os.O_RDONLY|os.O_DIRECTORY)
            # GLOBAL04: a creation attempt may leave a proxy before inode capture.
            self.safe_to_fallback = False
            if self.plan.deployment_method == 'copy':
                self._create_copy()
            else:
                os.symlink(str(self.plan.dll),self.plan.dll_name,dir_fd=self.directory_fd)
                info = os.stat(self.plan.dll_name,dir_fd=self.directory_fd,follow_symlinks=False)
                self.owned = (info.st_dev,info.st_ino)
            return self
        except BaseException:
            self.__exit__(None,None,None)
            raise

    def __exit__(self,*_):
        """Remove an unchanged owned proxy and receipt, then release resources (PLL-MFG-010).

        A proven proxy removal or confirmed absence certifies safe fallback
        (GLOBAL04). Replaced, uncertain, and recovery-preserved proxies keep
        that certificate false. Copy receipts are removed only after the proxy
        is proven safe to remove (PLL-MFG-010).
        """
        try:
            if self.receipt_fd is not None:
                try:
                    receipt = os.stat(COPY_RECEIPT, dir_fd=self.directory_fd, follow_symlinks=False)
                    if (receipt.st_dev, receipt.st_ino) != self.receipt_owned:
                        self.preserve = True
                except FileNotFoundError:
                    self.preserve = True
            if self.owned is not None and not self.preserve:
                try:
                    info = os.stat(self.plan.dll_name,dir_fd=self.directory_fd,follow_symlinks=False)
                    if (info.st_dev,info.st_ino) == self.owned and (
                            self._copy_unchanged(info) if self.plan.deployment_method == 'copy' else
                            stat.S_ISLNK(info.st_mode) and os.readlink(self.plan.dll_name,dir_fd=self.directory_fd) == str(self.plan.dll)):
                        os.unlink(self.plan.dll_name,dir_fd=self.directory_fd)
                        self.safe_to_fallback = True
                except FileNotFoundError:
                    self.safe_to_fallback = True
            elif not self.safe_to_fallback and not self.preserve:
                try:
                    os.stat(self.plan.dll_name,dir_fd=self.directory_fd,follow_symlinks=False)
                except FileNotFoundError:
                    self.safe_to_fallback = True
            if self.receipt_fd is not None and self.safe_to_fallback:
                self.safe_to_fallback = False
                os.unlink(COPY_RECEIPT, dir_fd=self.directory_fd)
                os.fsync(self.directory_fd)
                self.safe_to_fallback = True
        finally:
            if self.receipt_fd is not None:
                os.close(self.receipt_fd)
                self.receipt_fd = None
            if self.directory_fd is not None:
                os.close(self.directory_fd)
                self.directory_fd = None
            if self.lock is not None:
                self.lock.close()
                self.lock = None
