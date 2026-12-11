# ------------------------------------------------------------------------------
# Name:        exporter/validation.py
# Purpose:     CryTools Export Check port for BCRYExporter
# ------------------------------------------------------------------------------

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

import bpy
from mathutils import kdtree

from .. import utils


@dataclass(frozen=True)
class ValidationIssue:
    """One Export Check finding."""

    category: str
    object_name: str
    message: str
    blocking: bool = False

    def format(self):
        level = "ERROR" if self.blocking else "WARNING"
        return f"{level} [{self.category}] {self.object_name}: {self.message}"


EXPECTED_TWIST_PARENTS = {
    "bip01 r foretwist": "bip01 r forearm",
    "bip01 l foretwist": "bip01 l forearm",
    "bip01 luparmtwist": "bip01 l upperarm",
    "bip01 ruparmtwist": "bip01 r upperarm",
}


def _normalize_bone_name(name):
    return " ".join(name.replace("_", " ").lower().split())


def _armatures_for_export(selected_only=False):
    armatures = set()
    for group in utils.get_mesh_export_nodes(selected_only):
        for obj in group.objects:
            if obj.type == "ARMATURE":
                armatures.add(obj)
            elif obj.type == "MESH" and obj.parent and obj.parent.type == "ARMATURE":
                armatures.add(obj.parent)
    return sorted(armatures, key=lambda item: item.name)


def _check_object_transform(obj, issues):
    matrix = obj.matrix_basis
    quaternion = matrix.to_quaternion()
    angle = quaternion.angle
    if angle > 1e-4:
        issues.append(
            ValidationIssue(
                "Transform",
                obj.name,
                f"object has rotation applied ({quaternion.angle:.4f} rad); reset Xform before export",
                blocking=True,
            )
        )

    scale = matrix.to_scale()
    if any(abs(component - 1.0) > 1e-4 for component in scale):
        issues.append(
            ValidationIssue(
                "Transform",
                obj.name,
                f"object has non-identity scale {tuple(round(v, 5) for v in scale)}; reset Xform before export",
                blocking=True,
            )
        )


def _check_materials(obj, issues):
    if not obj.material_slots:
        issues.append(
            ValidationIssue(
                "Material",
                obj.name,
                "mesh has no material slot",
                blocking=True,
            )
        )
        return
    for index, slot in enumerate(obj.material_slots):
        if slot.material is None:
            issues.append(
                ValidationIssue(
                    "Material",
                    obj.name,
                    f"material slot {index} is empty",
                    blocking=True,
                )
            )


def _check_shape_keys(obj, issues):
    if not obj.data.shape_keys:
        return
    blocks = list(obj.data.shape_keys.key_blocks)
    basis = None
    if "Basis" in obj.data.shape_keys.key_blocks:
        basis = obj.data.shape_keys.key_blocks["Basis"]
    elif len(blocks) > 1:
        for block in blocks:
            if block.relative_key == block:
                basis = block
                break
    nonzero = [
        block.name
        for block in blocks
        if block != basis
        and block.name.casefold() != "basis"
        and abs(block.value) > 1e-6
    ]
    if nonzero:
        issues.append(
            ValidationIssue(
                "Morph",
                obj.name,
                f"non-zero shape keys are not exported: {', '.join(nonzero[:10])}",
            )
        )


def _check_close_vertices(obj, threshold, max_pairs, issues):
    vertices = obj.data.vertices
    if threshold <= 0.0 or len(vertices) < 2:
        return
    tree = kdtree.KDTree(len(vertices))
    coords = [obj.matrix_world @ vertex.co for vertex in vertices]
    for index, co in enumerate(coords):
        tree.insert(co, index)
    tree.balance()

    pairs = []
    for index, co in enumerate(coords):
        for _found_co, other_index, distance in tree.find_range(co, threshold):
            if other_index <= index:
                continue
            pairs.append((index, other_index, distance))
            if len(pairs) >= max_pairs:
                break
        if len(pairs) >= max_pairs:
            break
    if pairs:
        sample = ", ".join(f"{a}/{b}" for a, b, _distance in pairs[:8])
        issues.append(
            ValidationIssue(
                "Geometry",
                obj.name,
                f"{len(pairs)} vertex pair(s) closer than {threshold:.6f}: {sample}",
            )
        )


