"""Discover Windows rendering executables for one processlasso-linux profile (MFGUI02).

Boundaries: discovery reads profile aliases, supplied session arguments, Steam
manifests, and candidate files. Installation walks stay within selected game
roots and skip directory symlinks; the module does not modify game directories.
"""
from __future__ import annotations
from dataclasses import dataclass
import os
from pathlib import Path
import re
from game_identity import steam_manifests
from mfg_pe import imported_dlls, validate_x64_pe

_RENDER_IMPORTS = {'d3d9.dll','d3d10.dll','d3d11.dll','d3d12.dll','dxgi.dll','vulkan-1.dll','opengl32.dll'}
_GENERIC = re.compile(r'launcher|launch(?:er)?$|setup|installer|unins|crash(?:report|handler|pad|sender|uploader)|anticheat|anti.cheat|easyanticheat|battleye|bootstrap|prereq',re.I)
_GENERIC_TITLES = {'game','client','gameclient','launcher','application','app','main','server','bootstrap','starter','shipping','win64','windows'}
MAX_SCAN_ENTRIES = 30000


def _normalized_title(value):
    """Case-fold a complete title/stem and keep only its alphanumeric characters.

    Normalizing both complete strings permits title equality despite spaces and
    punctuation without stripping suffixes or matching partial titles (UI-MFG05).
    """
    return ''.join(character for character in str(value).casefold() if character.isalnum())


@dataclass(frozen=True)
class ExecutableCandidate:
    """Describe a validated Windows executable and its selection evidence.

    ``path`` is canonical, ``reason`` explains its source and rendering evidence,
    and ``automatic`` marks candidates eligible for unambiguous auto-selection.
    """
    path: Path
    reason: str
    automatic: bool


def discover_executables(profile,session_argvs=(),*,manifests=None):
    """Return x64 PE candidates found in this profile's Steam roots or sessions.

    ``session_argvs`` supplies captured launch argument lists; ``manifests`` maps
    Steam app IDs to game install roots. Default manifest lookup requires a safe,
    positively scoped installation directory (UI-MFG04). Exact profile aliases
    and selected-session paths require rendering evidence for automatic eligibility.
    UI-MFG05 also accepts full normalized equality between a non-generic Steam
    manifest title and an executable stem inside that app's selected install root.
    Editable profile names do not provide title evidence; partial and suffix
    matches are not used.
    Installation scans avoid directory symlinks and raise ``ValueError`` when
    the entry bound is exhausted, prompting explicit executable selection.
    """
    aliases = {str(value).casefold() for value in profile.get('executable_aliases',[]) if str(value).casefold().endswith('.exe')}
    appids = {value.split(':',1)[1] for value in profile.get('source_aliases',[]) if isinstance(value,str) and value.startswith('steam:') and value.split(':',1)[1].isdigit()}
    known = steam_manifests(require_install_directory=True) if manifests is None else manifests
    roots = []
    for appid in appids:
        if appid in known:
            root = Path(known[appid][1])
            if root.is_dir():
                roots.append((root.resolve(),_normalized_title(known[appid][0])))
    sources = {}
    for argv in session_argvs:
        for argument in argv:
            path = Path(argument)
            if path.is_absolute() and path.suffix.casefold() == '.exe' and path.is_file():
                sources[path.resolve()] = True
    installation_titles = {}
    scanned = 0
    for root,title in roots:
        for directory,dirs,files in os.walk(root,followlinks=False):
            base = Path(directory)
            dirs[:] = [name for name in dirs if not (base/name).is_symlink()]
            scanned += len(dirs)+len(files)
            if scanned > MAX_SCAN_ENTRIES:
                raise ValueError('Steam installation discovery limit exceeded; select the executable manually')
            for name in files:
                path = base/name
                if path.suffix.casefold() != '.exe' or path.is_symlink():
                    continue
                resolved = path.resolve()
                if resolved.is_relative_to(root):
                    sources.setdefault(resolved,False)
                    if title and title not in _GENERIC_TITLES:
                        installation_titles.setdefault(resolved,set()).add(title)
    result = []
    for path,from_session in sorted(sources.items(),key=lambda item:str(item[0]).casefold()):
        if _GENERIC.search(path.stem):
            continue
        try:
            validate_x64_pe(path)
            imports = imported_dlls(path)
            adjacent_dlss = any(entry.name.casefold().startswith(('nvngx_dlss','sl.dlss')) and entry.suffix.casefold() == '.dll' and entry.is_file() for entry in path.parent.iterdir())
        except (OSError,ValueError,UnicodeError):
            continue
        rendering = bool(imports & _RENDER_IMPORTS) or adjacent_dlss
        exact = path.name.casefold() in aliases
        title_match = _normalized_title(path.stem) in installation_titles.get(path,set())
        automatic = rendering and (from_session or exact or title_match)
        reason = ('selected session executable' if from_session else 'exact profile executable alias' if exact else 'exact Steam manifest title' if title_match else 'Steam installation executable')
        reason += '; rendering evidence' if rendering else '; rendering behavior needs confirmation'
        result.append(ExecutableCandidate(path,reason,automatic))
    return result
