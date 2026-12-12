# ------------------------------------------------------------------------------
# Name:        core/config.py
# Purpose:     Stores BCRY Exporter configuration settings
# ------------------------------------------------------------------------------

import json
import os
from typing import ClassVar

import bpy

from .logger import bcPrint


def _get_filename(path):
    """Helper to extract filename without extension.

    This avoids importing from 'utils' package, preventing circular dependency issues.
    """
    base = os.path.basename(path.replace("\\", "/"))
    return os.path.splitext(base)[0]


def _matches_default_type(value, default):
    """Return True when a persisted value has the type of its default."""
    if isinstance(default, bool):
        return isinstance(value, bool)
    if isinstance(default, str):
        return isinstance(value, str)
    return type(value) is type(default)


def _extension_config_path():
    """User-writable dir for this extension (kept across upgrades).

    Blender docs: add-ons must not write into their own directory;
    use bpy.utils.extension_path_user(__package__). That helper only
    accepts an installed extension package (bl_ext.<repo>.<id>).
    For a plain repo checkout (tests, development) build the same
    user_default path by hand. There is one config path only.
    """
    # __package__ here is "<extension>.core"; the extension package
    # name is its parent (bl_ext.<repo>.<id> when installed).
    extension_package = __package__.rpartition(".")[0] or __package__
    try:
        return bpy.utils.extension_path_user(extension_package, path="", create=True)
    except (AttributeError, ValueError):
        extension_id = extension_package.rpartition(".")[2] or extension_package
        path = os.path.join(
            bpy.utils.user_resource("EXTENSIONS"),
            ".user",
            "user_default",
            extension_id,
        )
        os.makedirs(path, exist_ok=True)
        return path


def templates_folder():
    """User-writable folder for named export-setting templates (JSON)."""
    folder = os.path.join(_extension_config_path(), "export_templates")
    os.makedirs(folder, exist_ok=True)
    return folder


