---
name: deploy-processlasso-linux
description: Verify, reinstall, and restart the local processlasso-linux application from its source checkout. Use when asked to build, deploy, reinstall, refresh, or restart this repository's local desktop installation or systemd user service after code changes.
---

# Deploy processlasso-linux

Deploy the current source tree to the user's existing local installation without rerunning the interactive privileged-helper installer.

## Workflow

1. Confirm the current directory is the processlasso-linux source checkout. Inspect `git status --short` and preserve unrelated or uncommitted work.
2. Use an isolated venv. Reuse a suitable existing venv when available; otherwise create one under `/tmp` with `python3 -m venv --system-site-packages`.
3. Before deployment, run:
   - `python -m compileall -q .`
   - `python -m unittest discover -q -s tests -p 'test_*.py'`
   - `git diff --check`
4. Inspect `install.sh` if the installation layout may have changed. The expected paths are:
   - App: `~/.local/share/processlasso-linux`
   - GUI modules: `~/.local/share/processlasso-linux/gui`
   - GUI launcher: `/usr/local/bin/processlasso-linux`
   - Game launcher: `/usr/local/bin/processlasso-linux-game`
   - User service: `processlasso-linux.service`
5. Do not run `install.sh` for ordinary code refreshes. It interactively reinstalls the privileged helper and is unnecessary when the launcher and service already exist.
6. Stop `processlasso-linux.service`, copy every runtime `*.py` module from the repository root and `gui/` into the corresponding installed directories, then restart the service. Include newly added runtime modules; do not deploy tests, caches, screenshots, or repository metadata.
7. Request the required approval for writes outside the workspace and user-service control. Keep the stop-copy-restart sequence together so partially updated code is never running.
8. Verify:
   - `systemctl --user is-active processlasso-linux.service` returns `active`.
   - `systemctl --user show processlasso-linux.service -p MainPID -p NRestarts -p ExecMainStatus` reports a live PID, zero unexpected restarts, and successful status.
   - Key changed files match their installed copies with `cmp -s`.
   - Recent `journalctl --user -u processlasso-linux.service` output contains no Python traceback or import failure.
9. Report test count, installation path, service PID, and health. Mention that a restarted window can appear behind another window or require clicking the tray icon.

## Safety

- Preserve `~/.config/processlasso-linux`; deployment must not overwrite user configuration.
- Never uninstall as part of a refresh.
- Do not reinstall or modify `/usr/local/bin/processlasso-linux-sysfs` unless explicitly requested.
- Do not start a second manual GUI instance when the systemd-managed instance is running.
- If tests or compilation fail, stop before deployment and fix or report the failure.
