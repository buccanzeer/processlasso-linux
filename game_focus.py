"""Opt-in, bounded launch autofocus. No compositor connections are made on import.

Window API: https://develop.kde.org/docs/plasma/kwin/api/
Only process-tree-owned windows are considered; Steam classes never grant ownership.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time

import psutil


def supported_session(environment):
    return (environment.get("XDG_SESSION_TYPE", "").lower() == "wayland"
            and "KDE" in environment.get("XDG_CURRENT_DESKTOP", "").upper().split(":"))


def steam_app_id(environment):
    value = environment.get("SteamAppId", "")
    return value if re.fullmatch(r"[0-9]+", value) and int(value) > 0 else ""


def start_focus_helper(pid, created):
    if not supported_session(os.environ):
        return
    environment = dict(os.environ)
    # The observer must never prolong the Game Mode session it observes.
    environment.pop("PROCESS_LASSO_GAME_SESSION", None)
    subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), str(pid), str(created),
         "--app-id", steam_app_id(environment)],
        env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True,
    )


# These processes can own launcher windows while a later child owns the game.
_LAUNCHERS = re.compile(
    r"^(?:steam.*|.*launcher.*|proton.*|python[0-9.]*|wine(?:64)?(?:-preloader)?|"
    r"wineserver|pressure-vessel.*|umu.*|lutris.*|bash|sh|env|gamemoderun|mangohud)$",
    re.IGNORECASE,
)


def owned_game_pids(pid, created, helper_pid):
    """Return a fresh snapshot; root PID reuse cancels the attempt, never widens it."""
    root = psutil.Process(pid)
    if root.create_time() != created:
        raise ProcessLookupError("launch process identity changed")
    descendants = root.children(recursive=True)
    excluded = {helper_pid}
    for process in descendants:
        if process.pid == helper_pid:
            excluded.update(child.pid for child in process.children(recursive=True))
    owned = []
    for process in [root] + descendants:
        try:
            if (process.pid not in excluded and process.create_time() >= created
                    and not _LAUNCHERS.fullmatch(process.name())):
                owned.append(process.pid)
        except (psutil.Error, OSError):
            continue
    # Recheck after traversal to avoid accepting children from a reused root.
    if root.create_time() != created:
        raise ProcessLookupError("launch process identity changed")
    return owned


def focus_script(pids, app_id, service):
    """A one-shot script: no compositor-side timers or persistent signal handlers."""
    return """(function () {
    const pids = %s;
    const appClass = %s;
    const windows = workspace.windowList();
    for (const w of windows) {
        const cls = String(w.resourceClass).toLowerCase();
        if (!pids.includes(w.pid) || !w.normalWindow || !w.wantsInput ||
            w.dialog || w.splash || w.modal || w.transient || w.specialWindow ||
            w.minimized || w.hidden || w.deleted || w.opacity === 0) continue;
        if (/steam|launcher|lutris|proton|wineboot|winedbg/.test(cls) && cls !== appClass) continue;
        if (cls.startsWith('steam_app_') && cls !== appClass) continue;
        if (workspace.activeWindow !== w) workspace.activeWindow = w;
        if (workspace.activeWindow === w)
            callDBus(%s, '/Focus', 'org.processlasso_linux.LaunchFocus', 'focused');
        return;
    }
})();
""" % (json.dumps(pids), json.dumps("steam_app_" + app_id if app_id else ""),
       json.dumps(service))


class FocusAttempt:
    """Own script files and unload state; Qt transport and process discovery are injected."""
    def __init__(self, backend, targets, directory, service, app_id, clock=time.monotonic):
        self.backend, self.targets = backend, targets
        self.path = Path(directory) / "focus.js"
        self.service, self.app_id = service, app_id
        self.clock, self.deadline = clock, clock() + 59
        self.done = False
        self.loaded = False

    def close(self):
        self.done = True
        if self.loaded:
            self.loaded = False
            try:
                self.backend.unload()
            except Exception:
                pass  # Best effort on a disappearing compositor or disconnected bus.

    def poll(self):
        if self.done:
            return
        try:
            if self.clock() >= self.deadline:
                self.close()
                return
            pids = self.targets()
            if self.loaded:
                self.backend.unload()
                self.loaded = False
            if pids:
                self.path.write_text(focus_script(pids, self.app_id, self.service))
                # Mark ownership before loading, including ambiguous transport failure.
                self.loaded = True
                self.backend.load(self.path)
        except Exception:
            self.close()


def run(pid, created, app_id):
    # Deliberately lazy: wrapper import must not initialize Qt or connect to D-Bus.
    from PyQt6.QtCore import QCoreApplication, QObject, QTimer, pyqtSlot, pyqtClassInfo
    from PyQt6.QtDBus import QDBusConnection, QDBusMessage, QDBus

    app = QCoreApplication([])
    bus = QDBusConnection.sessionBus()
    if not bus.isConnected():
        return
    service = f"org.processlasso_linux.LaunchFocus.p{os.getpid()}"
    name = service.replace(".", "_")

    def call(path, interface, method, *args):
        message = QDBusMessage.createMethodCall("org.kde.KWin", path, interface, method)
        message.setArguments(list(args))
        reply = bus.call(message, QDBus.CallMode.Block, 250)
        if reply.type() == QDBusMessage.MessageType.ErrorMessage:
            raise RuntimeError(reply.errorMessage())
        return reply.arguments()

    class Backend:
        def unload(self):
            call("/Scripting", "org.kde.kwin.Scripting", "unloadScript", name)

        def load(self, path):
            values = call("/Scripting", "org.kde.kwin.Scripting", "loadScript", str(path), name)
            if not values or int(values[0]) < 0:
                raise RuntimeError("KWin script could not be loaded")
            call(f"/Scripting/Script{int(values[0])}", "org.kde.kwin.Script", "run")

    @pyqtClassInfo("D-Bus Interface", "org.processlasso_linux.LaunchFocus")
    class Receiver(QObject):
        @pyqtSlot()
        def focused(self):
            app.quit()

    receiver = Receiver()
    if not bus.registerService(service):
        return
    attempt = None
    previous_handlers = {}
    try:
        if not bus.registerObject("/Focus", receiver,
                                  QDBusConnection.RegisterOption.ExportAllSlots):
            return
        with tempfile.TemporaryDirectory(prefix="processlasso-linux-focus-", dir="/tmp") as directory:
            attempt = FocusAttempt(Backend(),
                lambda: owned_game_pids(pid, created, os.getpid()), directory, service, app_id)
            timer = QTimer()
            def poll():
                attempt.poll()
                if attempt.done:
                    app.quit()
            timer.timeout.connect(poll)
            timer.start(500)
            for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                previous_handlers[signum] = signal.signal(signum, lambda *_: app.quit())
            try:
                poll()
                if not attempt.done:
                    app.exec()
            finally:
                timer.stop()
                attempt.close()
    finally:
        for signum, previous in previous_handlers.items():
            signal.signal(signum, previous)
        bus.unregisterObject("/Focus")
        bus.unregisterService(service)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("pid", type=int)
    parser.add_argument("created", type=float)
    parser.add_argument("--app-id", default="")
    args = parser.parse_args()
    if supported_session(os.environ):
        try:
            run(args.pid, args.created, steam_app_id({"SteamAppId": args.app_id}))
        except Exception:
            pass  # Focus is optional; a compositor failure must never affect the game.


if __name__ == "__main__":
    main()
