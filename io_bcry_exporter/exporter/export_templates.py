# SPDX-License-Identifier: GPL-3.0-or-later
# ------------------------------------------------------------------------------
# Name:        exporter/export_templates.py
# Purpose:     Named export-setting templates (presets) for the export
#              dialog: save the current operator settings under a name,
#              list them, apply one, delete one. User templates live as
#              JSON in the user extension config folder; built-in
#              templates ship with the addon. Inspired by the settings
#              templates in Epic's BlenderTools (MIT); this module is an
#              original implementation on top of export_metadata fields.
#              No bpy import: path helpers are injected by the caller so
#              the logic stays testable from plain pytest.
# ------------------------------------------------------------------------------

from __future__ import annotations

import json
import math
import os
import re

from .export_metadata import EXPORT_FIELDS, _json_safe

SCHEMA = 1
TEMPLATE_SUFFIX = ".json"
_UNSAFE_CHARS = re.compile(r"[^A-Za-z0-9 _-]+")
_MAX_NAME_LENGTH = 64

# Built-in templates: name -> partial settings dict. Keys not listed keep
# the operator defaults. Deliberately no file paths: RC path and game
# dir are machine-specific and stay in Configuration.
BUILTIN_TEMPLATES = {
    "cryengine_default": {
        "apply_modifiers": True,
        "export_check": True,
        "custom_normals": True,
        "generate_materials": True,
        "include_material_textures": True,
        "convert_textures": False,
        "target_profile": "cryengine",
    },
    "cryengine_character": {
        "apply_modifiers": True,
        "export_check": True,
        "custom_normals": True,
        "fix_weights": True,
        "generate_materials": True,
        "include_material_textures": True,
        "convert_textures": True,
        "make_chrparams": True,
        "make_cdf": True,
        "target_profile": "cryengine",
    },
    "cryengine_animation_only": {
        "apply_modifiers": False,
        "export_check": True,
        "generate_materials": False,
        "include_material_textures": False,
        "convert_textures": False,
        "disable_rc": False,
        "target_profile": "cryengine",
    },
    "crysis2_legacy": {
        "apply_modifiers": True,
        "export_check": True,
        "custom_normals": True,
        "legacy_rc": True,
        "export_for_lumberyard": False,
        "target_profile": "crysis2_ce3",
    },
    "lumberyard": {
        "apply_modifiers": True,
        "export_check": True,
        "custom_normals": True,
        "export_for_lumberyard": True,
        "generate_materials": True,
        "include_material_textures": True,
        "target_profile": "cryengine",
    },
    "dae_only_debug": {
        "apply_modifiers": True,
        "export_check": False,
        "custom_normals": True,
        "generate_materials": False,
        "disable_rc": True,
        "save_dae": True,
        "target_profile": "cryengine",
    },
}

_BOOL_FIELDS = frozenset(
    field for field in EXPORT_FIELDS if field not in ("filepath", "target_profile")
)


def _warn(message):
    """Log a template warning; logger import stays lazy for standalone use."""
    try:
        from ..core.logger import bcPrint
    except Exception:  # noqa: BLE001 - templates must never break export
        return
    bcPrint(message, "warning")


def sanitize_template_name(name):
    """Return a safe template name or raise ValueError.

    Strips path separators and control characters, collapses whitespace,
    and rejects empty or overlong names so a template name can never
    escape the templates folder or become an unreadable file name.
    """
    if not isinstance(name, str):
        raise TypeError(f"Template name must be text, got {type(name).__name__}.")
    cleaned = _UNSAFE_CHARS.sub("", name).strip()
    cleaned = " ".join(cleaned.split())
    if not cleaned:
        raise ValueError("Template name must not be empty.")
    if len(cleaned) > _MAX_NAME_LENGTH:
        cleaned = cleaned[:_MAX_NAME_LENGTH].rstrip()
    if cleaned in (".", ".."):
        raise ValueError(f"Invalid template name: {name!r}")
    return cleaned


def is_valid_template_value(field, value):
    """Return True when a stored value has the right kind for a field."""
    if field == "filepath":
        return isinstance(value, str)
    if field == "target_profile":
        return isinstance(value, str)
    if field in _BOOL_FIELDS:
        return isinstance(value, bool)
    return isinstance(value, (bool, int, float, str)) or value is None


