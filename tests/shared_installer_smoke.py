#!/usr/bin/env python3
"""Exercise the shared package lifecycle in a disposable filesystem (PLL-STATUS-001).

Boundaries: FakeHost records service and account operations. Targeted input
checks use independent local fixtures and production installer parsing.
"""
import importlib.util
import errno
import json
import os
import subprocess
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from types import SimpleNamespace

MODULE = Path(__file__).resolve().parents[1] / 'scripts/install_shared_runtime.py'
spec = importlib.util.spec_from_file_location('shared_installer', MODULE)
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


class FakeHost:
    """Model loaded units and activation while recording privileged adapter calls."""
    def __init__(self, root):
        """Bind the disposable package root and start with no loaded or running units."""
        self.root = root
        self.active = set()
        self.calls = []
        self.accounts = []
        self.failure = False

    def run(self, *args):
        """Emulate fixed sysusers/systemctl operations and return requested unit state."""
        self.calls.append(args)
        if args[0].endswith('systemctl'):
            action = args[1]
            if action == 'show':
                if 'LoadState' in args[2]:
                    path = self.root / 'usr/local/lib/systemd/system' / args[-1]
                    return 'loaded' if path.exists() else 'not-found'
                return 'active' if args[-1] in self.active else 'inactive'
            if action == 'stop':
                self.active.difference_update(args[2:])
            if action in ('start', 'restart'):
                self.active.update(args[2:])
        return ''

    def legacy(self):
        """Record a legacy guard check without inspecting host processes or home directories."""
        self.calls.append(('legacy',))

    def validate_identity(self):
        """Accept the isolated service identity contract without accessing host accounts (R4)."""
        self.calls.append(('validate_identity',))
        return 900

    def enroll(self, account):
        """Record enrollment; no user database is modified."""
        self.accounts.append(account)

    def verify(self, account):
        """Record read-only verification and optionally fail after activation."""
        self.calls.append(('verify', account))
        if self.failure:
            raise RuntimeError('injected snapshot failure')


