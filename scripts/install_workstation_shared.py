#!/usr/bin/env python3
"""Preserve workstation launch routes during the shared-runtime cutover.

Boundaries: the core installer owns package publication and systemd. This adapter
validates the two account routes and delegates home-file changes to fixed Python
code running as the original account.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import os
from pathlib import Path
import pwd
import re
import stat
import subprocess
import sys

# Isolated Python omits the script directory; load only this helper's explicit sibling.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from install_shared_runtime import Host, Installer, MARKER, COMMANDS

ACCOUNTS = ('user', 'streaming')
ACCOUNT_UIDS = {'user': 1000, 'streaming': 1501}
MODULES = ('main.py', 'processlasso_linux_game.py', 'mfg_game.py')
GAME_ADAPTER = '/usr/local/libexec/game-launch.py'
GAME_SHA256 = 'abddd198805d0414b240a05aa69472818e338bb0ba20713ce7e84b5d6a584919'
HANDOFF_ADAPTER = '/usr/local/libexec/game-handoff-launch.py'
HANDOFF_SHA256 = '3197319a49ebde3e72be9c0adc5b5109013ac9254f1cd6b19ce04c7f13569c1c'
LIMIT = 8 * 1024 * 1024


def previous_bridge_digest(name, digest, *, namespace_marker=True):
    """Return the digest of one exact historical WS1 bridge for migration recognition.

    ``name`` and ``digest`` identify a supported module and its archived original.
    ``namespace_marker`` selects the historical marker-validation variant. The
    result recognizes old bridge bytes so installation can replace them safely;
    it does not authorize executing archived account code (PLL-SHARED-ONLY).
    """
    if name not in MODULES or not re.fullmatch('[0-9a-f]{64}', digest):
        raise ValueError('Invalid compatibility shim identity')
    owner_check = '_row.st_uid != 0 or _row.st_mode & 0o022'
    namespace_owner = ''
    if namespace_marker:
        owner_check = '_row.st_mode & 0o022 or (_row.st_uid != 0 and not _unmapped_owner(_row.st_uid))'
        namespace_owner = '''def _unmapped_owner(uid):
    # Steam can run with only the calling account mapped into its user namespace.
    with open('/proc/sys/kernel/overflowuid', encoding='ascii') as stream:
        overflow = int(stream.read())
    if uid != overflow or uid == _os.geteuid():
        return False
    with open('/proc/self/uid_map', encoding='ascii') as stream:
        ranges = [tuple(map(int, line.split())) for line in stream]
    return bool(ranges) and all(start > 0 and host >= 0 and size > 0 for start, host, size in ranges)
'''
    historical = f'''#!/usr/bin/env python3
"""Workstation shared-mode compatibility bridge (WS1)."""
import hashlib as _hashlib
import os as _os
import stat as _stat
import sys as _sys
{namespace_owner}_marker = {MARKER!r}
try:
    _fd = _os.open(_marker, _os.O_RDONLY | _os.O_NOFOLLOW | _os.O_NONBLOCK)
except FileNotFoundError:
    _shared = False
else:
    try:
        _row = _os.fstat(_fd)
        if not _stat.S_ISREG(_row.st_mode) or {owner_check} or _os.read(_fd, 64) != b'shared\\n':
            raise RuntimeError('Unsafe shared-mode marker')
        _shared = True
    finally:
        _os.close(_fd)
if _shared:
    _source = '/usr/local/lib/processlasso-linux/{name}'
    if __name__ == '__main__':
        _os.execv('/usr/bin/python3', ['/usr/bin/python3', _source, *_sys.argv[1:]])
    __file__ = _source
    _sys.path.insert(0, '/usr/local/lib/processlasso-linux')
else:
    _source = _os.path.join(_os.path.dirname(__file__), '.pll-original-{name}')
_fd = _os.open(_source, _os.O_RDONLY | _os.O_NOFOLLOW | _os.O_NONBLOCK)
try:
    _row = _os.fstat(_fd)
    if not _stat.S_ISREG(_row.st_mode) or _row.st_size > {LIMIT}:
        raise RuntimeError('Unsafe compatibility source')
    _data = _os.read(_fd, {LIMIT + 1})
finally:
    _os.close(_fd)
if not _shared and _hashlib.sha256(_data).hexdigest() != {digest!r}:
    raise RuntimeError('Legacy compatibility source changed')
exec(compile(_data, __file__, 'exec'), globals())
'''.encode()
    return hashlib.sha256(historical).hexdigest()


def shim(name, digest, *, legacy_argv0=False):
    """Build a WS1 bridge that requires the marker and forwards only shared code.

    ``name`` and ``digest`` identify the supported module and its archival original.
    The returned bytes validate the shared marker and load the fixed shared package
    for either direct execution or import (PLL-SHARED-ONLY). The desktop advertises
    its full process name in argv[0] for exact-name rules. ``legacy_argv0`` reproduces
    earlier bridge bytes for upgrades.
    """
    if name not in MODULES or not re.fullmatch('[0-9a-f]{64}', digest):
        raise ValueError('Invalid compatibility shim identity')
    argv0 = 'processlasso-linux' if name == 'main.py' and not legacy_argv0 else '/usr/bin/python3'
    # Preserve the audited namespace marker contract for Steam account namespaces.
    validation = """#!/usr/bin/env python3
