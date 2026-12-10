# ------------------------------------------------------------------------------
# Name:        importer/__init__.py
# Purpose:     Initialization and reloading of CryEngine asset importer modules
# ------------------------------------------------------------------------------

import bpy  # noqa: F401

if "bpy" in locals():
    import importlib

    from . import cryengine_import

    importlib.reload(cryengine_import)
else:
    from . import cryengine_import

submodules = (cryengine_import,)


def register():
    """Importer modules do not register classes themselves."""


def unregister():
    """Importer modules do not register classes themselves."""
