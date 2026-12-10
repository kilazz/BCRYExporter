# ------------------------------------------------------------------------------
# Name:        operators/__init__.py
# Purpose:     Initialization, reloading, and registration of all operator submodules
# ------------------------------------------------------------------------------

import importlib

MODULE_NAMES = (
    "export_ops",
    "validation_ops",
    "mesh_ops",
    "bone_ops",
    "material_ops",
    "proxy_ops",
    "import_ops",
    "morph_ops",
    "batch_ops",
    "rigging_ops",
    "max_plugin_tools.abnormals",
    "max_plugin_tools.super_array",
    "max_plugin_tools.geom_decal",
    "max_plugin_tools.flow_paint",
)


def _load_submodules(reload_requested):
    modules = []
    for module_name in MODULE_NAMES:
        module = importlib.import_module(f".{module_name}", __name__)
        if reload_requested:
            importlib.reload(module)
        alias = module_name.rsplit(".", 1)[-1]
        globals()[alias] = module
        modules.append(module)
    return tuple(modules)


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

    globals()["abnormals"].register_keymaps()


def unregister():
    """Unregister operator classes and shared viewport state."""
    abnormals = globals()["abnormals"]
    flow_paint = globals()["flow_paint"]
    abnormals.shutdown()
    flow_paint.shutdown()

    for sub in reversed(submodules):
        for cls in reversed(getattr(sub, "classes", ())):
            bpy.utils.unregister_class(cls)