\"\"\"Workstation shared-mode compatibility bridge (WS1).\"\"\"
import os as _os
import stat as _stat
import sys as _sys
def _unmapped_owner(uid):
    '''Accept overflow ownership only when UID maps omit root (WS1).'''
    # Steam may map only the calling account into its user namespace.
    with open('/proc/sys/kernel/overflowuid', encoding='ascii') as stream:
        overflow = int(stream.read())
    if uid != overflow or uid == _os.geteuid():
        return False
    with open('/proc/self/uid_map', encoding='ascii') as stream:
        ranges = [tuple(map(int, line.split())) for line in stream]
    return bool(ranges) and all(start > 0 and host >= 0 and size > 0 for start, host, size in ranges)
"""
    return (validation + f'''_fd = _os.open({MARKER!r}, _os.O_RDONLY | _os.O_NOFOLLOW | _os.O_NONBLOCK)
try:
    _row = _os.fstat(_fd)
    if not _stat.S_ISREG(_row.st_mode) or _row.st_mode & 0o022 or (_row.st_uid != 0 and not _unmapped_owner(_row.st_uid)) or _os.read(_fd, 64) != b'shared\\n':
        raise RuntimeError('Unsafe shared-mode marker')
finally:
    _os.close(_fd)
_source = '/usr/local/lib/processlasso-linux/{name}'
if __name__ == '__main__':
    _os.execv('/usr/bin/python3', [{argv0!r}, _source, *_sys.argv[1:]])
__file__ = _source
_sys.path.insert(0, '/usr/local/lib/processlasso-linux')
_fd = _os.open(_source, _os.O_RDONLY | _os.O_NOFOLLOW | _os.O_NONBLOCK)
try:
    _row = _os.fstat(_fd)
    if not _stat.S_ISREG(_row.st_mode) or _row.st_size > {LIMIT}:
        raise RuntimeError('Unsafe compatibility source')
    _data = _os.read(_fd, {LIMIT + 1})
finally:
    _os.close(_fd)
exec(compile(_data, __file__, 'exec'), globals())
''').encode()


# This fixed source runs only after runuser changes UID; root never imports account code.
WORKER = r'''
import hashlib, os, stat, sys, tempfile
operation, home = sys.argv[1:]
uid = os.geteuid()
if uid == 0 or operation not in ('check', 'install', 'verify', 'verify-compatible'):
    raise RuntimeError('Compatibility worker requires an ordinary account')
fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
try:
    for part in (home + '/.local/share/processlasso-linux').split('/')[1:]:
        child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        os.close(fd)
        fd = child
        row = os.fstat(fd)
        if row.st_uid not in (0, uid) or row.st_mode & 0o022:
            raise RuntimeError('Unsafe compatibility directory')
    if os.fstat(fd).st_uid != uid:
        raise RuntimeError('Runtime directory must belong to account')
    def read(name):
        """Read one bounded regular account file through the held runtime directory (WS1)."""
        item = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        try:
            row = os.fstat(item)
            if not stat.S_ISREG(row.st_mode) or row.st_uid != uid or row.st_mode & 0o022 or row.st_size > LIMIT:
                raise RuntimeError('Unsafe compatibility source: ' + name)
            data = b''
            while len(data) <= LIMIT:
                block = os.read(item, min(65536, LIMIT + 1 - len(data)))
                if not block:
                    break
                data += block
            if len(data) > LIMIT:
                raise RuntimeError('Compatibility source too large')
            return data, stat.S_IMODE(row.st_mode)
        finally:
            os.close(item)
    def publish(name, data, mode, exclusive=False):
        """Durably publish account bytes and retain exclusive archival originals (PLL-SHARED-ONLY)."""
        temporary = '.pll-tmp-' + os.urandom(12).hex()
        out = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=fd)
        try:
            with os.fdopen(out, 'wb') as stream:
                stream.write(data)
                stream.flush()
                os.fchmod(stream.fileno(), mode)
                os.fsync(stream.fileno())
            if exclusive:
                os.link(temporary, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
            else:
                os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
            os.fsync(fd)
        finally:
            try:
                os.unlink(temporary, dir_fd=fd)
            except FileNotFoundError:
                pass
    entries = []
    for name in MODULES:
        data, mode = read(name)
        original = '.pll-original-' + name
        try:
            saved, original_mode = read(original)
        except FileNotFoundError:
            saved, original_mode = data, mode
            if b'Workstation shared-mode compatibility bridge (WS1)' in data:
                raise RuntimeError('Compatibility bridge lost original: ' + name)
            has_backup = False
        else:
            has_backup = True
        digest = hashlib.sha256(saved).hexdigest()
        expected = shim(name, digest)
        historical = {previous_bridge_digest(name, digest, namespace_marker=value) for value in (False, True)}
        recognized = (data in (expected, shim(name, digest, legacy_argv0=True))
                      or hashlib.sha256(data).hexdigest() in historical)
        if has_backup and data != saved and not recognized:
            raise RuntimeError('Compatibility source changed: ' + name)
        if (operation == 'verify' and data != expected
                or operation == 'verify-compatible' and not recognized):
            raise RuntimeError('Compatibility bridge missing: ' + name)
        entries.append((name, original, saved, original_mode, expected, has_backup))
    for name, original, saved, mode, expected, has_backup in entries:
        if operation == 'install':
            if not has_backup:
                publish(original, saved, mode, exclusive=True)
            publish(name, expected, mode)
finally:
    os.close(fd)
'''


def worker_source():
    """Build fixed isolated account-worker source; includes no repository or account imports (WS1)."""
    import inspect
    return ('import re, hashlib\n' + f'MARKER = {MARKER!r}\nLIMIT = {LIMIT}\nMODULES = {MODULES!r}\n'
            + inspect.getsource(previous_bridge_digest) + '\n' + inspect.getsource(shim) + '\n' + WORKER)


class WorkstationHost(Host):
    """Recognize only fixed workstation launch routes and run shim changes as their owner (WS1)."""
    def __init__(self):
        """Resolve local homes and the audited handoff UID map, user 1000/streaming 1501 (WS-M1)."""
        self.accounts = {}
        self.bridges_required = False
        for name in ACCOUNTS:
            row = pwd.getpwnam(name)
            if name not in {line.split(':')[0] for line in Path('/etc/passwd').read_text().splitlines()}:
                raise RuntimeError('Workstation account must be local: ' + name)
            if row.pw_uid != ACCOUNT_UIDS[name] or row.pw_dir != '/home/' + name:
                raise RuntimeError('Unexpected workstation account: ' + name)
            self.accounts[Path(row.pw_dir)] = row
        if len({row.pw_uid for row in self.accounts.values()}) != len(ACCOUNTS):
            raise RuntimeError('Workstation accounts must have distinct UIDs')

    def worker(self, operation):
        """Execute only fixed helper source after changing to each target UID (WS1)."""
        source = worker_source()
        for home, row in self.accounts.items():
            try:
                self.run('/usr/bin/runuser', '-u', row.pw_name, '--', '/usr/bin/python3', '-I', '-c', source, operation, str(home))
            except subprocess.CalledProcessError as error:
                detail = (error.stderr or '').strip().splitlines()
                raise RuntimeError(f'Compatibility {operation} failed for {row.pw_name}: ' + (detail[-1] if detail else f'exit {error.returncode}')) from None

    def link(self, home, relative):
        """Return a known account symlink target using held nofollow parent descriptors (WS1)."""
        directory = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        path = home / relative
        try:
            for part in path.parts[1:-1]:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                os.close(directory)
                directory = child
                parent = os.fstat(directory)
                if parent.st_uid not in (0, self.accounts[home].pw_uid) or parent.st_mode & 0o022:
                    raise RuntimeError('Unsafe account launcher directory: ' + str(path))
            try:
                row = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                return None
            if row.st_uid != self.accounts[home].pw_uid or (not stat.S_ISLNK(row.st_mode) and row.st_mode & 0o022):
                raise RuntimeError('Unexpected launcher owner: ' + str(path))
            return os.readlink(path.name, dir_fd=directory) if stat.S_ISLNK(row.st_mode) else None
        finally:
            os.close(directory)

    def game_adapter(self):
        """Verify both audited root adapter fingerprints and executable ownership paths (WS-M1)."""
        probe = Installer(host=self)
        for path, digest in ((GAME_ADAPTER, GAME_SHA256), (HANDOFF_ADAPTER, HANDOFF_SHA256)):
            data, mode = probe.read(Path(path))
            if not mode & 0o111 or hashlib.sha256(data).hexdigest() != digest:
                raise RuntimeError('Workstation game adapter fingerprint changed: ' + path)

    def legacy_launcher(self, home, alias):
        """Normalize only exact verified account routes for the core launcher validator (WS1)."""
        if home not in self.accounts:
            return super().legacy_launcher(home, alias)
        target = self.link(home, '.local/bin/' + alias)
        if target is not None:
            links = {'processlasso': 'processlasso-linux', 'processlasso-mfg': 'processlasso-linux-mfg',
                     'processlasso-linux-game': GAME_ADAPTER, 'processlasso-game': GAME_ADAPTER}
            if links.get(alias) != target:
                raise RuntimeError('Unknown workstation launcher symlink: ' + str(home / '.local/bin' / alias))
            if target == GAME_ADAPTER:
                self.game_adapter()
            if target != GAME_ADAPTER and self.legacy_launcher(home, target) is None:
                raise RuntimeError('Workstation alias target missing: ' + target)
            # Target bytes must satisfy the same canonical global proxy contract.
            if target != GAME_ADAPTER:
                text = self.legacy_launcher(home, target)
                if not re.fullmatch(r'#!/(?:bin/bash|usr/bin/env bash)\nexec [\"]?/usr/local/bin/' + re.escape(target) + r'[\"]? \"\$@\"\n?', text):
                    raise RuntimeError('Workstation alias target is unverified: ' + target)
            return f'#!/bin/bash\nexec /usr/local/bin/{alias} "$@"\n'
        text = super().legacy_launcher(home, alias)
        if text is None:
            return None
        module = {'processlasso-linux': 'main.py', 'processlasso-linux-mfg': 'mfg_game.py',
                  'processlasso-linux-game': 'processlasso_linux_game.py'}.get(alias)
        expected = []
        if home.name == 'user':
            expected = ['#!/bin/bash\nexec -a processlasso-linux /usr/bin/python3 "/home/user/.local/share/processlasso-linux/main.py" "$@"\n'] if module == 'main.py' else []
            if module == 'mfg_game.py':
                expected.append('#!/bin/bash\nexec /usr/bin/python3 "${XDG_DATA_HOME:-$HOME/.local/share}/processlasso-linux/mfg_game.py" "$@"\n')
        elif module:
            expected = ['#!/bin/bash\nexport HOME="/home/streaming"\n'
                        'export XDG_CONFIG_HOME="$HOME/.config"\n'
                        'export XDG_DATA_HOME="$HOME/.local/share"\n'
                        'export XDG_STATE_HOME="$HOME/.local/state"\n'
                        'export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin"\n'
                        + 'exec ' + ('-a processlasso-linux ' if module == 'main.py' else '')
                        + '/usr/bin/python3 "$XDG_DATA_HOME/processlasso-linux/' + module + '" "$@"\n']
        if text in expected:
            return f'#!/bin/bash\nexec /usr/local/bin/{alias} "$@"\n'
        return text

    def legacy_command(self, home, value):
        """Accept exact fixed-account desktop commands after launcher route checks (WS1)."""
        if home in self.accounts and value in (str(home / '.local/bin/processlasso-linux'),
                                               str(home / '.local/bin/processlasso-linux') + ' --minimized',
                                               *(['%h/.local/bin/processlasso-linux --minimized'] if home.name == 'streaming' else [])):
            return True
        return super().legacy_command(home, value)

    def workstation_routes(self):
        """Check the additional workstation MFG alias and streaming unit explicitly (WS1)."""
        self.game_adapter()
        for home in self.accounts:
            alias = self.legacy_launcher(home, 'processlasso-mfg')
            if alias is not None and not re.fullmatch(r'#!/(?:bin/bash|usr/bin/env bash)\nexec [\"]?/usr/local/bin/processlasso-mfg[\"]? \"\$@\"\n?', alias):
                raise RuntimeError('Unknown MFG alias route: ' + str(home))
            text = self.legacy_entry(home, '.config/systemd/user/streaming-processlasso.service')
            if text is not None:
                commands = [line[len('ExecStart='):].strip() for line in text.splitlines() if line.startswith('ExecStart=')]
                if home.name != 'streaming' or commands != ['%h/.local/bin/processlasso-linux --minimized']:
                    raise RuntimeError('Unknown streaming service route: ' + str(home))

    def legacy(self):
        """Reject running account legacy entrypoints, then check all ordinary core routes (WS1)."""
        super().legacy()
        self.workstation_routes()
        for process in Path('/proc').iterdir():
            if not process.name.isdecimal():
                continue
            try:
                words = (process / 'cmdline').read_bytes().split(b'\0')
            except (FileNotFoundError, ProcessLookupError):
                continue
            old = {str(home / '.local/share/processlasso-linux' / name) for home in self.accounts for name in MODULES}
            if any(os.fsdecode(word) in old for word in words if word):
                raise RuntimeError('Close workstation legacy launcher PID ' + process.name)
        self.worker('verify-compatible' if self.bridges_required else 'check')

    def enroll(self, account):
        """Enroll both fixed account identities before core activation refreshes admission (WS1)."""
        if account != ACCOUNTS[0]:
            raise RuntimeError('Workstation primary account must be user')
        for name in ACCOUNTS:
            super().enroll(name)

    def verify(self, account, *, compatible_bridges=False):
        """Verify both fixed accounts against the shared socket and compatibility bridges (WS1)."""
        marker, _ = Installer(host=self).read(Path(MARKER))
        if marker != b'shared\n':
            raise RuntimeError('Workstation shared-mode marker differs from contract')
        # Read-only route audit allows active shared clients during verification.
        for home in self.accounts:
            for alias in COMMANDS:
                text = self.legacy_launcher(home, alias)
                if text is not None and not re.fullmatch(r'#!/(?:bin/bash|usr/bin/env bash)\nexec [\"]?/usr/local/bin/' + re.escape(alias) + r'[\"]? \"\$@\"\n?', text):
                    raise RuntimeError('Unknown workstation launcher during verification: ' + alias)
        self.workstation_routes()
        for name in ACCOUNTS:
            super().verify(name)
        self.worker('verify-compatible' if compatible_bridges else 'verify')


def main(argv=None):
    """Run one workstation transaction under the core install lock; preserve core recovery (WS1)."""
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--stage', type=Path)
    for name in ('check', 'verify', 'repair-bridges', 'rollback', 'uninstall'):
        action.add_argument('--' + name, action='store_true')
    args = parser.parse_args(argv)
    if os.geteuid() != 0:
        parser.error('Run through scripts/install-workstation-shared.sh as an ordinary account')
    host = WorkstationHost()
    installer = Installer(host=host)
    if args.check:
        host.legacy()
        print('Workstation launch routes and legacy process exit verified')
        return
    existing_only = args.verify or args.repair_bridges
    installer.checked(installer.private, create=not existing_only, private=True)
    lock = installer.private / 'lock'
    fd = os.open(lock, os.O_RDWR | os.O_NOFOLLOW | (0 if existing_only else os.O_CREAT), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if existing_only:
            current = installer.document('current.json')
            for name, record in current['files'].items():
                if hashlib.sha256(installer.read(installer.path(name))[0]).hexdigest() != record['sha256']:
                    raise RuntimeError('Managed file changed: ' + name)
            if args.repair_bridges:
                if (installer.private / 'pending.json').exists():
                    raise RuntimeError('Pending core transaction retained; run --rollback first')
                host.verify(ACCOUNTS[0], compatible_bridges=True)
                host.worker('install')
            host.verify(ACCOUNTS[0])
        elif args.stage:
            if (installer.private / 'pending.json').exists():
                raise RuntimeError('Pending core transaction retained; run --rollback first')
            host.legacy()
            host.worker('install')
            host.bridges_required = True
            installer.install(args.stage, ACCOUNTS[0])
        else:
            host.legacy()
            if (installer.private / 'current.json').exists() or (installer.private / 'pending.json').exists():
                installer.remove(rollback=args.rollback)
            elif not args.rollback:
                raise RuntimeError('No managed shared package to remove')
    finally:
        os.close(fd)
    print('Workstation shared-runtime operation complete; account routes remain shared-only')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.CalledProcessError) as error:
        raise SystemExit(f'Workstation cutover stopped: {error}. Keep compatibility bridges while shared-mode marker remains; use --rollback for core recovery.')