def _check_bones(
    armature,
    issues,
    fix_twist_parents=False,
    unlink_weapon_children=False,
    unlink_weapon_bone_children=False,
):
    for pose_bone in armature.pose.bones:
        scale = pose_bone.scale
        if any(abs(component - 1.0) > 1e-4 for component in scale):
            issues.append(
                ValidationIssue(
                    "Bone",
                    armature.name,
                    f"bone '{pose_bone.name}' has non-identity scale "
                    f"{tuple(round(v, 5) for v in scale)}; reset bone scale before export",
                    blocking=True,
                )
            )

    edit_bones = None
    if fix_twist_parents:
        bpy.ops.object.mode_set(mode="OBJECT")
        bpy.ops.object.select_all(action="DESELECT")
        armature.select_set(True)
        bpy.context.view_layer.objects.active = armature
        bpy.ops.object.mode_set(mode="EDIT")
        edit_bones = armature.data.edit_bones

    for bone_name, expected_parent in EXPECTED_TWIST_PARENTS.items():
        normalized = {
            _normalize_bone_name(bone.name): bone for bone in armature.data.bones
        }
        bone = normalized.get(bone_name)
        if bone is None:
            continue
        parent = bone.parent
        if parent is not None and _normalize_bone_name(parent.name) == expected_parent:
            continue
        issues.append(
            ValidationIssue(
                "Rig",
                armature.name,
                f"twist bone '{bone.name}' should be parented to '{expected_parent}'",
            )
        )
        if edit_bones is not None:
            wanted = normalized.get(expected_parent)
            if wanted is not None and bone.name in edit_bones:
                edit_bones[bone.name].parent = edit_bones[wanted.name]

    if edit_bones is not None:
        bpy.ops.object.mode_set(mode="OBJECT")

    weapon_bones = [
        bone
        for bone in armature.data.bones
        if _normalize_bone_name(bone.name) == "weapon bone"
    ]
    for weapon_bone in weapon_bones:
        object_children = [
            obj
            for obj in bpy.data.objects
            if obj.parent == armature
            and obj.parent_type == "BONE"
            and obj.parent_bone == weapon_bone.name
        ]
        object_child_names = [obj.name for obj in object_children]
        bone_children = list(weapon_bone.children)
        bone_child_names = [child.name for child in bone_children]
        children = [*object_child_names, *bone_child_names]
        if children:
            issues.append(
                ValidationIssue(
                    "Rig",
                    armature.name,
                    f"weapon bone '{weapon_bone.name}' has children "
                    f"({', '.join(children[:8])}); unlink before export",
                )
            )
            if unlink_weapon_children:
                for obj in object_children:
                    matrix = obj.matrix_world.copy()
                    obj.parent = None
                    obj.parent_type = "OBJECT"
                    obj.parent_bone = ""
                    obj.matrix_world = matrix
            if unlink_weapon_bone_children and bone_children:
                _unlink_weapon_bone_children(armature, weapon_bone.name)


