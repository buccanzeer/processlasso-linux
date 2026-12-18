"""Desktop dispatch and revisioned drafts for PLL-STATUS-001."""

import os
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QObject, QPoint, Qt, pyqtSignal
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QInputDialog, QMenu, QMessageBox, QSystemTrayIcon

from daemon_client import (
    DaemonGame, DaemonHardware, DaemonPolicy, DaemonProcess, DaemonScheduler, LaunchNice, RuntimeSnapshot,
    DaemonThread, SettingsConflict, SettingsSnapshot, ThreadSnapshot,
)
from gui.daemon_window import DaemonWindow
from gui.process_tree import _owner_name
from gui.dialogs import IoNiceDialog
import main


class FakeBridge(QObject):
    account_settings_received = pyqtSignal(object)
    account_settings_result = pyqtSignal(object)
    account_status_changed = pyqtSignal(str)
    settings_received = pyqtSignal(object)
    runtime_received = pyqtSignal(object)
    threads_received = pyqtSignal(object, object)
    status_changed = pyqtSignal(str)
    settings_result = pyqtSignal(object)
    process_rules_result = pyqtSignal(object)
    process_signal_result = pyqtSignal(object)
    process_nice_result = pyqtSignal(object)
    process_control_result = pyqtSignal(object)

    def __init__(self):
        super().__init__()
        self.stopped = False
        self.requests = []
        self.thread_targets = {}
        self.account_requests = []
        self.process_requests = []
        self.nice_requests = []
        self.control_requests = []

    def refresh_threads(self, targets):
        self.thread_targets = targets

    def start(self):
        self.status_changed.emit("connected")
        self.account_status_changed.emit("connected")

    def stop(self):
        self.stopped = True

    def submit_process_signal(self, instance, process, signal):
        self.process_requests.append((instance, process, signal))
        return True

    def submit_process_nice(self, instance, process, nice):
        self.nice_requests.append((instance, process, nice))
        return True

    def submit_process_affinity(self, instance, process, cpulist):
        self.control_requests.append((instance, process, cpulist))
        return True

    def submit_process_ionice(self, instance, process, io_class, level):
        self.control_requests.append((instance, process, io_class, level))
        return True

    def submit_account_settings(self, revision, changes):
        """Capture independent account patches (PLL-ACCOUNT)."""
        self.account_requests.append((revision, changes))
        return True

    def submit_settings(self, revision, changes):
        self.requests.append((revision, changes))
        return True


class DaemonWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.bridge = FakeBridge()
        self.window = DaemonWindow(bridge=self.bridge)
        self.addCleanup(self.window.close)
        self.editor = self.window.settings

    def test_games_tab_keeps_sessions_and_account_editor_together(self):
        tabs = self.window.centralWidget().layout().itemAt(1).widget()
        self.assertEqual([tabs.tabText(i) for i in range(tabs.count())],
                         ["Processes", "Games", "ProBalance", "Settings"])
        tabs.setCurrentWidget(self.window.games_page)
        self.assertTrue(self.window.games_page.isAncestorOf(self.window.games))
        self.assertTrue(self.window.games_page.isAncestorOf(self.window.account_settings))
        self.assertTrue(self.window.games.isVisible())
        self.assertTrue(self.window.account_settings.isVisible())

        self.bridge.account_settings_received.emit(SettingsSnapshot(1, {"game_mode": {}}))
        wrappers = self.window.account_settings.forms.sections["game_mode"].fields["wrappers"].input
        wrappers.setPlainText("game-wrapper")
        self.bridge.runtime_received.emit(RuntimeSnapshot("daemon", 1, 1, (), games=(
            DaemonGame("session", 1000, 54, "Test Game"),
        ), games_verified=True))
        self.assertEqual(self.window.games.rowCount(), 1)
        self.assertEqual(wrappers.toPlainText(), "game-wrapper")
        self.assertTrue(self.window.account_settings.forms.dirty)

    def test_settings_and_probalance_share_one_draft_across_top_level_tabs(self):
        tabs = self.window.centralWidget().layout().itemAt(1).widget()
        probalance = self.editor.probalance_page
        probalance_view = self.editor.forms.probalance_view
        self.assertEqual(tabs.tabText(tabs.indexOf(probalance)), "ProBalance")
        self.assertEqual(tabs.tabText(tabs.indexOf(self.editor)), "Settings")
        self.assertFalse(probalance_view.isEnabled())
        self.assertFalse(self.editor.forms.isEnabled())

        initial = {"probalance": {"consecutive_seconds": 3}, "monitor": {"interval_ms": 1000},
                   "game_mode": {"ccd_preference": "cache"}}
        self.bridge.settings_received.emit(SettingsSnapshot(1, initial))
        sections = self.editor.forms.sections
        self.assertTrue(probalance.isAncestorOf(sections["probalance"]))
        self.assertTrue(self.editor.isAncestorOf(sections["game_mode"]))
        self.assertTrue(self.editor.isAncestorOf(sections["monitor"]))
        tabs.setCurrentWidget(probalance)
        self.assertTrue(probalance_view.isVisible())
        qualification = sections["probalance"].fields["consecutive_seconds"].input
        interval = sections["monitor"].fields["interval_ms"].input

        interval.setText("750")
        qualification.setText("invalid")
        self.editor.save.click()
        self.assertEqual(self.bridge.requests, [])
        self.assertTrue(probalance.message.text())
        self.assertEqual(probalance.message.text(), self.editor.message.text())
        qualification.setText("5")
        probalance.save.click()
        self.assertEqual(self.bridge.requests, [(1, {
            "monitor": {"interval_ms": 750}, "probalance": {"consecutive_seconds": 5},
        })])
        self.assertFalse(self.editor.forms.isEnabled())
        self.assertFalse(probalance_view.isEnabled())
        self.assertFalse(self.editor.save.isEnabled())
        self.assertFalse(probalance.save.isEnabled())

        remote = SettingsSnapshot(2, {**initial, "monitor": {"interval_ms": 2000}})
        self.bridge.settings_result.emit(SettingsConflict(remote))
        self.assertEqual(interval.text(), "750")
        self.assertEqual(qualification.text(), "5")
        self.assertTrue(self.editor.forms.isEnabled())
        self.assertTrue(probalance_view.isEnabled())
        self.assertEqual(probalance.message.text(), self.editor.message.text())
        self.assertEqual(probalance.revision.text(), self.editor.revision.text())
        probalance.reload.click()
        self.assertIs(self.editor.forms.probalance_view, probalance_view)
        self.assertEqual(self.editor.forms.collect(), remote.settings)
        self.assertFalse(self.editor.forms.dirty)

    def test_account_draft_revision_environment_and_reply_are_independent(self):
        """Shared commits cannot overwrite account environments or edits (PLL-ACCOUNT)."""
        account = self.window.account_settings
        self.bridge.settings_received.emit(SettingsSnapshot(2, {"game_mode": {"ccd_preference": "cache"}}))
        self.bridge.account_settings_received.emit(SettingsSnapshot(8, {"game_mode": {
            "environment": ["PLAYER=one"], "games": [{"id": "game", "name": "Game",
            "environment": ["PLAYER=two"]}]}}))
        account.forms.sections["game_mode"].fields["environment"].input.setPlainText("PLAYER=three")
        self.bridge.settings_received.emit(SettingsSnapshot(3, {"game_mode": {"ccd_preference": "frequency"}}))
        account.save.click()
        self.assertEqual(self.bridge.requests, [])
        revision, changes = self.bridge.account_requests[0]
        self.assertEqual(revision, 8)
        self.assertEqual(changes["game_mode"]["environment"], ["PLAYER=three"])
        self.assertEqual(changes["game_mode"]["games"][0]["environment"], ["PLAYER=two"])
        self.bridge.settings_result.emit(SettingsSnapshot(4, {"game_mode": {"ccd_preference": "cache"}}))
        self.assertTrue(account._saving)
        self.bridge.account_settings_result.emit(SettingsConflict(SettingsSnapshot(9, {"game_mode": {}})))
        self.assertFalse(account._saving)
        self.assertEqual(account.forms.sections["game_mode"].fields["environment"].input.toPlainText(),
                         "PLAYER=three")
        self.assertEqual(self.editor._base.revision, 4)
        self.assertEqual(account._base.revision, 8)
        self.assertNotIn("ccd_preference", account.forms.sections["game_mode"].fields)
        self.assertIsNone(self.editor.forms.games)
        self.assertEqual(set(self.editor.forms.sections["game_mode"].fields), {"ccd_preference"})

    def test_remote_save_and_conflict_preserve_original_draft(self):
        initial = SettingsSnapshot(1, {"monitor": {"interval_ms": 1000, "future": 8}, "scheduler": {}})
        remote = SettingsSnapshot(2, {"monitor": {"interval_ms": 1500}, "scheduler": {}})
        self.bridge.settings_received.emit(initial)
        interval = self.editor.forms.sections["monitor"].fields["interval_ms"].input
        interval.setText("700")
        self.bridge.settings_received.emit(remote)
        self.editor.save.click()
        self.assertEqual(self.bridge.requests, [(1, {"monitor": {"interval_ms": 700, "future": 8}})])
        self.assertFalse(self.editor.forms.isEnabled())
        self.bridge.settings_result.emit(SettingsConflict(remote))
        self.assertEqual(interval.text(), "700")
        self.assertTrue(self.editor.forms.isEnabled())
        self.assertIn("revision 2", self.editor.revision.text())
        self.editor.reload.click()
        self.assertEqual(self.editor.forms.collect()["monitor"]["interval_ms"], 1500)
        self.assertFalse(self.editor.save.isEnabled())

    def test_late_edit_reply_cannot_replace_newer_snapshot(self):
        self.bridge.settings_received.emit(SettingsSnapshot(1, {"scheduler": {"normal_preference": "frequency"}}))
        preference = self.editor.forms.sections["scheduler"].fields["normal_preference"].choice
        preference.setCurrentIndex(preference.findData("cache"))
        self.editor.save.click()
        self.bridge.settings_received.emit(
            SettingsSnapshot(3, {"scheduler": {"normal_preference": "frequency"}})
        )
        self.bridge.settings_result.emit(
            SettingsSnapshot(2, {"scheduler": {"normal_preference": "cache"}})
        )
        self.assertEqual(self.editor.forms.collect()["scheduler"]["normal_preference"], "frequency")
        self.assertEqual(self.editor.revision.text(), "Saved revision 3")

    def test_disconnect_preserves_draft_and_marks_readings_stale(self):
        self.bridge.settings_received.emit(SettingsSnapshot(1, {"monitor": {"interval_ms": 1000}}))
        interval = self.editor.forms.sections["monitor"].fields["interval_ms"].input
        interval.setText("700")
        self.bridge.status_changed.emit("disconnected")
        self.assertEqual(interval.text(), "700")
        self.assertFalse(self.editor.save.isEnabled())
        self.assertIn("out of date", self.window.connection_status.text())
        self.bridge.status_changed.emit("connected")
        self.assertTrue(self.editor.save.isEnabled())
        self.window.close()
        self.assertTrue(self.bridge.stopped)

    def process_cells(self, row):
        table = self.window.processes
        return {table.headerItem().text(col).replace("\n", " "): table.topLevelItem(row).data(col, 0)
                for col in range(table.columnCount())}

    def test_process_columns_separate_defaults_and_report_restoration(self):
        process = DaemonProcess(
            54, 430, 2, "test", (1000,) * 4, -3, 0, 0.0,
            planned_policy=DaemonPolicy("default", "0-3", None, None),
            always_nice=LaunchNice("absolute", 0), probalance_status="restoring",
            current_ionice=(2, 4), always_ionice=(3, None),
        )
        self.bridge.runtime_received.emit(RuntimeSnapshot("daemon", 1, 5, (process,)))
        row = self.process_cells(0)
        self.assertEqual(row["Affinity Current"], "—")
        self.assertEqual(row["Affinity Always"], "—")
        self.assertEqual(row["Nice Current"], -3)
        self.assertEqual(row["Nice Always"], 0)
        self.assertEqual(row["I/O Priority Current"], "2/4")
        self.assertEqual(row["I/O Priority Always"], "3/0")
        self.assertEqual(row["Status"], "⏸ Throttled")

    def test_process_column_order_puts_status_last_and_metrics_after_owner(self):
        table = self.window.processes
        self.assertEqual(
            [table.headerItem().text(col).replace("\n", " ")
             for col in range(table.columnCount())],
            ["PID", "Process", "Owner", "CPU %", "RAM MiB", "GPU %", "GPU memory MiB",
             "Affinity Current", "Affinity Always", "Nice Current", "Nice Always",
             "I/O Priority Current", "I/O Priority Always", "Status"],
        )

    def test_affinity_column_reports_the_group_and_flags_thread_variation(self):
        server = DaemonProcess(
            54, 430, 2, "server", (1000, 1000, 1000, 1000), 5, 2**21, 0.0,
            current_affinity="0-31", affinity_variants=4,
        )
        plain = DaemonProcess(
            55, 431, 2, "plain", (1000, 1000, 1000, 1000), 0, 0, 0.0, current_affinity="0-3")
        self.bridge.runtime_received.emit(RuntimeSnapshot("daemon", 1, 5, (server, plain)))
        table = self.window.processes
        rows = {}
        for index in range(table.topLevelItemCount()):
            item = table.topLevelItem(index)
            assert item is not None
            rows[item.text(1)] = item
        self.assertEqual(rows["server"].data(7, Qt.ItemDataRole.DisplayRole), "0-31")
        self.assertIn("4 different CPU sets", rows["server"].toolTip(7))
        self.assertIn("expand the row", rows["server"].toolTip(7))
        self.assertEqual(rows["plain"].data(7, Qt.ItemDataRole.DisplayRole), "0-3")
        self.assertNotIn("different CPU sets", rows["plain"].toolTip(7))
        self.assertIn("process and all its threads", rows["plain"].toolTip(7))

    def test_renders_daemon_frames_and_resets_cpu_on_restart(self):
        process = DaemonProcess(
            54, 430, 2, "test", (1000,) * 4, 5, 2**21, 65.5, 0.0,
            probalance_status="throttled", current_affinity="0-7", always_affinity="2-5",
            always_nice=LaunchNice("offset", 2, -8, 15), in_game=True,
        )
        game = DaemonGame("session", 1000, 54, "Test Game")
        self.bridge.runtime_received.emit(RuntimeSnapshot(
            "first", 1, 5, (process,), DaemonHardware((1.0, None), None, None), (game,),
            True, DaemonScheduler("applied", 5, "cache"),
        ))
        row = self.process_cells(0)
        self.assertEqual(row["PID"], 54)
        self.assertEqual(row["GPU %"], 0.0)
        self.assertEqual(row["GPU memory MiB"], "—")
        self.assertEqual(row["Affinity Current"], "0-7")
        self.assertEqual(row["Affinity Always"], "2-5")
        self.assertEqual(row["Nice Current"], 5)
        self.assertEqual(row["Nice Always"], "+2 [-8, 15]")
        self.assertEqual(row["Status"], "🔥 Game · ⏸ Throttled")
        self.assertNotIn("Planned policy", row)
        self.assertNotIn("ProBalance", row)
        self.assertEqual(self.window.games.item(0, 0).text(), "Test Game")
        self.assertIn("cache", self.window.games_page.scheduler_status.text())
        self.assertEqual(self.window.cpu._history, [(1.0, None)])
        self.bridge.runtime_received.emit(RuntimeSnapshot(
            "second", 1, 5, None, DaemonHardware((4.0,), None, None),
        ))
        self.assertEqual(self.window.processes.topLevelItemCount(), 0)
        self.assertIn("unavailable", self.window.process_status.text())
        self.assertEqual(self.window.cpu._history, [(4.0,)])

    def test_process_owners_and_root_filter_use_the_latest_sample(self):
        root = DaemonProcess(1, 10, 0, "systemd", (0,) * 4, 0, 0, 0.0)
        # A process with a non-root real UID remains visible, even if its effective UID is root.
        player = DaemonProcess(15, 100, 1, "game", (42001, 0, 0, 0), 0, 0, 0.0)
        unknown = DaemonProcess(33, 120, 1, "worker", (42002,) * 4, 0, 0, 0.0)

        def get_user(uid):
            if uid == 42002:
                raise KeyError(uid)
            return mock.Mock(pw_name={0: "root", 42001: "player"}[uid])

        def owners_by_pid():
            table = self.window.processes
            return {int(table.topLevelItem(row).text(0)): table.topLevelItem(row).text(2)
                    for row in range(table.topLevelItemCount())}

        _owner_name.cache_clear()
        self.addCleanup(_owner_name.cache_clear)
        with mock.patch("gui.process_tree.pwd.getpwuid", side_effect=get_user):
            self.assertTrue(self.window.hide_root.isChecked())
            self.bridge.runtime_received.emit(RuntimeSnapshot(
                "daemon", 1, 5, (root, player, unknown), DaemonHardware((4.0,), None, None),
            ))
            self.assertEqual(self.window.processes.headerItem().text(2), "Owner")
            self.assertEqual(owners_by_pid(), {15: "player", 33: "42002"})
            self.assertEqual(self.window.process_status.text(), "2 of 3 processes")

            self.window.hide_root.setChecked(False)
            self.assertEqual(owners_by_pid(), {1: "root", 15: "player", 33: "42002"})
            self.assertEqual(self.window.cpu._history, [(4.0,)])
            self.bridge.runtime_received.emit(RuntimeSnapshot("daemon", 2, 5, (root,)))
            self.assertEqual(owners_by_pid(), {1: "root"})

            self.window.hide_root.setChecked(True)
            self.assertEqual(owners_by_pid(), {})
            self.assertEqual(self.window.process_status.text(), "0 of 1 processes")

    def test_expand_threads_and_preserve_group_selection_and_sorting(self):
        tree = self.window.processes
        p = DaemonProcess(54, 430, 2, "worker", (1000,) * 4, 5, 64, 25.0)
        other = DaemonProcess(70, 430, 2, "game", (1000,) * 4, 0, 64, 1.0)
        self.bridge.runtime_received.emit(RuntimeSnapshot("d", 1, 1, (p, other)))
        self.assertFalse(self.bridge.thread_targets)
        parent = tree.topLevelItem(0)
        assert parent is not None
        pos = QPoint(130, tree.visualItemRect(parent).center().y())
        QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=pos)
        QTest.mouseDClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=pos)
        self.assertTrue(parent.isExpanded())
        token, = self.bridge.thread_targets
        self.assertEqual(self.bridge.thread_targets[token], ("d", 54, 430))
        tree.hide()
        self.assertFalse(self.bridge.thread_targets)
        tree.show()
        self.assertIn(token, self.bridge.thread_targets)

        def sample(at, start, cpu):
            self.bridge.threads_received.emit(token, ThreadSnapshot(at, (
                DaemonThread(54, 430, "main", 0, 5, "0-7", None),
                DaemonThread(67, start, "render", cpu, -3, "4-7", (2, 4)),
            ), True))

        sample(10, 500, 0.5)
        self.assertEqual(parent.childCount(), 2)
        child = parent.child(1)
        self.assertEqual(child.text(1), "render")
        self.assertEqual(child.text(3), "—")
        self.assertEqual(child.text(7), "4-7")
        self.assertEqual(child.data(9, 0), -3)
        self.assertEqual(child.data(11, 0), "2/4")
        self.assertEqual(child.data(12, 0), "")
        self.assertEqual(child.text(13), "Thread")
        # A thread whose I/O priority could not be read shows the dash, not a fake class.
        main_row = parent.child(0)
        assert main_row is not None
        self.assertEqual(main_row.data(11, 0), "—")
        tree.setCurrentItem(child)
        tree.sortItems(1, Qt.SortOrder.AscendingOrder)
        self.bridge.runtime_received.emit(RuntimeSnapshot("d", 2, 1, (other, p)))
        sample(12, 500, 1.0)
        self.assertIs(tree.topLevelItem(1), parent)
        self.assertTrue(parent.isExpanded())
        self.assertIs(tree.currentItem(), child)
        self.assertEqual(child.data(3, 0), 25.0)
        self.assertEqual(self.window.process_status.text(), "2 processes")
        sample(13, 501, 1.5)
        self.assertEqual(parent.child(1).text(3), "—")
        self.bridge.threads_received.emit(token, ThreadSnapshot(14, (
            DaemonThread(54, 430, "main", 0, 5, "0-7", None),
        ), True))
        self.assertEqual(parent.childCount(), 1)
        # Even the main thread, whose TID equals its parent's PID, has no process menu.
        with mock.patch.object(self.window, "_own_uid", 1000), mock.patch.object(QMenu, "exec") as menu:
            point = tree.visualItemRect(parent.child(0)).center()
            self.assertIs(tree.itemAt(point), parent.child(0))
            self.window._process_menu(point)
            menu.assert_not_called()

    def test_thread_replies_expire_on_collapse_reuse_restart_and_filter(self):
        tree = self.window.processes
        self.window.hide_root.setChecked(False)

        def refresh(instance, start):
            p = DaemonProcess(10, start, 1, "group", (0,) * 4, 1, 100, 5.0)
            self.bridge.runtime_received.emit(RuntimeSnapshot(instance, 1, 1, (p,)))
            return tree.topLevelItem(0)

        parent = refresh("first", 30)
        parent.setExpanded(True)
        old, = self.bridge.thread_targets
        parent.setExpanded(False)
        self.assertFalse(self.bridge.thread_targets)
        self.assertEqual(parent.childCount(), 0)
        parent.setExpanded(True)
        self.bridge.threads_received.emit(old, ConnectionError())
        self.assertIn("Loading", parent.child(0).text(1))
        token, = self.bridge.thread_targets
        self.bridge.threads_received.emit(token, ConnectionError())
        self.assertIn("unavailable", parent.child(0).text(1))
        self.bridge.threads_received.emit(token, ThreadSnapshot(1, (
            DaemonThread(10, 30, "main", 0, 5, None, None),
        ), False))
        self.assertEqual(parent.childCount(), 2)
        replacement = refresh("first", 31)
        self.assertFalse(replacement.isExpanded())
        self.assertFalse(self.bridge.thread_targets)
        replacement.setExpanded(True)
        restarted = refresh("second", 31)
        self.assertFalse(restarted.isExpanded())
        restarted.setExpanded(True)
        self.window.hide_root.setChecked(True)
        self.assertFalse(self.bridge.thread_targets)
        self.assertEqual(tree.topLevelItemCount(), 0)

    def test_context_menu_has_current_and_always_actions_for_owned_processes(self):
        with mock.patch.object(self.window, "_own_uid", 1000):
            process = DaemonProcess(54, 430, 2, "game", (1000,) * 4, 5, 2**21, 65.5)
            self.bridge.runtime_received.emit(RuntimeSnapshot("daemon", 1, 1, (process,)))
            actions = []

            def inspect(menu, _point):
                actions.extend(action.text() for action in menu.actions())

            with mock.patch.object(QMenu, "exec", new=inspect):
                self.window._process_menu(QPoint(1, 1))
            self.assertIn("Change current affinity…", actions)
            self.assertIn("Set CPU affinity (Always)…", actions)
            self.assertIn("Set CPU priority (Always)…", actions)
            self.assertIn("Set I/O priority (Always)…", actions)

    def test_process_rule_updates_preserve_unsaved_machine_edits(self):
        initial = {"monitor": {"interval_ms": 1000}, "process_policies": {"legacy": True}}
        self.bridge.settings_received.emit(SettingsSnapshot(1, initial))
        interval = self.editor.forms.sections["monitor"].fields["interval_ms"].input
        interval.setText("750")
        updated = {**initial, "process_policies": [{"process_name": "game", "affinity": "0-3"}]}
        self.bridge.settings_received.emit(SettingsSnapshot(2, updated))
        self.assertEqual(interval.text(), "750")
        self.assertTrue(self.editor.forms.dirty)
        self.editor.save.click()
        self.assertEqual(self.bridge.requests, [(2, {"monitor": {"interval_ms": 750}})])

    def test_process_action_keeps_its_captured_identity_across_restart(self):
        process = DaemonProcess(54, 430, 2, "<test>", (1000,) * 4, 5, 2**21, 65.5)
        def confirm_after_restart():
            self.bridge.runtime_received.emit(RuntimeSnapshot("new", 1, 0, ()))
            return QMessageBox.StandardButton.Yes

        with mock.patch.object(QMessageBox, "exec", side_effect=confirm_after_restart):
            self.window._confirm_signal("old", process, "terminate")
        self.assertEqual(self.bridge.process_requests, [("old", process, "terminate")])
        self.bridge.process_signal_result.emit(PermissionError("Stale process selection"))
        self.assertIn("Stale process selection", self.window.action_status.text())

    def test_current_nice_uses_the_captured_selection_and_reports_partial_results(self):
        process = DaemonProcess(54, 430, 2, "test", (1000,) * 4, 5, 2**21, 65.5)
        with mock.patch.object(QInputDialog, "getInt", return_value=(12, True)):
            self.window._request_nice("instance", process)
        self.assertEqual(self.bridge.nice_requests, [("instance", process, 12)])
        self.bridge.process_nice_result.emit(OSError("some threads changed"))
        self.assertIn("some threads changed", self.window.action_status.text())

    def test_current_affinity_and_io_submit_the_captured_selection(self):
        process = DaemonProcess(54, 430, 2, "test", (1000,) * 4, 5, 2**21, 65.5)

        def choose_cpus_after_refresh(*args):
            self.bridge.runtime_received.emit(RuntimeSnapshot("new", 1, 0, ()))
            return " 0-3,8 ", True

        with mock.patch.object(QInputDialog, "getText", side_effect=choose_cpus_after_refresh):
            self.window._request_affinity("original", process)
        with (
            mock.patch.object(IoNiceDialog, "exec", return_value=IoNiceDialog.DialogCode.Accepted),
            mock.patch.object(IoNiceDialog, "get_ionice_class", return_value=3),
        ):
            self.window._request_ionice("original", process)
        self.assertEqual(self.bridge.control_requests, [
            ("original", process, "0-3,8"),
            ("original", process, 3, 0),
        ])
        self.bridge.process_control_result.emit(OSError("some threads changed"))
        self.assertIn("some threads changed", self.window.action_status.text())

    def test_tray_close_keeps_connection_and_quit_stops_it(self):
        bridge = FakeBridge()
        with mock.patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True):
            window = DaemonWindow(bridge=bridge, start_minimized=True)
            self.assertFalse(window.isVisible())
            window._tray.activated.emit(QSystemTrayIcon.ActivationReason.Trigger)
            self.assertTrue(window.isVisible())
            window.close()
            self.assertFalse(window.isVisible())
            self.assertFalse(bridge.stopped)

            bridge.runtime_received.emit(RuntimeSnapshot(
                "runtime", 1, 0, (), DaemonHardware((20.0, None, 50.0), None, None),
            ))
            self.assertEqual(window.cpu._history, [(20.0, None, 50.0)])
            self.assertIn("CPU avg 35%", window._tray.toolTip())
            bridge.runtime_received.emit(RuntimeSnapshot("runtime", 2, 0, ()))
            self.assertEqual(window.cpu._history, [])
            self.assertIn("CPU sample unavailable", window._tray.toolTip())
            bridge.status_changed.emit("disconnected")
            self.assertIn("disconnected", window._tray.toolTip())
            with mock.patch.object(QApplication, "quit") as quit_app:
                window._tray.contextMenu().actions()[1].trigger()
            quit_app.assert_called_once_with()
            self.assertTrue(bridge.stopped)

    def test_minimized_without_tray_can_close_normally(self):
        bridge = FakeBridge()
        with mock.patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False):
            window = DaemonWindow(bridge=bridge, start_minimized=True)
            self.assertTrue(window.isMinimized())
            self.assertIsNone(window._tray)
            window.close()
            self.assertTrue(bridge.stopped)

    def test_shared_startup_uses_no_legacy_backend(self):
        for argv in [
            ["main.py", "--daemon", "--minimized"],
            ["main.py", "--minimized"],
        ]:
            with (
                self.subTest(argv=argv),
                mock.patch.object(main.sys, "argv", argv),
                mock.patch.object(main, "_set_process_name"),
                mock.patch.object(main, "QApplication") as app,
                mock.patch("gui.daemon_window.DaemonWindow") as window,
            ):
                app.return_value.exec.return_value = 0
                with self.assertRaises(SystemExit):
                    main.main()
                window.assert_called_once_with(start_minimized=True)
                app.assert_called_once_with(["main.py", "--minimized"])