class __Configuration:
    _CONFIG_FILENAME = "bcry.json"
    _CONFIG_PATH = _extension_config_path()
    _CONFIG_FILEPATH = os.path.join(_CONFIG_PATH, _CONFIG_FILENAME)

    # Dictionary containing all default configurable key-value pairs
    _DEFAULT_CONFIGURATION: ClassVar[dict[str, object]] = {
        "RC_PATH": r"",
        "TEXTURE_RC_PATH": r"",
        "GAME_DIR": r"",
        "LEGACY_RC": False,
        "APPLY_MODIFIERS": True,
        "EXPORT_CHECK": True,
        "MERGE_ALL_NODES": False,
        "EXPORT_SELECTED_NODES": False,
        "CUSTOM_NORMALS": True,
        "USE_F32_VERTEX_FORMAT": False,
        "EIGHT_WEIGHTS_PER_VERTEX": False,
        "VCLOTH_PRE_PROCESS": False,
        "GENERATE_MATERIALS": False,
        "INCLUDE_MATERIAL_TEXTURES": False,
        "CONVERT_TEXTURES": False,
        "MAKE_CHRPARAMS": False,
        "CHRPARAMS_INCLUDE": "",
        "CHRPARAMS_ANIM_EVENTS": "",
        "CHRPARAMS_TRACKS_DATABASES": "",
        "REMOVE_FORWARD_MOTION": False,
        "MAKE_CDF": False,
        "FIX_WEIGHTS": False,
        "EXPORT_FOR_LUMBERYARD": False,
        "MAKE_LAYER": False,
        "DISABLE_RC": False,
        "SAVE_DAE": False,
        "SAVE_TIFFS": False,
        "RUN_IN_PROFILER": False,
        "TARGET_PROFILE": "cryengine",
    }

    def __init__(self):
        super().__init__()
        # Assign configuration dict explicitly via super().__setattr__ to bypass
        # dynamic overrides during initialization
        super().__setattr__("_config", self.__load({}))

    @property
    def rc_path(self):
        return self._config["RC_PATH"]

    @rc_path.setter
    def rc_path(self, value):
        self._config["RC_PATH"] = value

    @property
    def texture_rc_path(self):
        if not self._config["TEXTURE_RC_PATH"]:
            return self.rc_path

        return self._config["TEXTURE_RC_PATH"]

    @texture_rc_path.setter
    def texture_rc_path(self, value):
        self._config["TEXTURE_RC_PATH"] = value

    @property
    def game_dir(self):
        return self._config["GAME_DIR"]

    @game_dir.setter
    def game_dir(self, value):
        self._config["GAME_DIR"] = value

    def __getattr__(self, name):
        # Dynamic reading of exporter properties from JSON settings
        upper_name = name.upper()
        if upper_name in self._DEFAULT_CONFIGURATION:
            return self._config.get(upper_name, self._DEFAULT_CONFIGURATION[upper_name])
        raise AttributeError(f"__Configuration object has no attribute {name!r}")

    def __setattr__(self, name, value):
        upper_name = name.upper()
        if upper_name in self._DEFAULT_CONFIGURATION:
            self._config[upper_name] = value
        else:
            super().__setattr__(name, value)

    def configured(self):
        """Checks if the Resource Compiler executable path is set and valid."""
        path = self._config["RC_PATH"]
        return bool(len(path) > 0 and _get_filename(path).lower() == "rc")

    def save(self):
        """Saves current configuration parameters to a persistent JSON file."""
        bcPrint("Saving configuration file.", "debug")

        if os.path.isdir(self._CONFIG_PATH):
            try:
                for key, default in self._DEFAULT_CONFIGURATION.items():
                    value = self._config.get(key, default)
                    if not _matches_default_type(value, default):
                        raise TypeError(
                            f"Configuration value {key!r} must be {type(default).__name__}."
                        )
                serialized = json.dumps(self._config, indent=4, ensure_ascii=False)
                temporary_path = self._CONFIG_FILEPATH + ".tmp"
                with open(temporary_path, "w", encoding="utf-8") as f:
                    f.write(serialized)
                os.replace(temporary_path, self._CONFIG_FILEPATH)
                bcPrint("Configuration file saved.")
                bcPrint(f"Saved {self._CONFIG_FILEPATH}")
                return True

            except (OSError, ValueError, TypeError) as e:
                bcPrint(f"[IO] Can not write {self._CONFIG_FILEPATH!r}: {e}", "error")

        else:
            bcPrint(
                f"Configuration file path is missing {self._CONFIG_PATH}",
                "error",
            )
        return False

    def __load(self, current_configuration):
        """Load validated persistent JSON; never deserialize legacy pickle data."""
        new_configuration = {}
        new_configuration.update(self._DEFAULT_CONFIGURATION)
        new_configuration.update(current_configuration)

        if os.path.isfile(self._CONFIG_FILEPATH):
            try:
                with open(self._CONFIG_FILEPATH, encoding="utf-8") as f:
                    loaded = json.load(f)
                if not isinstance(loaded, dict):
                    raise TypeError("configuration root must be a JSON object")
                # Keep known schema keys whose values match the default type.
                for key, value in loaded.items():
                    default = self._DEFAULT_CONFIGURATION.get(key)
                    if default is None:
                        continue
                    if not _matches_default_type(value, default):
                        bcPrint(
                            f"[IO] Ignoring {key!r} with invalid type in "
                            f"{self._CONFIG_FILEPATH!r}.",
                            "warning",
                        )
                        continue
                    new_configuration[key] = value
                bcPrint("Configuration file loaded.")
            except (OSError, ValueError, TypeError) as e:
                bcPrint(f"[IO] Can not read {self._CONFIG_FILEPATH!r}: {e}", "error")

        return new_configuration


# Singleton instance shared throughout the modules
Configuration = __Configuration()

# Expose the VERSION constant to resolve import errors in operator submodules
# Keep in sync with version in blender_manifest.toml (test-enforced).
VERSION = "2.0.0"
