"""Autofocus regression checks: fake processes, fake KWin, never the live bus."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

import game_focus
import processlasso_linux_game
from test_mfg_game import shared_launch


class WrapperTests(unittest.TestCase):
    def setUp(self):
        """Isolate persisted feature policy for existing focus scenarios (PLL-FLAGS-001)."""
        policy = mock.patch("processlasso_linux_game.feature_enabled", return_value=True)
        policy.start()
        self.addCleanup(policy.stop)

    def test_resolved_policy_and_cli_precedence_preserve_argv(self):
        for ok, saved, flag, expected in (
            (True, True, None, True), (True, False, None, False),
            (True, None, None, False), (True, "true", None, False),
            (False, True, None, False), (True, True, "--no-focus-game", False),
            (True, False, "--focus-game", True),
            (False, True, "--no-focus-game", False),
            (False, False, "--focus-game", False),
        ):
            with self.subTest(ok=ok, saved=saved, flag=flag), \
                    mock.patch.object(processlasso_linux_game, "_request_shared", return_value=shared_launch({"focus_game": saved}) if ok else None), \
                    mock.patch("mfg_game.prepare_launch", return_value=None), \
                    mock.patch.object(processlasso_linux_game, "start_focus_helper") as helper, \
                    mock.patch.object(processlasso_linux_game.os, "execvp") as execute, \
                    mock.patch.dict(os.environ, {}, clear=True):
                processlasso_linux_game.main(([flag] if flag else []) + ["--", "game", "two words"])
                self.assertEqual(helper.call_count, int(expected))
                execute.assert_called_once_with("game", ["game", "two words"])

    def test_conflicting_focus_flags_are_rejected_before_launch(self):
        with mock.patch.object(processlasso_linux_game, "_request_shared") as request:
            with self.assertRaises(SystemExit):
                processlasso_linux_game.main(["--focus-game", "--no-focus-game", "game"])
            request.assert_not_called()

    def launch(self, args, environment, spawn_error=None):
        with mock.patch.dict(os.environ, environment, clear=True), \
                mock.patch.object(processlasso_linux_game, "_request_shared", return_value=shared_launch()), \
                mock.patch("mfg_game.prepare_launch", return_value=None), \
                mock.patch.object(processlasso_linux_game.os, "execvp") as execute, \
                mock.patch.object(game_focus.subprocess, "Popen", side_effect=spawn_error) as spawn:
            processlasso_linux_game.main(args)
        return execute, spawn

    def test_default_off_preserves_argv(self):
        execute, spawn = self.launch(["game", "two words", "--flag"], {})
        execute.assert_called_once_with("game", ["game", "two words", "--flag"])
        spawn.assert_not_called()

    def test_supported_opt_in_detaches_without_changing_game_argv(self):
        execute, spawn = self.launch(["--focus-game", "--", "game", "two words", "--flag"], {
            "XDG_SESSION_TYPE": "wayland", "XDG_CURRENT_DESKTOP": "KDE",
            "PROCESS_LASSO_GAME_SESSION": "old", "SteamAppId": "123",
        })
        execute.assert_called_once_with("game", ["game", "two words", "--flag"])
        command = spawn.call_args.args[0]
        self.assertEqual(command[:2], [game_focus.sys.executable,
                                      str(Path(game_focus.__file__).resolve())])
        self.assertEqual(int(command[2]), os.getpid())
        self.assertEqual(command[-2:], ["--app-id", "123"])
        self.assertNotIn("PROCESS_LASSO_GAME_SESSION", spawn.call_args.kwargs["env"])
        self.assertTrue(spawn.call_args.kwargs["start_new_session"])
        self.assertTrue(spawn.call_args.kwargs["close_fds"])

    def test_unsupported_session_has_no_helper(self):
        for session, desktop in [("x11", "KDE"), ("wayland", "GNOME"), ("", "")]:
            _, spawn = self.launch(["--focus-game", "game"], {
                "XDG_SESSION_TYPE": session, "XDG_CURRENT_DESKTOP": desktop})
            spawn.assert_not_called()

    def test_failed_spawn_still_executes_game(self):
        execute, _ = self.launch(["--focus-game", "game"], {
            "XDG_SESSION_TYPE": "wayland", "XDG_CURRENT_DESKTOP": "KDE"}, OSError("no helper"))
        execute.assert_called_once_with("game", ["game"])

    def test_app_id_validation(self):
        for value in ("0", "-1", "12x", " 123", "", "2;foo"):
            self.assertEqual(game_focus.steam_app_id({"SteamAppId": value}), "")
        self.assertEqual(game_focus.steam_app_id({"SteamAppId": "123"}), "123")


class ProcessTests(unittest.TestCase):
    def process(self, pid, name, created=10):
        process = mock.Mock(pid=pid)
        process.name.return_value = name
        process.create_time.return_value = created
        process.children.return_value = []
        return process

    def test_only_owned_game_processes_excluding_helper_subtree(self):
        root = self.process(1, "python3")
        game = self.process(2, "Game.exe", 12)
        helper = self.process(3, "python3", 11)
        helper_child = self.process(4, "another.exe", 12)
        helper.children.return_value = [helper_child]
        steam = self.process(5, "steam", 11)
        root.children.return_value = [game, helper, helper_child, steam]
        with mock.patch.object(game_focus.psutil, "Process", return_value=root):
            self.assertEqual(game_focus.owned_game_pids(1, 10, 3), [2])

    def test_native_exec_root_can_own_window(self):
        root = self.process(1, "native-game")
        with mock.patch.object(game_focus.psutil, "Process", return_value=root):
            self.assertEqual(game_focus.owned_game_pids(1, 10, 3), [1])

    def test_root_reuse_cancels_before_and_after_traversal(self):
        for identities in ([11], [10, 11]):
            root = self.process(1, "native-game")
            root.create_time.side_effect = identities if len(identities) == 1 else [10, 10, 11]
            with mock.patch.object(game_focus.psutil, "Process", return_value=root):
                with self.assertRaises(ProcessLookupError):
                    game_focus.owned_game_pids(1, 10, 3)


class LifecycleTests(unittest.TestCase):
    def test_unload_failure_is_nonfatal_and_idempotent(self):
        backend = mock.Mock()
        backend.unload.side_effect = RuntimeError("compositor disconnected")
        with tempfile.TemporaryDirectory(prefix="focus-test-", dir="/tmp") as directory:
            attempt = game_focus.FocusAttempt(backend, lambda: [123], directory, "test", "123")
            attempt.poll()
            attempt.close()
            attempt.close()
            self.assertTrue(attempt.done)
            backend.unload.assert_called_once()

    def test_poll_timeout_and_cancel_unload_once_and_remove_script(self):
        for finish in ("timeout", "cancel", "target_error"):
            backend = mock.Mock()
            now = [10]
            targets = mock.Mock(return_value=[123])
            with tempfile.TemporaryDirectory(prefix="focus-test-", dir="/tmp") as directory:
                attempt = game_focus.FocusAttempt(backend, targets, directory, "test", "123", lambda: now[0])
                attempt.poll()
                backend.load.assert_called_once()
                self.assertTrue(attempt.path.exists())
                if finish == "timeout":
                    now[0] = 70
                    attempt.poll()
                elif finish == "target_error":
                    targets.side_effect = ProcessLookupError()
                    attempt.poll()
                else:
                    attempt.close()
                attempt.poll()
                attempt.close()
                backend.unload.assert_called_once()
                self.assertTrue(attempt.done)
            self.assertFalse(Path(directory).exists())

    def test_reload_unloads_old_script_and_load_failure_cleans_up(self):
        backend = mock.Mock()
        with tempfile.TemporaryDirectory(prefix="focus-test-", dir="/tmp") as directory:
            attempt = game_focus.FocusAttempt(backend, lambda: [123], directory, "test", "123")
            attempt.poll()
            attempt.poll()
            self.assertEqual(backend.unload.call_count, 1)
            backend.load.side_effect = RuntimeError("bus failure")
            attempt.poll()
            self.assertTrue(attempt.done)
            self.assertEqual(backend.unload.call_count, 3)


class TransportTests(unittest.TestCase):
    def test_run_cleans_transport_on_success_timeout_cancel_and_bus_error(self):
        # Patch sessionBus itself: this test cannot connect to the user's compositor.
        from PyQt6 import QtCore, QtDBus
        for outcome in ("focused", "timeout", "cancel", "bus_error"):
            with self.subTest(outcome=outcome):
                bus, app, timer = mock.Mock(), mock.Mock(), mock.Mock()
                messages, receiver, handlers = [], [], {}
                bus.isConnected.return_value = True
                bus.registerService.return_value = True
                def register(path, obj, flags):
                    receiver.append(obj)
                    return True
                bus.registerObject.side_effect = register
                def call(message, mode, timeout):
                    self.assertEqual(timeout, 250)
                    messages.append(message)
                    response = mock.Mock()
                    failed = outcome == "bus_error" and message.member() == "run"
                    response.type.return_value = (QtDBus.QDBusMessage.MessageType.ErrorMessage
                        if failed else QtDBus.QDBusMessage.MessageType.ReplyMessage)
                    response.arguments.return_value = [7] if message.member() == "loadScript" else []
                    return response
                bus.call.side_effect = call
                now = [100]
                def execute():
                    if outcome == "focused":
                        metadata = receiver[0].metaObject()
                        self.assertEqual(metadata.classInfo(0).value(), "org.processlasso_linux.LaunchFocus")
                        receiver[0].focused()
                    elif outcome == "timeout":
                        now[0] = 160
                        timer.timeout.connect.call_args.args[0]()
                    elif outcome == "cancel":
                        handlers[game_focus.signal.SIGTERM](None, None)
                app.exec.side_effect = execute
                def register_signal(signum, handler):
                    handlers[signum] = handler
                    return game_focus.signal.SIG_DFL
                real_attempt = game_focus.FocusAttempt
                def attempt(*args):
                    return real_attempt(*args, clock=lambda: now[0])
                with mock.patch.object(QtDBus.QDBusConnection, "sessionBus", return_value=bus), \
                        mock.patch.object(QtCore, "QCoreApplication", return_value=app), \
                        mock.patch.object(QtCore, "QTimer", return_value=timer), \
                        mock.patch.object(game_focus, "owned_game_pids", return_value=[123]), \
                        mock.patch.object(game_focus, "FocusAttempt", side_effect=attempt), \
                        mock.patch.object(game_focus.signal, "signal", side_effect=register_signal):
                    game_focus.run(123, 10, "456")
                self.assertEqual([message.member() for message in messages],
                                 ["loadScript", "run", "unloadScript"])
                self.assertEqual(messages[1].path(), "/Scripting/Script7")
                self.assertEqual(messages[1].interface(), "org.kde.kwin.Script")
                self.assertFalse(Path(messages[0].arguments()[0]).exists())
                bus.unregisterObject.assert_called_once_with("/Focus")
                bus.unregisterService.assert_called_once()
                app.quit.assert_called_once()
                timer.stop.assert_called_once()


@unittest.skipUnless(shutil.which("node"), "node required to execute KWin matching script")
class WindowTests(unittest.TestCase):
    def window(self, pid=123, cls="steam_app_456", **overrides):
        window = dict(pid=pid, resourceClass=cls, normalWindow=True, wantsInput=True,
                      dialog=False, splash=False, modal=False, transient=False,
                      specialWindow=False, minimized=False, hidden=False, deleted=False, opacity=1)
        window.update(overrides)
        return window

    def evaluate(self, windows):
        setup = """
        const windows = %s;
        let active = null, activations = 0, callbacks = 0;
        const workspace = {windowList: () => windows,
            get activeWindow() { return active; },
            set activeWindow(w) { active = w; activations++; }};
        function callDBus() { callbacks++; }
        """ % json.dumps(windows)
        script = game_focus.focus_script([123], "456", "org.test.Focus")
        output = subprocess.run(["node", "-e", setup + script + script +
            "console.log(JSON.stringify({active, activations, callbacks}));"],
            check=True, capture_output=True, text=True).stdout
        return json.loads(output)

    def test_correct_owned_window_and_exactly_one_activation(self):
        windows = [self.window(pid=999), self.window(cls="steam"),
                   self.window(cls="steam_app_999"), self.window()]
        result = self.evaluate(windows)
        self.assertEqual(result["active"], windows[-1])
        self.assertEqual(result["activations"], 1)

    def test_dialog_splash_hidden_and_unfocusable_excluded(self):
        for property, value in [("dialog", True), ("splash", True), ("modal", True),
                ("transient", True), ("normalWindow", False), ("hidden", True),
                ("minimized", True), ("wantsInput", False), ("specialWindow", True),
                ("deleted", True), ("opacity", 0)]:
            with self.subTest(property=property):
                result = self.evaluate([self.window(**{property: value})])
                self.assertIsNone(result["active"])
                self.assertEqual(result["callbacks"], 0)

    def test_matching_class_never_overrides_process_ownership(self):
        self.assertIsNone(self.evaluate([self.window(pid=999)])["active"])


if __name__ == "__main__":
    unittest.main()
