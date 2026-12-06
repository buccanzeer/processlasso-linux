# Optional hardware features

Use **Shared machine settings → General → Features** to control optional runtime actions.
Saved account preferences remain available when a machine-wide switch is off.

## NVIDIA DLSS Multi Frame Generation

MFG setup and launch require a recognized NVIDIA GeForce RTX 20, 30, 40, or 50 series GPU
and an enabled machine-wide MFG switch. Global automatic MFG
and per-game **Enabled** settings remain opt-in choices, and existing global
and per-game preferences are retained while the feature switch is off.

Hardware detection does not establish that a particular game, runner, driver,
or anti-cheat configuration is compatible. Game Mode continues to apply its
existing per-launch eligibility checks. See [MFG setup and launch behavior](mfg.md).
An explicit `--mfg` launch option cannot bypass a disabled or unsupported MFG
feature switch.

## AMD scheduler hints

Scheduler hints require X3D preferred-CCD control.
When enabled, the Game Mode cache/frequency preference may apply while a game
session is active. If the switch is turned off during a session, Game Mode
attempts to restore the scheduler mode it previously took ownership of and
retries restoration after a failed helper write. Other CPU affinity and priority
policies are unchanged by this switch.

## Launch autofocus

Launch autofocus requires a KDE Wayland session. The global and per-game focus options
are configured under **My game settings**. The per-game setting can
inherit the global preference, enable focus, or disable it. The saved focus
preferences remain intact while autofocus is switched off. Its default policy
remains opt-in through the Game Mode focus settings. The `--focus-game` launch
option cannot bypass a disabled or unsupported switch; the ordinary game launch
continues without autofocus.

## Monitoring

The feature switches do not include a GPU-monitoring flag. GPU monitoring keeps
its existing controls and configuration.
