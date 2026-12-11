"""Check global MFG eligibility before optional runtime preparation (GLOBAL-MFG02).

Boundaries: eligibility reads process identity, executable imports, and install
evidence. Recursive scans stay within the selected strict install root; automatic
preparation requests runtime setup only after all positive checks pass.
"""
from __future__ import annotations
import os
from pathlib import Path
from game_identity import STEAM_APP_ID_KEYS, steam_manifests
from mfg_deployment import validate_deployment_method, MfgRecoveryRequired, merge_launch_environment, plan_deployment, select_dll_name
from mfg_discovery import MAX_SCAN_ENTRIES, discover_executables
from mfg_pe import validate_x64_pe
from mfg_runtime import DEFAULT_DLL, ensure_runtime, runtime_ready

_ANTI_CHEAT_NAMES = {
    'easyanticheat','easyanticheat_eos','easyanticheat.exe','easyanticheat_x64.dll',
    'easyanticheat_eos.exe','easyanticheat_eos_sdk.dll','easyanticheat_launcher.exe',
    'easyanticheat_setup.exe','easyanticheat_eos_setup.exe','easyanticheat_eos_x64.dll',
    'battleye','beservice.exe','beservice_x64.exe','beclient.dll','beclient_x64.dll',
    'start_protected_game.exe','eac_launcher.exe','anticheatexpert','vanguard','vgk.sys',
}


class AutoMfgUnavailable(ValueError):
    """Report an automatic-mode skip while normal launch remains available (GLOBAL-MFG01).

    This exception represents a best-effort setup failure before command
    supervision starts or while acquiring the pre-spawn deployment lease.
    """


def ephemeral_profile(environment):
    """Build a transient profile identity from one Steam app ID and safe manifest.

    Requires exactly one numeric Steam app ID and validated install-root
    metadata. Returns the manifest title and Steam alias without writing a game
    profile or changing the catalog; otherwise raises ``AutoMfgUnavailable``.
    """
    appids = {str(environment[key]) for key in STEAM_APP_ID_KEYS if environment.get(key) and str(environment[key]).isdigit()}
    if len(appids) != 1:
        raise AutoMfgUnavailable('automatic MFG needs one unambiguous Steam game identity')
    appid = next(iter(appids))
    manifest = steam_manifests(require_install_directory=True).get(appid)
    if manifest is None:
        raise AutoMfgUnavailable('automatic MFG has no scoped Steam installation metadata')
    return {'id':'','name':manifest[0],'source_aliases':['steam:'+appid],'executable_aliases':[]}


def _scoped_roots(profile,manifests,executable):
    """Return evidence roots and whether each root may be scanned recursively.

    The executable's parent is always a direct-entry scope. A selected Steam
    install root containing the executable adds recursive scope for that app.
    """
    roots = {executable.parent:False}
    for alias in profile.get('source_aliases',[]):
        if isinstance(alias,str) and alias.startswith('steam:'):
            metadata = manifests.get(alias.split(':',1)[1])
            if metadata is not None:
                root = Path(metadata[1]).resolve()
                if executable.is_relative_to(root):
                    roots[root] = True
    return roots


def _installation_evidence(roots):
    """Require a valid x64 Streamline FG component and no scoped anti-cheat marker.

    Searches for ``sl.dlss_g.dll`` and known anti-cheat names within the supplied
    bounded scopes. Directory and file symlinks are excluded from traversal and
    component evidence. A selected install root permits plugin subtrees such as
    UE Streamline; without one, checks use direct executable-parent entries only
    (GLOBAL-MFG02). Unreadable or over-limit scans raise ``AutoMfgUnavailable``.
    """
    scopes = [(root,recursive) for root,recursive in roots.items() if not any(root != parent and recursive_parent and root.is_relative_to(parent) for parent,recursive_parent in roots.items())]
    scanned = 0
    frame_generation = False
    def scan_error(error):
        """Propagate scan errors so incomplete evidence blocks automatic setup."""
        raise error
    for root,recursive in scopes:
        for directory,dirs,files in os.walk(root,followlinks=False,onerror=scan_error):
            base = Path(directory)
            entries = dirs+files
            scanned += len(entries)
            if scanned > MAX_SCAN_ENTRIES:
                raise AutoMfgUnavailable('automatic MFG installation evidence scan limit exceeded')
            if any(name.casefold() in _ANTI_CHEAT_NAMES and ((base/name).is_file() or (base/name).is_dir()) for name in entries):
                raise AutoMfgUnavailable('automatic MFG skipped a recognized anti-cheat installation')
            dirs[:] = [name for name in dirs if recursive and not (base/name).is_symlink() and (base/name).resolve().is_relative_to(root)]
            for name in files:
                component = base/name
                if name.casefold() != 'sl.dlss_g.dll' or component.is_symlink() or not component.is_file() or not component.resolve().is_relative_to(root):
                    continue
                try:
                    validate_x64_pe(component)
                except (OSError,ValueError):
                    continue
                frame_generation = True
    if not frame_generation:
        raise AutoMfgUnavailable('automatic MFG requires a scoped x64 sl.dlss_g.dll frame-generation component')


def prepare_automatic(profile,settings,argv,environment,*,dll_path=None):
    """Build a best-effort launch plan after identity, FG, and proxy checks pass.

    ``profile`` and ``settings`` provide identity and per-game hints; ``argv``
    and ``environment`` provide the active launch context. ``dll_path`` can pin
    a runtime path for callers that supply one.
    A saved executable takes precedence; otherwise exactly one confident
    discovery candidate is required. Requires a valid Streamline FG component,
    no scoped anti-cheat marker, a free supported proxy name, and compatible Wine
    overrides before downloading or using the runtime. Returns the deployment
    plan and merged environment, or raises ``AutoMfgUnavailable`` for a
    pre-launch skip. The saved deployment method defaults to symlink (PLL-MFG-010).
    GLOBAL07 retained-proxy errors propagate as ``MfgRecoveryRequired`` so the
    caller requires manual recovery. The returned copied environment preserves
    an explicitly inherited ``PROTON_NVIDIA_NVCUDA`` value and defaults it to ``1``
    when absent (PLL-MFG-011). The input mapping remains unchanged.
    """
    try:
        method = validate_deployment_method(settings.get('deployment_method','symlink'))
        manifests = steam_manifests(require_install_directory=True)
        saved = settings.get('executable')
        if saved and Path(saved).is_file():
            executable = Path(saved)
        else:
            candidates = [candidate for candidate in discover_executables(profile,[argv],manifests=manifests) if candidate.automatic]
            if len(candidates) != 1:
                raise AutoMfgUnavailable('automatic MFG needs exactly one confident rendering executable')
            executable = candidates[0].path
        executable,name = select_dll_name(executable,settings.get('dll_name'))
        _installation_evidence(_scoped_roots(profile,manifests,executable))
        merged = merge_launch_environment(environment,name)
        runtime = Path(dll_path or DEFAULT_DLL)
        if not runtime_ready(runtime):
            if dll_path is not None:
                raise AutoMfgUnavailable('automatic MFG runtime override is missing or invalid')
            runtime = ensure_runtime()
        plan = plan_deployment(executable,runtime,name,method)
        return plan,merged
    except (AutoMfgUnavailable,MfgRecoveryRequired):
        raise
    except Exception as exc:
        raise AutoMfgUnavailable(str(exc)) from exc
