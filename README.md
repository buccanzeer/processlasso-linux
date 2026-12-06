# processlasso-linux — CPU affinity and priority manager

A KDE/Linux process manager inspired by Windows Process Lasso. Built with Python + PyQt6.

## Screenshots

| ProBalance | Settings | Log |
|---|---|---|
| ![ProBalance tab](screenshots/v2/probalance.png) | ![Settings tab](screenshots/v2/settings.png) | ![Log tab](screenshots/v2/log.png) |

---

## Asymmetric CPU controls

CPU topology and feature support are detected once when the app starts. Dynamic
state—processes, threads, saved process policies, ProBalance, GPU/CPU utilization, online CPUs,
and the current X3D scheduler mode—is updated at one global monitor interval.

On supported asymmetric dual-CCD AMD X3D processors, Settings exposes the
kernel scheduler's raw preferred-CCD modes. The selector is gated behind dual
X3D CCD detection and is disabled on unsupported systems. Changing the mode
adjusts scheduler rankings while leaving every CPU online and available.

---

## Features

### Game Mode

Add this to a Steam game's launch options:

```text
processlasso-linux-game %command%
```

For optional launch autofocus, enable **Focus game window once at launch (KDE
Wayland)** in the **Game Mode** tab and click **Save**. In **Edit Selected
Profile**, each game can inherit that default, enable autofocus, or disable it
individually. To enable it only for streaming games, leave the default off and
enable it in those profiles. Keep using `processlasso-linux-game %command%`;
no launch flag is needed. Changes apply on the next launch. Autofocus waits up to 60 seconds for a
matching game window, focuses it once, then exits. It is off by default and does
not continuously enforce focus; unsupported desktops and focus failures leave
the game launch unaffected. Launcher windows are excluded conservatively, so
some games or launch chains may not be matched.

Optional `--focus-game` and `--no-focus-game` launch flags override the saved
setting for an individual launch.

For Lutris, set **Configure → System options → Command prefix** to
`processlasso-linux-game` (enable advanced options if needed). Each launch uses Lutris's
`GAME_NAME` and `GAME_DIRECTORY` to identify the individual game, including games
launched through `umu-run`. Without that metadata, Wine/UMU commands fall back to
the actual executable. Launching a whole store launcher identifies that launcher;
it cannot distinguish games subsequently started inside it.

Select a saved profile and click **Delete Selected Profile(s)…** to remove it.
Running sessions keep their launch policy; the next launch creates a fresh profile
with default settings. Old shared `umu-run` profiles can be deleted this way.

The wrapper asks the user service to resolve the Steam/Lutris/native game identity,
applies the Game Mode affinity and nice policy once to the launch process,
applies the configured launch wrappers and environment, and temporarily selects
the configured AMD X3D CCD preference. The game and its initial threads inherit
that exact launch affinity and nice value, but Game Mode does not continuously
force either setting. An offset nice policy is calculated from the wrapper's
inherited nice value and clamped to its configured floor and ceiling. The game
may later change its own thread masks or priorities; use a process-level Always
policy when an ongoing affinity boundary or nice policy is required.

Each game profile can inherit, disable, or replace the default launch wrappers and environment assignments in **Edit Selected Profile**. Custom lists replace the corresponding defaults; wrapper order is outermost first. Disabling environment overrides preserves variables inherited from the launching process. These settings apply on the next launch.

Launch wrappers are blank by default; adding `gamemoderun` then
`mangohud` in the Game Mode tab runs games as
`gamemoderun mangohud %command%` while Steam's launch option remains
`processlasso-linux-game %command%`. Remove matching wrappers from existing Steam
launch options to avoid applying them twice. The default environment enables
NVIDIA PRIME render offload for OpenGL and Vulkan games; edit or clear the
assignments in the Game Mode tab when another GPU policy is desired. The Game
Mode tab edits defaults, per-game overrides, aliases, and identity merges and
shows live sessions. Process-level Always settings remain authoritative after launch;
ProBalance and the global default affinity do not alter active game sessions.

