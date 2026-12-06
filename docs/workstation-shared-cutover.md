# Workstation shared-runtime cutover

This installer prepares the existing `user` and `streaming` accounts for the
shared Process Lasso daemon. Run it from the `local-runtime` checkout as
`user`. It needs Rust and Cargo, Python with `psutil` and `PyQt6`, systemd,
and interactive sudo. Builds and staging run as the ordinary account.

The Steam and Lutris entry points, the existing account handoff, and each
game's caller UID stay the same. The installer validates the existing local
launchers and prepares the account-local Process Lasso Python entry points.
The original files stay alongside them for recovery. When shared mode is
enabled, the entry points run the installed shared client with the same
arguments. The shared daemon holds private game profiles and environments
for each account.

The Games tab lists sessions registered when the launcher connects to the
daemon. The streaming Steam sandbox can use the packaged systemd socket
when host root is unmapped. If the launcher reports that the shared runtime
is unavailable, quit and relaunch the game once daemon access is restored.

## Install

Let managed games exit, then choose **Quit** from each legacy Process Lasso
tray icon. A window close hides the legacy desktop. Both legacy owners must
exit before the new daemon starts. Keep both login sessions available for
testing.

Run the read-only check, then install from the same terminal:

```sh
bash scripts/install-workstation-shared.sh --check
bash scripts/install-workstation-shared.sh
bash scripts/install-workstation-shared.sh --verify
```

The installer checks both accounts' launcher routes and verifies their shared
daemon access. If an entry point differs from the supported layout, the check
reports the path that needs inspection. The check includes the two installed
handoff scripts and the workstation account IDs. Enter sudo credentials in your
terminal. Start a fresh login for each account to pick up the socket group,
then open Process Lasso normally and check **My game settings**.

To review account settings from the legacy configuration, run these commands
from each account:

```sh
processlasso-linux-settings migrate --account --preview
processlasso-linux-settings migrate --account
```

Each account reviews and saves its own game profiles and environment. Shared
process and scheduler settings have a separate migration workflow described
in [Shared settings and runtime](shared-runtime.md#import-an-existing-accounts-settings).

## Update and rollback

For an installed system, run `bash scripts/install-workstation-shared.sh --repair-bridges`
to refresh both accounts' compatibility bridges without restarting the daemon.
This updates older bridges that reject the shared-mode marker inside Steam's
user namespace. Retry the game from Steam after the command succeeds.

Run the same install command to update. It revalidates the existing account
launchers and preserves the settings and recovery ledgers. Use
`bash scripts/install-workstation-shared.sh --rollback` to restore the
previous package generation and
`bash scripts/install-workstation-shared.sh --uninstall` to remove the
managed package. When the operation clears shared mode, the compatibility
entry points can load their saved originals again. If recovery state blocks
returning to legacy mode, the marker and shared ownership stay active until
the daemon reconciles that state.
