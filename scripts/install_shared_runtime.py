#!/usr/bin/env python3
"""Install and recover the shared Process Lasso package (PLL-STATUS-001).

Boundaries: Host handles local identity, systemd, and legacy entrypoint probes.
Installer owns the managed package paths, private receipts, and recovery order.
Durable application settings and boot-local recovery state stay in place.
"""
from __future__ import annotations

import argparse
import fcntl
import grp
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import socket
import stat
import struct
import subprocess
import tempfile

PREFIX = 'processlasso-linux'
UNITS = [f'{PREFIX}-{kind}.{suffix}' for suffix in ('socket', 'service') for kind in ('daemon', 'scheduler')]
SOCKETS = UNITS[:2]
SERVICES = UNITS[2:]
ALIASES = ('processlasso-linux', 'processlasso', 'process-lasso')
# Linux comm stores at most 15 bytes of the name set by the desktop entrypoint.
LEGACY_COMM = {name[:15] for name in ALIASES}
COMMANDS = tuple(name + suffix for name in ALIASES for suffix in ('', '-game')) + ('processlasso-linux-settings', 'processlasso-linux-mfg')
MARKER = '/etc/processlasso-linux/daemon-mode'
PRIVATE = '/var/lib/processlasso-linux-installer'
LEDGERS = {'sessions.json': 'sessions', 'scheduler.json': 'ownership', 'manual-overrides.json': 'marks',
           'affinity-policy.json': 'records', 'nice-policy.json': 'records', 'io-policy.json': 'records'}


def allowed(path):
    """Return whether an absolute regular package path belongs to the fixed install contract."""
    p = Path(path)
    if not p.is_absolute() or '..' in p.parts or str(p) != path:
        return False
    parent, name = str(p.parent), p.name
    return ((parent == '/usr/local/bin' and name in COMMANDS)
            or (parent == '/usr/local/libexec/processlasso-linux' and name in ('processlasso-daemon', 'processlasso-privileged'))
            or (parent in ('/usr/local/lib/processlasso-linux', '/usr/local/lib/processlasso-linux/gui') and re.fullmatch(r'[a-zA-Z_][a-zA-Z_0-9]*\.py', name) is not None)
            or (parent == '/usr/local/lib/systemd/system' and name in UNITS)
            or path == '/usr/local/lib/sysusers.d/processlasso-linux.conf'
            or path == '/usr/local/share/applications/processlasso-linux.desktop')


def sync_directory(path):
    """Synchronize directory entries before journal publication or after removal (R2)."""
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def durable_remove(path, missing_ok=False):
    """Unlink a managed path and durably publish its absence to the parent directory (R2)."""
    try:
        path.unlink()
    except FileNotFoundError:
        if not missing_ok:
            raise
        return
    sync_directory(path.parent)


