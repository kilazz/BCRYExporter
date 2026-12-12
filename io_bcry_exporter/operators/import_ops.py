# ------------------------------------------------------------------------------
# Name:        operators/import_ops.py
# Purpose:     Import CryEngine CDF/CGA/CGF/CHR/SKIN assets into Blender
# ------------------------------------------------------------------------------
import struct
from pathlib import Path
from typing import ClassVar

import bpy
from bpy.props import EnumProperty, StringProperty
from bpy_extras.io_utils import ImportHelper

from .. import importer
from ..core.logger import bcPrint
from ..utils.scene_state import _attach_restoration_errors, _restore_step


class BCRY_OT_import_cryengine_asset(bpy.types.Operator, ImportHelper):
    """Import CryEngine character, geometry or skinned mesh assets."""

    bl_label = "Import CryEngine Asset"
    bl_idname = "bcry.import_cryengine_asset"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    filename_ext = ".cdf"
    filter_glob: StringProperty(
        default="*.cdf;*.cga;*.cgf;*.chr;*.skin",
        options={"HIDDEN"},
    )
    asset_root: StringProperty(
        name="Asset Root",
        description="Optional game asset root used to resolve relative paths",
        default="",
    )
    skeleton_override: StringProperty(
        name="Skeleton (.chr)",
        description="Optional explicit skeleton for a .skin import; "
        "empty means auto-detect (own .chr first, then generic skeletons)",
        default="",
    )
    missing_bone_policy: EnumProperty(
        name="Missing Bone Weights",
        description="What to do when a skin weights a bone the skeleton lacks",
        items=(
            (
                "renormalize",
                "Drop + Renormalize",
                "Drop the missing bone and renormalize the remaining weights",
            ),
            (
                "remap",
                "Remap to Closest Bone",
                "Rebind the weights to the closest rig bone by name",
            ),
            (
                "reject",
                "Reject Import",
                "Fail the import when a weighted bone is missing",
            ),
        ),
        default="renormalize",
    )

    def execute(self, context):
        if context is None:
            self.report({"ERROR"}, "No context.")
            return {"CANCELLED"}

        filepath = str(getattr(self, "filepath", "") or "").strip()
        if not filepath:
            self.report({"ERROR"}, "No CryEngine asset file selected.")
            return {"CANCELLED"}
        extension = Path(filepath).suffix.casefold()
        if extension not in (".cdf", ".cga", ".cgf", ".chr", ".skin"):
            self.report(
                {"ERROR"}, f"Unsupported CryEngine asset type: {extension or 'none'}"
            )
            return {"CANCELLED"}
        try:
            path = Path(filepath).expanduser().resolve()
        except (OSError, ValueError) as exception:
            self.report({"ERROR"}, f"Invalid CryEngine asset path: {exception}")
            return {"CANCELLED"}
        asset_root = str(getattr(self, "asset_root", "") or "").strip() or None
        skeleton_override = (
            str(getattr(self, "skeleton_override", "") or "").strip() or None
        )
        missing_policy = (
            str(getattr(self, "missing_bone_policy", "") or "").strip() or None
        )
        if missing_policy not in (None, "renormalize", "remap", "reject"):
            self.report({"ERROR"}, f"Unknown missing-bone policy: {missing_policy!r}")
            return {"CANCELLED"}

        data_collections = (
            ("objects", bpy.data.objects),
            ("meshes", bpy.data.meshes),
            ("armatures", bpy.data.armatures),
            ("materials", bpy.data.materials),
            ("images", bpy.data.images),
            ("actions", bpy.data.actions),
            ("collections", bpy.data.collections),
        )
        original_names = {
            label: [(item, item.name) for item in collection]
            for label, collection in data_collections
        }
        original_selected = list(context.selected_objects)
        original_active = (
            context.view_layer.objects.active if context.view_layer else None
        )
        original_mode = getattr(context, "mode", "OBJECT")
        original_frame = context.scene.frame_current
        original_subframe = context.scene.frame_subframe

        def restore_import_scene():
            restoration_errors = []

            def restore_frame():
                context.scene.frame_set(original_frame, subframe=original_subframe)

            _restore_step("restore import frame", restore_frame, restoration_errors)

            for label in (
                "objects",
                "meshes",
                "armatures",
                "materials",
                "images",
                "actions",
                "collections",
            ):
                collection = dict(data_collections)[label]
                original_items = {id(item) for item, _name in original_names[label]}

                def remove_created(
                    collection=collection, original_items=original_items
                ):
                    for item in list(collection):
                        if id(item) in original_items:
                            continue
                        collection.remove(item)

                _restore_step(
                    f"remove created {label}", remove_created, restoration_errors
                )

            for label, entries in original_names.items():
                for item, name in entries:
                    if item.name == name:
                        continue
                    _restore_step(
                        f"restore original {label} name {name!r}",
                        lambda item=item, name=name: setattr(item, "name", name),
                        restoration_errors,
                    )

            def restore_selection_mode():
                for obj in bpy.data.objects:
                    obj.select_set(False)
                for obj in original_selected:
                    if obj is not None and obj.name in bpy.data.objects:
                        obj.select_set(True)
                if context.view_layer:
                    context.view_layer.objects.active = original_active
                if (
                    original_active is not None
                    and original_active.mode != original_mode
                ):
                    bpy.ops.object.mode_set(mode=original_mode)

            _restore_step(
                "restore import selection + active + mode",
                restore_selection_mode,
                restoration_errors,
            )
            return restoration_errors

        try:
            if extension == ".cdf":
                importer.cryengine_import.import_cdf(
                    str(path),
                    asset_root,
                    missing_bone_policy=missing_policy,
                )
            elif extension in (".cga", ".cgf"):
                importer.cryengine_import.import_cgf(
                    str(path), asset_root, missing_bone_policy=missing_policy
                )
            elif extension == ".chr":
                bones = importer.cryengine_import._read_bones(path)
                collection = importer.cryengine_import._create_collection(path.stem)
                armature, _bone_names = importer.cryengine_import._create_armature(
                    path, bones, collection
                )
                importer.cryengine_import._register_export_node(
                    path.stem, "chr", [armature]
                )
            elif extension == ".skin":
                importer.cryengine_import.import_skin(
                    str(path),
                    asset_root,
                    skeleton_override=skeleton_override,
                    missing_bone_policy=missing_policy,
                )
            else:
                raise ValueError(f"Unsupported CryEngine asset type: {extension}")
        except (
            OSError,
            RuntimeError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            IndexError,
            OverflowError,
            struct.error,
        ) as exception:
            restoration_errors = restore_import_scene()
            _attach_restoration_errors(exception, restoration_errors)
            message = "\n".join(
                [
                    f"CryEngine import failed: {exception}",
                    *getattr(exception, "__notes__", []),
                ]
            )
            bcPrint(message, "error")
            self.report({"ERROR"}, message)
            return {"CANCELLED"}

        bcPrint(f"Imported CryEngine asset: {path.name}")
        self.report({"INFO"}, f"Imported {path.name}")
        return {"FINISHED"}


classes = (BCRY_OT_import_cryengine_asset,)
