"""PLL-STATUS-001: deliver daemon settings and runtime to a Qt client.

Three interruptible workers consume daemon streams and coalesce unread snapshots;
a separate worker reads expanded thread groups on demand. A request worker
handles one settings edit or process action at a time. A Qt timer emits
the latest stream values and completed request results on the object's thread.

Boundaries:
- DaemonClient is the bridge's transport for shared state and user requests.
- The bridge has no local backend fallback.
"""

from copy import deepcopy
import threading

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from daemon_client import DaemonClient


class DaemonBridge(QObject):
    """Own three interruptible subscriptions and one request slot for a GUI client.

    Public methods run on the QObject's thread. Signals carry daemon snapshots
    unchanged. Request results are emitted with the value or exception.
    PLL-STATUS-001 keeps network work off Qt and coalesces unread stream samples.
    """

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

    def __init__(self, client=None, parent=None):
        """Accept an injectable DaemonClient and optional Qt parent."""
        super().__init__(parent)
        self._client = client if client is not None else DaemonClient()
        self._condition = threading.Condition()
        self._stop = threading.Event()
        self._stop.set()
        self._threads = []
        self._interrupts = {}
        self._connected = set()
        self._latest = {}
        self._thread_reads = {}
        self._request = None
        self._result = None
        self._busy = False
        self._account_status = "stopped"
        self._desired_account_status = "stopped"
        self._status = "stopped"
        self._desired_status = "stopped"
        self._timer = QTimer(self)
        self._timer.setInterval(25)
        self._timer.timeout.connect(self._drain)

    def start(self):
        """Start shared/runtime/account workers with client timeouts (PLL-ACCOUNT)."""
        if not self._stop.is_set():
            return
        self._stop = threading.Event()
        self._desired_status = "connecting"
        self._desired_account_status = "connecting"
        self._threads = [
            threading.Thread(target=self._subscribe, args=(kind,), daemon=True)
            for kind in ("settings", "runtime", "account_settings")
        ]
        self._threads.append(threading.Thread(target=self._perform_request, daemon=True))
        self._threads.append(threading.Thread(target=self._read_threads, daemon=True))
        for thread in self._threads:
            thread.start()
        self._timer.start()
        self._set_status("connecting")
        self._set_account_status("connecting")

    def stop(self):
        """Interrupt all scope streams and join bounded requests (PLL-ACCOUNT)."""
        self._timer.stop()
        with self._condition:
            self._stop.set()
            self._thread_reads.clear()
            interrupts = tuple(self._interrupts.values())
            self._request = None
            self._condition.notify_all()
        for interrupt in interrupts:
            interrupt()
        for thread in self._threads:
            thread.join()
        with self._condition:
            self._threads.clear()
            self._interrupts.clear()
            self._connected.clear()
            self._latest.clear()
            self._result = None
            self._busy = False
            self._desired_status = "stopped"
            self._desired_account_status = "stopped"
        self._set_status("stopped")
        self._set_account_status("stopped")

    def refresh_threads(self, targets):
        """Keep at most one pending read per expansion and drop collapsed groups."""
        with self._condition:
            if self._stop.is_set():
                return
            for token in self._thread_reads.keys() - targets.keys():
                del self._thread_reads[token]
            self._thread_reads.update(targets)
            if targets:
                self._condition.notify_all()

    def _read_threads(self):
        """Use an independent worker so thread inspection cannot occupy the edit slot."""
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._stop.is_set() or self._thread_reads)
                if self._stop.is_set():
                    return
                token = next(iter(self._thread_reads))
                selection = self._thread_reads.pop(token)
            try:
                result = self._client.get_threads(*selection)
            except Exception as exc:
                result = exc
            with self._condition:
                self._latest.setdefault("threads", {})[token] = result

    def submit_settings(self, base_revision, changes):
        """Copy one revisioned edit into the slot; return False when unavailable."""
        return self._submit("settings", base_revision, deepcopy(changes))

    def submit_process_rules(self, base_revision, rules):
        """Apply a named process-rule edit through the shared settings revision."""
        return self._submit("process_rules", base_revision, {"process_policies": deepcopy(rules)})

    def submit_account_settings(self, base_revision, changes):
        """Queue a copied account patch in the bounded request slot (PLL-ACCOUNT)."""
        return self._submit("account_settings", base_revision, deepcopy(changes))

    def submit_process_signal(self, instance, process, signal):
        """Queue a signal for an immutable daemon process selection."""
        return self._submit("process", instance, process, signal)

    def submit_process_nice(self, instance, process, nice):
        """Queue a nice change for an immutable daemon process selection."""
        return self._submit("nice", instance, process, nice)

    def submit_process_affinity(self, instance, process, cpulist):
        """Queue an affinity change for an immutable daemon process selection."""
        return self._submit("affinity", instance, process, cpulist)

    def submit_process_ionice(self, instance, process, io_class, level):
        """Queue an I/O priority change for an immutable daemon process selection."""
        return self._submit("ionice", instance, process, io_class, level)

    def _submit(self, kind, *arguments):
        """Accept one request when its scope streams are available (PLL-ACCOUNT)."""
        with self._condition:
            ready = ("account_settings" in self._connected if kind == "account_settings"
                     else {"settings", "runtime"}.issubset(self._connected))
            if self._stop.is_set() or not ready or self._busy:
                return False
            self._request = (kind, arguments)
            self._busy = True
            self._condition.notify_all()
            return True

    def _subscribe(self, kind):
        """Consume one scoped stream with interruptible reconnect backoff (PLL-ACCOUNT)."""
        subscribe = (lambda: self._client.subscribe_settings(scope="account")) if (
            kind == "account_settings"
        ) else getattr(self._client, f"subscribe_{kind}")
        backoff = 0.1
        while not self._stop.is_set():
            try:
                with subscribe() as (snapshots, interrupt):
                    with self._condition:
                        self._interrupts[kind] = interrupt
                        stopped = self._stop.is_set()
                    if stopped:
                        interrupt()
                        break
                    for snapshot in snapshots:
                        with self._condition:
                            if self._stop.is_set():
                                break
                            self._latest[kind] = snapshot
                            self._connected.add(kind)
                            if kind == "account_settings":
                                self._desired_account_status = "connected"
                            elif {"settings", "runtime"}.issubset(self._connected):
                                self._desired_status = "connected"
                        backoff = 0.1
                    if not self._stop.is_set():
                        raise ConnectionError("Daemon subscription ended")
            except Exception:
                # Stream errors affect connection state. Request errors go to the caller.
                pass
            finally:
                with self._condition:
                    self._interrupts.pop(kind, None)
                    self._connected.discard(kind)
                    if not self._stop.is_set():
                        if kind == "account_settings":
                            self._desired_account_status = "disconnected"
                        else:
                            self._desired_status = "disconnected"
                        if self._request is not None and (
                            (self._request[0] == "account_settings") == (kind == "account_settings")
                        ):
                            request_kind, _ = self._request
                            self._request = None
                            self._result = (request_kind, ConnectionError(
                                "Daemon disconnected before sending the request"
                            ))
            if self._stop.wait(backoff):
                break
            backoff = min(2.0, backoff * 2)

    def _perform_request(self):
        """Perform each scoped request once; retain its tagged reply for Qt (PLL-ACCOUNT)."""
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._stop.is_set() or self._request is not None)
                if self._stop.is_set():
                    return
                (kind, arguments), self._request = self._request, None
            try:
                method = {
                    "settings": "patch_settings",
                    "process_rules": "patch_settings",
                    "account_settings": "patch_settings",
                    "process": "signal_process",
                    "nice": "renice_process",
                    "affinity": "set_process_affinity",
                    "ionice": "set_process_ionice",
                }[kind]
                options = {"scope": "account"} if kind == "account_settings" else {}
                result = getattr(self._client, method)(*arguments, **options)
            except Exception as exc:
                result = exc
            with self._condition:
                if not self._stop.is_set():
                    self._result = (kind, result)

    def _set_status(self, status):
        """Emit a connection status only when its visible value changes."""
        if status != self._status:
            self._status = status
            self.status_changed.emit(status)

    def _set_account_status(self, status):
        """Emit only changes in account subscription availability (PLL-ACCOUNT)."""
        if status != self._account_status:
            self._account_status = status
            self.account_status_changed.emit(status)

    def _drain(self):
        """Emit scoped samples, status and tagged replies on Qt (PLL-ACCOUNT)."""
        with self._condition:
            if self._stop.is_set():
                return
            latest, self._latest = self._latest, {}
            result, self._result = self._result, None
            status = self._desired_status
            account_status = self._desired_account_status
            if result is not None:
                self._busy = False
        self._set_status(status)
        self._set_account_status(account_status)
        if not self._stop.is_set() and "settings" in latest:
            self.settings_received.emit(latest["settings"])
        if not self._stop.is_set() and "account_settings" in latest:
            self.account_settings_received.emit(latest["account_settings"])
        if not self._stop.is_set() and "runtime" in latest:
            self.runtime_received.emit(latest["runtime"])
        for token, details in latest.get("threads", {}).items():
            if not self._stop.is_set():
                self.threads_received.emit(token, details)
        if not self._stop.is_set() and result is not None:
            kind, value = result
            output = {
                "settings": self.settings_result,
                "process_rules": self.process_rules_result,
                "account_settings": self.account_settings_result,
                "process": self.process_signal_result,
                "nice": self.process_nice_result,
                "affinity": self.process_control_result,
                "ionice": self.process_control_result,
            }[kind]
            output.emit(value)