class InstallerLifecycle(unittest.TestCase):
    """Exercise generation replacement, enrollment, recovery, and ownership fences."""
    def setUp(self):
        """Create independent installer, boot ID, and staged payload in a temporary directory."""
        self.temporary = tempfile.TemporaryDirectory(prefix='pll-installer-test-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.host = FakeHost(self.root)
        self.install = installer.Installer(self.root, self.host)
        self.install.checked(self.install.private, create=True, private=True)
        boot = self.install.path('/proc/sys/kernel/random/boot_id')
        boot.parent.mkdir(parents=True)
        boot.write_text('test-boot\n')
        self.stage = self.root / 'package'
        names = {'/usr/local/bin/' + name for name in installer.COMMANDS}
        names |= {'/usr/local/lib/systemd/system/' + name for name in installer.UNITS}
        names |= {'/usr/local/libexec/processlasso-linux/processlasso-daemon',
                  '/usr/local/libexec/processlasso-linux/processlasso-privileged',
                  '/usr/local/lib/sysusers.d/processlasso-linux.conf'}
        for name in names:
            path = self.stage / name.lstrip('/')
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('package-one\n')

    def ledger(self, name, data):
        """Write one disposable boot-local ledger for removal admission checks."""
        path = self.install.path('/run/processlasso-linux/state') / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))

    def test_enroll_refreshes_only_admission(self):
        """Account-only enrollment restarts and verifies without publishing another generation."""
        self.install.install(self.stage, 'captain')
        before = (self.install.private / 'current.json').read_bytes()
        generations = set(self.install.private.glob('generation-*'))
        self.host.calls.clear()
        self.install.enroll('mate')
        self.assertEqual(self.host.accounts, ['captain', 'mate'])
        self.assertEqual((self.install.private / 'current.json').read_bytes(), before)
        self.assertEqual(set(self.install.private.glob('generation-*')), generations)
        self.assertEqual(self.host.calls, [('/usr/bin/systemctl', 'restart', 'processlasso-linux-daemon.service'), ('verify', 'mate')])

    def test_upgrade_rejects_occupied_new_destination(self):
        """R1 preserves an unrelated existing path newly introduced by an upgrade."""
        self.install.install(self.stage, 'captain')
        new = self.stage / 'usr/local/lib/processlasso-linux/new_module.py'
        new.parent.mkdir(parents=True)
        new.write_text('package addition')
        target = self.install.path('/usr/local/lib/processlasso-linux/new_module.py')
        target.parent.mkdir(parents=True)
        target.write_text('captain data')
        before = (self.install.private / 'current.json').read_bytes()
        with self.assertRaisesRegex(RuntimeError, 'Unmanaged destination already exists'):
            self.install.install(self.stage, 'captain')
        self.assertEqual(target.read_text(), 'captain data')
        self.assertEqual((self.install.private / 'current.json').read_bytes(), before)
        self.assertFalse((self.install.private / 'pending.json').exists())
        self.assertEqual(self.host.active, set(installer.UNITS))

    def test_prepared_generation_is_synced_before_journal(self):
        """R2 persists generation entries before publishing the pending recovery reference."""
        events = []
        original_sync = installer.sync_directory
        original_save = self.install.save
        def synchronized(path):
            """Record real directory synchronization to inspect journal ordering (R2)."""
            events.append(('sync', path))
            original_sync(path)
        def saved(name, data):
            """Record journal publication alongside actual private metadata writes (R2)."""
            events.append(('save', name))
            original_save(name, data)
        with mock.patch.object(installer, 'sync_directory', side_effect=synchronized), mock.patch.object(self.install, 'save', side_effect=saved):
            self.install.install(self.stage, 'captain')
        pending = events.index(('save', 'pending.json'))
        self.assertTrue(any(kind == 'sync' and isinstance(path, Path) and path.name.startswith('generation-') for kind, path in events[:pending]))

    def test_first_fence_syncs_new_directory_before_the_marker(self):
        """Persist both new directory entries before reporting the mode marker durable."""
        with mock.patch.object(installer, 'sync_directory', wraps=installer.sync_directory) as synced:
            self.install.fence()
        self.assertEqual([call.args[0] for call in synced.call_args_list], [
            self.root, self.install.path('/etc'), self.install.path(installer.MARKER).parent,
        ])

    def test_removal_syncs_files_marker_and_journal_parents(self):
        """R2 removal durably publishes deleted package and recovery metadata entries."""
        self.install.install(self.stage, 'captain')
        with mock.patch.object(installer, 'sync_directory', wraps=installer.sync_directory) as synced:
            self.install.remove()
        parents = [call.args[0] for call in synced.call_args_list]
        self.assertIn(self.install.path('/usr/local/bin'), parents)
        self.assertIn(self.install.path(installer.MARKER).parent, parents)
        self.assertIn(self.install.private, parents)

    def test_update_omission_and_rollback_restore(self):
        """Verified obsolete files disappear on upgrade and return with their saved generation."""
        omitted = self.stage / 'usr/local/lib/processlasso-linux/obsolete.py'
        omitted.parent.mkdir(parents=True)
        omitted.write_text('old implementation\n')
        self.install.install(self.stage, 'captain')
        omitted.unlink()
        self.install.install(self.stage, 'captain')
        destination = self.install.path('/usr/local/lib/processlasso-linux/obsolete.py')
        self.assertFalse(destination.exists())
        self.install.remove(rollback=True)
        self.assertEqual(destination.read_text(), 'old implementation\n')
        self.assertTrue(self.install.path(installer.MARKER).exists())
        self.assertEqual(self.host.active, set(installer.UNITS))

    def test_changed_omitted_file_blocks_upgrade(self):
        """External modifications remain intact and prevent package replacement."""
        omitted = self.stage / 'usr/local/lib/processlasso-linux/obsolete.py'
        omitted.parent.mkdir(parents=True)
        omitted.write_text('old\n')
        self.install.install(self.stage, 'captain')
        omitted.unlink()
        target = self.install.path('/usr/local/lib/processlasso-linux/obsolete.py')
        target.write_text('captain edit\n')
        with self.assertRaisesRegex(RuntimeError, 'changed outside installer'):
            self.install.install(self.stage, 'captain')
        self.assertEqual(target.read_text(), 'captain edit\n')
        self.assertFalse((self.install.private / 'pending.json').exists())

    def test_blocked_debt_reactivates_shared_units(self):
        """Same-boot restoration debt retains files and fence and restores running shared units."""
        self.install.install(self.stage, 'captain')
        self.ledger('sessions.json', {'version': 1, 'boot_id': 'test-boot', 'sessions': [{}]})
        before = set(self.host.active)
        with self.assertRaisesRegex(RuntimeError, 'Recovery debt'):
            self.install.remove()
        self.assertEqual(self.host.active, before)
        self.assertTrue(self.install.path(installer.MARKER).exists())
        self.assertTrue((self.install.private / 'current.json').exists())

    def test_manual_claim_is_not_restoration_debt(self):
        """Valid manual intent survives uninstall without holding the legacy fence."""
        self.install.install(self.stage, 'captain')
        self.ledger('manual-overrides.json', {'version': 1, 'boot_id': 'test-boot', 'marks': [
            {'uid': 1000, 'identity': {'pid': 12, 'start_time_ticks': 123}, 'field': 'nice'}]})
        self.install.remove()
        self.assertTrue(self.install.path(installer.MARKER).exists())
        self.assertTrue(self.install.path('/run/processlasso-linux/state/manual-overrides.json').exists())
        self.assertEqual(self.host.active, set())

    def test_malformed_claim_retains_fence(self):
        """Malformed manual state fails closed and returns the previously running package."""
        self.install.install(self.stage, 'captain')
        self.ledger('manual-overrides.json', {'version': 1, 'boot_id': 'test-boot', 'marks': [{}]})
        with self.assertRaisesRegex(RuntimeError, 'Malformed manual'):
            self.install.remove()
        self.assertEqual(self.host.active, set(installer.UNITS))
        self.assertTrue(self.install.path(installer.MARKER).exists())

    def test_uninstall_preserves_durable_and_boot_local_data(self):
        """Removal preserves account-independent settings and empty same-boot recovery ledgers."""
        durable = self.install.path('/var/lib/processlasso-linux/state.json')
        durable.parent.mkdir(parents=True)
        durable.write_text('captain settings')
        self.ledger('sessions.json', {'version': 1, 'boot_id': 'test-boot', 'sessions': []})
        self.install.install(self.stage, 'captain')
        self.install.remove()
        self.assertEqual(durable.read_text(), 'captain settings')
        self.assertTrue(self.install.path('/run/processlasso-linux/state/sessions.json').exists())

    def test_unknown_recovery_file_restores_running_package(self):
        """Unknown runtime records block removal and retain shared ownership for inspection."""
        self.install.install(self.stage, 'captain')
        self.ledger('unknown.json', {})
        with self.assertRaisesRegex(RuntimeError, 'Unknown runtime recovery'):
            self.install.remove()
        self.assertEqual(self.host.active, set(installer.UNITS))
        self.assertTrue(self.install.path(installer.MARKER).exists())

    def test_failed_first_publish_rollback_disables_loaded_only(self):
        """Activation failure keeps the journal; rollback removes only managed package files."""
        self.host.failure = True
        with self.assertRaisesRegex(RuntimeError, 'snapshot failure'):
            self.install.install(self.stage, 'captain')
        self.assertTrue((self.install.private / 'pending.json').exists())
        self.assertTrue(self.install.path(installer.MARKER).exists())
        self.host.calls.clear()
        self.install.remove(rollback=True)
        disabled = [args[2:] for args in self.host.calls if args[:2] == ('/usr/bin/systemctl', 'disable')]
        self.assertEqual(disabled, [tuple(installer.UNITS)])
        self.assertTrue(self.install.path(installer.MARKER).exists())
        self.assertFalse((self.install.private / 'pending.json').exists())
        self.assertFalse(self.install.path('/usr/local/bin/processlasso-linux').exists())

    def test_initial_rollback_never_restores_pre_cutover_launchers(self):
        """Initial journals remove managed paths and retain the WS1 fallback fence (PLL-SHARED-ONLY)."""
        launcher = self.install.path('/usr/local/bin/processlasso-linux')
        launcher.parent.mkdir(parents=True)
        old = b'#!/bin/bash\nexec -a processlasso-linux python3 "/home/user/.local/share/processlasso-linux/main.py" "$@"\n'
        launcher.write_bytes(old)
        self.install.install(self.stage, 'captain')
        self.install.remove(rollback=True)
        self.assertFalse(launcher.exists())
        self.assertTrue(self.install.path(installer.MARKER).exists())
        self.assertFalse((self.install.private / 'current.json').exists())

    def test_interrupted_initial_journal_keeps_legacy_backup_archival(self):
        """Interrupted initial rollback leaves pre-cutover launcher bytes only in its backup."""
        launcher = self.install.path('/usr/local/bin/processlasso-linux')
        launcher.parent.mkdir(parents=True)
        old = b'#!/bin/bash\nexec python3 "/home/user/.local/share/processlasso-linux/main.py" "$@"\n'
        launcher.write_bytes(old)
        self.host.failure = True
        with self.assertRaisesRegex(RuntimeError, 'snapshot failure'):
            self.install.install(self.stage, 'captain')
        journal = self.install.document('pending.json')
        backup = self.install.private / journal['directory'] / 'before' / journal['files']['/usr/local/bin/processlasso-linux']['backup']
        self.install.remove(rollback=True)
        self.assertEqual(backup.read_bytes(), old)
        self.assertFalse(launcher.exists())
        self.assertTrue(self.install.path(installer.MARKER).exists())

    def test_failed_prepublication_rollback_avoids_missing_units(self):
        """A journal before any unit publication rolls back without disabling absent units."""
        self.install.install(self.stage, 'captain')
        # Use a fresh root to model an interrupted first transaction before file publication.
        self.install.remove()
        generation = Path(tempfile.mkdtemp(prefix='generation-', dir=self.install.private))
        (generation / 'before').mkdir()
        self.install.save('pending.json', {'version': 1, 'files': {}, 'directory': generation.name,
                                         'previous': None, 'account': 'captain'})
        self.host.calls.clear()
        self.install.remove(rollback=True)
        self.assertFalse(any(args[:2] == ('/usr/bin/systemctl', 'disable') for args in self.host.calls))


