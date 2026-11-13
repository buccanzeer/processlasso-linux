"""Supervise Linux descendants for the lifetime of an MFG deployment.

Boundaries: this module owns Linux subreaper state and temporary signal
handlers for its calling thread. It tracks descendants of the launched command
and restores the prior subreaper setting and signal handlers (MFG02).
"""
from __future__ import annotations
import ctypes
import os
import signal
import subprocess
import time
import psutil


class SupervisionError(RuntimeError):
    """Report that a spawned command's descendants may still be running (MFG04)."""


def supervise(command, environment):
    """Run argv with ``environment`` and wait for its descendant processes.

    Returns the direct child's exit code, or its signal-based shell status.
    Linux subreaping adopts detached descendants; pending termination signals
    are forwarded to tracked descendants. A post-spawn failure raises
    ``SupervisionError`` because descendant completion is unproven.
    """
    # MFG02: helpers already present belong to the caller, outside the game tree.
    excluded = psutil.Process().children(recursive=True)
    def game_children():
        """Return current descendants excluding preexisting helper subtrees."""
        outside = set()
        for helper in excluded:
            try:
                outside.add(helper)
                outside.update(helper.children(recursive=True))
            except psutil.Error:
                pass
        return [child for child in psutil.Process().children(recursive=True) if child not in outside]
    libc = ctypes.CDLL(None,use_errno=True)
    old_subreaper = ctypes.c_int()
    if libc.prctl(37,ctypes.byref(old_subreaper),0,0,0) != 0 or libc.prctl(36,1,0,0,0) != 0:
        raise OSError(ctypes.get_errno(),'cannot enable Linux child subreaper')
    launched = False
    completed = False
    previous = {}
    pending = []
    delivered = set()
    def receive(signum,frame):
        """Queue termination signals for descendant delivery in the wait loop."""
        pending.append(signum)
    try:
        for signum in (signal.SIGTERM,signal.SIGINT,signal.SIGHUP):
            previous[signum] = signal.signal(signum,receive)
        process = subprocess.Popen(command,env=environment)
        launched = True
        direct_status = None
        while True:
            if pending:
                for child in game_children():
                    for signum in set(pending):
                        try:
                            key = (child.pid,child.create_time(),signum)
                            if key not in delivered:
                                child.send_signal(signum)
                                delivered.add(key)
                        except psutil.Error:
                            pass
            if direct_status is not None and not game_children():
                break
            try:
                pid,status = os.waitpid(-1,os.WNOHANG)
            except ChildProcessError:
                break
            if pid == process.pid:
                direct_status = os.waitstatus_to_exitcode(status)
                process.returncode = direct_status
            if pid == 0:
                time.sleep(.03)
        if direct_status is None:
            raise RuntimeError('direct child exit status unavailable')
        completed = True
        return direct_status if direct_status >= 0 else 128-direct_status
    except BaseException as exc:
        if launched and not completed:
            raise SupervisionError("descendant completion unproven; deployment retained for manual recovery") from exc
        raise
    finally:
        for signum,handler in previous.items():
            signal.signal(signum,handler)
        libc.prctl(36,old_subreaper.value,0,0,0)
