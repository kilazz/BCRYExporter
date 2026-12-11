# ------------------------------------------------------------------------------
# Name:        operators/validation_ops.py
# Purpose:     CryTools Export Check operator
# ------------------------------------------------------------------------------

from typing import ClassVar

import bpy
from bpy.props import BoolProperty, EnumProperty, FloatProperty, IntProperty

from ..core.logger import bcPrint
from ..exporter.game_profiles import GAME_PROFILES
from ..exporter.validation import blocking_issues, validate_scene
from .export_ops import _report_operator_cancelled


class BCRY_OT_export_check(bpy.types.Operator):
    """Validate CryExportNodes before compiling them with RC."""

    bl_label = "Export Check"
    bl_idname = "bcry.export_check"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    min_vertex_distance: FloatProperty(
        name="Minimum Vertex Distance",
        description="Warn on vertex pairs closer than this distance (Blender units)",
        default=0.0008,
        min=0.0,
        max=1.0,
        precision=6,
    )
    max_close_vertex_pairs: IntProperty(
        name="Max Close Pairs",
        default=32,
        min=1,
        max=1000,
    )
    check_transforms: BoolProperty(name="Check Object Transforms", default=True)
    check_materials: BoolProperty(name="Check Materials", default=True)
    check_vertices: BoolProperty(name="Check Close Vertices", default=True)
    check_shape_keys: BoolProperty(name="Check Shape Keys", default=True)
    check_bones: BoolProperty(name="Check Bones", default=True)
    fix_twist_parents: BoolProperty(name="Reparent Twist Bones", default=False)
    unlink_weapon_children: BoolProperty(
        name="Unlink Weapon Bone Attachments", default=False
    )
    unlink_weapon_bone_children: BoolProperty(
        name="Unlink Weapon Bone Children", default=False
    )
    selected_only: BoolProperty(name="Selected Export Nodes Only", default=False)
    target_profile: EnumProperty(
        name="Target Game",
        description="Game rules: skin influence limit and material IDs.",
        items=[(key, key, "") for key in GAME_PROFILES],
        default="cryengine",
    )

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        try:
            issues = validate_scene(
                min_vertex_distance=self.min_vertex_distance,
                max_close_vertex_pairs=self.max_close_vertex_pairs,
                check_transforms=self.check_transforms,
                check_materials=self.check_materials,
                check_vertices=self.check_vertices,
                check_shape_keys=self.check_shape_keys,
                check_bones=self.check_bones,
                fix_twist_parents=self.fix_twist_parents,
                unlink_weapon_children=self.unlink_weapon_children,
                unlink_weapon_bone_children=self.unlink_weapon_bone_children,
                selected_only=self.selected_only,
                target_profile=getattr(self, "target_profile", "cryengine"),
            )
            for issue in issues:
                bcPrint(issue.format(), "error" if issue.blocking else "warning")

            blocking = blocking_issues(issues)
            if blocking:
                message = (
                    f"Export Check found {len(blocking)} blocking issue(s) and "
                    f"{len(issues) - len(blocking)} warning(s). See console for details."
                )
                self.report({"ERROR"}, message)
                return {"CANCELLED"}
            elif issues:
                self.report(
                    {"WARNING"},
                    f"Export Check found {len(issues)} warning(s); no blocking issues.",
                )
            else:
                self.report({"INFO"}, "Export Check passed with no issues.")
        except (
            OSError,
            RuntimeError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            IndexError,
            OverflowError,
        ) as exception:
            return _report_operator_cancelled(self, exception)

        return {"FINISHED"}


classes = (BCRY_OT_export_check,)
