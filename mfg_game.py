#!/usr/bin/env python3
"""Configure MFG per game and prepare immutable launch plans (MFG03).

Boundaries: profile lookup reads the existing catalog, while MFG settings are
stored separately. Launch preparation snapshots the inherited environment and
does not mutate the game catalog or process environment.
"""
from __future__ import annotations
import argparse
import copy
import fcntl
from contextlib import ExitStack
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sys
import tempfile
from types import MappingProxyType
from typing import Mapping
from daemon_client import DaemonClient, DaemonProtocolError, SettingsRejected
from game_identity import STEAM_APP_ID_KEYS, executable_alias
from feature_flags import feature_enabled
from mfg_auto import AutoMfgUnavailable, ephemeral_profile, prepare_automatic
from mfg_deployment import DEPLOYMENT_METHODS, validate_deployment_method, DeploymentPlan, OwnedDeployment, merge_launch_environment, plan_deployment
from mfg_discovery import discover_executables
from mfg_runtime import DEFAULT_DLL
from mfg_pe import SUPPORTED_NAMES
from mfg_supervision import SupervisionError, supervise

CONFIG_DIR = Path(os.environ.get('XDG_CONFIG_HOME',Path.home()/'.config'))/'processlasso-linux'


def read_json(path,default=None):
    """Read a JSON object, using a default only when an optional file is absent.

    Raises ``ValueError`` for a JSON value other than an object, and propagates
    file and decoding errors to the caller.
    """
    try:
        value = json.loads(Path(path).read_text())
    except FileNotFoundError:
        if default is not None:
            return default
        raise
    if not isinstance(value,dict):
        raise ValueError(f'configuration must be an object: {path}')
    return value


def get_game_settings(game_id,config_path=None):
    """Return a detached settings dictionary for one catalog UUID (MFGUI03).

    Returns an empty dictionary when the UUID has no saved mapping. Invalid
    settings container types raise ``ValueError``; changes to the returned
    dictionary do not mutate the loaded configuration.
    """
    config = read_json(config_path or CONFIG_DIR/'mfg.json',{'version':1,'games':{}})
    games = config.get('games',{})
    if not isinstance(games,dict) or not isinstance(games.get(game_id,{}),dict):
        raise ValueError('MFG games and profile settings must be objects')
    return copy.deepcopy(games.get(game_id,{}))


def update_game_settings(game_id,settings,config_path=None):
    """Merge settings for one UUID while preserving concurrent profile updates (MFGUI03).

    Takes a persistent file lock, reloads the current settings, and merges only
    the supplied keys into the selected UUID. Other UUIDs and unrelated keys
    remain intact. A ``None`` or ``auto`` DLL name removes that override.
    Invalid IDs, containers, or deployment methods raise ``ValueError`` (PLL-MFG-010).
    """
    if not isinstance(game_id,str) or not game_id or not isinstance(settings,dict):
        raise ValueError('game ID and settings object are required')
    if 'deployment_method' in settings:
        validate_deployment_method(settings['deployment_method'])
    path = Path(config_path or CONFIG_DIR/'mfg.json')
    path.parent.mkdir(parents=True,exist_ok=True)
    with path.with_name(path.name+'.lock').open('a+b') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        config = read_json(path,{'version':1,'games':{}})
        games = config.setdefault('games',{})
        if not isinstance(games,dict) or not isinstance(games.get(game_id,{}),dict):
            raise ValueError('MFG games and profile settings must be objects')
        selected = copy.deepcopy(games.get(game_id,{}))
        selected.update(copy.deepcopy(settings))
        if selected.get('dll_name') in (None,'auto'):
            selected.pop('dll_name',None)
        games[game_id] = selected
        save_config(path,config)


class ProfileNotFound(ValueError):
    """Report when an identity does not match a catalog profile (MFG05).

    Automatic optional launches may use this condition to bypass MFG when no
    profile is identified. Explicit identities and required MFG launches
    propagate it as a configuration error.
    """


