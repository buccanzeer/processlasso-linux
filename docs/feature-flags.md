# Optional hardware features

processlasso-linux detects whether optional controls apply to the current hardware
and desktop session. Supported features have an enable switch in **Settings**.
Those switches default on for supported systems, and remain available there
when a feature is turned off. Unsupported feature controls are hidden.

Turning a switch off hides its related controls in Settings and Game Mode while
preserving saved preferences. The feature gate also prevents new runtime
actions. Turning it back on restores access to the saved preferences.

## NVIDIA DLSS Multi Frame Generation

The MFG switch is shown for recognized NVIDIA GeForce RTX 20, 30, 40, and 50
series GPUs. Detection is conservative; unrecognized models do not expose the
controls. The switch controls MFG support in Game Mode. Global automatic MFG
and per-game **Enabled** settings remain opt-in choices, and existing global
and per-game preferences are retained while the feature switch is off.

Hardware detection does not establish that a particular game, runner, driver,
or anti-cheat configuration is compatible. Game Mode continues to apply its
existing per-launch eligibility checks. See [MFG setup and launch behavior](mfg.md).
An explicit `--mfg` launch option cannot bypass a disabled or unsupported MFG
feature switch.

## AMD scheduler hints

The scheduler switch is shown when the CPU reports X3D preferred-CCD control.
When enabled, the Game Mode cache/frequency preference may apply while a game
session is active. If the switch is turned off during a session, Game Mode
attempts to restore the scheduler mode it previously took ownership of and
retries restoration after a failed helper write. Other CPU affinity and priority
policies are unchanged by this switch.

## Launch autofocus

The autofocus switch is available for KDE Wayland sessions. When enabled, the
global and per-game focus controls appear in Game Mode. The per-game setting can
inherit the global preference, enable focus, or disable it. The saved focus
preferences remain intact while autofocus is switched off. Its default policy
remains opt-in through the Game Mode focus settings. The `--focus-game` launch
option cannot bypass a disabled or unsupported switch; the ordinary game launch
continues without autofocus.

## Monitoring

The feature switches do not include a GPU-monitoring flag. GPU monitoring keeps
its existing controls and configuration.
