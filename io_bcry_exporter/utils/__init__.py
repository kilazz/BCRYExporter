# ruff: noqa: F403, F405
# ------------------------------------------------------------------------------
# Name:        utils/__init__.py
# Purpose:     Unified package interface for BCRY Exporter utilities
# ------------------------------------------------------------------------------

# Handle reloading when pressing F8 in Blender to update modified submodules
if "bpy" in locals():
    import importlib

    # Explicitly import submodules into current namespace before reloading to prevent NameError on script reloads
    from . import armature, export_node, math, mesh, mesh_attributes, paths, scene_state

    importlib.reload(math)
    importlib.reload(paths)
    importlib.reload(mesh)
    importlib.reload(armature)
    importlib.reload(export_node)
    importlib.reload(scene_state)
    importlib.reload(mesh_attributes)
else:
    # Initial import of our split utility modules
    from . import armature, export_node, math, mesh, mesh_attributes, paths, scene_state

# Expose all utility functions at the 'utils' package namespace level.
# This prevents breaking imports in existing exporter and operator code.
from .armature import *
from .export_node import *
from .math import *
from .mesh import *
from .paths import *
from .scene_state import *


def register():
    """No Blender class registration needed for pure Python helper utilities."""
    pass


def unregister():
    """No Blender class unregistration needed for pure Python helper utilities."""
    pass
