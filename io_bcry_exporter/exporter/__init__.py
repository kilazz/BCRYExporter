# ------------------------------------------------------------------------------
# Name:        exporter/__init__.py
# Purpose:     Initialization and reload management for the COLLADA exporters
# ------------------------------------------------------------------------------

if "bpy" in locals():
    import importlib

    # Explicitly import submodules into current namespace before reloading to prevent NameError on script reloads
    from . import (
        dae_animation,
        dae_base,
        dae_geometry,
        export_metadata,
        game_profiles,
        materials,
        rc_inspect,
        validation,
    )

    importlib.reload(game_profiles)
    importlib.reload(export_metadata)
    importlib.reload(rc_inspect)
    importlib.reload(dae_base)
    importlib.reload(dae_geometry)
    importlib.reload(dae_animation)
    importlib.reload(materials)
    importlib.reload(validation)
else:
    import bpy  # noqa: F401

    from . import (
        dae_animation,
        dae_base,
        dae_geometry,
        export_metadata,
        game_profiles,
        materials,
        rc_inspect,
        validation,
    )


def register():
    """No Blender class registration needed for core DAE exporter modules."""


def unregister():
    """No Blender class unregistration needed for core DAE exporter modules."""