def validate_template_data(data):
    """Filter a raw template dict to known, well-typed export fields.

    Unknown keys, wrong-typed values and non-finite floats are dropped
    with a warning, never passed on to an operator.
    """
    if not isinstance(data, dict):
        raise TypeError("Template data must be a JSON object.")
    settings = data.get("settings", data)
    if not isinstance(settings, dict):
        raise TypeError("Template settings must be a JSON object.")
    cleaned = {}
    for field, value in settings.items():
        if field not in EXPORT_FIELDS:
            _warn(f"Ignoring unknown export template field {field!r}.")
            continue
        if isinstance(value, float) and not math.isfinite(value):
            _warn(f"Ignoring non-finite export template field {field!r}.")
            continue
        if not is_valid_template_value(field, value):
            _warn(f"Ignoring export template field {field!r} with the wrong type.")
            continue
        cleaned[field] = _json_safe(value)
    return cleaned


def build_template(operator, name):
    """Capture the EXPORT_FIELDS currently set on an operator."""
    clean_name = sanitize_template_name(name)
    settings = {}
    for field in EXPORT_FIELDS:
        if hasattr(operator, field):
            settings[field] = _json_safe(getattr(operator, field))
    return {"schema": SCHEMA, "name": clean_name, "settings": settings}


def template_path(folder, name):
    """Return the file path for a template name inside a folder."""
    return os.path.join(folder, sanitize_template_name(name) + TEMPLATE_SUFFIX)


def list_user_templates(folder):
    """Return sorted user template names found in a folder (may be empty)."""
    if not folder or not os.path.isdir(folder):
        return []
    names = []
    for entry in os.listdir(folder):
        if entry.casefold().endswith(TEMPLATE_SUFFIX) and os.path.isfile(
            os.path.join(folder, entry)
        ):
            names.append(entry[: -len(TEMPLATE_SUFFIX)])
    return sorted(names, key=str.casefold)


def list_templates(folder):
    """Return all template names: built-in first-class names plus user ones."""
    return sorted(set(BUILTIN_TEMPLATES) | set(list_user_templates(folder)))


def save_template(folder, operator, name):
    """Write the operator settings as a named template; return its path."""
    data = build_template(operator, name)
    path = template_path(folder, data["name"])
    os.makedirs(folder, exist_ok=True)
    temporary_path = path + ".tmp"
    with open(temporary_path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(data, indent=4, ensure_ascii=False))
    os.replace(temporary_path, path)
    return path


def load_template(folder, name):
    """Load one template by name (built-in templates win over user files
    with the same name only when no user file exists). Returns the
    cleaned settings dict. Raises FileNotFoundError for unknown names.
    """
    clean_name = sanitize_template_name(name)
    user_path = template_path(folder, clean_name) if folder else None
    if user_path and os.path.isfile(user_path):
        with open(user_path, encoding="utf-8") as handle:
            data = json.load(handle)
        return validate_template_data(data)
    if clean_name in BUILTIN_TEMPLATES:
        return validate_template_data({"settings": BUILTIN_TEMPLATES[clean_name]})
    raise FileNotFoundError(f"No export template named {clean_name!r}.")


def delete_template(folder, name):
    """Delete a user template file. Built-in templates cannot be deleted."""
    clean_name = sanitize_template_name(name)
    if clean_name in BUILTIN_TEMPLATES and not (
        folder and os.path.isfile(template_path(folder, clean_name))
    ):
        raise ValueError(f"Built-in template {clean_name!r} cannot be deleted.")
    path = template_path(folder, clean_name)
    if not os.path.isfile(path):
        raise FileNotFoundError(f"No user export template named {clean_name!r}.")
    os.remove(path)
    return path


def apply_template_to_operator(settings, operator):
    """Copy template settings onto an operator; return applied keys.

    Unknown fields and wrong-typed values are skipped with a warning,
    exactly like export_metadata.apply_to_operator.
    """
    cleaned = validate_template_data({"settings": settings})
    applied = []
    for field, value in cleaned.items():
        if not hasattr(operator, field):
            continue
        try:
            setattr(operator, field, value)
        except Exception as exc:  # noqa: BLE001 - bad enum/value guard
            _warn(f"Could not apply export template field {field!r}: {exc}")
            continue
        applied.append(field)
    return applied