Game Mode defaults to `cache (recommended)`. Select `Disabled` if Game Mode
should leave the global X3D scheduler mode unchanged. Settings defaults to
`frequency (recommended)`; for games, use `processlasso-linux-game` and Game Mode so
the game session can temporarily select the cache CCD. These controls are only
available when dual-CCD X3D mode control is detected.

The Game Mode screen shows a green enabled indicator while sessions are active.
A newly detected session flashes the running-session area once. If the window
or tab is hidden, one notification is queued and displayed the next time the
Game Mode screen is shown.

DLSS Multi Frame Generation (MFG) is optional and off by default for new or
missing settings. Existing saved global and per-game choices are preserved.
See [MFG setup and launch behavior](docs/mfg.md) for game eligibility and
per-game setup.

### Processes tab
- Live process table — sortable by CPU%, RAM, NVIDIA GPU%, GPU memory, PID,
  nice, affinity, and I/O
- **Per-CPU utilization bars** — htop-style with colour ramp (green → yellow → orange → red by load)
- **CPU frequency display** — each bar shows current GHz (e.g. `4.43 GHz`) alongside utilization % when it fits
- **Temperature tooltip** — hover a CPU bar to see its available temperature reading
- **Rolling CPU history chart** — average CPU utilization across logical CPUs, with a labelled 0–100% scale and the latest 120 monitor samples
- **Readable CPU utilization grid** — per-CPU bars reflow into readable rows inside a 110–230 px scroll area
- **System resource summary** — system RAM used / total (used is total minus available) and one GPU utilization / VRAM meter per detected GPU; unavailable GPU usage counters are labelled unavailable
- Filter bar (Ctrl+F) — live search by process name or PID
- Right-click context menu: current/Always affinity and priority, clear Always settings, Kill / Force Kill
- Multi-select with Shift/Ctrl+click; Delete key to kill selected processes
- Column visibility toggle; cmdline tooltip on process name

- Current affinity is an exact, verified write across the process's live threads;
  Current priority actions likewise update the visible threads once
- Always affinity is an allowed CPU boundary: narrower application-selected
  thread masks are preserved, while masks extending outside the boundary are
  constrained back inside it
- A successful Current action suppresses only the corresponding Always field for
  that process lifetime, so changing priority does not disable affinity enforcement
- Per-process Always affinity, CPU priority, and I/O priority persist across restarts
- **Visual CPU affinity picker** — topology-aware checkbox grid, no manual range typing required

### ProBalance tab
- Automatically throttles CPU-hogging background processes when system load spikes
- Configurable CPU threshold, throttle nice value, and cooldown period
- Live count of currently throttled processes shown as a badge on the tab label
- Restore the original priority after load remains below the restore threshold;
  failed restoration writes remain tracked and are retried

### Settings tab
- Detected CPU topology
- Current and configured AMD X3D scheduler preferred-CCD modes when supported
- Default CPU affinity applied to current and newly discovered threads of
  non-game processes without an Always affinity policy; Always priority and I/O
  policies do not disable the default
- Global monitor interval (0.5 s – 10 s)
- Start minimized to tray on launch
- `processlasso-linux.service` systemd user-service autostart toggle (starts minimised in the system tray; no root required)
- Privileged helper status and install/update action

### System tray
- Minimize to tray on window close
- Tray tooltip shows live average CPU %

---

## Requirements

- Python 3.8+
- `psutil >= 5.9`
- `PyQt6 >= 6.4`
- Linux kernel with the relevant scheduler/sysfs interfaces for optional CPU controls
- The optional legacy per-user sysfs helper uses a scoped sudo rule set up via Settings.

---

## Install the shared runtime (CachyOS)

Live cutover to the account game settings change is paused. Keep the existing per-user runtime and
Steam launch handoff in place until cutover resumes. The shared runtime documentation describes the
account scopes, protected legacy archive, and explicit import steps.

Run the installer from the source checkout as an ordinary local account. It builds and stages
the locked Rust package, then prompts for sudo authentication in your terminal. You need Rust
and Cargo, Python 3 with `psutil` and `PyQt6`, systemd, sudo, and a local administrator account.

```bash
bash install-shared.sh
```