def atomic(path, data, mode=0o600):
    """Replace a checked private/managed file atomically and synchronize its directory."""
    fd, temporary = tempfile.mkstemp(prefix='.pll-', dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, 'wb') as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
        sync_directory(path.parent)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class Host:
    """Production side effects; tests inject a separate adapter with a disposable filesystem."""
    def run(self, *args):
        """Run fixed administrator argv and propagate any failure to the transaction caller."""
        return subprocess.run(args, check=True, text=True, capture_output=True).stdout.strip()

    def legacy_entry(self, home, relative):
        """Read a UTF-8 account entry through held directory descriptors.

        Missing paths return None. Symlinks and files larger than 64 KiB fail closed.
        """
        path = home / relative
        if not home.is_absolute() or '..' in path.parts:
            raise RuntimeError(f'Invalid account entrypoint path: {path}')
        directory = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for component in path.parts[1:-1]:
                try:
                    child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                except FileNotFoundError:
                    return None
                except NotADirectoryError:
                    # Non-directory service homes contain no entrypoints; symlink prefixes require inspection.
                    row = os.stat(component, dir_fd=directory, follow_symlinks=False)
                    if stat.S_ISLNK(row.st_mode):
                        raise RuntimeError(f'Symlink in account entrypoint path: {path}')
                    return None
                os.close(directory)
                directory = child
            try:
                fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            except FileNotFoundError:
                return None
            try:
                row = os.fstat(fd)
                if not stat.S_ISREG(row.st_mode) or row.st_size > 65536:
                    raise RuntimeError(f'Unsafe account entrypoint: {path}')
                with os.fdopen(fd, 'rb', closefd=False) as stream:
                    data = stream.read(65537)
                if len(data) > 65536:
                    raise RuntimeError(f'Account entrypoint exceeds read limit: {path}')
                return data.decode('utf-8')
            finally:
                os.close(fd)
        except OSError as error:
            raise RuntimeError(f'Cannot safely inspect account entrypoint: {path}: {error.strerror}') from error
        finally:
            os.close(directory)

    def legacy_launcher(self, home, alias):
        """Read an account launcher; adapters may recognize additional verified routes."""
        return self.legacy_entry(home, '.local/bin/' + alias)

    def legacy_command(self, home, value):
        """Accept only global desktop entrypoints; adapters retain explicit route ownership."""
        return re.fullmatch(r'/usr/local/bin/(processlasso-linux|processlasso|process-lasso)( --minimized)?', value) is not None

    def legacy(self):
        """Reject known live legacy backends and configured entrypoints that bypass global launchers."""
        for process in Path('/proc').iterdir():
            if not process.name.isdecimal():
                continue
            try:
                words = (process / 'cmdline').read_bytes().split(b'\0')
            except (FileNotFoundError, ProcessLookupError):
                continue
            argv = [os.fsdecode(word) for word in words if word]
            try:
                comm = (process / 'comm').read_text().strip()
            except (FileNotFoundError, ProcessLookupError):
                continue
            known = any(Path(word).name in ('processlasso_linux_game.py', 'process_lasso_game.py')
                        or (Path(word).name == 'main.py' and any(part in ('processlasso-linux', 'processlasso-linux-worktrees') for part in Path(word).parts))
                        for word in argv)
            shared = any(word.startswith('/usr/local/lib/processlasso-linux/') for word in argv)
            if (known or comm in LEGACY_COMM or (argv and argv[0] in ALIASES)) and not shared:
                raise RuntimeError(f'Close legacy backend/launcher PID {process.name} before cutover')
        homes = [Path(row.split(':')[5]) for row in Path('/etc/passwd').read_text().splitlines() if len(row.split(':')) == 7]
        for home in homes:
            for alias in COMMANDS:
                path = home / '.local/bin' / alias
                text = self.legacy_launcher(home, alias)
                if text is None:
                    continue
                if not re.fullmatch(r'#!/(?:bin/bash|usr/bin/env bash)\nexec [\"]?/usr/local/bin/' + re.escape(alias) + r'[\"]? \"\$@\"\n?', text):
                    raise RuntimeError(f'Local launcher bypasses shared entrypoint: {path}')
            for base, suffix, key in (('.config/systemd/user', '.service', 'ExecStart='),
                                      ('.config/autostart', '.desktop', 'Exec=')):
                for alias in ALIASES:
                    path = home / base / (alias + suffix)
                    text = self.legacy_entry(home, base + '/' + alias + suffix)
                    if text is None:
                        continue
                    commands = [line[len(key):].strip() for line in text.splitlines() if line.startswith(key)]
                    if not commands or any(not self.legacy_command(home, value) for value in commands):
                        raise RuntimeError(f'Direct/unknown legacy entrypoint bypasses shared launchers: {path}')

    def validate_identity(self):
        """Return the dedicated service UID after checking the sysusers identity contract (R4)."""
        service = pwd.getpwnam('processlasso-linux')
        group = grp.getgrnam('processlasso-linux')
        clients = grp.getgrnam('processlasso-users')
        if (service.pw_uid <= 0 or group.gr_gid <= 0 or clients.gr_gid <= 0
                or service.pw_gid != group.gr_gid
                or group.gr_gid == clients.gr_gid
                or service.pw_dir != '/nonexistent' or service.pw_shell != '/usr/bin/nologin'):
            raise RuntimeError('Dedicated shared service identity differs from sysusers contract')
        return service.pw_uid

    def enroll(self, account):
        """Enroll a validated local account; no PAM, sudoers, or account credentials are changed."""
        local = {line.split(':')[0] for line in Path('/etc/passwd').read_text().splitlines()}
        service_uid = self.validate_identity()
        if account not in local or pwd.getpwnam(account).pw_uid in (0, service_uid):
            raise RuntimeError('Enrollment requires an existing non-root local account separate from the service identity')
        self.run('/usr/sbin/usermod', '-a', '-G', 'processlasso-users', account)

    def verify(self, account):
        """Check managed socket ownership and authenticate a read-only request as an enrolled account."""
        self.validate_identity()
        for name, group in (('daemon', 'processlasso-users'), ('scheduler', 'processlasso-linux')):
            row = Path(f'/run/processlasso-linux/{name}.sock').lstat()
            if not stat.S_ISSOCK(row.st_mode) or row.st_uid != 0 or row.st_gid != grp.getgrnam(group).gr_gid or stat.S_IMODE(row.st_mode) != 0o660:
                raise RuntimeError(f'Shared {name} socket ownership/mode mismatch')
        probe = "import socket,struct,json;s=socket.socket(socket.AF_UNIX);s.settimeout(5);s.connect('/run/processlasso-linux/daemon.sock');assert struct.unpack('3i',s.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))[1]==0;s.sendall(b'{\"version\":1,\"type\":\"get\"}\\n');r=s.makefile('rb').readline(1048577);j=json.loads(r);assert isinstance(j,dict) and set(j)=={'version','type','revision','settings'} and type(j['version']) is int and j['version']==1 and j['type']=='snapshot' and type(j['revision']) is int and j['revision']>=0 and isinstance(j['settings'],dict),j"
        self.run('/usr/bin/runuser', '-u', account, '--', '/usr/bin/python3', '-c', probe)


