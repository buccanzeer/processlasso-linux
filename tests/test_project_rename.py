"""Check offline storage migration and installer compatibility for PLL-RENAME-001.

Boundaries: Tests use temporary user paths and stubbed commands so no installed
application, service, or user data is changed.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import textwrap
from pathlib import Path
import tempfile
import unittest
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/migrate-project-name.py"
SPEC = importlib.util.spec_from_file_location("project_rename_migration", SCRIPT)
migration = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(migration)


class ProjectRenameTests(unittest.TestCase):
    """Exercise opaque storage, inode ownership and offline guards."""

    def setUp(self):
        """Provide isolated user paths and a complete XDG storage layout."""
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name)
        self.environment = {
            "XDG_CONFIG_HOME": str(self.home / "custom-config"),
            "XDG_DATA_HOME": str(self.home / "custom-data"),
            "XDG_STATE_HOME": str(self.home / "custom-state"),
            "XDG_RUNTIME_DIR": str(self.home / "runtime"),
        }
        (self.home / "runtime").mkdir()
        self.pairs = migration.migration_paths(self.home, self.environment, os.getuid())

    def populate(self):
        """Seed user settings, deployment ownership, lock and session bytes."""
        for source, _ in self.pairs:
            source.parent.mkdir(parents=True, exist_ok=True)
            if source.suffix == ".json":
                source.write_bytes(b'{"sessions": [{"saved_ccd": "cache"}]}')
            else:
                source.mkdir()
                (source / "config.json").write_text(json.dumps({"game_mode": {"mfg_auto": False}}))
                (source / "deployment.json").write_bytes(b'{"owned":true,"original":"saved"}')
                (source / "active.lock").write_bytes(b"locked-state")

    def test_migration_preserves_settings_ownership_and_locked_inode(self):
        """Directory renames retain opaque bytes and open-file lock identity."""
        import fcntl

        self.populate()
        before = {source: source.stat().st_ino for source, _ in self.pairs}
        lock_source, lock_destination = self.pairs[0]
        with (lock_source / "active.lock").open("rb") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            migration.migrate(self.pairs)
            with (lock_destination / "active.lock").open("rb") as contender:
                self.assertEqual(os.fstat(held.fileno()).st_ino, os.fstat(contender.fileno()).st_ino)
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for source, destination in self.pairs:
            self.assertFalse(source.exists())
            self.assertEqual(destination.stat().st_ino, before[source])
            if destination.is_dir():
                self.assertFalse(json.loads((destination / "config.json").read_text())["game_mode"]["mfg_auto"])
                self.assertEqual((destination / "deployment.json").read_bytes(), b'{"owned":true,"original":"saved"}')
            else:
                self.assertEqual(destination.read_bytes(), b'{"sessions": [{"saved_ccd": "cache"}]}')
        self.assertEqual(migration.migrate(self.pairs), [])

    def test_late_destination_conflict_leaves_all_sources_untouched(self):
        """A runtime collision prevents earlier config and data moves."""
        self.populate()
        destination = self.pairs[-1][1]
        destination.write_bytes(b"canonical-session")
        with self.assertRaisesRegex(RuntimeError, "destination already exists"):
            migration.migrate(self.pairs)
        self.assertTrue(all(source.exists() for source, _ in self.pairs))
        self.assertEqual(destination.read_bytes(), b"canonical-session")
        self.assertTrue(all(not target.exists() for _, target in self.pairs[:-1]))

    def test_custom_xdg_state_also_preserves_fixed_scheduler_ledger(self):
        """R1: custom XDG state keeps the fixed-home restoration ledger reachable."""
        self.populate()
        source = self.home / ".local/state/process-lasso"
        destination = self.home / ".local/state/processlasso-linux"
        ledger = source / "thread-priorities.json"
        ledger.write_bytes(b'{"threads":[{"original_nice":7}]}')
        inode = ledger.stat().st_ino
        migration.migrate(self.pairs)
        self.assertEqual((destination / ledger.name).stat().st_ino, inode)
        self.assertEqual((destination / ledger.name).read_bytes(), b'{"threads":[{"original_nice":7}]}')
        self.assertTrue((self.home / "custom-state/processlasso-linux").is_dir())

    def test_broken_destination_symlink_is_also_a_collision(self):
        """Even dangling canonical paths require manual reconciliation."""
        self.populate()
        self.pairs[-1][1].symlink_to(self.home / "absent")
        with self.assertRaisesRegex(RuntimeError, "destination already exists"):
            migration.migrate(self.pairs)
        self.assertTrue(all(source.exists() for source, _ in self.pairs))

    def test_default_paths_and_config_deduplication(self):
        """Unset or empty XDG values use standard homes once."""
        for environment in ({}, {key: "" for key in self.environment},
                            {"XDG_CONFIG_HOME": str(self.home / ".config")}):
            pairs = migration.migration_paths(self.home, environment, 4321)
            self.assertEqual([old.parent for old, _ in pairs[:4]], [
                self.home / ".config", self.home / ".local/share",
                self.home / ".local/state", Path("/run/user/4321")])

    def test_absent_runtime_recovers_fallback_session_without_changing_inode(self):
        """R2: fallback recovery survives an unavailable configured runtime root."""
        (self.home / "runtime").rmdir()
        fallback_root = self.home / "fallback"
        source = fallback_root / "process-lasso-4321/process-lasso-game-sessions.json"
        destination = fallback_root / "processlasso-linux-4321/processlasso-linux-game-sessions.json"
        source.parent.mkdir(parents=True)
        source.write_bytes(b'{"saved_ccd":"cache","sessions":[]}')
        inode = source.stat().st_ino
        pairs = migration.migration_paths(self.home, self.environment, 4321, fallback_root)
        migration.migrate(pairs)
        self.assertFalse(source.exists())
        self.assertEqual(destination.stat().st_ino, inode)
        self.assertEqual(destination.read_bytes(), b'{"saved_ccd":"cache","sessions":[]}')
        self.assertEqual(migration.migrate(pairs), [])

    def test_fallback_conflict_prevents_earlier_config_migration(self):
        """R2: a fallback destination collision is checked before moving config."""
        (self.home / "runtime").rmdir()
        fallback_root = self.home / "fallback"
        pairs = migration.migration_paths(self.home, self.environment, 4321, fallback_root)
        config_source, config_destination = pairs[0]
        config_source.mkdir(parents=True)
        (config_source / "config.json").write_text('{"preserved":true}')
        source, destination = pairs[-1]
        source.parent.mkdir(parents=True)
        destination.parent.mkdir(parents=True)
        source.write_text("legacy")
        destination.write_text("canonical")
        with self.assertRaisesRegex(RuntimeError, "destination already exists"):
            migration.migrate(pairs)
        self.assertTrue(config_source.exists())
        self.assertFalse(config_destination.exists())
        self.assertEqual(source.read_text(), "legacy")
        self.assertEqual(destination.read_text(), "canonical")

    def test_active_game_marker_blocks_cli_before_any_move(self):
        """A managed game's marker keeps persisted recovery state unmoved."""
        self.populate()
        proc = self.home / "proc"
        entry = proc / "987654321"
        entry.mkdir(parents=True)
        (entry / "environ").write_bytes(b"HOME=/home/player\0PROCESS_LASSO_GAME_SESSION=token\0")
        (entry / "cmdline").write_bytes(b"game\0--arg\0")
        (entry / "comm").write_text("game\n")
        with self.assertRaisesRegex(RuntimeError, "still managed"):
            migration.ensure_offline(proc, os.getuid())
        self.assertTrue(all(source.exists() for source, _ in self.pairs))
        with mock.patch.object(migration, "ensure_offline", side_effect=RuntimeError("active game")), \
                mock.patch.object(migration, "migrate") as move, \
                mock.patch("sys.stderr"):
            self.assertEqual(migration.main(), 1)
            move.assert_not_called()

    def test_old_and_new_app_process_names_block_migration(self):
        """Running UI instances must close even without a game marker."""
        proc = self.home / "proc"
        entry = proc / "987654321"
        entry.mkdir(parents=True)
        (entry / "environ").write_bytes(b"HOME=/home/player\0")
        for name in ("processlasso", "process-lasso", "processlasso-linux"):
            with self.subTest(name=name):
                (entry / "cmdline").write_bytes(name.encode() + b"\0main.py\0")
                (entry / "comm").write_text(name[:15] + "\n")
                with self.assertRaisesRegex(RuntimeError, "still managed"):
                    migration.ensure_offline(proc, os.getuid())