The invoking account is enrolled for the shared sockets during the initial install. To enroll
another existing local account explicitly, run `bash install-shared.sh --enroll ACCOUNT` from
your ordinary account, replacing `ACCOUNT` with its login name. An enrolled account needs a
fresh login session before its new supplementary socket-group membership is available. Check the
installed package and its read-only socket request with:

```bash
bash install-shared.sh --verify
```

Run `bash install-shared.sh` again to build and install an update.
`bash install-shared.sh --rollback` restores the saved prior package generation (or undoes an
incomplete first install). Run `bash install-shared.sh --uninstall` to remove the managed shared
package while preserving account settings and runtime ledgers. If it reports retained same-boot recovery debt or unknown
recovery data, the shared-mode fence remains in place and running shared units are restored when
possible; use the shared runtime to reconcile the affected state or retry after reboot. Do not
remove the fence or its recovery metadata by hand.

When cutover resumes, checks reject known running legacy backends and direct or unrecognized legacy
entrypoints that could bypass the shared launchers. The installer covers known processes and
configured launchers and prints any required inspection steps. Independently maintained copies of
the old backend must also be out of service before switching. The shared mode marker blocks the
legacy `install.sh`.

## Install the per-user runtime

```bash
git clone https://github.com/nztom/processlasso-linux.git
cd processlasso-linux
bash install.sh
```

The installer detects your package manager and prints the correct install command for any missing dependency.

After installation, launch the UI with `processlasso-linux`. The background user
service is named `processlasso-linux.service`; inspect it with:

```bash
systemctl --user status processlasso-linux.service
```

The process is named `processlasso-linux` by default. To customize it, change
`PROCESS_NAME` in `app_identity.py` and run the installer again.

Existing installations can migrate their configuration and data directories
with the [project rename guide](docs/project-rename.md) before installing the
renamed application.

For instructions on importing account settings, see
[Shared settings and runtime](docs/shared-runtime.md#import-an-existing-accounts-settings).

For exact Current, Always, default, Game Mode, nice-offset, and ProBalance
behavior, see [Policy semantics](docs/policy-semantics.md). Runtime state owners
and cleanup triggers are documented in
[Runtime process-state ownership](docs/runtime-state-ownership.md).
See [Contributing](CONTRIBUTING.md) for branch, local-runtime, and source-update
guidance.

## Distro compatibility

| Distro | Package manager | psutil | PyQt6 |
|---|---|---|---|
| Arch / Manjaro | pacman | `python-psutil` | `python-pyqt6` |
| Ubuntu / Debian | apt | `python3-psutil` | `python3-pyqt6` |
| Fedora / RHEL | dnf | `python3-psutil` | `python3-PyQt6` |
| openSUSE | zypper | `python3-psutil` | `python3-pyqt6` |
| Any | pip | `psutil` | `PyQt6` |

---

## Asymmetric CPU settings

### AMD X3D — multi-CCD only

Only applies to CPUs with **two CCDs where one has 3D V-Cache and the other does not**:

| CPU | Cores | 3D V-Cache CCD |
|---|---|---|
| Ryzen 9 7900X3D | 12 | CCD0 (6 cores, large L3) |
| Ryzen 9 7950X3D | 16 | CCD0 (8 cores, large L3) |
| Ryzen 9 9900X3D | 12 | CCD0 (6 cores, large L3) |
| Ryzen 9 9950X3D | 16 | CCD0 (8 cores, large L3) |

Single-CCD X3D chips (5800X3D, 7800X3D, 9800X3D) have all cores on the same die, so there is no CCD preference to select.

The detector finds the CCD with the larger L3 cache and identifies those cores
as V-Cache cores. Use **Settings → AMD X3D — Scheduler Preferred CCD** to change
the scheduler ranking without taking either CCD offline. Mode values come from
the CPU/kernel interface and are presented raw, so modes beyond `cache` and
`frequency` remain usable when exposed by the system.

### Intel Hybrid (12th gen+, Core Ultra)

The detector identifies P-cores by their higher maximum frequency for
topology-aware affinity selection.

---

---

## License

MIT — see [LICENSE](LICENSE).
