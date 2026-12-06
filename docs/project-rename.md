# Project rename migration

The application now uses `processlasso-linux` for its commands, user service,
and XDG configuration, data, and state directories. Game launch wrappers retain
the `PROCESS_LASSO_GAME_SESSION` environment marker; the migration helper uses
it to identify running managed games.

## Migrate an existing installation

Close the application and every game launched through its Game Mode wrapper,
and stop any old user services, including `processlasso.service`, `process-lasso.service`,
and the per-user `processlasso-linux.service`. Then run the storage rename helper from
the source checkout as your normal account:

```sh
python3 scripts/migrate-project-name.py
```

After migration, follow the [shared installation instructions](../README.md#install-on-cachyos)
and import the saved settings. The helper checks for same-user
application and game-session processes, then migrates existing `process-lasso`
storage directories. It checks the fixed
`~/.config` directory and `$XDG_CONFIG_HOME`, `$XDG_DATA_HOME`, and
`$XDG_STATE_HOME`; unset XDG values use `~/.config`, `~/.local/share`, and
`~/.local/state`. It also checks `~/.local/state` independently so the scheduler
restoration ledger is migrated when a custom `XDG_STATE_HOME` is set.

The helper migrates the runtime game-session state file from
`$XDG_RUNTIME_DIR` (or `/run/user/<uid>` when unset). If that runtime directory
is unavailable, it checks the per-user fallback under `/tmp`, moving
`process-lasso-<uid>/process-lasso-game-sessions.json` to
`processlasso-linux-<uid>/processlasso-linux-game-sessions.json`. The helper
preflights the complete path plan before moving and preserves directory and
state-file inodes. A destination collision requires manually comparing and
reconciling the old and new contents before retrying; the helper never merges
the contents.

The helper checks process command lines and Linux process names (`comm`). The
kernel truncates `comm` to 15 bytes, so `processlasso-linux` appears there as
`processlasso-lin`; the helper accounts for that truncated name. Keep running
game sessions open until they exit normally so their saved scheduler state can
be restored before migration.

The installer keeps compatibility commands `processlasso` and `process-lasso`
as aliases for `processlasso-linux`, and keeps `processlasso-game` and
`process-lasso-game` as aliases for `processlasso-linux-game`. Existing Steam
and Lutris launch options can continue using those aliases; new launch options
should use `processlasso-linux-game`.

The GitHub repository rename is separate from local storage migration. Clone
URLs use `https://github.com/nztom/processlasso-linux`; the third-party upstream
project and its repository remain unchanged.
