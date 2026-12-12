# ------------------------------------------------------------------------------
# Name:        operators/rigging_ops.py
# Purpose:     CryRiggingTools port for Blender armatures
# ------------------------------------------------------------------------------

import re
from typing import ClassVar

import bmesh
import bpy
from bpy.props import BoolProperty, EnumProperty, IntProperty, StringProperty

from ..core.logger import bcPrint
from ..utils.scene_state import _restore_step

HELPER_TOKENS = (
    "nub",
    "helper",
    "aim",
    "target",
    "ik",
    "look",
    "camera",
    "hud",
    "dummy",
    "fcl",
)

FORE_TWIST_TOKENS = ("foretwist",)
UPPER_TWIST_TOKENS = (
    "uppertwist",
    "upper twist",
    "upperarmtwist",
    "upper arm twist",
    "uparmtwist",
    "up arm twist",
)
FOREARM_TOKENS = ("forearm", "fore arm")
UPPERARM_TOKENS = ("upperarm", "upper arm", "uparm", "up arm")


def _is_unwanted_bone_name(name):
    """Match CryTools nub / toe-helper / heel and already-commented bones."""
    if name.startswith("_"):
        return True
    normalized = _normalize(name)
    normalized = re.sub(r"\.[0-9]+$", "", normalized)
    # Tokens may arrive as "nub", "_nub" or "nub helper" spacing variants.
    compact = normalized.replace(" ", "")
    return "nub" in compact or "toehelper" in compact or compact.endswith("heel")


def _bone_side(normalized):
    for token in normalized.split():
        if token in ("l", "left"):
            return "l"
        if token in ("r", "right"):
            return "r"
    return None


def _twist_kind(normalized):
    if any(token in normalized for token in FORE_TWIST_TOKENS):
        return "forearm"
    if any(token in normalized for token in UPPER_TWIST_TOKENS):
        return "upperarm"
    return None


def _find_twist_pairs(armature):
    """Return (twist bone, source bone) pairs for known name variants."""
    bones = {}
    for bone in armature.data.bones:
        normalized = re.sub(r"\.\d+$", "", _normalize(bone.name))
        bones.setdefault(normalized, []).append(bone.name)

    pairs = []
    for bone in armature.data.bones:
        normalized = re.sub(r"\.\d+$", "", _normalize(bone.name))
        kind = _twist_kind(normalized)
        if kind is None:
            continue
        side = _bone_side(normalized)
        parent_tokens = FOREARM_TOKENS if kind == "forearm" else UPPERARM_TOKENS
        candidates = []
        for candidate_name, names in bones.items():
            if candidate_name == normalized:
                continue
            if _twist_kind(candidate_name) is not None:
                continue
            if not any(token in candidate_name for token in parent_tokens):
                continue
            if side is not None and _bone_side(candidate_name) != side:
                continue
            candidates.extend(names)
        if candidates:
            pairs.append((bone.name, min(candidates)))
    return pairs


def _normalize(name):
    # Strip a trailing Blender duplicate suffix (weapon_bone.001) so the
    # mirrored source is still found.
    name = re.sub(r"\.[0-9]+$", "", name)
    return " ".join(name.replace("_", " ").lower().split())


def _is_helper(bone):
    name = _normalize(bone.name)
    return any(token in name for token in HELPER_TOKENS)


def _active_armature(context):
    obj = context.active_object
    if obj is not None and obj.type == "ARMATURE":
        return obj
    for obj in context.selected_objects:
        if obj.type == "ARMATURE":
            return obj
    return None


class _EditModeRestore:
    """Snapshot of selection, active object and mode before entering Edit Mode."""

    def __init__(self):
        context = bpy.context
        self.selected = list(context.selected_objects)
        self.active = context.view_layer.objects.active
        self.mode = getattr(context, "mode", "OBJECT")

    def restore(self):
        """Restore the snapshot; errors surface via the original exception."""
        errors = []

        def restore_state():
            context = bpy.context
            current = context.object
            if current is not None and current.mode != "OBJECT":
                bpy.ops.object.mode_set(mode="OBJECT")
            for obj in context.selected_objects:
                obj.select_set(False)
            for obj in self.selected:
                if obj.name in bpy.data.objects:
                    obj.select_set(True)
            context.view_layer.objects.active = self.active
            if self.active is not None and self.active.mode != self.mode:
                bpy.ops.object.mode_set(mode=self.mode)

        _restore_step(
            "restore rigging selection + active + mode", restore_state, errors
        )
        return errors