class Installer:
    """Own root-private generations and a pending rollback journal under a held host lock."""
    def __init__(self, root=Path('/'), host=None):
        """Bind a filesystem root and side-effect adapter; alternate roots are test-only Python API."""
        self.root = Path(root)
        self.host = host or Host()
        self.private = self.path(PRIVATE)

    def path(self, absolute):
        """Map a fixed absolute contract path beneath the test or production root."""
        return self.root / absolute.lstrip('/')

    def checked(self, path, create=False, private=False):
        """Verify root-owned directories and persist each newly created parent entry."""
        relative = path.relative_to(self.root)
        current = self.root
        for part in relative.parts:
            current = current / part
            if create and not current.exists() and not current.is_symlink():
                current.mkdir(mode=0o700 if private else 0o755)
                sync_directory(current.parent)
            row = current.lstat()
            if not stat.S_ISDIR(row.st_mode) or row.st_uid != os.geteuid() or row.st_mode & 0o022:
                raise RuntimeError(f'Unsafe directory: {current}')

    def read(self, path):
        """Read a bounded regular file without following its final symlink; return bytes and mode."""
        self.checked(path.parent)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            row = os.fstat(fd)
            if not stat.S_ISREG(row.st_mode) or row.st_uid != os.geteuid() or row.st_mode & 0o022 or row.st_size > 128 * 1024 * 1024:
                raise RuntimeError(f'Unsafe file: {path}')
            with os.fdopen(fd, 'rb', closefd=False) as stream:
                return stream.read(128 * 1024 * 1024 + 1), stat.S_IMODE(row.st_mode)
        finally:
            os.close(fd)

    def document(self, name):
        """Load a private JSON manifest only when every recorded destination is in the contract."""
        data = json.loads(self.read(self.private / name)[0])
        if data.get('version') != 1 or not isinstance(data.get('files'), dict) or not all(allowed(key) for key in data['files']):
            raise RuntimeError('Invalid installer manifest')
        return data

    def save(self, name, data):
        """Persist private transaction metadata atomically while the install lock is held."""
        atomic(self.private / name, json.dumps(data, sort_keys=True).encode())

    def snapshot(self, paths, directory):
        """Capture only known managed regular destinations before any replacement."""
        directory.mkdir(mode=0o700)
        result = {}
        for index, name in enumerate(sorted(paths)):
            target = self.path(name)
            try:
                data, mode = self.read(target)
            except FileNotFoundError:
                result[name] = None
                continue
            backup = str(index)
            atomic(directory / backup, data)
            result[name] = {'backup': backup, 'mode': mode, 'sha256': hashlib.sha256(data).hexdigest()}
        return result

    def apply(self, files, directory):
        """Restore a validated snapshot through same-directory atomic destination replacements."""
        for name, record in files.items():
            if not allowed(name):
                raise RuntimeError('Unmanaged destination in snapshot')
            target = self.path(name)
            self.checked(target.parent, create=True)
            if record is None:
                if target.exists() or target.is_symlink():
                    self.read(target)
                    durable_remove(target)
            else:
                if not re.fullmatch(r'[0-9]+', record['backup']):
                    raise RuntimeError('Invalid backup path')
                data = self.read(directory / record['backup'])[0]
                if hashlib.sha256(data).hexdigest() != record['sha256']:
                    raise RuntimeError('Backup digest mismatch')
                atomic(target, data, record['mode'])

    def stop(self):
        """Stop activation first, then both services, retaining all runtime/state directories."""
        loaded = [unit for unit in UNITS if self.host.run('/usr/bin/systemctl', 'show', '--property=LoadState', '--value', unit) != 'not-found']
        for units in (SOCKETS, SERVICES):
            present = [unit for unit in units if unit in loaded]
            if present:
                self.host.run('/usr/bin/systemctl', 'stop', *present)
        for unit in loaded:
            state = self.host.run('/usr/bin/systemctl', 'show', '--property=ActiveState', '--value', unit)
            if state not in ('inactive', 'failed'):
                raise RuntimeError(f'Unit still owns runtime state: {unit}: {state}')
        return loaded

    def active_units(self):
        """Capture running shared units before a removal may need recovery (PLL-STATUS-001)."""
        return [unit for unit in UNITS if self.host.run('/usr/bin/systemctl', 'show', '--property=ActiveState', '--value', unit) == 'active']

    def disable(self, loaded):
        """Disable only units PID 1 loaded before package removal (PLL-STATUS-001)."""
        if loaded:
            self.host.run('/usr/bin/systemctl', 'disable', *loaded)

    def enroll(self, account):
        """Add one account and refresh the daemon admission snapshot without replacing files."""
        if (self.private / 'pending.json').exists():
            raise RuntimeError('Pending transaction retained; run --rollback before enrollment')
        self.document('current.json')
        self.host.enroll(account)
        self.host.run('/usr/bin/systemctl', 'restart', f'{PREFIX}-daemon.service')
        self.host.verify(account)

    def activate(self, account):
        """Reload installed units and activate shared ownership before verifying account access."""
        self.host.validate_identity()
        self.host.run('/usr/bin/systemctl', 'daemon-reload')
        self.host.run('/usr/bin/systemctl', 'enable', *SOCKETS)
        self.host.run('/usr/bin/systemctl', 'start', *SOCKETS, *SERVICES)
        self.host.verify(account)

    def debt_clear(self):
        """Block fence removal on unknown, malformed, unreadable, or nonempty same-boot recovery data."""
        boot = self.path('/proc/sys/kernel/random/boot_id').read_text().strip()
        directory = self.path('/run/processlasso-linux/state')
        if not directory.exists() and not directory.is_symlink():
            return
        # Service-owned ledgers are read only after activation and services have stopped.
        if directory.is_symlink() or not directory.is_dir():
            raise RuntimeError('Unsafe runtime state directory')
        for path in directory.iterdir():
            if path.name not in LEDGERS:
                raise RuntimeError(f'Unknown runtime recovery file: {path}')
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                row = os.fstat(fd)
                if not stat.S_ISREG(row.st_mode) or row.st_size > 16 * 1024 * 1024:
                    raise RuntimeError(f'Unsafe recovery ledger: {path}')
                with os.fdopen(fd, 'rb', closefd=False) as stream:
                    ledger = json.load(stream)
            finally:
                os.close(fd)
            key = LEDGERS[path.name]
            empty = None if key == 'ownership' else []
            boot_key = 'boot' if key == 'records' else 'boot_id'
            if (not isinstance(ledger, dict) or type(ledger.get('version')) is not int or ledger.get('version') != 1
                    or not isinstance(ledger.get(boot_key), str) or not ledger[boot_key]
                    or len(ledger[boot_key]) > 128 or any(ord(c) < 32 or ord(c) == 127 for c in ledger[boot_key]) or key not in ledger
                    or set(ledger) != {'version', boot_key, key}
                    or (key != 'ownership' and not isinstance(ledger[key], list))):
                raise RuntimeError(f'Malformed recovery ledger: {path}')
            if key == 'marks':
                self.validate_marks(ledger[key])
                continue
            if ledger[boot_key] == boot and ledger[key] != empty:
                raise RuntimeError(f'Recovery debt retained in {path}; restore with shared runtime or retry after reboot')

    def validate_marks(self, marks):
        """Validate manual intent records, which carry no restoration debt (PLL-STATUS-001)."""
        seen = set()
        if len(marks) > 65536:
            raise RuntimeError('Too many manual override marks')
        for mark in marks:
            if not isinstance(mark, dict) or set(mark) != {'uid', 'identity', 'field'}:
                raise RuntimeError('Malformed manual override mark')
            identity = mark['identity']
            uid = mark['uid']
            if (type(uid) is not int or not 0 < uid < 2**32 - 1
                    or mark['field'] not in ('affinity', 'nice', 'io_priority')
                    or not isinstance(identity, dict) or set(identity) != {'pid', 'start_time_ticks'}
                    or type(identity['pid']) is not int or not 0 < identity['pid'] < 2**31
                    or type(identity['start_time_ticks']) is not int or not 0 < identity['start_time_ticks'] < 2**64):
                raise RuntimeError('Malformed manual override mark')
            key = (uid, identity['pid'], identity['start_time_ticks'], mark['field'])
            if key in seen:
                raise RuntimeError('Duplicate manual override mark')
            seen.add(key)

    def fence(self):
        """Set the persistent shared-mode marker before files or service activation can change."""
        marker = self.path(MARKER)
        self.checked(marker.parent, create=True)
        if marker.exists() or marker.is_symlink():
            self.read(marker)
        atomic(marker, b'shared\n', 0o644)

    def payload(self, stage, directory):
        """Copy a user-built bundle into private storage using no-follow directory descriptors."""
        directory.mkdir(mode=0o700)
        result = {}
        def visit(fd, prefix):
            """Read stage descendants through held directory descriptors to reject symlink races."""
            for entry in sorted(os.listdir(fd)):
                child = os.open(entry, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                try:
                    row = os.fstat(child)
                    name = prefix + '/' + entry
                    if stat.S_ISDIR(row.st_mode):
                        visit(child, name)
                    elif stat.S_ISREG(row.st_mode) and allowed(name) and row.st_size <= 128 * 1024 * 1024:
                        with os.fdopen(child, 'rb', closefd=False) as stream:
                            data = stream.read(128 * 1024 * 1024 + 1)
                        index = str(len(result))
                        atomic(directory / index, data)
                        result[name] = {'backup': index, 'mode': 0o755 if name.startswith(('/usr/local/bin/', '/usr/local/libexec/')) else 0o644,
                                        'sha256': hashlib.sha256(data).hexdigest()}
                    else:
                        raise RuntimeError(f'Unsupported package entry: {name}')
                finally:
                    os.close(child)
        fd = os.open(stage, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            visit(fd, '')
        finally:
            os.close(fd)
        required = {'/usr/local/bin/' + name for name in COMMANDS} | {'/usr/local/lib/systemd/system/' + name for name in UNITS}
        required |= {'/usr/local/libexec/processlasso-linux/processlasso-daemon', '/usr/local/libexec/processlasso-linux/processlasso-privileged', '/usr/local/lib/sysusers.d/processlasso-linux.conf'}
        if not required <= result.keys():
            raise RuntimeError('Incomplete shared runtime bundle')
        return result

    def legacy_files(self, files):
        """Accept only root-owned canonical legacy shell launchers; preserve all other existing files."""
        for name, record in files.items():
            if record is None:
                continue
            if not name.startswith('/usr/local/bin/'):
                raise RuntimeError(f'Unmanaged destination already exists: {name}')
            data = self.read(self.path(name))[0].decode()
            patterns = (r'#!/bin/bash\nexec(?: -a processlasso-linux)? python3 "/[^"\n]+/(?:main|processlasso_linux_game)\.py" "\$@"\n*',
                        r'#!/bin/bash\nexec "/usr/local/bin/processlasso-linux(?:-game)?" "\$@"\n?')
            if not any(re.fullmatch(pattern, data) for pattern in patterns):
                raise RuntimeError(f'Unknown global launcher: {name}')

    def install(self, stage, account):
        """Publish a staged generation after verifying existing file ownership.

        Persist the rollback data before replacing the package. A later failure retains the
        pending journal for an explicit rollback.
        """
        if (self.private / 'pending.json').exists():
            raise RuntimeError('Pending transaction retained; inspect it and run --rollback first')
        self.host.legacy()
        generation = Path(tempfile.mkdtemp(prefix='generation-', dir=self.private))
        payload = self.payload(stage, generation / 'payload')
        old = self.document('current.json') if (self.private / 'current.json').exists() else None
        paths = set(payload) | (set(old['files']) if old else set())
        before = self.snapshot(paths, generation / 'before')
        if old is None:
            self.legacy_files(before)
        else:
            for name in set(payload) - set(old['files']):
                if before[name] is not None:
                    raise RuntimeError(f'Unmanaged destination already exists: {name}')
            for name, record in old['files'].items():
                if before[name] is None or before[name]['sha256'] != record['sha256']:
                    raise RuntimeError(f'Managed file changed outside installer: {name}')
        # Persist payload/before directory entries before the durable journal can refer to them (R2).
        sync_directory(generation)
        transaction = {'version': 1, 'files': before, 'directory': generation.name, 'previous': old, 'account': account}
        self.save('pending.json', transaction)
        self.stop()
        self.fence()
        self.host.legacy()
        # Verified old digests authorize removal of files omitted by this generation.
        publication = dict.fromkeys(set(old['files']) - set(payload)) if old else {}
        publication.update(payload)
        self.apply(publication, generation / 'payload')
        self.host.run('/usr/bin/systemd-sysusers', '/usr/local/lib/sysusers.d/processlasso-linux.conf')
        self.host.validate_identity()
        self.host.enroll(account)
        self.host.legacy()
        self.activate(account)
        current = {'version': 1, 'files': payload, 'directory': generation.name, 'account': account}
        self.save('previous.json', transaction)
        self.save('current.json', current)
        durable_remove(self.private / 'pending.json')

    def remove(self, rollback=False):
        """Remove the package or restore a prior shared generation (PLL-SHARED-ONLY).

        Rollback restores a prior shared generation. Initial rollback removes paths
        managed by the first shared generation while keeping its fence, so earlier
        account launchers cannot be republished. Removal clears recovery debt first;
        blocked debt leaves the shared package running.
        """
        if not rollback and (self.private / 'pending.json').exists():
            raise RuntimeError('Pending transaction retained; run --rollback before uninstall')
        current = self.document('current.json') if (self.private / 'current.json').exists() else None
        journal_name = 'pending.json' if (self.private / 'pending.json').exists() else 'previous.json'
        journal = self.document(journal_name) if rollback else None
        if not current and not journal:
            raise RuntimeError('No managed shared package to remove')
        running = self.active_units()
        loaded = self.stop()
        self.fence()
        previous = journal.get('previous') if journal else None
        if not previous:
            try:
                self.debt_clear()
            except (OSError, ValueError, RuntimeError):
                if running:
                    self.host.run('/usr/bin/systemctl', 'start', *running)
                raise
        if not rollback:
            generation = Path(tempfile.mkdtemp(prefix='generation-', dir=self.private))
            before = self.snapshot(current['files'], generation / 'before')
            sync_directory(generation)
            self.save('pending.json', {'version': 1, 'files': before, 'directory': generation.name, 'previous': current, 'account': current['account']})
        if rollback:
            dirname = journal['directory']
            if not re.fullmatch(r'generation-[a-zA-Z0-9_]+', dirname):
                raise RuntimeError('Invalid generation directory')
            if not previous:
                self.disable(loaded)
            # Initial journals may contain pre-cutover launcher backups; keep those archival.
            recovery = journal['files'] if previous else dict.fromkeys(journal['files'])
            self.apply(recovery, self.private / dirname / 'before')
            if previous:
                self.save('current.json', previous)
                self.activate(previous['account'])
        else:
            self.disable(loaded)
            for name, record in current['files'].items():
                data, _ = self.read(self.path(name))
                if hashlib.sha256(data).hexdigest() != record['sha256']:
                    raise RuntimeError(f'Managed file changed outside installer: {name}')
            self.apply(dict.fromkeys(current['files']), self.private)
        self.host.run('/usr/bin/systemctl', 'daemon-reload')
        if not previous:
            # Keep the fence for already-installed WS1 bridges and installer entrypoints.
            durable_remove(self.private / 'current.json', missing_ok=True)
        if rollback:
            durable_remove(self.private / journal_name)
            # A consumed rollback cannot toggle back into an incompatible generation.
            durable_remove(self.private / 'previous.json', missing_ok=True)
        else:
            durable_remove(self.private / 'previous.json', missing_ok=True)
            durable_remove(self.private / 'pending.json', missing_ok=True)


def main():
    """Accept one privileged operation; filesystem/service adapters are unavailable on the CLI."""
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--verify', action='store_true')
    action.add_argument('--rollback', action='store_true')
    action.add_argument('--uninstall', action='store_true')
    parser.add_argument('--stage', type=Path)
    action.add_argument('--enroll', metavar='ACCOUNT')
    parser.add_argument('--account', default=os.environ.get('SUDO_USER'))
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error('Run through bash install-shared.sh from an ordinary account')
    installer = Installer()
    if args.verify:
        # Verification neither creates metadata/lock nor changes enrollment or service state.
        installer.checked(installer.private)
        current = installer.document('current.json')
        for name, record in current['files'].items():
            if hashlib.sha256(installer.read(installer.path(name))[0]).hexdigest() != record['sha256']:
                raise RuntimeError(f'Managed file changed: {name}')
        installer.host.verify(args.account or current['account'])
        print('Shared runtime verified')
        return
    installer.checked(installer.private, create=True, private=True)
    lock = installer.private / 'lock'
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.rollback or args.uninstall:
            installer.remove(args.rollback)
        elif args.enroll:
            if args.stage:
                parser.error('--enroll is a separate operation; omit --stage')
            installer.enroll(args.enroll)
        elif args.stage and args.account:
            installer.install(args.stage, args.account)
        else:
            parser.error('Install requires --stage and a non-root enrollment account')
    finally:
        os.close(fd)
    print('Shared runtime operation complete; saved account settings and runtime ledgers retained')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.CalledProcessError) as error:
        raise SystemExit(f'Shared install stopped: {error}. Shared-mode fence/recovery metadata retained; inspect before retrying.')