class InstallerRenameTests(unittest.TestCase):
    """Exercise the installer with isolated command stubs and user paths."""

    def setUp(self):
        """Provide safe service, privilege and dependency stubs for installation."""
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / "source"
        self.bin = self.root / "bin"
        (self.source / "scripts").mkdir(parents=True)
        (self.source / "gui").mkdir()
        self.bin.mkdir()
        shutil.copyfile(SCRIPT.parents[1] / "install.sh", self.source / "install.sh")
        (self.source / "scripts/prepare-mfg-source.sh").write_text("exit 0\n")
        for filename in ("main.py", "processlasso_linux_game.py", "gui/widgets.py"):
            (self.source / filename).write_text("# fixture\n")
        self.environment = dict(os.environ, HOME=str(self.root / "home"),
                                PATH=str(self.bin) + os.pathsep + os.environ["PATH"],
                                RENAME_TEST_ROOT=str(self.root))
        self.stub("systemctl", r"""
            #!/bin/bash
            printf '%s\n' "$*" >> "$RENAME_TEST_ROOT/services.log"
            unit="${@: -1}"
            if [[ "$*" == *LoadState* ]]; then
                echo loaded
            elif [[ "$*" == *ActiveState* ]]; then
                [[ -e "$RENAME_TEST_ROOT/$unit.stopped" ]] && echo inactive || echo active
            elif [[ "$*" == *' stop '* ]]; then
                [[ "$RENAME_TEST_FAIL_STOP" == 1 ]] && exit 1
                touch "$RENAME_TEST_ROOT/$unit.stopped"
            fi
            exit 0
        """)
        self.stub("sudo", r"""
            #!/bin/bash
            case "$1" in
                tee) mkdir -p "$(dirname "$RENAME_TEST_ROOT$2")"; /usr/bin/tee "$RENAME_TEST_ROOT$2" ;;
                chmod) /usr/bin/chmod "$2" "$RENAME_TEST_ROOT$3" ;;
                *) exit 90 ;;
            esac
        """)
        self.stub("python3", r"""
            #!/usr/bin/python3
            import json, os, pathlib, sys
            root = pathlib.Path(os.environ["RENAME_TEST_ROOT"])
            if sys.argv[1] == "-c":
                if "app_identity" in sys.argv[2]:
                    print("processlasso-linux")
            elif sys.argv[1].endswith("migrate-project-name.py"):
                (root / "migration.called").touch()
            else:
                (root / "arguments.json").write_text(json.dumps(sys.argv[1:]))
        """)

    def stub(self, name, contents):
        """Write an executable command fixture with normalized indentation."""
        path = self.bin / name
        path.write_text(textwrap.dedent(contents).lstrip())
        path.chmod(0o755)

    def run_installer(self):
        """Run a fixture installation and capture diagnostic output."""
        return subprocess.run(["bash", str(self.source / "install.sh")],
                              env=self.environment, capture_output=True, text=True)

    def test_failed_active_service_stop_aborts_before_migration(self):
        """A failed active-unit stop leaves all migration and install work pending."""
        self.environment["RENAME_TEST_FAIL_STOP"] = "1"
        result = self.run_installer()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Could not stop processlasso.service", result.stdout)
        self.assertFalse((self.root / "migration.called").exists())
        self.assertFalse((self.root / "usr/local/bin").exists())

    def test_success_stops_all_units_and_keeps_forwarding_aliases(self):
        """All three services stop and old app/game commands retain exact argv."""
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((self.root / "migration.called").exists())
        events = (self.root / "services.log").read_text().splitlines()
        for unit in ("processlasso.service", "process-lasso.service", "processlasso-linux.service"):
            self.assertIn("--user stop " + unit, events)
        installed = self.root / "usr/local/bin"
        for game in (False, True):
            canonical = "processlasso-linux" + ("-game" if game else "")
            canonical_path = installed / canonical
            self.assertTrue(canonical_path.is_file())
            for legacy in ("processlasso", "process-lasso"):
                alias = installed / (legacy + ("-game" if game else ""))
                # Point the generated absolute destination at the isolated fixture.
                contents = alias.read_text().replace("/usr/local/bin/", str(installed) + "/")
                alias.write_text(contents)
                arguments = ["space argument", "$literal", "--minimized"]
                launched = subprocess.run([str(alias), *arguments], env=self.environment,
                                          capture_output=True, text=True)
                self.assertEqual(launched.returncode, 0, launched.stderr)
                recorded = json.loads((self.root / "arguments.json").read_text())
                self.assertEqual(recorded[-len(arguments):], arguments)
                self.assertTrue(recorded[0].endswith("processlasso_linux_game.py" if game else "main.py"))


if __name__ == "__main__":
    unittest.main()