def _enter_edit(armature):
    """Switch to Edit Mode and return a restore handle for the caller."""
    restore = _EditModeRestore()
    bpy.ops.object.mode_set(mode="OBJECT")
    bpy.ops.object.select_all(action="DESELECT")
    armature.select_set(True)
    bpy.context.view_layer.objects.active = armature
    bpy.ops.object.mode_set(mode="EDIT")
    return restore


POSE_CONSTRAINT_ATTRIBUTES = (
    "target",
    "subtarget",
    "influence",
    "owner_space",
    "target_space",
    "mix_mode",
    "use_x",
    "use_y",
    "use_z",
    "min_x",
    "max_x",
    "min_y",
    "max_y",
    "min_z",
    "max_z",
    "offset",
    "head_tail",
    "chain_count",
)


def _copy_pose_constraints(armature, source_name, target_name):
    """Copy pose-bone constraints to the mirrored bone."""
    source_pose = armature.pose.bones.get(source_name)
    target_pose = armature.pose.bones.get(target_name)
    if source_pose is None or target_pose is None:
        return
    for constraint in source_pose.constraints:
        copied = target_pose.constraints.new(type=constraint.type)
        copied.name = constraint.name
        for attribute in POSE_CONSTRAINT_ATTRIBUTES:
            if not hasattr(constraint, attribute):
                continue
            try:
                setattr(copied, attribute, getattr(constraint, attribute))
            except (AttributeError, TypeError, ValueError) as attribute_error:
                bcPrint(
                    f"Could not copy constraint attribute {attribute!r} "
                    f"to {target_name!r}: {attribute_error}",
                    "warning",
                )


def _free_name(base, existing):
    """Return ``base`` or the first free ``base.NNN`` name in ``existing``."""
    if base not in existing:
        return base
    for counter in range(1, 1000):
        candidate = f"{base}.{counter:03d}"
        if candidate not in existing:
            return candidate
    return base


_MIRROR_SIDES = {
    "l": "r",
    "left": "right",
    "r": "l",
    "right": "left",
}


def _mirror_side_token(token):
    """Return the opposite side token, preserving case (L -> R)."""
    mirrored = _MIRROR_SIDES.get(token.lower())
    if mirrored is None:
        return None
    if token.isupper():
        return mirrored.upper()
    if token[:1].isupper():
        return mirrored[:1].upper() + mirrored[1:]
    return mirrored


def _mirror_parent_name(armature, parent_name):
    """Existing bone that mirrors ``parent_name`` across X, or None.

    Tokenized on ``_``/space/``.`` boundaries with the Blender ``.001``
    suffix stripped, matched case/separator-insensitively. The first side
    token (L/R, Left/Right) is flipped and looked up literally, then by
    normalized form, so ``Bip01 L Hand`` finds ``Bip01 R Hand``.
    """
    parts = re.split(r"([_\s.]+)", parent_name)
    for index, part in enumerate(parts):
        mirrored = _mirror_side_token(part) if part else None
        if mirrored is None:
            continue
        raw = "".join(parts[:index] + [mirrored] + parts[index + 1 :])
        candidate = re.sub(r"\.[0-9]+$", "", raw)
        if candidate in armature.data.bones:
            return candidate
        wanted = _normalize(candidate)
        for bone in armature.data.bones:
            if _normalize(bone.name) == wanted:
                return bone.name
        return None
    return None


def _copy_bone_metadata(armature, source_name, target_name):
    """Copy custom properties, bone collections and constraints."""
    source_bone = armature.data.bones.get(source_name)
    target_bone = armature.data.bones.get(target_name)
    if source_bone is None or target_bone is None:
        return
    for key in source_bone.keys():  # noqa: SIM118 - Bone is not a mapping
        target_bone[key] = source_bone[key]
    for collection in source_bone.collections:
        collection.assign(target_bone)
    _copy_pose_constraints(armature, source_name, target_name)


