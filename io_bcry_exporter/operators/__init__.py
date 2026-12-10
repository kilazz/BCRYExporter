# ------------------------------------------------------------------------------
# Name:        operators/__init__.py
# Purpose:     Initialization, reloading, and registration of all operator submodules
# ------------------------------------------------------------------------------

import importlib

MODULE_NAMES = (
    "export_ops",
    "mesh_ops",
    "bone_ops",
    "material_ops",
    "proxy_ops",
    "import_ops",
    "max_tools",
    "super_array",
    "geom_decal",
    "flow_paint_full",
)


def _load_submodules(reload_requested):
    for module_name in MODULE_NAMES:
        module = importlib.import_module(f".{module_name}", __name__)
        if reload_requested:
            importlib.reload(module)
        globals()[module_name] = module
    return tuple(globals()[module_name] for module_name in MODULE_NAMES)


if "bpy" in locals():
    import bpy

    submodules = _load_submodules(reload_requested=True)
else:
    import bpy

    submodules = _load_submodules(reload_requested=False)


def register():
    """Register all operator classes from each submodule."""
    for sub in submodules:
        for cls in getattr(sub, "classes", ()):
            bpy.utils.register_class(cls)

    globals()["max_tools"].register_keymaps()


def unregister():
    """Unregister operator classes and shared viewport state."""
    max_tools = globals()["max_tools"]
    flow_paint_full = globals()["flow_paint_full"]
    max_tools.shutdown()
    flow_paint_full.shutdown()

    for sub in reversed(submodules):
        for cls in reversed(getattr(sub, "classes", ())):
            bpy.utils.unregister_class(cls)
