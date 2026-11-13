# Universal MFG Unlocker integration

processlasso-linux can temporarily deploy Universal MFG Unlocker for a configured
Windows game running through Wine/Proton. Native Linux executables are
unsupported. Successful deployment prepares the DLL for loading; it does not
prove that the game, NVIDIA runtime, GPU, and Proton combination produces DLSS
Frame Generation.

The official source is tracked as the `vendor/mfg-unlocker` Git submodule. Normal
installation and source preparation use the commit recorded in the project,
keeping installs reproducible. Preparing source does not compile it or produce a
DLL. To intentionally update the source snapshot, use the explicit refresh
command described in [MFG source refresh and build preparation](mfg-source-refresh.md).

The source submodule and the downloadable release runtime are separate. Process
Lasso downloads and verifies the pinned v1.7.1 runtime for the user when an
explicit **Enabled** choice is saved in MFG Setup or a globally enabled launch
passes eligibility. The
DLL is stored under `~/.local/share/processlasso-linux/mfg/v1.7.1/` (or
`$XDG_DATA_HOME/processlasso-linux/mfg/v1.7.1/`). The game must already have a suitable
Streamline DLSS Frame Generation integration. See
the [upstream requirements and instructions](https://github.com/dashdogy/MFG-Unlocker#install).
Upstream cautions that anti-cheat can treat the mod as a risk; use it for games
where mod loading is appropriate.

This integration prepares the unlocker DLL for loading. Select frame-generation
mode and multiplier in the game's or mod's own overlay; processlasso-linux does not
rewrite game graphics settings.

## Enable MFG in Game Mode

Install processlasso-linux first. In Game Mode, enable **Automatically enable DLSS
Multi Frame Generation when supported**, then click **Save**. The option defaults
off for new or missing settings. Existing saved global and per-game choices are
preserved. With the global option enabled, normal
`processlasso-linux-game %command%` launches check whether the selected Windows game is
eligible for MFG; no per-game setup is required.

Automatic mode requires one confident rendering executable, a supported
Streamline Frame Generation component, a free proxy name, compatible Wine
overrides, and no recognized anti-cheat marker within the selected game scope.
It skips native games and uncertain or unsupported installations, reports the
reason, and continues the normal launch. The pinned runtime downloads only after
all eligibility checks pass. Setup and automatic discovery do not deploy files
into game folders; a temporary proxy link is created beside the rendering
executable only at launch.

To change one game's behavior, select exactly one profile in Game Mode and choose
**MFG Setup…**. The **MFG mode** choices are **Use global automatic setting**,
**Enabled**, and **Disabled**. Inherited mode follows the global checkbox;
**Enabled** forces MFG for that profile and validates its setup when saved;
**Disabled** suppresses MFG for that profile. Unconfigured profiles inherit the
global setting. Per-game data is stored separately by catalog UUID at
`$XDG_CONFIG_HOME/processlasso-linux/mfg.json` (default
`~/.config/processlasso-linux/mfg.json`).

The dialog can detect or **Browse…** for a Windows x64 rendering executable and
accepts an optional **Proxy DLL override**. A unique automatic candidate can be
selected from a profile executable alias, selected session, or exact non-generic
Steam manifest title inside its scoped install root, together with rendering
evidence. If the dialog cannot identify exactly one automatic candidate, choose
an executable explicitly. Known anti-cheat markers and unsupported games are
skipped by global automatic mode; use per-game Enabled only
when the game is appropriate and MFG setup validates successfully. The game
executable may be under `Binaries/Win64` rather than beside its launcher. Native
Linux executables are unsupported.

Explicit Enabled setup downloads and verifies the pinned runtime and validates
the executable in background workers before saving the profile override. Errors
leave the override unchanged. Cancel or closing setup invalidates pending results.
Inherited and Disabled modes do not download the runtime unless another eligible
global launch needs it. Manual recovery and runtime installation never rename or
replace original game DLLs.

For scripting compatibility, `processlasso-linux-game --mfg %command%` requires MFG and
`--no-mfg` suppresses it for one launch. Required/forced setup errors stop before
launch. Automatic mode falls back to one normal launch only for failures found
before a game process is spawned; it does not retry after spawning.

The user-level `processlasso-linux-mfg` configuration command remains available. From
the source checkout, install the wrapper modules and helper with:

```sh
bash scripts/install-mfg.sh
```

The script copies files under `$XDG_DATA_HOME/processlasso-linux/` (default
`~/.local/share/processlasso-linux/`) and places the helper in `~/.local/bin/`. The
separate release installer can be run manually with
`python3 scripts/download-mfg.py`. `processlasso-linux-mfg` can list mappings, configure
an explicit profile path, and inspect a launch plan:

```sh
processlasso-linux-mfg list
processlasso-linux-mfg configure 12345678-1234-1234-1234-123456789abc \
  --exe "/path/to/Game/Binaries/Win64/Game.exe"
processlasso-linux-mfg inspect 12345678-1234-1234-1234-123456789abc
```

## Launch

Keep the game's existing Steam launch command:

```text
processlasso-linux-game %command%
```

The global option and each profile override apply to normal game launches while
preserving configured gamemoderun/MangoHud wrappers and the session marker. To
override MFG for one launch, put `--mfg` or `--no-mfg` before `%command%`:

```text
processlasso-linux-game --mfg %command%
processlasso-linux-game --no-mfg %command%
```

The launch wrapper passes through an explicitly configured
`PROTON_NVIDIA_NVCUDA` value and leaves the variable unset when it was not set by
the launching environment. To opt in for a runner that supports Proton's NVIDIA
CUDA bridge, set it in the game's launch options:

```text
PROTON_NVIDIA_NVCUDA=1 processlasso-linux-game %command%
```

This variable only enables the bridge when the selected runner provides it. It
does not install missing runner support or guarantee that a game supports MFG.
Runner selection and bridge installation remain part of the user's Proton setup.

These command-line choices are per-launch overrides and do not change saved
settings. `--mfg` takes precedence over global and profile modes and requires a
usable profile configuration; preparation errors stop before launch. `--no-mfg`
takes precedence over all settings and bypasses MFG for that launch. Automatic
mode falls back to one normal launch only when eligibility or setup fails before
a game process is spawned and any attempted deployment is proven absent. It does
not retry after spawning, and uncertain cleanup requires manual recovery.

## Deployment and ownership

Automatic DLL-name selection inspects normal and delay PE imports for a
supported, unused name. An explicit override may select a supported name for
games whose loading behavior needs it. The chosen name must be one the game
loads; random names will not load. An imported name can load too late for frame
generation, and PE imports do not prove that the game loads the DLL early
enough. Confirm the unlocker's menu/status in the game. Bink routes requiring
original DLL renaming are excluded.

Deployment creates an exclusive symlink beside the rendering executable and
holds a per-directory lock for the session. Existing entries, including
case-insensitive aliases and dangling links, are never replaced; name selection
uses another supported imported DLL name when available. The matching Wine
native/builtin DLL override is added while unrelated overrides are preserved.
The Windows DLL remains in application data, which Steam/Proton's container must
be able to access.

A supported proxy-name symlink targeting `MFGUnlocker.dll` or `RTXMFG.dll` blocks
deployment, including case variants and dangling links. Automatic mode does not
continue with a second loader name. Wait until all game processes have exited,
inspect the link, and remove it only when it is confirmed stale.

The supervisor waits for descendant processes, including detached children
adopted through Linux's subreaper mechanism. A game handed to an already-running
external service falls outside that process tree and requires separate
compatibility testing. Terminating the wrapper forwards signals and waits for
tracked game processes. On normal exit or launch failure, cleanup removes only
the original owned symlink. Settings and logs created by the unlocker remain in
the game directory for future launches.

SIGKILL, power failure, or system crashes can leave a symlink behind. Inspect
the entry and verify the game is stopped before manually removing it. If setup
cannot prove that a partial link was removed, automatic mode stops and reports
that manual recovery is needed instead of continuing the game launch. If
supervision cannot prove that descendants finished, the wrapper also preserves
the link. Remove a retained link only after verifying its target and that no game
process still uses it.