def resolve_profile(catalog,game,argv,environment):
    """Resolve exactly one existing profile from explicit or launch identity.

    Explicit UUIDs, names, and Steam aliases take precedence. Otherwise Steam
    environment aliases are checked before safe executable aliases. No match
    raises ``ProfileNotFound``; ambiguous matches raise ``ValueError``
    and require an explicit unique profile. The catalog is read-only.
    """
    games = catalog.get('game_mode',{}).get('games',[])
    if game:
        matches = [record for record in games if game in (record.get('id'),record.get('name')) or game in record.get('source_aliases',[])]
    else:
        sources = {'steam:'+str(environment[key]) for key in STEAM_APP_ID_KEYS if environment.get(key) and str(environment[key]).isdigit()}
        matches = [record for record in games if sources.intersection(record.get('source_aliases',[]))]
        if not matches:
            alias = executable_alias(argv)
            unsafe = {'','wine','wine64','python','python3','bash','sh','steam','env','gamemoderun','mangohud'}
            matches = [record for record in games if alias not in unsafe and alias in {str(item).casefold() for item in record.get('executable_aliases',[])}]
    if not matches:
        raise ProfileNotFound('no existing processlasso-linux UUID, name, or Steam alias matches this game')
    if len(matches) != 1:
        raise ValueError('ambiguous game identity; choose a unique processlasso-linux UUID')
    return matches[0]


@dataclass(frozen=True)
class LaunchPlan:
    """Pair a frozen deployment plan and environment with its activation mode.

    ``environment`` is exposed as a read-only mapping so launch preparation
    preserves inherited session markers and Wine policy. ``automatic`` marks
    plans whose pre-spawn lease failure may safely request normal launch.
    """
    deployment: DeploymentPlan
    environment: Mapping[str,str]
    automatic: bool = False


def resolve_activation(cli_enabled,profile_settings,global_enabled):
    """Return ``off``, ``required``, or ``automatic`` using activation precedence.

    ``cli_enabled`` wins over a per-profile Boolean; missing or null profile
    values inherit ``global_enabled``. (GLOBAL-MFG01).
    """
    if cli_enabled is False:
        return 'off'
    if cli_enabled is True:
        return 'required'
    selected = profile_settings.get('enabled') if isinstance(profile_settings,dict) else None
    if selected is False:
        return 'off'
    if selected is True:
        return 'required'
    return 'automatic' if global_enabled is True else 'off'