def _object_uses_armature(object_, armature):
    if object_.parent == armature:
        return True
    for modifier in object_.modifiers or []:
        if modifier.type == "ARMATURE" and modifier.object == armature:
            return True
    return False


def _influenced_unwanted_groups(armature, unwanted):
    influenced = []
    for obj in bpy.data.objects:
        if obj.type != "MESH" or not _object_uses_armature(obj, armature):
            continue
        for name in unwanted:
            group = obj.vertex_groups.get(name)
            if group is None:
                continue
            group_index = group.index
            if any(
                vertex_group.group == group_index
                for vertex in obj.data.vertices
                for vertex_group in vertex.groups
            ):
                influenced.append(f"{obj.name}:{name}")
    return influenced


class BCRY_OT_helper_bones(bpy.types.Operator):
    """Select, deselect, hide or unhide CryEngine helper bones."""

    bl_label = "Helper Bones"
    bl_idname = "bcry.helper_bones"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    operation: EnumProperty(
        name="Operation",
        items=(
            ("SELECT", "Select", ""),
            ("DESELECT", "Deselect", ""),
            ("HIDE", "Hide", ""),
            ("UNHIDE", "Unhide", ""),
        ),
        default="SELECT",
    )

    def execute(self, context):
        armature = _active_armature(context)
        if armature is None:
            self.report({"ERROR"}, "Select an armature.")
            return {"CANCELLED"}
        restore = _enter_edit(armature)
        count = 0
        try:
            for bone in armature.data.edit_bones:
                if not _is_helper(bone):
                    continue
                if self.operation == "SELECT":
                    bone.select = True
                elif self.operation == "DESELECT":
                    bone.select = False
                elif self.operation == "HIDE":
                    bone.hide = True
                else:
                    bone.hide = False
                count += 1
            bpy.ops.object.mode_set(mode="OBJECT")
        finally:
            restore.restore()
        self.report({"INFO"}, f"Processed {count} helper bone(s).")
        return {"FINISHED"}


class BCRY_OT_comment_out_nub_bones(bpy.types.Operator):
    """Prefix nub / toe-helper / heel bones with '_' like CryTools."""

    bl_label = "Comment Out Nub Bones"
    bl_idname = "bcry.comment_out_nub_bones"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    rename_groups: BoolProperty(name="Rename Vertex Groups", default=True)

    def execute(self, context):
        armature = _active_armature(context)
        if armature is None:
            self.report({"ERROR"}, "Select an armature.")
            return {"CANCELLED"}
        renamed = {}
        restore = _enter_edit(armature)
        try:
            for bone in armature.data.edit_bones:
                name = bone.name
                if name.startswith("_") or not _is_unwanted_bone_name(name):
                    continue
                new_name = "_" + name
                bone.name = new_name
                renamed[name] = new_name
            bpy.ops.object.mode_set(mode="OBJECT")
        finally:
            restore.restore()
        if self.rename_groups:
            for obj in bpy.data.objects:
                if not _object_uses_armature(obj, armature):
                    continue
                for old, new in renamed.items():
                    group = obj.vertex_groups.get(old)
                    if group is not None:
                        group.name = new
        self.report({"INFO"}, f"Commented out {len(renamed)} bone(s).")
        return {"FINISHED"}


class BCRY_OT_remove_unwanted_bones(bpy.types.Operator):
    """Remove commented-out and nub bones from armature and skin."""

    bl_label = "Remove Unwanted Bones"
    bl_idname = "bcry.remove_unwanted_bones"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    remove_groups: BoolProperty(name="Remove Vertex Groups", default=True)

    def execute(self, context):
        armature = _active_armature(context)
        if armature is None:
            self.report({"ERROR"}, "Select an armature.")
            return {"CANCELLED"}
        unwanted = {
            bone.name
            for bone in armature.data.bones
            if _is_unwanted_bone_name(bone.name)
        }
        if not unwanted:
            self.report({"INFO"}, "No unwanted bones found.")
            return {"FINISHED"}

        influenced = _influenced_unwanted_groups(armature, unwanted)
        if influenced:
            message = (
                "Refusing to silently drop influence; reassign, transfer, normalize, "
                "or clear influence first. Influenced unwanted bones: "
                + ", ".join(sorted(influenced)[:20])
            )
            self.report({"ERROR"}, message)
            return {"CANCELLED"}

        restore = _enter_edit(armature)
        try:
            edit_bones = armature.data.edit_bones
            for name in unwanted:
                bone = edit_bones.get(name)
                if bone is None:
                    continue
                child_matrices = []
                for child in list(bone.children):
                    child_matrices.append((child, child.matrix.copy()))
                    child.parent = bone.parent
                for child, matrix in child_matrices:
                    child.matrix = matrix
                edit_bones.remove(bone)
            bpy.ops.object.mode_set(mode="OBJECT")
        finally:
            restore.restore()
        if self.remove_groups:
            for obj in bpy.data.objects:
                if not _object_uses_armature(obj, armature):
                    continue
                for name in unwanted:
                    group = obj.vertex_groups.get(name)
                    if group is not None:
                        obj.vertex_groups.remove(group)
        self.report({"INFO"}, f"Removed {len(unwanted)} unwanted bone(s).")
        return {"FINISHED"}


