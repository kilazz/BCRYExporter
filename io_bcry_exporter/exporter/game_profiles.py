# SPDX-License-Identifier: GPL-3.0-or-later
# ------------------------------------------------------------------------------
# Name:        exporter/game_profiles.py
# Purpose:     Per-game CryTools rules as plain data (no bpy import):
#              skin influence limits and XSI-style material ID names
#              (_<ID>_<Name>, range 0-31). Pure helpers are testable
#              from plain pytest; validation.py applies them to meshes.
# ------------------------------------------------------------------------------

from __future__ import annotations

import math
import re
from dataclasses import dataclass

# CryEngine skin influence limits per game profile.
SKIN_INFLUENCE_LIMITS = {
    "crysis1_ce2": 5,
    "crysis2_ce3": 5,
    "crysis3_ce3": 8,
    "cryengine": 8,
}

GAME_PROFILES = tuple(SKIN_INFLUENCE_LIMITS)

# XSI-style material IDs: '_<ID>_<Name>', ID in 0..31.
MATERIAL_ID_MIN = 0
MATERIAL_ID_MAX = 31
_MATERIAL_ID_RE = re.compile(r"^_(\d+)_(.+)$")


@dataclass(frozen=True)
class GameProfile:
    """One game's export rules."""

    key: str
    skin_influence_limit: int
    material_id_max: int = MATERIAL_ID_MAX

    @property
    def label(self):
        return self.key


PROFILES = {
    key: GameProfile(key=key, skin_influence_limit=limit)
    for key, limit in SKIN_INFLUENCE_LIMITS.items()
}

DEFAULT_PROFILE_KEY = "cryengine"


def get_profile(key=None):
    """Return a GameProfile by key; unknown keys fall back to the default."""
    return PROFILES.get(key or DEFAULT_PROFILE_KEY, PROFILES[DEFAULT_PROFILE_KEY])


def skin_influence_limit(key=None):
    return get_profile(key).skin_influence_limit


def parse_material_id(name):
    """Parse an XSI-style '_<ID>_<Name>' material name.

    Returns (id, rest) or None when the name has no material ID.
    """
    if not name:
        return None
    match = _MATERIAL_ID_RE.match(name.strip())
    if not match:
        return None
    return int(match.group(1)), match.group(2)


def format_material_id(material_id, name):
    """Build an XSI-style '_<ID>_<Name>' material name."""
    return f"_{int(material_id)}_{name}"


def check_material_ids(names, profile_key=None):
    """Check XSI material ID names; return a list of problem strings.

    Checks only apply to names that already carry an ID: plain names
    are left alone (BCRY's own '__' layout is checked elsewhere).
    Problems: ID out of range, duplicate ID, gap in the ID sequence.
    """
    profile = get_profile(profile_key)
    problems = []
    seen = {}
    ids = []
    for name in names:
        parsed = parse_material_id(name)
        if parsed is None:
            continue
        material_id, _rest = parsed
        ids.append(material_id)
        if not (MATERIAL_ID_MIN <= material_id <= profile.material_id_max):
            problems.append(
                f"material {name!r}: ID {material_id} is outside "
                f"{MATERIAL_ID_MIN}..{profile.material_id_max}"
            )
        if material_id in seen:
            problems.append(
                f"duplicate material ID {material_id}: {seen[material_id]!r} and {name!r}"
            )
        else:
            seen[material_id] = name
    if ids:
        missing = [i for i in range(min(ids), max(ids) + 1) if i not in set(ids)]
        if missing:
            problems.append(
                "gap(s) in material ID sequence: " + ", ".join(str(i) for i in missing)
            )
    return problems


def count_vertex_influences(group_weights):
    """Count influences above a tiny epsilon in one vertex's weights.

    ``group_weights`` is any iterable of weights; values that are not
    finite numbers count as influences (they are problems elsewhere).
    """
    count = 0
    for weight in group_weights:
        try:
            value = float(weight)
        except (TypeError, ValueError, OverflowError):
            count += 1
            continue
        if not math.isfinite(value) or value > 1e-6:
            count += 1
    return count


def check_skin_influences(vertex_weights, profile_key=None):
    """Check per-vertex influence counts against the profile limit.

    Returns (worst_count, [vertex indices over the limit]).
    """
    limit = skin_influence_limit(profile_key)
    worst = 0
    over = []
    for index, weights in enumerate(vertex_weights):
        count = count_vertex_influences(weights)
        worst = max(worst, count)
        if count > limit:
            over.append(index)
    return worst, over