def _unlink_weapon_bone_children(armature, weapon_bone_name):
    """Detach child bones while restoring scene selection/mode afterwards."""
    original_active = bpy.context.view_layer.objects.active
    original_mode = armature.mode
    original_selected = list(bpy.context.selected_objects)
    original_bone_selection = {}
    original_active_bone_name = None
    if original_mode == "EDIT":
        original_active_bone_name = (
            armature.data.edit_bones.active.name
            if armature.data.edit_bones.active is not None
            else None
        )
        original_bone_selection = {
            bone.name: (bone.select, bone.select_head, bone.select_tail)
            for bone in armature.data.edit_bones
        }
    elif original_mode == "POSE":
        original_active_bone_name = (
            armature.data.bones.active.name
            if armature.data.bones.active is not None
            else None
        )
        original_bone_selection = {
            bone.name: bone.select for bone in armature.pose.bones
        }

    pose_matrices = {}
    pose_bases = {}
    unlinked_child_names = []
    try:
        if armature.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")

        weapon_bone = armature.data.bones.get(weapon_bone_name)
        if weapon_bone is not None:
            for child in weapon_bone.children:
                pose_bone = armature.pose.bones.get(child.name)
                if pose_bone is not None:
                    pose_matrices[child.name] = pose_bone.matrix.copy()
                    pose_bases[child.name] = pose_bone.matrix_basis.copy()

        bpy.ops.object.select_all(action="DESELECT")
        armature.select_set(True)
        bpy.context.view_layer.objects.active = armature
        bpy.ops.object.mode_set(mode="EDIT")
        edit_bones = armature.data.edit_bones
        weapon_edit_bone = edit_bones.get(weapon_bone_name)
        if weapon_edit_bone is not None:
            for child in list(weapon_edit_bone.children):
                child_name = child.name
                rest_matrix = child.matrix.copy()
                rest_head = child.head.copy()
                rest_tail = child.tail.copy()
                rest_roll = child.roll
                child.parent = None
                unlinked_child_names.append(child_name)
                child.head = rest_head
                child.tail = rest_tail
                child.roll = rest_roll
                # Re-apply armature-space rest orientation without dropping head/tail.
                child.matrix = rest_matrix
                child.head = rest_head
                child.tail = rest_tail
                child.roll = rest_roll
    finally:
        if armature.name in bpy.data.objects:
            if armature.mode != "OBJECT":
                bpy.ops.object.mode_set(mode="OBJECT")

            # Removing inheritance changes which local pose components produce
            # the same armature-space pose; restore the evaluated pose explicitly.
            for child_name in unlinked_child_names:
                pose_bone = armature.pose.bones.get(child_name)
                if pose_bone is None or child_name not in pose_matrices:
                    continue

                target_matrix = pose_matrices[child_name]
                pose_bone.matrix = target_matrix
                bpy.context.view_layer.update()
                pose_error = sum(
                    abs(pose_bone.matrix[row][col] - target_matrix[row][col])
                    for row in range(4)
                    for col in range(4)
                )
                if pose_error > 1e-4 and child_name in pose_bases:
                    # Blender cannot always recreate inherited shear after a
                    # parent is removed. Keep original local pose components
                    # rather than silently discarding them.
                    pose_bone.matrix_basis = pose_bases[child_name]
                    bpy.context.view_layer.update()
            bpy.context.view_layer.update()
            bpy.ops.object.select_all(action="DESELECT")
            for obj in original_selected:
                if obj.name in bpy.data.objects:
                    obj.select_set(True)
            if original_mode != "OBJECT":
                armature.select_set(True)
                bpy.context.view_layer.objects.active = armature
                bpy.ops.object.mode_set(mode=original_mode)

                if original_mode == "EDIT":
                    for name, selection in original_bone_selection.items():
                        bone = armature.data.edit_bones.get(name)
                        if bone is not None:
                            bone.select, bone.select_head, bone.select_tail = selection
                    armature.data.edit_bones.active = (
                        armature.data.edit_bones.get(original_active_bone_name)
                        if original_active_bone_name is not None
                        else None
                    )
                elif original_mode == "POSE":
                    for name, selected in original_bone_selection.items():
                        bone = armature.pose.bones.get(name)
                        if bone is not None:
                            bone.select = selected
                    armature.data.bones.active = (
                        armature.data.bones.get(original_active_bone_name)
                        if original_active_bone_name is not None
                        else None
                    )

            if original_active is not None and original_active.name in bpy.data.objects:
                bpy.context.view_layer.objects.active = original_active
            else:
                bpy.context.view_layer.objects.active = armature


def validate_scene(
    *,
    min_vertex_distance=0.0008,
    max_close_vertex_pairs=32,
    check_transforms=True,
    check_materials=True,
    check_vertices=True,
    check_shape_keys=True,
    check_bones=True,
    fix_twist_parents=False,
    unlink_weapon_children=False,
    unlink_weapon_bone_children=False,
    selected_only=False,
):
    """Run CryTools Export Check on all mesh export nodes."""
    issues = []

    for group in utils.get_mesh_export_nodes(selected_only):
        for obj in group.objects:
            if obj.type != "MESH" or not obj.data:
                continue
            if check_transforms:
                _check_object_transform(obj, issues)
            if check_materials:
                _check_materials(obj, issues)
            if check_shape_keys:
                _check_shape_keys(obj, issues)
            if check_vertices:
                _check_close_vertices(
                    obj, min_vertex_distance, max_close_vertex_pairs, issues
                )

    if check_bones:
        for armature in _armatures_for_export(selected_only):
            _check_bones(
                armature,
                issues,
                fix_twist_parents=fix_twist_parents,
                unlink_weapon_children=unlink_weapon_children,
                unlink_weapon_bone_children=unlink_weapon_bone_children,
            )
    return issues


def blocking_issues(issues: Iterable[ValidationIssue]):
    return [issue for issue in issues if issue.blocking]
