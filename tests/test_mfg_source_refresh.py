"""PLL-MAIN-001: check pinned preparation and opt-in refresh with local Git remotes."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


SOURCE_ROOT = Path(__file__).resolve().parents[1]


class MfgLauncherDeployTests(unittest.TestCase):
    def test_incremental_update_installs_the_launchers_new_dependencies(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="mfg-launcher-test-")))
        project, home = base / "project", base / "home"
        install_dir = home / ".local" / "share" / "processlasso-linux"
        install_dir.mkdir(parents=True)
        (project / "scripts").mkdir(parents=True)
        (project / "gui").mkdir()
        for source in SOURCE_ROOT.glob("*.py"):
            shutil.copyfile(source, project / source.name)
            if source.name not in {"daemon_client.py", "daemon_launch.py", "processlasso_linux_game.py"}:
                shutil.copyfile(source, install_dir / source.name)
        for name in ("mfg_dialog.py", "game_mode_tab.py"):
            shutil.copyfile(SOURCE_ROOT / "gui" / name, project / "gui" / name)
        script = project / "scripts" / "install-mfg.sh"
        shutil.copyfile(SOURCE_ROOT / "scripts" / script.name, script)
        (script.parent / "prepare-mfg-source.sh").write_text("exit 0\n")
        env = dict(os.environ, HOME=str(home), XDG_DATA_HOME=str(home / ".local" / "share"), PYTHONPATH="")
        updated = subprocess.run(["bash", str(script)], cwd=home, env=env, text=True, capture_output=True)
        self.assertEqual(updated.returncode, 0, updated.stdout + updated.stderr)
        result = subprocess.run(["/usr/bin/python3", "-I", "-c",
                                 "import sys; sys.path.insert(0, sys.argv[1]); import processlasso_linux_game",
                                 str(install_dir)], cwd=home, env=env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)


class MfgSourceRefreshTests(unittest.TestCase):
    """Use disposable Git repositories; refresh must preserve local source edits."""

    def setUp(self):
        """Create a bare upstream and an uninitialized project clone in /tmp."""
        self.temporary = tempfile.TemporaryDirectory(prefix="mfg-source-test-", dir="/tmp")
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
                        GIT_ALLOW_PROTOCOL="file", GIT_TERMINAL_PROMPT="0")
        self.remote = self.base / "upstream.git"
        self.upstream = self.base / "upstream"
        self.git(self.base, "init", "--bare", str(self.remote))
        self.git(self.base, "init", "-b", "main", str(self.upstream))
        (self.upstream / "source.txt").write_text("first\n")
        self.git(self.upstream, "add", ".")
        self.git(self.upstream, "commit", "-m", "first")
        self.git(self.upstream, "remote", "add", "origin", str(self.remote))
        self.git(self.upstream, "push", "origin", "main")
        self.git(self.remote, "symbolic-ref", "HEAD", "refs/heads/main")
        self.initial = self.git(self.upstream, "rev-parse", "HEAD").stdout.strip()
        seed = self.base / "seed"
        self.git(self.base, "init", "-b", "main", str(seed))
        self.git(seed, "submodule", "add", str(self.remote), "vendor/mfg-unlocker")
        self.git(seed, "commit", "-am", "submodule")
        self.project = self.base / "project"
        self.git(self.base, "clone", str(seed), str(self.project))
        (self.project / "scripts").mkdir()
        for name in ("refresh-mfg-source.sh", "prepare-mfg-source.sh", "prepare-build.sh"):
            shutil.copyfile(SOURCE_ROOT / "scripts" / name, self.project / "scripts" / name)
        self.submodule = self.project / "vendor/mfg-unlocker"

    def git(self, directory, *arguments):
        """Run fixture Git with explicit identity and local-only transport."""
        return subprocess.run(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
             "-C", str(directory), *arguments], env=self.env, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)

    def refresh(self, *, success=True, prepare=False):
        """Run the source entry from an unrelated directory and assert its outcome."""
        script = "prepare-build.sh" if prepare else "refresh-mfg-source.sh"
        result = subprocess.run(["bash", str(self.project / "scripts" / script)],
                                cwd=self.base, env=self.env, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if success:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def advance(self, branch="main"):
        """Publish a new source commit on the selected upstream branch."""
        self.git(self.upstream, "checkout", "-B", branch)
        (self.upstream / "source.txt").write_text("updated " + branch + "\n")
        self.git(self.upstream, "commit", "-am", "advance")
        self.git(self.upstream, "push", "origin", branch)
        return self.git(self.upstream, "rev-parse", "HEAD").stdout.strip()

    def test_initializes_and_prepares_from_unrelated_directory(self):
        """Source preparation initializes the declared gitlink and reports its SHA."""
        result = self.refresh(prepare=True)
        self.assertIn(self.initial, result.stdout)
        self.assertEqual(self.git(self.submodule, "rev-parse", "HEAD").stdout.strip(), self.initial)
        self.assertEqual(self.git(self.submodule, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), "HEAD")

    def test_default_keeps_pin_when_upstream_advances(self):
        """Default preparation initializes the recorded gitlink despite a newer HEAD."""
        advanced = self.advance()
        self.assertIn(self.initial, self.refresh(prepare=True).stdout)
        self.assertEqual(self.git(self.submodule, "rev-parse", "HEAD").stdout.strip(), self.initial)
        self.assertIn(advanced, self.refresh().stdout)
        self.assertIn(self.initial, self.refresh(prepare=True).stdout)

    def test_initialized_default_works_offline(self):
        """An available gitlink is prepared without contacting an unavailable origin."""
        self.refresh(prepare=True)
        self.git(self.submodule, "remote", "set-url", "origin", str(self.base / "missing.git"))
        self.assertIn(self.initial, self.refresh(prepare=True).stdout)

    def test_refreshes_actual_remote_default_and_repeats(self):
        """A changed remote HEAD wins over the clone's obsolete origin/HEAD."""
        self.refresh()
        target = self.advance("next")
        self.git(self.remote, "symbolic-ref", "HEAD", "refs/heads/next")
        self.assertIn(target, self.refresh().stdout)
        self.assertIn(target, self.refresh().stdout)
        self.assertEqual(self.git(self.submodule, "rev-parse", "HEAD").stdout.strip(), target)

    def test_refuses_tracked_staged_and_untracked_edits(self):
        """Tracked, staged, and untracked edits survive preparation refusal."""
        self.refresh()
        self.advance()
        source = self.submodule / "source.txt"
        source.write_text("captain edit\n")
        for prepare in (False, True):
            self.assertIn("local changes", self.refresh(success=False, prepare=prepare).stderr)
        self.git(self.submodule, "add", "source.txt")
        for prepare in (False, True):
            self.assertIn("local changes", self.refresh(success=False, prepare=prepare).stderr)
        self.assertEqual(source.read_text(), "captain edit\n")
        self.git(self.submodule, "reset", "--hard", "HEAD")
        extra = self.submodule / "untracked.txt"
        extra.write_text("preserve\n")
        for prepare in (False, True):
            self.assertIn("local changes", self.refresh(success=False, prepare=prepare).stderr)
        self.assertEqual(extra.read_text(), "preserve\n")
        self.assertEqual(self.git(self.submodule, "rev-parse", "HEAD").stdout.strip(), self.initial)

    def test_refuses_ignored_local_files(self):
        """Ignored files are protected because Git checkout can overwrite them."""
        self.refresh()
        git_dir = self.git(self.submodule, "rev-parse", "--absolute-git-dir").stdout.strip()
        (Path(git_dir) / "info/exclude").write_text("ignored.txt\n")
        ignored = self.submodule / "ignored.txt"
        ignored.write_text("preserve\n")
        for prepare in (False, True):
            self.assertIn("local changes", self.refresh(success=False, prepare=prepare).stderr)
        self.assertEqual(ignored.read_text(), "preserve\n")

    def installer_fixture(self):
        """Stub external effects and force refresh failure for deployment checks."""
        shutil.copyfile(SOURCE_ROOT / "install.sh", self.project / "install.sh")
        shutil.copyfile(SOURCE_ROOT / "scripts/install-mfg.sh", self.project / "scripts/install-mfg.sh")
        marker = self.base / "refresh-called"
        effects = self.base / "effects-called"
        home = self.base / "home"
        home.mkdir()
        commands = self.base / "commands"
        commands.mkdir()
        for name in ("sudo", "systemctl", "rm"):
            command = commands / name
            command.write_text('#!/bin/bash\nprintf "effect\\n" >> "$EFFECT_MARKER"\n')
            command.chmod(0o755)
        (self.project / "scripts/prepare-mfg-source.sh").write_text(
            '#!/bin/bash\nprintf "refresh\\n" > "$REFRESH_MARKER"\nexit 73\n')
        return dict(self.env, HOME=str(home), PATH=str(commands) + os.pathsep + os.environ["PATH"],
                    REFRESH_MARKER=str(marker), EFFECT_MARKER=str(effects))

    def test_installers_fail_before_deployment_side_effects(self):
        """Both deployment paths stop on source-preparation failure before copying."""
        env = self.installer_fixture()
        for script in ("install.sh", "scripts/install-mfg.sh"):
            with self.subTest(script=script):
                marker = Path(env["REFRESH_MARKER"])
                marker.unlink(missing_ok=True)
                result = subprocess.run(["bash", str(self.project / script)], cwd=self.base,
                                        env=env, text=True, capture_output=True)
                self.assertEqual(result.returncode, 73, result.stdout + result.stderr)
                self.assertTrue(marker.exists())
                self.assertFalse(Path(env["EFFECT_MARKER"]).exists())
                self.assertEqual(list(Path(env["HOME"]).iterdir()), [])

    def test_uninstall_bypasses_refresh(self):
        """Uninstall bypasses source preparation; external operations are stubbed."""
        env = self.installer_fixture()
        result = subprocess.run(["bash", str(self.project / "install.sh"), "--uninstall"],
                                cwd=self.base, env=env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(Path(env["REFRESH_MARKER"]).exists())
        self.assertTrue(Path(env["EFFECT_MARKER"]).exists())

    def test_failed_fetch_keeps_checkout_and_fails_closed(self):
        """An unreachable origin cannot silently reuse a previously fetched SHA."""
        self.refresh()
        advanced = self.advance()
        self.refresh()
        self.git(self.submodule, "remote", "set-url", "origin", str(self.base / "missing.git"))
        self.refresh(success=False)
        self.assertEqual(self.git(self.submodule, "rev-parse", "HEAD").stdout.strip(), advanced)

    def test_uninitialized_local_files_survive(self):
        """Files without submodule Git metadata prevent initialization."""
        source = self.submodule / "local.txt"
        source.write_text("preserve\n")
        for prepare in (False, True):
            self.assertIn("contains local files", self.refresh(success=False, prepare=prepare).stderr)
        self.assertEqual(source.read_text(), "preserve\n")

    def test_refuses_parent_worktree_resolution(self):
        """Git metadata resolving to the parent fails before status or fetch."""
        self.refresh()
        self.git(self.submodule, "config", "core.worktree", str(self.project))
        self.assertIn("not its own Git worktree", self.refresh(success=False).stderr)

    def test_requires_declared_tracked_submodule(self):
        """Both the declaration and gitlink are required before initialization."""
        modules = self.project / ".gitmodules"
        original = modules.read_text()
        modules.write_text(original.replace("path = vendor/mfg-unlocker", "path = vendor/other"))
        self.assertIn("missing MFG submodule declaration", self.refresh(success=False).stderr)
        modules.write_text(original)
        self.git(self.project, "rm", "--cached", "vendor/mfg-unlocker")
        self.assertIn("not a tracked Git submodule", self.refresh(success=False).stderr)


if __name__ == "__main__":
    unittest.main()
