# ------------------------------------------------------------------------------
# Name:        importer/__init__.py
# Purpose:     Initialization and reloading of CryEngine asset importer modules
# ------------------------------------------------------------------------------

import bpy  # noqa: F401

if "bpy" in locals():
    import importlib

    from . import chunk_reader, cry_xml, cryengine_import, mtl_reader

    importlib.reload(chunk_reader)
    importlib.reload(cry_xml)
    importlib.reload(mtl_reader)
    importlib.reload(cryengine_import)
else:
    from . import chunk_reader, cry_xml, cryengine_import, mtl_reader

submodules = (chunk_reader, cry_xml, mtl_reader, cryengine_import)


def register():
    """Importer modules do not register classes themselves."""


def unregister():
    """Importer modules do not register classes themselves."""