def prepare_launch(game,argv,environment,*,enabled=None,config_path=None,catalog_path=None,dll_path=None,catalog_override=None):
    """Resolve activation and prepare required or automatic MFG (GLOBAL-MFG01).

    Hardware support and the saved feature switch gate all activation, including
    CLI requests (PLL-FLAGS-001).
    ``game`` selects an optional profile; ``argv`` and ``environment`` provide
    launch identity and inherited process policy. ``enabled`` is the CLI override.
    ``catalog_override`` supplies the caller’s committed shared settings.
    An explicit ``catalog_path`` supports offline inspection; runtime preparation
    requires a supplied catalog and never reads the legacy config.json.
    The per-account MFG executable mapping still comes from the local MFG file.
    Returns ``None`` when activation is off, otherwise an immutable ``LaunchPlan``.
    CLI activation overrides per-game Enabled/Disabled, then the saved global
    option applies to inherited profiles. Automatic mode can use a transient Steam
    identity without writing a profile, and raises ``AutoMfgUnavailable`` when
    pre-launch eligibility or setup fails. Catalog read errors become optional
    skips only when CLI activation is unset and no saved mapping requires MFG;
    explicit CLI or known required profile activation keeps them strict (GLOBAL05).
    Required and automatic plans use the saved deployment method, defaulting to
    symlink (PLL-MFG-010). Required mode returns a plan or raises configuration errors, using an already
    installed runtime. Prepared launch environments preserve an explicitly
    inherited ``PROTON_NVIDIA_NVCUDA`` value and default it to ``1`` when absent
    (PLL-MFG-011). Skipped launches retain their original environment.
    """
    if enabled is False:
        return None
    mappings = {}
    config_error = None
    try:
        config = read_json(config_path or CONFIG_DIR/'mfg.json',{'version':1,'games':{}})
        mappings = config.get('games',{})
        if not isinstance(mappings,dict):
            raise ValueError('MFG games must be an object keyed by catalog UUID')
    except (OSError,ValueError,TypeError) as exc:
        config_error = exc
    known_required = isinstance(mappings,dict) and any(isinstance(value,dict) and value.get('enabled') is True for value in mappings.values())
    try:
        if catalog_override is None and catalog_path is None:
            raise ValueError('a caller catalog is required for MFG preparation')
        catalog = catalog_override if catalog_override is not None else read_json(catalog_path)
        game_mode = catalog.get('game_mode',{})
        if not isinstance(game_mode,dict):
            raise ValueError('game_mode must be an object')
        # Gate before discovery, automatic preparation, or deployment (PLL-FLAGS-001).
        if not feature_enabled(catalog, 'nvidia_mfg'):
            if enabled is True:
                raise ValueError('NVIDIA MFG is disabled or unsupported; enable it in Settings on a supported GeForce RTX GPU')
            return None
        global_enabled = game_mode.get('mfg_auto') is True
    except (OSError,ValueError,TypeError) as exc:
        if enabled is None and config_error is None and not known_required:
            raise AutoMfgUnavailable(f'MFG catalog unavailable: {exc}') from exc
        raise
    if config_error is not None:
        if global_enabled and enabled is None:
            raise AutoMfgUnavailable(str(config_error)) from config_error
        raise config_error
    if enabled is None and not global_enabled and not any(isinstance(value,dict) and value.get('enabled') is True for value in mappings.values()):
        return None
    try:
        profile = resolve_profile(catalog,game,argv,environment)
    except ProfileNotFound:
        if global_enabled and enabled is None:
            if game:
                raise AutoMfgUnavailable('automatic MFG profile was not found') from None
            profile = ephemeral_profile(environment)
        elif enabled is None and not game:
            return None
        else:
            raise
    except ValueError as exc:
        if global_enabled and enabled is None:
            raise AutoMfgUnavailable(str(exc)) from exc
        raise
    settings = mappings.get(profile['id'])
    if settings is None:
        settings = {}
    mode = resolve_activation(enabled,settings,global_enabled)
    if mode == 'off':
        return None
    if not isinstance(settings,dict):
        error = 'MFG profile settings must be an object'
        if mode == 'automatic':
            raise AutoMfgUnavailable(error)
        raise ValueError(error)
    if mode == 'automatic':
        deployment,merged = prepare_automatic(profile,settings,argv,environment,dll_path=dll_path)
        return LaunchPlan(deployment,MappingProxyType(merged),True)
    if not settings:
        raise ValueError('configure MFG for this profile in Game Mode first')
    executable = settings.get('executable')
    if not executable or not Path(executable).is_file():
        if settings.get('enabled') is not True:
            raise ValueError('enable and configure MFG for this profile in Game Mode first')
        candidates = [candidate for candidate in discover_executables(profile,[argv]) if candidate.automatic]
        if len(candidates) != 1:
            raise ValueError('MFG executable is missing or ambiguous; select it in Game Mode MFG setup')
        executable = candidates[0].path
    runtime = dll_path or DEFAULT_DLL
    if not Path(runtime).is_file():
        raise ValueError('MFG runtime is missing; open Game Mode MFG setup to install it')
    plan = plan_deployment(executable,runtime,settings.get('dll_name'),settings.get('deployment_method','symlink'))
    merged = merge_launch_environment(environment,plan.dll_name)
    return LaunchPlan(plan,MappingProxyType(merged))


