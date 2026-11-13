"""Plan MFG proxy names and manage their owned filesystem transactions.

Boundaries: planning reads executable imports and directory entries. A
deployment transaction creates and removes only its own symlink, and keeps a
persistent lock file under the configured per-user state directory (MFG01).
"""
from __future__ import annotations
from dataclasses import dataclass
import fcntl
import hashlib
import os
from pathlib import Path
import stat
from mfg_pe import SUPPORTED_NAMES, imported_dlls, validate_x64_pe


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
    """Validated absolute paths and supported proxy DLL basename (MFG03)."""
    executable: Path
    dll: Path
    dll_name: str

    @property
    def destination(self):
        """Return the selected proxy path in the executable's directory."""
        return self.executable.parent / self.dll_name


def occupied_names(directory):
    """Return case-folded names for every entry, including dangling links."""
    return {entry.name.casefold() for entry in directory.iterdir()}


def plan_deployment(executable, dll, dll_name=None):
    """Validate paths and select an available supported proxy DLL name.

    Automatic selection considers supported imported names. An explicit
    override must be supported, and neither mode replaces existing entries.
    Raises ``ValueError`` when paths, PE format, imports, or collisions fail
    validation (MFG03).
    """
    executable, dll = Path(executable), Path(dll)
    if not executable.is_absolute() or not dll.is_absolute():
        raise ValueError('executable and DLL paths must be absolute')
    dll = dll.resolve(strict=True)
    if not dll.is_file():
        raise ValueError('executable and DLL must be regular files')
    executable, chosen = select_dll_name(executable,dll_name)
    return DeploymentPlan(executable,dll,chosen)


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
    the Wine override. CUDA bridge variables remain explicit caller policy
    (PLL-MAIN-001), including empty strings and ``0``; copying leaves the
    input mapping unchanged. Wine override conflicts continue to raise the
    existing ``ValueError`` before a launch environment is returned.
    """
    merged = dict(environment)
    merged['WINEDLLOVERRIDES'] = merge_wine_overrides(merged.get('WINEDLLOVERRIDES',''),dll_name)
    return merged


class OwnedDeployment:
    """Own one temporary proxy link while holding its directory lock (MFG01).

    Cleanup verifies both the symlink inode and target before unlinking it.
    Persistent lock files serialize launches that target the same directory.
    """
    def __init__(self,plan,state_dir=None):
        """Accept a validated plan and optional private lock-root path.

        ``safe_to_fallback`` starts true and becomes false before link creation.
        Cleanup restores it only after proven unlink or proven link absence
        (GLOBAL04).
        """
        self.plan = plan
        self.state_dir = Path(state_dir) if state_dir else Path(os.environ.get('XDG_STATE_HOME',Path.home()/'.local/state'))/'processlasso-linux/mfg/locks'
        self.lock = None
        self.owned = None
        self.directory_fd = None
        self.preserve = False
        self.safe_to_fallback = True

    def preserve_for_recovery(self):
        """Keep the owned link when descendant completion is unproven (MFG04)."""
        self.preserve = True

    def __enter__(self):
        """Acquire the directory lock, recheck names, and create the proxy link.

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
            check_mfg_proxy_links(self.plan.executable.parent)
            occupied = occupied_names(self.plan.executable.parent)
            if occupied & {self.plan.dll_name.casefold(),'mfgunlocker.dll','rtxmfg.dll'}:
                raise ValueError('DLL collision under lock; inspect existing files or stale links manually')
            self.directory_fd = os.open(self.plan.executable.parent,os.O_RDONLY|os.O_DIRECTORY)
            # GLOBAL04: a creation attempt may leave a link before inode capture.
            self.safe_to_fallback = False
            os.symlink(str(self.plan.dll),self.plan.dll_name,dir_fd=self.directory_fd)
            info = os.stat(self.plan.dll_name,dir_fd=self.directory_fd,follow_symlinks=False)
            self.owned = (info.st_dev,info.st_ino)
            return self
        except BaseException:
            self.__exit__(None,None,None)
            raise

    def __exit__(self,*_):
        """Remove only the unchanged owned link, then release descriptors and lock.

        A proven unlink or absent link certifies safe fallback (GLOBAL04).
        Replaced, uncertain, and recovery-preserved links keep that certificate
        false so automatic launch cannot proceed without manual inspection.
        """
        try:
            if self.owned is not None and not self.preserve:
                try:
                    info = os.stat(self.plan.dll_name,dir_fd=self.directory_fd,follow_symlinks=False)
                    if (info.st_dev,info.st_ino) == self.owned and stat.S_ISLNK(info.st_mode) and os.readlink(self.plan.dll_name,dir_fd=self.directory_fd) == str(self.plan.dll):
                        os.unlink(self.plan.dll_name,dir_fd=self.directory_fd)
                        self.safe_to_fallback = True
                except FileNotFoundError:
                    self.safe_to_fallback = True
            elif not self.safe_to_fallback and not self.preserve:
                try:
                    os.stat(self.plan.dll_name,dir_fd=self.directory_fd,follow_symlinks=False)
                except FileNotFoundError:
                    self.safe_to_fallback = True
        finally:
            if self.directory_fd is not None:
                os.close(self.directory_fd)
                self.directory_fd = None
            if self.lock is not None:
                self.lock.close()
                self.lock = None