class BCRY_OT_mirror_weapon_bone(bpy.types.Operator):
    """Mirror CryEngine weapon_bone across X to alt_weapon_bone01."""

    bl_label = "Mirror Weapon Bone"
    bl_idname = "bcry.mirror_weapon_bone"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    new_name: StringProperty(name="New Name", default="alt_weapon_bone01")

    def execute(self, context):
        armature = _active_armature(context)
        if armature is None:
            self.report({"ERROR"}, "Select an armature.")
            return {"CANCELLED"}
        source = None
        for bone in armature.data.bones:
            if _normalize(bone.name) == "weapon bone":
                source = bone
                break
        if source is None:
            self.report({"ERROR"}, "No weapon_bone found.")
            return {"CANCELLED"}
        new_name = self.new_name.strip()
        if not new_name:
            self.report({"ERROR"}, "New bone name is empty.")
            return {"CANCELLED"}
        if new_name in armature.data.bones:
            self.report({"ERROR"}, f"'{new_name}' already exists.")
            return {"CANCELLED"}

        # Cache the name: the Bone wrapper is invalid while Edit Mode is active.
        source_name = source.name
        head = source.head_local.copy()
        tail = source.tail_local.copy()
        head.x *= -1.0
        tail.x *= -1.0

        # Mirror the parent across X (Bip01 L Hand -> Bip01 R Hand) when the
        # mirrored bone exists; otherwise keep the source parent.
        parent_name = None
        if source.parent is not None:
            parent_name = _mirror_parent_name(armature, source.parent.name)
            if parent_name is None:
                parent_name = source.parent.name

        restore = _enter_edit(armature)
        try:
            edit_bones = armature.data.edit_bones
            roll = edit_bones[source_name].roll
            new_bone = edit_bones.new(new_name)
            new_bone.head = head
            new_bone.tail = tail
            new_bone.roll = -roll
            if parent_name and parent_name in edit_bones:
                new_bone.parent = edit_bones[parent_name]
            bpy.ops.object.mode_set(mode="OBJECT")
        finally:
            restore.restore()
        try:
            _copy_bone_metadata(armature, source_name, new_name)
        except (AttributeError, ReferenceError, TypeError, ValueError) as exception:
            bcPrint(f"Could not copy weapon bone metadata: {exception}", "warning")
        self.report({"INFO"}, f"Created mirrored bone '{new_name}'.")
        return {"FINISHED"}


class BCRY_OT_reparent_twist_bones(bpy.types.Operator):
    """Reparent CryEngine twist bones to their animated source bones."""

    bl_label = "Reparent Twist Bones"
    bl_idname = "bcry.reparent_twist_bones"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    def execute(self, context):
        armature = _active_armature(context)
        if armature is None:
            self.report({"ERROR"}, "Select an armature.")
            return {"CANCELLED"}
        pairs = _find_twist_pairs(armature)
        if not pairs:
            self.report({"INFO"}, "No known twist bones found.")
            return {"FINISHED"}
        restore = _enter_edit(armature)
        try:
            edit_bones = armature.data.edit_bones
            changed = 0
            for child_name, parent_name in pairs:
                child = edit_bones.get(child_name)
                parent = edit_bones.get(parent_name)
                if child is None or parent is None or child.parent == parent:
                    continue

                # Never create a cycle; skip a candidate that descends from
                # the twist bone being reparented.
                ancestor = parent
                cyclic = False
                while ancestor is not None:
                    if ancestor == child:
                        cyclic = True
                        break
                    ancestor = ancestor.parent
                if cyclic:
                    continue

                saved_matrix = child.matrix.copy()
                child.parent = parent
                child.matrix = saved_matrix
                changed += 1
            bpy.ops.object.mode_set(mode="OBJECT")
        finally:
            restore.restore()
        self.report({"INFO"}, f"Reparented {changed} twist bone(s).")
        return {"FINISHED"}


