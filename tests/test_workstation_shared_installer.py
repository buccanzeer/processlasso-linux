"""Exercise workstation compatibility bridges without host accounts/services (WS1)."""
import importlib.util
import hashlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
spec = importlib.util.spec_from_file_location('workstation_installer', SCRIPTS / 'install_workstation_shared.py')
adapter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(adapter)


class BridgeTests(unittest.TestCase):
    """Run the actual account worker with a translated filesystem root (WS1)."""
    def setUp(self):
        """Create a private account fixture with distinct legacy module bytes (WS1)."""
        self.temporary = tempfile.TemporaryDirectory(prefix='pll-workstation-test-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.runtime = self.root / 'home/user/.local/share/processlasso-linux'
        self.runtime.mkdir(parents=True)
        self.original = {}
        for name in adapter.MODULES:
            self.original[name] = f"value = {name!r}\nobserved_file = __file__\n".encode()
            (self.runtime / name).write_bytes(self.original[name])
        self.marker = self.root / adapter.MARKER.lstrip('/')

    def worker(self, operation):
        """Translate absolute worker paths into fixtures without adding a production test CLI (WS1)."""
        original_open = os.open
        def fixture_open(path, *args, **kwargs):
            """Map absolute opens to the fixture and preserve held-directory relative opens (WS1)."""
            if isinstance(path, (str, Path)) and os.path.isabs(path):
                path = self.root / str(path).lstrip('/')
            return original_open(path, *args, **kwargs)
        with mock.patch.object(sys, 'argv', ['worker', operation, '/home/user']), mock.patch('os.open', side_effect=fixture_open):
            exec(adapter.worker_source(), {'__name__': '__main__'})

    def test_install_idempotent_retains_archival_originals(self):
        """Keep archival originals and modes while publishing only shared bridges (PLL-SHARED-ONLY)."""
        (self.runtime / 'main.py').chmod(0o750)
        self.worker('check')
        self.worker('install')
        self.worker('verify')
        installed = (self.runtime / 'main.py').read_bytes()
        self.worker('install')
        self.assertEqual((self.runtime / 'main.py').read_bytes(), installed)
        self.assertEqual((self.runtime / 'main.py').stat().st_mode & 0o777, 0o750)
        for name, original in self.original.items():
            self.assertNotEqual((self.runtime / name).read_bytes(), original)
            self.assertEqual((self.runtime / ('.pll-original-' + name)).read_bytes(), original)

    def test_upgrade_shared_only_desktop_bridge(self):
        """Accept the old desktop bridge and install the canonical process name."""
        self.worker('install')
        path = self.runtime / 'main.py'
        current = path.read_bytes()
        old = current.replace(b"['processlasso-linux', _source", b"['/usr/bin/python3', _source")
        self.assertNotEqual(old, current)
        path.write_bytes(old)
        self.worker('verify-compatible')
        self.worker('install')
        self.assertEqual(path.read_bytes(), current)

    def test_upgrade_previous_bridges_with_marker_present(self):
        self.worker('install')
        for name, original in self.original.items():
            previous = self.historical_bridge(name, original)
            (self.runtime / name).write_bytes(previous)
        self.marker.parent.mkdir(parents=True)
        self.marker.write_text('shared\n')
        self.worker('verify-compatible')
        with self.assertRaisesRegex(RuntimeError, 'bridge missing'):
            self.worker('verify')
        self.worker('install')
        self.worker('verify')
        for name, original in self.original.items():
            self.assertEqual((self.runtime / ('.pll-original-' + name)).read_bytes(), original)

    def test_reject_changed_source_without_partial_writes(self):
        """Refuse altered installed sources before touching any bridge (WS1)."""
        self.worker('install')
        before = (self.runtime / 'main.py').read_bytes()
        (self.runtime / 'mfg_game.py').write_text('tampered = True\n')
        with self.assertRaisesRegex(RuntimeError, 'source changed'):
            self.worker('install')
        self.assertEqual((self.runtime / 'main.py').read_bytes(), before)

    def test_reject_symlink_and_writable_source(self):
        """Reject symlink and writable legacy files with no backup side effects (WS1)."""
        path = self.runtime / 'main.py'
        path.chmod(0o666)
        with self.assertRaisesRegex(RuntimeError, 'Unsafe compatibility source'):
            self.worker('install')
        path.unlink()
        path.symlink_to('/etc/passwd')
        with self.assertRaises(OSError):
            self.worker('install')
        self.assertFalse((self.runtime / '.pll-original-main.py').exists())

    def historical_bridge(self, name, original, namespace=False):
        """Render independently captured historical WS1 fixture bytes for migration tests."""
        fixture = SCRIPTS.parent / 'tests/fixtures' / f'ws1-bridge-{namespace}.txt'
        return (fixture.read_bytes().replace(b'main.py', name.encode())
                .replace(b'a' * 64, hashlib.sha256(original).hexdigest().encode()))

    def test_historical_bridge_digests(self):
        """Match both historical WS1 forms exactly, preserving the migration contract."""
        for name, original in self.original.items():
            for namespace in (False, True):
                data = self.historical_bridge(name, original, namespace)
                self.assertEqual(hashlib.sha256(data).hexdigest(), adapter.previous_bridge_digest(
                    name, hashlib.sha256(original).hexdigest(), namespace_marker=namespace))

    def test_restore_operation_is_rejected(self):
        """Reject attempts to republish archived account entrypoints (PLL-SHARED-ONLY)."""
        self.worker('install')
        before = (self.runtime / 'main.py').read_bytes()
        with self.assertRaisesRegex(RuntimeError, 'ordinary account'):
            self.worker('restore')
        self.assertEqual((self.runtime / 'main.py').read_bytes(), before)

    def test_missing_marker_never_imports_original(self):
        """Missing shared deployment fails before archived code can execute (PLL-SHARED-ONLY)."""
        self.worker('install')
        code = (self.runtime / 'main.py').read_text().replace(repr(adapter.MARKER), repr(str(self.marker)))
        path = str(self.runtime / 'main.py')
        namespace = {'__name__': 'legacy_test', '__file__': path}
        with self.assertRaises(FileNotFoundError):
            exec(compile(code, path, 'exec'), namespace)
        self.assertNotIn('value', namespace)
        self.assertNotIn('.pll-original-', code)

    def test_missing_original_fails_closed(self):
        """Refuse an orphan bridge instead of treating its source as a fresh original (WS1)."""
        self.worker('install')
        (self.runtime / '.pll-original-main.py').unlink()
        with self.assertRaisesRegex(RuntimeError, 'lost original'):
            self.worker('check')

    def test_shared_direct_launch_preserves_arguments(self):
        """Exercise real bridge marker validation and fixed package exec argv (WS1)."""
        digest = hashlib.sha256(self.original['main.py']).hexdigest()
        code = adapter.shim('main.py', digest).decode().replace(repr(adapter.MARKER), repr(str(self.marker)))
        self.marker.parent.mkdir(parents=True)
        self.marker.write_text('shared\n')
        original_fstat = os.fstat
        def root_marker(fd):
            """Model root ownership only for the isolated marker fixture (WS1)."""
            row = original_fstat(fd)
            fields = list(row)
            fields[4] = 0
            return os.stat_result(fields)
        with mock.patch('os.fstat', side_effect=root_marker), mock.patch('os.execv', side_effect=SystemExit) as execute, mock.patch.object(sys, 'argv', ['legacy.py', '--', 'game', 'arg space']):
            with self.assertRaises(SystemExit):
                exec(code, {'__name__': '__main__', '__file__': str(self.runtime / 'main.py')})
        execute.assert_called_once_with('/usr/bin/python3', ['processlasso-linux', '/usr/local/lib/processlasso-linux/main.py', '--', 'game', 'arg space'])

    def test_shared_import_uses_only_fixed_package(self):
        """Preserve imports and argv while executing only shared source (PLL-SHARED-ONLY)."""
        self.worker('install')
        shared = self.root / 'shared.py'
        shared.write_text("value = 'shared'\nobserved_file = __file__\n")
        self.marker.parent.mkdir(parents=True)
        self.marker.write_text('shared\n')
        code = (self.runtime / 'main.py').read_text().replace(repr(adapter.MARKER), repr(str(self.marker)))
        code = code.replace("'/usr/local/lib/processlasso-linux/main.py'", repr(str(shared)))
        original_fstat = os.fstat
        def root_owner(fd):
            """Model root ownership for the marker fixture only (WS1)."""
            fields = list(original_fstat(fd))
            fields[4] = 0
            return os.stat_result(fields)
        namespace = {'__name__': 'shared_test', '__file__': str(self.runtime / 'main.py')}
        arguments = ['original-route', '--minimized']
        with mock.patch('os.fstat', side_effect=root_owner), mock.patch.object(sys, 'argv', arguments), mock.patch.object(sys, 'path', list(sys.path)):
            exec(code, namespace)
            self.assertEqual(sys.argv, arguments)
        self.assertEqual(namespace['value'], 'shared')
        self.assertEqual(namespace['observed_file'], str(shared))

    def test_overflow_uid_is_accepted_only_without_mapped_root(self):
        digest = hashlib.sha256(self.original['main.py']).hexdigest()
        code = adapter.shim('main.py', digest).decode().replace(repr(adapter.MARKER), repr(str(self.marker)))
        self.marker.parent.mkdir(parents=True)
        self.marker.write_text('shared\n')
        original_fstat = os.fstat

        for uid_map, owner, allowed in (
            ('1501 1501 1\n', 65534, True),
            ('0 0 4294967295\n', 65534, False),
            ('1501 1501 1\n', 1501, False),
            ('', 65534, False),
        ):
            with self.subTest(uid_map=uid_map, owner=owner):
                def marker_stat(fd):
                    fields = list(original_fstat(fd))
                    fields[4] = owner
                    return os.stat_result(fields)

                def proc_metadata(path, *, encoding):
                    return io.StringIO({
                        '/proc/sys/kernel/overflowuid': '65534\n',
                        '/proc/self/uid_map': uid_map,
                    }[path])

                namespace = {'__name__': '__main__', '__file__': str(self.runtime / 'main.py'),
                             'open': proc_metadata}
                with mock.patch('os.fstat', side_effect=marker_stat), \
                        mock.patch('os.geteuid', return_value=1501), \
                        mock.patch('os.execv', side_effect=SystemExit) as execute:
                    with self.assertRaises(SystemExit if allowed else RuntimeError):
                        exec(code, namespace)
                    self.assertEqual(execute.called, allowed)


class RouteTests(unittest.TestCase):
    """Check exact launcher/command contracts with disposable account homes (WS1)."""
    def setUp(self):
        """Bind account identity independently of the production workstation lookup (WS1)."""
        self.temporary = tempfile.TemporaryDirectory(prefix='pll-workstation-routes-')
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name) / 'user'
        (self.home / '.local/bin').mkdir(parents=True)
        self.host = adapter.WorkstationHost.__new__(adapter.WorkstationHost)
        self.host.accounts = {self.home: SimpleNamespace(pw_uid=os.geteuid(), pw_name='user')}
        self.host.bridges_required = False

    def test_exact_primary_launcher_and_unknown_refusal(self):
        """Normalize only the audited primary launcher bytes (WS1)."""
        launcher = self.home / '.local/bin/processlasso-linux'
        launcher.write_text('#!/bin/bash\nexec -a processlasso-linux /usr/bin/python3 "/home/user/.local/share/processlasso-linux/main.py" "$@"\n')
        # Route traversal tests use production paths with mocked safe nofollow reads.
        with mock.patch.object(self.host, 'link', return_value=None):
            self.assertIn('/usr/local/bin/processlasso-linux', self.host.legacy_launcher(self.home, 'processlasso-linux'))
        launcher.write_text('#!/bin/bash\nexec /tmp/unknown "$@"\n')
        with mock.patch.object(self.host, 'link', return_value=None):
            self.assertIn('/tmp/unknown', self.host.legacy_launcher(self.home, 'processlasso-linux'))

    def test_local_alias_requires_verified_target(self):
        """Reject missing or unknown relative alias targets (WS1)."""
        with mock.patch.object(self.host, 'link', side_effect=lambda home, relative: 'processlasso-linux' if relative.endswith('/processlasso') else None):
            with self.assertRaisesRegex(RuntimeError, 'target missing'):
                self.host.legacy_launcher(self.home, 'processlasso')
        with mock.patch.object(self.host, 'link', return_value='../unknown'):
            with self.assertRaisesRegex(RuntimeError, 'Unknown workstation'):
                self.host.legacy_launcher(self.home, 'processlasso')

    def test_exact_local_desktop_commands(self):
        """Accept absolute local desktop routes with only the audited optional argument (WS1)."""
        command = str(self.home / '.local/bin/processlasso-linux')
        self.assertTrue(self.host.legacy_command(self.home, command))
        self.assertTrue(self.host.legacy_command(self.home, command + ' --minimized'))
        self.assertFalse(self.host.legacy_command(self.home, command + ' --other'))
        self.assertFalse(self.host.legacy_command(self.home, '%h/.local/bin/processlasso-linux --minimized'))

    def test_changed_generic_handoff_refused(self):
        """Refuse a changed generic helper even with a matching game adapter (WS-M1)."""
        fixture_adapter = b'fixture game adapter'
        with mock.patch.object(adapter, 'GAME_SHA256', hashlib.sha256(fixture_adapter).hexdigest()), mock.patch.object(adapter.Installer, 'read', side_effect=[(fixture_adapter, 0o755), (b'changed generic helper', 0o755)]):
            with self.assertRaisesRegex(RuntimeError, 'game-handoff-launch.py'):
                self.host.game_adapter()

    def test_audited_uid_contract(self):
        """Reject accounts whose UIDs differ from the fixed generic handoff map (WS-M1)."""
        rows = {'user': SimpleNamespace(pw_uid=1010, pw_dir='/home/user'),
                'streaming': SimpleNamespace(pw_uid=1501, pw_dir='/home/streaming')}
        with mock.patch.object(adapter.pwd, 'getpwnam', side_effect=rows.__getitem__), mock.patch.object(Path, 'read_text', return_value='user:x:1010\nstreaming:x:1501\n'):
            with self.assertRaisesRegex(RuntimeError, 'Unexpected workstation account: user'):
                adapter.WorkstationHost()

    def test_verify_requires_shared_marker(self):
        """Reject missing or malformed markers before claiming shared client routing (WS1)."""
        with mock.patch.object(adapter.Installer, 'read', side_effect=FileNotFoundError):
            with self.assertRaises(FileNotFoundError):
                self.host.verify('user')
        with mock.patch.object(adapter.Installer, 'read', return_value=(b'legacy\n', 0o644)):
            with self.assertRaisesRegex(RuntimeError, 'marker differs'):
                self.host.verify('user')

    def test_worker_error_is_concise(self):
        """Report worker failure without echoing the complete source argv (WS1)."""
        with mock.patch.object(self.host, 'run', side_effect=subprocess.CalledProcessError(1, ['long-source'], stderr='Traceback\nRuntimeError: unsafe')):
            with self.assertRaisesRegex(RuntimeError, 'Compatibility check failed for user: RuntimeError: unsafe'):
                self.host.worker('check')

    def test_isolated_help_import(self):
        """Verify the documented isolated interpreter can import the sibling core (WS1)."""
        result = subprocess.run([sys.executable, '-I', str(SCRIPTS / 'install_workstation_shared.py'), '--help'], text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--stage', result.stdout)


if __name__ == '__main__':
    unittest.main()
