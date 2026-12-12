# SPDX-License-Identifier: GPL-3.0-or-later
# ------------------------------------------------------------------------------
# Name:        exporter/export_metadata.py
# Purpose:     Stamp the last export settings on each export-node
#              collection (collection["bcry_export"]) so a repeat export
#              can read them back in one click. JSON-safe values only.
# ------------------------------------------------------------------------------

from __future__ import annotations

import json
import math

KEY = "bcry_export"
SCHEMA = 1

# Operator property names copied into the metadata, in draw order.
EXPORT_FIELDS = (
    "filepath",
    "apply_modifiers",
    "export_check",
    "merge_all_nodes",
    "export_selected_nodes",
    "custom_normals",
    "use_f32_vertex_format",
    "eight_weights_per_vertex",
    "vcloth_pre_process",
    "generate_materials",
    "include_material_textures",
    "convert_textures",
    "make_chrparams",
    "chrparams_include",
    "chrparams_anim_events",
    "chrparams_tracks_databases",
    "remove_forward_motion",
    "make_cdf",
    "fix_weights",
    "export_for_lumberyard",
    "legacy_rc",
    "make_layer",
    "disable_rc",
    "save_dae",
    "save_tiffs",
    "run_in_profiler",
    "target_profile",
)


def _write_stderr(text):
    """Write one line to standard error; never raise."""
    import sys

    try:
        sys.stderr.write(text)
    except Exception:  # noqa: BLE001,S110 - logging must not break export
        pass


def _warn(message):
    """Log a metadata warning; logger import stays lazy for standalone use."""
    try:
        from ..core.logger import bcPrint
    except Exception as exc:  # noqa: BLE001 - metadata must never break export
        _write_stderr(f"WARNING: Could not log metadata warning ({message}): {exc}\n")
        return
    bcPrint(message, "warning")


def _json_safe(value):
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, (bool, int, float, str)) or value is None:
        return value
    return str(value)


def build_metadata(operator, **extra):
    """Build the JSON-safe metadata dict from an export operator."""
    data = {"schema": SCHEMA}
    for field in EXPORT_FIELDS:
        if hasattr(operator, field):
            data[field] = _json_safe(getattr(operator, field))
    for key, value in extra.items():
        data[key] = _json_safe(value)
    return data


def stamp_exports(collections, operator, **extra):
    """Write metadata onto every collection; returns how many were stamped."""
    data = build_metadata(operator, **extra)
    count = 0
    for collection in collections:
        try:
            collection[KEY] = json.dumps(data)
        except Exception as exc:  # noqa: BLE001 - metadata must never break export
            _warn(f"Could not stamp export metadata on {collection!r}: {exc}")
            continue
        count += 1
    return count


def read_metadata(collection):
    """Read stamped metadata from a collection, or None.

    Works with real Blender collections and plain dict-like test doubles.
    """
    try:
        raw = collection.get(KEY) if hasattr(collection, "get") else collection[KEY]
    except (KeyError, TypeError) as exc:
        _warn(f"Could not read export metadata from {collection!r}: {exc}")
        return None
    if raw is None:
        return None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as exc:
            _warn(f"Could not parse export metadata from {collection!r}: {exc}")
            return None
    if not isinstance(raw, dict):
        return None
    return dict(raw)


def apply_to_operator(metadata, operator):
    """Copy known fields from metadata onto an operator; returns applied keys."""
    applied = []
    if not metadata:
        return applied
    for field in EXPORT_FIELDS:
        if field in metadata and hasattr(operator, field):
            try:
                setattr(operator, field, metadata[field])
            except Exception as exc:  # noqa: BLE001 - enum/float mismatch guard
                _warn(f"Could not restore export field {field!r}: {exc}")
                continue
            applied.append(field)
    return applied