def run_mfg_launch(plan,command):
    """Run argv while retaining the owned link and directory lock.

    Returns the supervised command status. For automatic plans only, errors
    acquiring the deployment lease raise ``AutoMfgUnavailable`` only with proven
    safe cleanup/absence (GLOBAL04), before spawn so
    the caller can launch normally. Uncertain rollback remains terminal and
    preserves the path for manual recovery. Once supervision begins, failures
    remain terminal and unproven descendants keep the deployment for recovery.
    """
    deployment = OwnedDeployment(plan.deployment)
    with ExitStack() as stack:
        try:
            lease = stack.enter_context(deployment)
        except (OSError,ValueError) as exc:
            if deployment.safe_to_fallback is not True:
                raise RuntimeError("MFG deployment cleanup is unproven; inspect retained proxy for manual recovery") from exc
            if plan.automatic:
                raise AutoMfgUnavailable(str(exc)) from exc
            raise
        try:
            return supervise(command,dict(plan.environment))
        except SupervisionError:
            lease.preserve_for_recovery()
            raise


def save_config(path,value):
    """Atomically write the separate MFG settings object at ``path``.

    Parent directories are created as needed; entries supplied in ``value``
    are serialized together without changing the game catalog.
    """
    path = Path(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    fd,temporary = tempfile.mkstemp(prefix='.mfg-',dir=path.parent)
    try:
        with os.fdopen(fd,'w') as output:
            json.dump(value,output,indent=2)
            output.write('\n')
        os.replace(temporary,path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main(arguments=None):
    """Run the configure, list, or inspect command for per-game MFG settings.

    Configure persists the selected symlink/copy method and inspect reports it
    (PLL-MFG-010). Returns zero on success and one for configuration or filesystem errors.
    Settings remain in the separate MFG file; catalog records are only read.
    """
    parser = argparse.ArgumentParser(prog='processlasso-linux-mfg')
    parser.add_argument('--config',type=Path,default=CONFIG_DIR/'mfg.json')
    parser.add_argument('--catalog',type=Path,help='explicit offline catalog; defaults to shared account settings')
    sub = parser.add_subparsers(dest='action',required=True)
    configure = sub.add_parser('configure')
    configure.add_argument('game')
    configure.add_argument('--exe',type=Path,required=True)
    configure.add_argument('--dll-name',choices=('auto',)+SUPPORTED_NAMES,default='auto')
    configure.add_argument('--deployment-method',choices=DEPLOYMENT_METHODS,default='symlink')
    configure.add_argument('--disabled',action='store_true')
    sub.add_parser('list')
    inspect = sub.add_parser('inspect')
    inspect.add_argument('game')
    inspect.add_argument('--dll',type=Path)
    args = parser.parse_args(arguments)
    try:
        if args.catalog is not None:
            catalog = read_json(args.catalog)
        else:
            client = DaemonClient()
            shared = client.get_settings().settings
            account = client.get_settings(scope="account").settings
            catalog = {**account, "features": shared.get("features", {})}
        config = read_json(args.config,{'version':1,'games':{}})
        if args.action == 'list':
            for profile in catalog.get('game_mode',{}).get('games',[]):
                print(json.dumps({'id':profile['id'],'name':profile['name'],'mfg':config.get('games',{}).get(profile['id'])}))
        elif args.action == 'configure':
            profile = resolve_profile(catalog,args.game,[],{})
            if not args.exe.is_absolute() or not args.exe.is_file():
                raise ValueError('--exe must name an existing absolute executable path')
            entry = {'executable':str(args.exe.resolve()),'enabled':not args.disabled}
            entry['dll_name'] = args.dll_name
            entry['deployment_method'] = args.deployment_method
            update_game_settings(profile['id'],entry,args.config)
            print(f'Configured {profile["name"]} ({profile["id"]})')
        else:
            plan = prepare_launch(args.game,[],os.environ,enabled=True,config_path=args.config,catalog_override=catalog,dll_path=args.dll)
            print(json.dumps({'executable':str(plan.deployment.executable),'dll':str(plan.deployment.dll),'destination':str(plan.deployment.destination),'deployment_method':plan.deployment.deployment_method,'WINEDLLOVERRIDES':plan.environment['WINEDLLOVERRIDES']},indent=2))
        return 0
    except (OSError,ValueError,TypeError,KeyError,DaemonProtocolError,SettingsRejected) as exc:
        print(f'processlasso-linux-mfg: {exc}',file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
