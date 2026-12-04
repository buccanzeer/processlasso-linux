"""Project portable settings and plan explicit migration conflicts.

``plan_migration`` accepts decoded configuration snapshots and returns complete
replacement sections, conflict evidence, and a flag for omitted launch overrides.
PLL-STATUS-001 defines the import and conflict-selection contract. Recognized
fields are shape-checked before they enter the plan. An unsupported explicit
legacy ``nice.type`` raises ``ValueError`` so the source can be corrected;
unsupported committed values remain available as conflict evidence and can be
replaced only when the caller selects the proposed value. Unknown committed
fields are retained when a section is copied forward.

Boundaries:
    This module reads and returns in-memory values only. Callers handle user
    choices, revision checks, persistence, and daemon communication.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from math import isfinite
from typing import Callable

from config import LEGACY_MONITOR_INTERVAL_KEYS, monitor_interval_ms


@dataclass(frozen=True)
class MigrationConflict:
    """Copied evidence for a differing value at one portable settings path.

    ``shared`` is the currently committed value and ``local`` is the projected
    value proposed for import. The path identifies the setting or record group.
    """

    path: str
    shared: object
    local: object


@dataclass(frozen=True)
class MigrationPlan:
    """Result of planning portable changes without applying them.

    ``changes`` maps setting sections to complete replacements. ``conflicts``
    records differences encountered during planning, and
    ``omitted_launch_overrides`` reports whether launch fields were skipped.
    """

    changes: dict
    conflicts: tuple[MigrationConflict, ...]
    omitted_launch_overrides: bool


# Explicit field contracts prevent extension objects or account-local state escaping.
_SECTION_FIELDS = {
    "features": {"nvidia_mfg", "scheduler_hints", "launch_autofocus"},
    "cpu": {"default_affinity"},
    "probalance": {"enabled", "cpu_threshold_percent", "consecutive_seconds",
                   "nice_adjustment", "nice_floor", "restore_threshold_percent",
                   "restore_hysteresis_seconds", "exempt_patterns"},
    "monitor": {"interval_ms"},
    "scheduler": {"normal_preference"},
    "game_mode": {"defaults_initialized", "ccd_preference", "affinity", "nice",
                  "focus_game", "mfg_auto", "wrappers", "environment"},
}
_POLICY_FIELDS = {"policy_id", "process_name", "affinity", "nice", "nice_mode",
                  "nice_offset", "nice_floor", "nice_ceiling", "ionice_class", "ionice_level"}
_GAME_FIELDS = {"id", "name", "source_aliases", "executable_aliases", "affinity",
                "nice", "wrappers", "environment", "focus_game"}
_LAUNCH_FIELDS = {"wrappers", "environment"}
_BOOL_FIELDS = {"nvidia_mfg", "scheduler_hints", "launch_autofocus", "enabled",
                "defaults_initialized", "focus_game", "mfg_auto"}
_INT_FIELDS = {"interval_ms", "consecutive_seconds", "nice_adjustment", "nice_floor",
               "restore_hysteresis_seconds", "nice_offset", "nice_ceiling",
               "ionice_class", "ionice_level"}
_STRING_FIELDS = {"policy_id", "process_name", "id", "name", "nice_mode"}
_MISSING = object()


def _equal(left: object, right: object) -> bool:
    """Compare projected JSON values while preserving their exact types.

    Python treats booleans as integers for equality, so values such as ``True``
    and ``1`` must still count as a conflict in settings snapshots.
    """
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_equal(v, right[k]) for k, v in left.items())
    if isinstance(left, list):
        return len(left) == len(right) and all(_equal(a, b) for a, b in zip(left, right))
    return left == right


def _project_value(key: str, value: object, *, strict: bool = True) -> object:
    """Validate a recognized field and return its portable representation.

    Unsupported types and shapes return the private missing sentinel. An
    unsupported explicit legacy ``nice.type`` raises ``ValueError`` in strict
    mode, while non-strict projection preserves that value for committed-state
    comparison. Container fields are filtered to supported scalar members
    before entering the portable plan.
    """
    if key in _BOOL_FIELDS:
        return value if type(value) is bool else _MISSING
    if key in _INT_FIELDS:
        return value if type(value) is int or (value is None and key in {"ionice_class", "ionice_level"}) else _MISSING
    if key in _STRING_FIELDS:
        return value if isinstance(value, str) else _MISSING
    if key in {"cpu_threshold_percent", "restore_threshold_percent"}:
        return value if type(value) is int or (type(value) is float and isfinite(value)) else _MISSING
    if key in {"ccd_preference", "normal_preference"}:
        return value if value is None or value in ("cache", "frequency") else _MISSING
    if key in {"default_affinity", "affinity"}:
        return value if value is None or isinstance(value, str) else _MISSING
    if key in {"source_aliases", "executable_aliases", "exempt_patterns", "wrappers", "environment"}:
        if key in _LAUNCH_FIELDS and value in ("inherit", "disabled"):
            return value
        if not isinstance(value, list):
            return _MISSING
        # Path-shaped aliases can expose account-local filesystem locations.
        return [item for item in value if isinstance(item, str) and
                (key not in {"source_aliases", "executable_aliases"} or
                 not ("/" in item or "\\" in item or item.startswith("~") or
                      (len(item) >= 2 and item[0].isalpha() and item[1] == ":")))]
    if key == "nice":
        if value is None or type(value) is int or value in ("inherit", "disabled"):
            return value
        if isinstance(value, dict):
            if "type" in value and value["type"] not in ("absolute", "offset"):
                if strict:
                    raise ValueError("nice.type must be absolute or offset; correct the legacy policy")
                return value
            return {k: deepcopy(v) for k, v in value.items()
                    if (k == "type" and isinstance(v, str)) or
                    (k in {"value", "offset", "floor", "ceiling"} and type(v) is int)}
    return _MISSING


def _project(record: dict, fields: set[str], include_launch: bool, *, strict: bool = True) -> dict:
    """Build a copied record from recognized fields with supported shapes.

    Launch fields are included only when the caller opted in. The result contains
    no references to mutable containers in the input record.
    """
    result = {}
    for key in sorted(record.keys() & fields):
        if key in _LAUNCH_FIELDS and not include_launch:
            continue
        if fields == _POLICY_FIELDS and key == "nice" and not (
                record[key] is None or type(record[key]) is int):
            continue
        value = _project_value(key, record[key], strict=strict)
        if value is not _MISSING:
            result[key] = value
    return result


def _tokens(record: dict, games: bool) -> set[tuple[str, str]]:
    """Return identity tokens used to group records that may overlap.

    Policy names compare without case. Game records group by stable ID, folded
    name, and source or executable aliases so alias bridges receive one decision.
    """
    if not games:
        result = {("process", record["process_name"].strip().casefold())}
        if isinstance(record.get("policy_id"), str) and record["policy_id"]:
            result.add(("policy_id", record["policy_id"]))
        return result
    result = {("id", record["id"])}
    if record.get("name"):
        result.add(("name", record["name"].casefold()))
    for key in ("source_aliases", "executable_aliases"):
        aliases = _project_value(key, record.get(key, []))
        if isinstance(aliases, list):
            result.update((key, alias.casefold() if key == "executable_aliases" else alias)
                          for alias in aliases if alias.strip())
    return result


def _merge_records(shared: list, local: list, *, games: bool, include_launch: bool,
                   resolve: Callable[[str, object, object], bool]) -> list:
    """Append disjoint records and resolve each overlapping identity group.

    Existing order is retained, followed by additions in local order. A conflict
    decision selects the local group as a whole; stable-ID matches retain unknown
    committed fields and launch overrides omitted from the import.
    """
    fields = _GAME_FIELDS if games else _POLICY_FIELDS
    identity = "id" if games else "policy_id"
    required = ("id", "name") if games else ("process_name",)
    projected = [_project(r, fields, include_launch) for r in local if isinstance(r, dict)]
    projected = [r for r in projected if all(isinstance(r.get(k), str) and r[k].strip()
                                            for k in required)]
    seen_ids = set()
    for record in projected:
        stable_id = record.get(identity)
        if not isinstance(stable_id, str) or not stable_id:
            continue
        if stable_id in seen_ids:
            path = "game_mode.games" if games else "process_policies"
            raise ValueError(f"{path}: duplicate {identity} {stable_id!r}; correct the legacy list")
        seen_ids.add(stable_id)
    # Grouping both snapshots together makes duplicate policies and alias bridges
    # share one conflict decision, preserving each connected identity group intact.
    nodes = [(False, i, r) for i, r in enumerate(shared) if isinstance(r, dict) and
             all(isinstance(r.get(k), str) and r[k].strip() for k in required)]
    nodes += [(True, i, r) for i, r in enumerate(projected)]
    parents = list(range(len(nodes)))

    def root(index: int) -> int:
        """Find the representative for a record group and compress its path."""
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    representatives = {}
    for index, node in enumerate(nodes):
        for token in _tokens(node[2], games):
            previous = representatives.setdefault(token, index)
            left, right = root(index), root(previous)
            if left != right:
                parents[left] = right
    components = {}
    for index, node in enumerate(nodes):
        components.setdefault(root(index), []).append(node)
    replacements = {}
    removed = set()
    additions = []
    for members in components.values():
        old = sorted((n for n in members if not n[0]), key=lambda n: n[1])
        new = sorted((n for n in members if n[0]), key=lambda n: n[1])
        if not new:
            continue
        incoming = [n[2] for n in new]
        if not old:
            # Distinct incoming identities can collide with one another even when
            # no committed record matches, so adding that group still needs consent.
            identities = {r["id"] for r in incoming} if games else set()
            competing = len(identities) > 1
            label = incoming[0]["id" if games else "process_name"].casefold()
            path = f"game_mode.games[{label}]" if games else f"process_policies[{label}]"
            if not competing or resolve(path, [], incoming):
                additions.extend(new)
            continue
        existing = [n[2] for n in old]
        comparable = [_project(r, fields, include_launch, strict=False) for r in existing]
        if _equal(comparable, incoming):
            continue
        label = incoming[0]["id" if games else "process_name"].casefold()
        path = f"game_mode.games[{label}]" if games else f"process_policies[{label}]"
        if not resolve(path, existing, incoming):
            continue
        chosen = []
        existing_by_id = {r[identity]: r for r in reversed(existing)
                          if isinstance(r.get(identity), str) and r[identity]}
        for record in incoming:
            match = existing_by_id.get(record.get(identity), {})
            # Stable IDs let a selected record inherit its unknown committed fields;
            # launch overrides stay local when the import excluded those fields.
            preserved = {k: deepcopy(v) for k, v in match.items() if k not in fields or
                         (k in _LAUNCH_FIELDS and not include_launch)}
            preserved.update(deepcopy(record))
            chosen.append(preserved)
        replacements[old[0][1]] = chosen
        removed.update(n[1] for n in old)
    result = []
    for index, record in enumerate(shared):
        if index in replacements:
            result.extend(replacements[index])
        if index not in removed:
            result.append(deepcopy(record))
    result.extend(deepcopy(n[2]) for n in sorted(additions, key=lambda n: n[1]))
    return result


def plan_migration(current: dict, legacy: dict, *, include_launch_overrides: bool = False,
                   choose: Callable[[MigrationConflict], bool] | None = None) -> MigrationPlan:
    """Build complete section replacements from two decoded settings snapshots.

    Recognized local values fill missing keys; differing existing values produce
    ``MigrationConflict`` entries and remain shared unless ``choose`` selects the
    local value. For policies and game profiles, that choice applies to the whole
    overlapping identity group. PLL-STATUS-001 specifies this selection behavior.
    An unsupported explicit legacy ``nice.type`` raises ``ValueError`` and must be
    corrected; an unsupported committed value can be replaced through an explicit
    conflict choice.
    Launch wrappers and environment are omitted unless explicitly enabled, and
    account-local executable paths are excluded from aliases. Input snapshots and
    returned conflict evidence are independent copies; this function performs no
    prompting, file writes, or daemon calls.
    """
    conflicts = []
    changes = {}

    def resolve(path: str, shared: object, local: object) -> bool:
        """Store independent conflict evidence and ask whether local wins."""
        conflict = MigrationConflict(path, deepcopy(shared), deepcopy(local))
        conflicts.append(conflict)
        return bool(choose(conflict)) if choose else False

    raw_game = legacy.get("game_mode", {})
    raw_game = raw_game if isinstance(raw_game, dict) else {}
    raw_games = raw_game.get("games", [])
    raw_games = raw_games if isinstance(raw_games, list) else []
    omitted = not include_launch_overrides and (
        any(k in raw_game for k in _LAUNCH_FIELDS) or
        any(isinstance(r, dict) and any(k in r for k in _LAUNCH_FIELDS)
            for r in raw_games))
    for section, fields in _SECTION_FIELDS.items():
        source = legacy.get(section)
        if not isinstance(source, dict):
            continue
        incoming = _project(source, fields, include_launch_overrides)
        if section == "monitor" and ("interval_ms" in source or
                                     any(k in source for k in LEGACY_MONITOR_INTERVAL_KEYS)):
            try:
                incoming["interval_ms"] = monitor_interval_ms({"monitor": source})
            except OverflowError:
                incoming["interval_ms"] = monitor_interval_ms({"monitor": {"interval_ms": None}})
        if section == "game_mode":
            incoming = {k: v for k, v in incoming.items() if
                        k not in _LAUNCH_FIELDS or isinstance(v, list)}
            if isinstance(incoming.get("nice"), str):
                incoming.pop("nice")
        old = current.get(section, _MISSING)
        if old is not _MISSING and not isinstance(old, dict):
            if section == "game_mode" and isinstance(source.get("games"), list):
                projected_games = _merge_records([], source["games"], games=True,
                                                 include_launch=include_launch_overrides,
                                                 resolve=resolve)
                if projected_games:
                    incoming["games"] = projected_games
            if incoming and resolve(section, old, incoming):
                changes[section] = deepcopy(incoming)
            continue
        merged = deepcopy(old) if old is not _MISSING else {}
        for key, value in incoming.items():
            if key not in merged or (not _equal(merged[key], value) and
                                     resolve(f"{section}.{key}", merged[key], value)):
                merged[key] = deepcopy(value)
        if section == "game_mode" and isinstance(source.get("games"), list):
            existing = merged.get("games", [])
            if isinstance(existing, list):
                games = _merge_records(existing, source["games"], games=True,
                                       include_launch=include_launch_overrides, resolve=resolve)
                if not _equal(games, existing):
                    merged["games"] = games
            else:
                projected_games = _merge_records([], source["games"], games=True,
                                                 include_launch=include_launch_overrides,
                                                 resolve=resolve)
                if projected_games and resolve("game_mode.games", existing, projected_games):
                    merged["games"] = projected_games
        if not _equal(merged, {} if old is _MISSING else old):
            changes[section] = merged
    if isinstance(legacy.get("process_policies"), list):
        existing = current.get("process_policies", [])
        if isinstance(existing, list):
            policies = _merge_records(existing, legacy["process_policies"], games=False,
                                      include_launch=include_launch_overrides, resolve=resolve)
            if not _equal(policies, existing):
                changes["process_policies"] = policies
        else:
            policies = _merge_records([], legacy["process_policies"], games=False,
                                      include_launch=include_launch_overrides, resolve=resolve)
            if policies and resolve("process_policies", existing, policies):
                changes["process_policies"] = policies
    return MigrationPlan(changes, tuple(conflicts), omitted)