class InstallEntrypoint(unittest.TestCase):
    """Exercise the public shell entrypoint without privilege or build operations."""
    def test_delegates_arguments_and_exit_status(self):
        """Forward shared operations from any working directory (PLL-SHARED-ONLY)."""
        with tempfile.TemporaryDirectory(prefix='pll-entrypoint-') as directory:
            root = Path(directory)
            entrypoint = root / 'install.sh'
            entrypoint.write_bytes((MODULE.parents[1] / 'install.sh').read_bytes())
            (root / 'install-shared.sh').write_text("#!/bin/bash\nprintf '%s\\n' \"$@\"\nexit 23\n")
            for arguments in ([], ['--verify'], ['--rollback'], ['--uninstall'], ['--enroll', 'account with spaces']):
                with self.subTest(arguments=arguments):
                    result = subprocess.run(['bash', str(entrypoint), *arguments], cwd='/', capture_output=True, text=True)
                    self.assertEqual(result.returncode, 23, result.stderr)
                    self.assertEqual(result.stdout, '\n'.join(arguments) + '\n')


class HostInputContracts(unittest.TestCase):
    """Exercise account-controlled input traversal and dedicated identity validation (R3, R4)."""
    def setUp(self):
        """Create disposable home paths and a production adapter without host side effects."""
        self.temporary = tempfile.TemporaryDirectory(prefix='pll-host-input-')
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name)
        self.entry = self.home / '.config/autostart/processlasso-linux.desktop'
        self.entry.parent.mkdir(parents=True)
        self.entry.write_text('Exec=/usr/local/bin/processlasso-linux\n')
        self.host = installer.Host()

    def test_bounded_regular_entry_and_missing_path(self):
        """R3 accepts a bounded regular known entry and ignores absent named entries."""
        self.assertEqual(self.host.legacy_entry(self.home, '.config/autostart/processlasso-linux.desktop'), self.entry.read_text())
        self.assertIsNone(self.host.legacy_entry(self.home, '.local/bin/processlasso'))
        self.entry.write_bytes(b'x' * 65537)
        with self.assertRaisesRegex(RuntimeError, 'Unsafe account entrypoint'):
            self.host.legacy_entry(self.home, '.config/autostart/processlasso-linux.desktop')

    def test_symlink_entry_or_prefix_is_rejected(self):
        """R3 rejects both final symlinks and parent symlinks without opening their targets."""
        secret = self.home / 'unrelated-secret'
        secret.write_text('private')
        self.entry.unlink()
        self.entry.symlink_to(secret)
        with self.assertRaisesRegex(RuntimeError, 'Cannot safely inspect'):
            self.host.legacy_entry(self.home, '.config/autostart/processlasso-linux.desktop')
        self.entry.unlink()
        self.entry.parent.rmdir()
        self.entry.parent.symlink_to(self.home)
        with self.assertRaisesRegex(RuntimeError, 'Symlink|Cannot safely inspect'):
            self.host.legacy_entry(self.home, '.config/autostart/processlasso-linux.desktop')
        self.assertEqual(secret.read_text(), 'private')

    def test_opened_parent_survives_path_replacement(self):
        """R3 follows held directory descriptors when an account replaces a parent pathname."""
        original_open = os.open
        moved = self.home / 'held-config'
        replacement = self.home / 'replacement'
        (replacement / 'autostart').mkdir(parents=True)
        (replacement / 'autostart/processlasso-linux.desktop').write_text('unrelated secret')
        switched = False
        def opened(path, flags, *args, **kwargs):
            """Swap an account directory after its original descriptor has been opened (R3)."""
            nonlocal switched
            fd = original_open(path, flags, *args, **kwargs)
            if path == '.config' and not switched:
                switched = True
                (self.home / '.config').rename(moved)
                (self.home / '.config').symlink_to(replacement)
            return fd
        with mock.patch.object(installer.os, 'open', side_effect=opened):
            text = self.host.legacy_entry(self.home, '.config/autostart/processlasso-linux.desktop')
        self.assertEqual(text, 'Exec=/usr/local/bin/processlasso-linux\n')
        self.assertTrue(switched)

    def test_uninspectable_prefix_fails_closed(self):
        """R3 reports an unreadable known prefix without attempting an alternative read path."""
        original_open = os.open
        def opened(path, flags, *args, **kwargs):
            """Inject the prefix access failure independently of test runner privileges (R3)."""
            if path == '.config':
                raise PermissionError(errno.EACCES, 'permission denied')
            return original_open(path, flags, *args, **kwargs)
        with mock.patch.object(installer.os, 'open', side_effect=opened):
            with self.assertRaisesRegex(RuntimeError, 'Cannot safely inspect'):
                self.host.legacy_entry(self.home, '.config/autostart/processlasso-linux.desktop')

    def test_fifo_entry_is_rejected_without_blocking(self):
        """R3 rejects nonregular account entrypoints through a nonblocking descriptor."""
        self.entry.unlink()
        os.mkfifo(self.entry)
        with self.assertRaisesRegex(RuntimeError, 'Unsafe account entrypoint'):
            self.host.legacy_entry(self.home, '.config/autostart/processlasso-linux.desktop')

    def test_local_launcher_uses_same_bounded_reader(self):
        """R3 applies the bounded descriptor contract to user-owned launcher files."""
        launcher = self.home / '.local/bin/processlasso-linux'
        launcher.parent.mkdir(parents=True)
        launcher.write_bytes(b'x' * 65537)
        with self.assertRaisesRegex(RuntimeError, 'Unsafe account entrypoint'):
            self.host.legacy_entry(self.home, '.local/bin/processlasso-linux')

    def identities(self, **changes):
        """Return controlled NSS records for the staged sysusers contract (R4)."""
        service = dict(pw_uid=900, pw_gid=900, pw_dir='/nonexistent', pw_shell='/usr/bin/nologin')
        service.update(changes)
        return SimpleNamespace(**service)

    def test_reused_service_identity_must_match_contract(self):
        """R4 rejects root, wrong groups, interactive homes, and interactive shells."""
        for changes in ({}, {'pw_uid': 0}, {'pw_gid': 901}, {'pw_dir': '/home/service'}, {'pw_shell': '/bin/bash'}):
            with self.subTest(changes=changes):
                with mock.patch.object(installer.pwd, 'getpwnam', return_value=self.identities(**changes)), mock.patch.object(installer.grp, 'getgrnam', side_effect=lambda name: SimpleNamespace(gr_gid=900 if name == 'processlasso-linux' else 950)):
                    if changes:
                        with self.assertRaisesRegex(RuntimeError, 'identity differs'):
                            self.host.validate_identity()
                    else:
                        self.assertEqual(self.host.validate_identity(), 900)

    def test_user_and_group_numeric_namespaces_are_independent(self):
        """R4 permits a service UID numerically matching the distinct client group GID."""
        with mock.patch.object(installer.pwd, 'getpwnam', return_value=self.identities(pw_uid=950)), mock.patch.object(installer.grp, 'getgrnam', side_effect=lambda name: SimpleNamespace(gr_gid=900 if name == 'processlasso-linux' else 950)):
            self.assertEqual(self.host.validate_identity(), 950)

    def test_service_uid_alias_cannot_be_enrolled(self):
        """R4 prevents enrollment of another local name sharing the service UID."""
        with mock.patch.object(Path, 'read_text', return_value='alias:x:900:900::/nonexistent:/usr/bin/nologin\n'), mock.patch.object(self.host, 'validate_identity', return_value=900), mock.patch.object(installer.pwd, 'getpwnam', return_value=self.identities()), mock.patch.object(self.host, 'run') as command:
            with self.assertRaisesRegex(RuntimeError, 'separate from the service identity'):
                self.host.enroll('alias')
            command.assert_not_called()


if __name__ == '__main__':
    unittest.main()