class BCRY_OT_bake_deformation_to_bones(bpy.types.Operator):
    """Create animated empties from selected deforming vertices."""

    bl_label = "Bake Deformation to Bones"
    bl_idname = "bcry.bake_deformation_to_bones"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    max_frames: IntProperty(name="Max Frames", default=500, min=1, max=100000)

    def execute(self, context):
        obj = context.active_object
        if obj is None or obj.type != "MESH" or obj.mode != "EDIT":
            self.report({"ERROR"}, "Select mesh vertices in Edit Mode.")
            return {"CANCELLED"}
        if not any(mod.type == "ARMATURE" for mod in obj.modifiers):
            self.report({"ERROR"}, "Mesh has no Armature modifier.")
            return {"CANCELLED"}

        bm = bmesh.from_edit_mesh(obj.data)
        indices = [vert.index for vert in bm.verts if vert.select]
        if not indices:
            self.report({"ERROR"}, "No vertices selected.")
            return {"CANCELLED"}
        bpy.ops.object.mode_set(mode="OBJECT")

        scene = context.scene
        start = scene.frame_start
        end = scene.frame_end
        if end - start + 1 > self.max_frames:
            self.report({"ERROR"}, "Frame range exceeds Max Frames.")
            return {"CANCELLED"}

        original_frame = scene.frame_current
        original_subframe = scene.frame_subframe
        original_active = context.view_layer.objects.active
        original_selected = list(context.selected_objects)

        # Collision-free output: a leftover collection must not silently
        # merge runs; object names are de-duplicated by bpy.data itself.
        indices = sorted(set(indices))
        collection_name = "BakedDeformationBones"
        if collection_name in bpy.data.collections:
            collection_name = _free_name(collection_name, bpy.data.collections)
        collection = bpy.data.collections.new(collection_name)
        scene.collection.children.link(collection)
        empties = []
        try:
            for index in indices:
                empty = bpy.data.objects.new(f"bakeBone_{index}", None)
                empty.empty_display_type = "PLAIN_AXES"
                empty.empty_display_size = 0.05
                collection.objects.link(empty)
                empties.append(empty)

            for frame in range(start, end + 1):
                scene.frame_set(frame)
                depsgraph = context.evaluated_depsgraph_get()
                evaluated = obj.evaluated_get(depsgraph)
                mesh = evaluated.to_mesh()
                try:
                    for empty, index in zip(empties, indices):
                        if index < len(mesh.vertices):
                            empty.location = obj.matrix_world @ mesh.vertices[index].co
                            empty.keyframe_insert(data_path="location", frame=frame)
                finally:
                    evaluated.to_mesh_clear()
        except BaseException:
            for empty in empties:
                if empty.name in bpy.data.objects:
                    bpy.data.objects.remove(empty, do_unlink=True)
            if collection.name in bpy.data.collections:
                bpy.data.collections.remove(collection)
            raise
        finally:
            scene.frame_set(original_frame, subframe=original_subframe)
            for selected in context.selected_objects:
                selected.select_set(False)
            for selected in original_selected:
                if selected.name in bpy.data.objects:
                    selected.select_set(True)
            if original_active is not None:
                context.view_layer.objects.active = original_active

        self.report({"INFO"}, f"Baked {len(empties)} vertex bone(s).")
        return {"FINISHED"}


classes = (
    BCRY_OT_helper_bones,
    BCRY_OT_comment_out_nub_bones,
    BCRY_OT_remove_unwanted_bones,
    BCRY_OT_mirror_weapon_bone,
    BCRY_OT_reparent_twist_bones,
    BCRY_OT_bake_deformation_to_bones,
)
