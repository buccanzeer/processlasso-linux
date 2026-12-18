# processlasso-linux

A KDE/Linux process manager inspired by Windows Process Lasso. One systemd-activated Rust daemon
monitors processes and hardware, manages process policies and game sessions, and serves the PyQt6
desktop and game launcher. Monitoring continues when the desktop is closed.

## Install on CachyOS

Install Rust and Cargo, Python 3 with `psutil` and `PyQt6`, systemd, and sudo. CachyOS provides the
Python dependencies as `python-psutil` and `python-pyqt6`. From the source checkout, run this as an
ordinary local account with administrator access:

```bash
bash install-shared.sh
```

The installer builds and stages the package as your account. Enter the sudo password in your
terminal when prompted. Start a fresh login session to pick up socket-group membership, run
`bash install-shared.sh --verify`, and open **Process Lasso Linux** from the application menu or run
`processlasso-linux`. To enroll another local account, use `bash install-shared.sh --enroll ACCOUNT`.

Re-run the install command to update. Use `--rollback` to restore the previous shared package or
undo an interrupted first install. Use `--uninstall` to remove the package and preserve settings
and recovery state. See [Shared settings and runtime](docs/shared-runtime.md#shared-package-lifecycle)
for verification and recovery details.

When upgrading from the old per-user backend, let managed games finish, quit the old desktops,
and stop their user services before installing. Import saved settings explicitly through
[the settings migration command](docs/shared-runtime.md#import-an-existing-accounts-settings).
The [workstation guide](docs/workstation-shared-cutover.md) covers the separate two-account
Steam handoff.

## Desktop

- **Processes** shows process CPU, RAM, GPU, the CPU set covering the process and all its
  threads, current and saved nice, current and saved I/O priority, plus game and ProBalance
  status. The vertical bars show usage
  by Linux CPU ID; hover over a bar for its current percentage, average and peak over the last
  120 samples, and a dash marks a missing reading. When the daemon reports CPU frequencies, the
  row beneath the bars shows each core's current GHz, and hover adds the exact MHz. Click the
  arrow beside a process name or
  double-click the row to see its threads, each with its own CPU set and I/O priority; thread CPU
  usage appears on
  the second reading. Right-click a process owned by your account for affinity, nice, I/O
  priority, and signal actions. Use the **Always** actions to save shared rules for the process
  name.
- **Games** shows active sessions and scheduler status below your game defaults and profiles.
  A green flash marks newly detected sessions. Use the account settings to configure affinity,
  nice priority, wrappers, environment, launch autofocus, and MFG.
- **ProBalance** contains the machine-wide throttling and exemption settings.
- **Settings** contains the monitor interval, CPU defaults, optional features, and scheduler
  preferences, including the game CCD preference. These two tabs share one settings draft.

See [Process policy semantics](docs/policy-semantics.md), [GPU monitoring](docs/gpu-monitoring.md),
and [Optional hardware features](docs/feature-flags.md).

## Game launch

Set the Steam launch option to:

```text
processlasso-linux-game %command%
```

For Lutris, set **Configure → System options → Command prefix** to `processlasso-linux-game`.
The launcher registers the session with the daemon and applies the authenticated account's saved
launch policy. If the daemon is unavailable, the game launches normally. Save account settings
before launching a game to apply them on the next launch. See [MFG setup and launch behavior](docs/mfg.md)
for supported Windows games running through Wine or Proton.

See [Contributing](CONTRIBUTING.md) for branch and source-update guidance.

## License

[MIT](LICENSE).
