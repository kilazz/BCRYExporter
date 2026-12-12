# ------------------------------------------------------------------------------
# Name:        operators/bone_ops.py
# Purpose:     All operator classes related to bone and armature operations
# ------------------------------------------------------------------------------
import json
import math
import re
import struct
from pathlib import Path
from typing import ClassVar

import bmesh
import bpy
import mathutils
from bpy.props import (
    BoolProperty,
    BoolVectorProperty,
    EnumProperty,
    FloatProperty,
    FloatVectorProperty,
    IntVectorProperty,
    StringProperty,
)
from mathutils import Vector

from .. import utils

# Modular package imports
from ..core.logger import bcPrint
from ..engine import constants
from ..utils.scene_state import _attach_restoration_errors, _restore_step


class BCRY_OT_edit_inverse_kinematics(bpy.types.Operator):
    """Edit inverse kinematics properties for selected bone."""

    bl_label = "Edit Inverse Kinematics of Selected Bone"
    bl_idname = "bcry.edit_inverse_kinematics"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    info = "Force this bone proxy to be a {} primitive in the engine."

    proxy_type: EnumProperty(
        name="Physic Proxy",
        items=(
            ("box", "Box", info.format("Box")),
            ("cylinder", "Cylinder", info.format("Cylinder")),
            ("capsule", "Capsule", info.format("Capsule")),
            ("sphere", "Sphere", info.format("Sphere")),
        ),
        default="capsule",
    )

    is_rotation_lock: BoolVectorProperty(
        name="Rotation Lock  [X, Y, Z]:", description="Bone Rotation Lock X, Y, Z"
    )

    rotation_min: IntVectorProperty(
        name="Rot Limit Min:",
        description="Bone Rotation Minimum Limit X, Y, Z",
        default=(-180, -180, -180),
        min=-180,
        max=0,
    )

    rotation_max: IntVectorProperty(
        name="Rot Limit Max:",
        description="Bone Rotation Maximum Limit X, Y, Z",
        default=(180, 180, 180),
        min=0,
        max=180,
    )

    bone_spring: FloatVectorProperty(
        name="Spring  [X, Y, Z]:",
        description=constants.DESCRIPTIONS["spring"],
        default=(0.0, 0.0, 0.0),
        min=0.0,
        max=1.0,
    )

    bone_spring_tension: FloatVectorProperty(
        name="Spring Tension  [X, Y, Z]:",
        description=constants.DESCRIPTIONS["spring"],
        default=(1.0, 1.0, 1.0),
        min=-3.14159,
        max=3.14159,
    )

    bone_damping: FloatVectorProperty(
        name="Damping  [X, Y, Z]:",
        description=constants.DESCRIPTIONS["damping"],
        default=(1.0, 1.0, 1.0),
        min=0.0,
        max=1.0,
    )

    bone = None

    def invoke(self, context, event):
        if context is None:
            self.report({"ERROR"}, "No context.")
            return {"CANCELLED"}
        if (
            context.object is None
            or context.object.type != "ARMATURE"
            or context.object.mode != "POSE"
        ):
            self.report({"ERROR"}, "Please select a bone in POSE mode!")
            return {"CANCELLED"}

        self.bone = context.active_pose_bone
        if not self.bone:
            self.report({"ERROR"}, "Please select a bone in POSE mode!")
            return {"CANCELLED"}

        if "phys_proxy" in self.bone:
            self.proxy_type = self.bone["phys_proxy"]

        self.is_rotation_lock[0] = self.bone.lock_ik_x
        self.is_rotation_lock[1] = self.bone.lock_ik_y
        self.is_rotation_lock[2] = self.bone.lock_ik_z

        self.rotation_min[0] = int(math.degrees(self.bone.ik_min_x))
        self.rotation_min[1] = int(math.degrees(self.bone.ik_min_y))
        self.rotation_min[2] = int(math.degrees(self.bone.ik_min_z))

        self.rotation_max[0] = int(math.degrees(self.bone.ik_max_x))
        self.rotation_max[1] = int(math.degrees(self.bone.ik_max_y))
        self.rotation_max[2] = int(math.degrees(self.bone.ik_max_z))

        if "Spring" in self.bone:
            self.bone_spring = self.bone["Spring"]
        if "Spring Tension" in self.bone:
            self.bone_spring_tension = self.bone["Spring Tension"]
        if "Damping" in self.bone:
            self.bone_damping = self.bone["Damping"]

        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        bone = getattr(self, "bone", None)
        if bone is None:
            self.report({"ERROR"}, "No active bone selected.")
            return {"CANCELLED"}

        property_names = ("phys_proxy", "Spring", "Spring Tension", "Damping")
        attribute_names = (
            "lock_ik_x",
            "lock_ik_y",
            "lock_ik_z",
            "ik_min_x",
            "ik_min_y",
            "ik_min_z",
            "ik_max_x",
            "ik_max_y",
            "ik_max_z",
        )
        original_properties = {
            name: (name in bone, bone.get(name, None)) for name in property_names
        }
        original_attributes = {name: getattr(bone, name) for name in attribute_names}

        def restore_bone_state():
            restoration_errors = []
            for name, (existed, value) in original_properties.items():
                if not existed:

                    def remove_created_property(name=name):
                        if name in bone:
                            del bone[name]

                    _restore_step(
                        f"remove created bone property {name!r}",
                        remove_created_property,
                        restoration_errors,
                    )
                    continue

                def restore_property(name=name, value=value):
                    bone[name] = value

                _restore_step(
                    f"restore bone property {name!r}",
                    restore_property,
                    restoration_errors,
                )
            for name, value in original_attributes.items():

                def restore_attribute(name=name, value=value):
                    setattr(bone, name, value)

                _restore_step(
                    f"restore bone attribute {name!r}",
                    restore_attribute,
                    restoration_errors,
                )
            return restoration_errors

        try:
            bone["phys_proxy"] = self.proxy_type

            bone.lock_ik_x = self.is_rotation_lock[0]
            bone.lock_ik_y = self.is_rotation_lock[1]
            bone.lock_ik_z = self.is_rotation_lock[2]

            bone.ik_min_x = math.radians(self.rotation_min[0])
            bone.ik_min_y = math.radians(self.rotation_min[1])
            bone.ik_min_z = math.radians(self.rotation_min[2])

            bone.ik_max_x = math.radians(self.rotation_max[0])
            bone.ik_max_y = math.radians(self.rotation_max[1])
            bone.ik_max_z = math.radians(self.rotation_max[2])

            bone["Spring"] = self.bone_spring
            bone["Spring Tension"] = self.bone_spring_tension
            bone["Damping"] = self.bone_damping
        except BaseException as exception:  # noqa: BLE001 - preserve original
            restoration_errors = restore_bone_state()
            _attach_restoration_errors(exception, restoration_errors)
            rendered_message = "\n".join(
                [str(exception), *getattr(exception, "__notes__", [])]
            )
            self.report({"ERROR"}, rendered_message)
            return {"CANCELLED"}

        return {"FINISHED"}


class BCRY_OT_apply_animation_scale(bpy.types.Operator):
    """Select to apply animation skeleton scaling and rotation"""

    bl_label = "Apply Animation Scaling"
    bl_idname = "bcry.apply_animation_scaling"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    def _cancelled(self, message):
        self.report({"ERROR"}, str(message))
        return {"CANCELLED"}

    def execute(self, context):
        try:
            active_object = context.active_object if context is not None else None
            if active_object is None:
                return self._cancelled("No active object selected.")
            if active_object.type != "ARMATURE":
                return self._cancelled("Select an armature in OBJECT mode.")
            if getattr(active_object, "mode", "OBJECT") != "OBJECT":
                return self._cancelled("Select an armature in OBJECT mode.")

            utils.apply_animation_scale(active_object)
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
            return self._cancelled(exception)

        return {"FINISHED"}

    def invoke(self, context, event):
        if context is None:
            return self._cancelled("No context.")
        if context.object is None:
            return self._cancelled("No active object selected.")
        if context.object.type != "ARMATURE" or context.object.mode != "OBJECT":
            return self._cancelled("Select an armature in OBJECT mode.")

        return self.execute(context)


class BCRY_OT_add_root_bone(bpy.types.Operator):
    """Click to add a root bone to the active armature."""

    bl_label = "Add Root Bone"
    bl_idname = "bcry.add_root_bone"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    forward_direction: EnumProperty(
        name="Forward Direction",
        items=(
            ("y", "+Y", "The Locator Locomotion is faced to positive Y direction."),
            ("_y", "-Y", "The Locator Locomotion is faced to negative Y direction."),
            ("x", "+X", "The Locator Locomotion is faced to positive X direction."),
            ("_x", "-X", "The Locator Locomotion is faced to negative Y direction."),
            ("z", "+Z", "The Locator Locomotion is faced to positive Z direction."),
            ("_z", "-Z", "The Locator Locomotion is faced to negative Z direction."),
        ),
        default="y",
    )

    bone_length: FloatProperty(
        name="Bone Length",
        default=0.18,
        description=constants.DESCRIPTIONS["locator_length"],
    )
    root_name: StringProperty(name="Root Name", default="Root")
    hips_bone: StringProperty(name="Hips Bone", default="hips")

    def invoke(self, context, event):
        if context is None or context.active_object is None:
            self.report({"ERROR"}, "Please select an armature object!")
            return {"CANCELLED"}
        armature = context.active_object
        if armature.type != "ARMATURE":
            self.report({"ERROR"}, "Please select an armature object!")
            return {"CANCELLED"}
        if armature.pose.bones.find(self.root_name) != -1:
            message = (
                f"{armature.name} armature already has a Root ({self.root_name}) bone!"
            )
            self.report({"INFO"}, message)
            return {"CANCELLED"}

        bones = [bone for bone in armature.pose.bones]
        search_words = ["hips", "pelvis"]
        for bone in bones:
            for word in search_words:
                if word in bone.name.lower():
                    self.hips_bone = bone.name

        original_mode = armature.mode
        try:
            bpy.ops.object.mode_set(mode="EDIT")
            root_bone = utils.get_root_bone(armature)
            loc = root_bone.head
            if loc.x == 0 and loc.y == 0 and loc.z == 0:
                message = "Armature seems to already have a root/center bone at ZERO location!"
                self.report({"INFO"}, message)
                return {"CANCELLED"}
            self.hips_bone = root_bone.name
        finally:
            if armature.mode != original_mode:
                bpy.ops.object.mode_set(mode=original_mode)

        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        if context is None or context.active_object is None:
            self.report({"ERROR"}, "Please select an armature object!")
            return {"CANCELLED"}
        armature = context.active_object
        if armature.type != "ARMATURE":
            self.report({"ERROR"}, "Please select an armature object!")
            return {"CANCELLED"}
        root_name = self.root_name.strip()
        hips_bone = self.hips_bone.strip()
        if not root_name:
            self.report({"ERROR"}, "Root bone name is empty.")
            return {"CANCELLED"}
        if not hips_bone:
            self.report({"ERROR"}, "Hips bone name is empty.")
            return {"CANCELLED"}
        if hips_bone == root_name:
            self.report({"ERROR"}, "The root bone and hips bone names must differ.")
            return {"CANCELLED"}
        if armature.pose.bones.find(root_name) != -1:
            self.report({"ERROR"}, f"Root bone {root_name!r} already exists.")
            return {"CANCELLED"}
        if hips_bone not in armature.data.bones:
            self.report({"ERROR"}, f"Hips bone {hips_bone!r} was not found.")
            return {"CANCELLED"}
        if not math.isfinite(float(self.bone_length)) or float(self.bone_length) <= 0:
            self.report({"ERROR"}, "Bone length must be finite and positive.")
            return {"CANCELLED"}

        original_mode = armature.mode
        bpy.ops.object.mode_set(mode="EDIT")

        try:
            bpy.ops.armature.select_all(action="DESELECT")
            bpy.ops.armature.bone_primitive_add(name=root_name)
            root_bone = armature.data.edit_bones[root_name]
            root_bone.select = True
            root_bone.select_head = True
            root_bone.select_tail = True

            root_collection_index = -1
            root_collection_name = "bcry_root"
            for index in range(len(root_bone.collections)):
                collection_name = armature.data.collections_all[index].name
                bpy.ops.armature.collection_unassign_named(
                    name=collection_name, bone_name=root_bone.name
                )
                if collection_name == root_collection_name:
                    root_collection_index = index
            if root_collection_index == -1:
                bpy.ops.armature.assign_to_collection(
                    collection_index=-1, new_collection_name=root_collection_name
                )
            else:
                bpy.ops.armature.assign_to_collection(root_collection_index)
            armature.data.collections_all[root_collection_name].is_visible = True

            root_bone.head.zero()
            root_bone.tail.zero()
            if self.forward_direction == "y":
                root_bone.tail.y = self.bone_length
            elif self.forward_direction == "_y":
                root_bone.tail.y = -self.bone_length
            elif self.forward_direction == "x":
                root_bone.tail.x = self.bone_length
            elif self.forward_direction == "_x":
                root_bone.tail.x = -self.bone_length
            elif self.forward_direction == "z":
                root_bone.tail.z = self.bone_length
            elif self.forward_direction == "_z":
                root_bone.tail.z = -self.bone_length

            armature.data.edit_bones[hips_bone].parent = root_bone

            bpy.ops.object.mode_set(mode="POSE")
            root_pose_bone = armature.pose.bones[root_name]
            root_pose_bone.select = True
            armature.data.bones.active = root_pose_bone.bone
        finally:
            if armature.mode != original_mode:
                bpy.ops.object.mode_set(mode=original_mode)

        return {"FINISHED"}


class BCRY_OT_add_locator_locomotion(bpy.types.Operator):
    """Add locator locomotion bone for movement in CryEngine."""

    bl_label = "Add Locator Locomotion"
    bl_idname = "bcry.add_locator_locomotion"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    forward_direction: EnumProperty(
        name="Forward Direction",
        items=(
            ("y", "+Y", "The Locator Locomotion is faced to positive Y direction."),
            ("_y", "-Y", "The Locator Locomotion is faced to negative Y direction."),
            ("x", "+X", "The Locator Locomotion is faced to positive X direction."),
            ("_x", "-X", "The Locator Locomotion is faced to negative Y direction."),
            ("z", "+Z", "The Locator Locomotion is faced to positive Z direction."),
            ("_z", "-Z", "The Locator Locomotion is faced to negative Z direction."),
        ),
        default="y",
    )

    bone_length: FloatProperty(
        name="Bone Length",
        default=0.5,
        description=constants.DESCRIPTIONS["locator_length"],
    )
    root_bone: StringProperty(
        name="Root Bone",
        default="Root",
        description=constants.DESCRIPTIONS["locator_root"],
    )
    movement_bone: StringProperty(
        name="Movement Bone",
        default="Bip01__Pelvis",
        description=constants.DESCRIPTIONS["locator_move"],
    )

    x_axis: BoolProperty(
        name="X Axis",
        default=False,
        description="Use X axis from movement reference bone.",
    )

    y_axis: BoolProperty(
        name="Y Axis",
        default=True,
        description="Use Y axis from movement reference bone.",
    )

    z_axis: BoolProperty(
        name="Z Axis",
        default=False,
        description="Use Z axis from movement reference bone.",
    )

    def draw(self, context):
        layout = self.layout
        col = layout.column()
        col.prop(self, "forward_direction")
        col.separator()

        col.prop(self, "bone_length")
        col.separator()

        col.prop(self, "root_bone")
        col.prop(self, "movement_bone")
        col.separator()

        col.label(text="Movement Axis:")
        col.prop(self, "x_axis")
        col.prop(self, "y_axis")
        col.prop(self, "z_axis")

    def invoke(self, context, event):
        if context is None or context.active_object is None:
            self.report({"ERROR"}, "Please select an armature object!")
            return {"CANCELLED"}
        armature = context.active_object
        if armature.type != "ARMATURE":
            self.report({"ERROR"}, "Please select an armature object!")
            return {"CANCELLED"}
        if armature.pose.bones.find("Locator_Locomotion") != -1:
            message = f"{armature.name} armature already has a Locator Locomotion bone!"
            self.report({"ERROR"}, message)
            return {"CANCELLED"}

        root_bone = utils.get_root_bone(armature)
        if root_bone is None or not root_bone.children:
            self.report({"ERROR"}, "Root bone has no child movement bone.")
            return {"CANCELLED"}
        self.root_bone = root_bone.name
        self.movement_bone = root_bone.children[0].name
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        if context is None or context.active_object is None:
            self.report({"ERROR"}, "Please select an armature object!")
            return {"CANCELLED"}
        armature = context.active_object
        if armature.type != "ARMATURE":
            self.report({"ERROR"}, "Please select an armature object!")
            return {"CANCELLED"}
        if armature.pose.bones.find("Locator_Locomotion") != -1:
            self.report({"ERROR"}, "Locator Locomotion bone already exists.")
            return {"CANCELLED"}
        root_bone_name = self.root_bone.strip()
        movement_name = self.movement_bone.strip()
        if not root_bone_name or not movement_name:
            self.report({"ERROR"}, "Root and movement bone names must not be empty.")
            return {"CANCELLED"}
        if root_bone_name == movement_name:
            self.report({"ERROR"}, "Root and movement bones must differ.")
            return {"CANCELLED"}
        if not (self.x_axis or self.y_axis or self.z_axis):
            self.report({"ERROR"}, "Enable at least one movement axis.")
            return {"CANCELLED"}

        if not math.isfinite(float(self.bone_length)) or float(self.bone_length) <= 0:
            self.report({"ERROR"}, "Bone length must be finite and positive.")
            return {"CANCELLED"}
        missing_bones = [
            name
            for name in (root_bone_name, movement_name)
            if armature.data.bones.get(name) is None
        ]
        if missing_bones:
            self.report(
                {"ERROR"}, f"Missing reference bone(s): {', '.join(missing_bones)}."
            )
            return {"CANCELLED"}

        original_mode = armature.mode
        bpy.ops.object.mode_set(mode="EDIT")

        try:
            bpy.ops.armature.select_all(action="DESELECT")
            bpy.ops.armature.bone_primitive_add(name="Locator_Locomotion")
            locator_bone = armature.data.edit_bones["Locator_Locomotion"]
            locator_bone.select = True
            locator_bone.select_head = True
            locator_bone.select_tail = True

            rootCollectionIndex = -1
            rootCollectionName = "bcry_root"
            for index in range(len(locator_bone.collections)):
                collectionName = armature.data.collections_all[index].name
                bpy.ops.armature.collection_unassign_named(
                    name=collectionName, bone_name=locator_bone.name
                )
                if collectionName == rootCollectionName:
                    rootCollectionIndex = index
            if rootCollectionIndex == -1:
                bpy.ops.armature.assign_to_collection(
                    collection_index=-1, new_collection_name=rootCollectionName
                )
            else:
                bpy.ops.armature.assign_to_collection(rootCollectionIndex)
            armature.data.collections_all[rootCollectionName].is_visible = True

            locator_bone.parent = armature.data.edit_bones[root_bone_name]
            locator_bone.head.zero()
            locator_bone.tail = locator_bone.head
            if self.forward_direction == "y":
                locator_bone.tail.y += self.bone_length
            elif self.forward_direction == "_y":
                locator_bone.tail.y += -self.bone_length
            elif self.forward_direction == "x":
                locator_bone.tail.x += self.bone_length
            elif self.forward_direction == "_x":
                locator_bone.tail.x += -self.bone_length
            elif self.forward_direction == "z":
                locator_bone.tail.z += self.bone_length
            elif self.forward_direction == "_z":
                locator_bone.tail.z += -self.bone_length

            movement_bone = armature.data.edit_bones[movement_name]

            bpy.ops.object.mode_set(mode="POSE")
            locator_pose_bone = armature.pose.bones["Locator_Locomotion"]

            # Updated bone selection property mapping for Blender 5.0+
            locator_pose_bone.select = True
            armature.data.bones.active = locator_pose_bone.bone

            locator_pose_bone.constraints.new(type="COPY_LOCATION")
            copy_location = locator_pose_bone.constraints["Copy Location"]
            copy_location.target = armature
            copy_location.subtarget = movement_name
            copy_location.use_x = self.x_axis
            copy_location.use_y = self.y_axis
            copy_location.use_z = self.z_axis
            copy_location.use_offset = True

            if self.x_axis:
                locator_pose_bone.location[0] = -1 * movement_bone.head.x
            if self.y_axis:
                locator_pose_bone.location[1] = -1 * movement_bone.head.y
            if self.z_axis:
                locator_pose_bone.location[2] = -1 * movement_bone.head.z
            locator_pose_bone.keyframe_insert("location", frame=1)

            for child in locator_pose_bone.parent.children:
                if child.name != locator_pose_bone.name and child.name != movement_name:
                    child.constraints.new(type="COPY_LOCATION")
                    copy_location = child.constraints["Copy Location"]
                    copy_location.target = armature
                    copy_location.subtarget = locator_pose_bone.name
                    copy_location.use_x = True
                    copy_location.use_y = True
                    copy_location.use_z = True
                    copy_location.use_offset = True

                    child.constraints.new(type="COPY_ROTATION")
                    copy_rotation = child.constraints["Copy Rotation"]
                    copy_rotation.target = armature
                    copy_rotation.subtarget = locator_pose_bone.name
                    copy_rotation.use_x = True
                    copy_rotation.use_y = True
                    copy_rotation.use_z = True
                    copy_rotation.mix_mode = "AFTER"

            bpy.ops.object.mode_set(mode=original_mode)
        finally:
            if armature.mode != original_mode:
                bpy.ops.object.mode_set(mode=original_mode)
        return {"FINISHED"}


class BCRY_OT_add_primitive_mesh(bpy.types.Operator):
    """Add primitive mesh for active skeleton."""

    bl_label = "Add Primitive Mesh"
    bl_idname = "bcry.add_primitive_mesh"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    root_bone: StringProperty(
        name="Root Bone",
        default="Root",
        description=constants.DESCRIPTIONS["locator_root"],
    )

    def draw(self, context):
        layout = self.layout
        col = layout.column()
        col.prop(self, "root_bone")
        col.separator()

    def invoke(self, context, event):
        armature = context.active_object if context is not None else None
        if not armature or armature.type != "ARMATURE":
            self.report({"ERROR"}, "Please select an armature object!")
            return {"CANCELLED"}
        root_bone = utils.get_root_bone(armature)
        if root_bone is None:
            self.report({"ERROR"}, "Armature has no root bone.")
            return {"CANCELLED"}
        self.root_bone = root_bone.name
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        armature = context.active_object if context is not None else None
        if not armature or armature.type != "ARMATURE":
            self.report({"ERROR"}, "Please select an armature object!")
            return {"CANCELLED"}
        root_bone = getattr(self, "root_bone", None)
        if not isinstance(root_bone, str) or not root_bone.strip():
            self.report({"ERROR"}, "Root bone name must be a non-empty string.")
            return {"CANCELLED"}
        if armature.pose.bones.find(root_bone.strip()) == -1:
            self.report({"ERROR"}, f"Root bone {root_bone!r} not found.")
            return {"CANCELLED"}

        x = context.view_layer.layer_collection
        context.view_layer.active_layer_collection = x

        bpy.ops.mesh.primitive_plane_add()
        triangle = context.active_object

        bm = bmesh.new()
        bm.verts.new((1.0, 1.0, 0.0))
        bm.verts.new((-1.0, -1.0, 0.0))
        bm.verts.new((1.0, -1.0, 0.0))

        bm.faces.new(bm.verts)
        bm.to_mesh(triangle.data)
        triangle.name = "No_Draw"
        triangle.data.name = "No_Draw"

        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_all()
        bpy.ops.object.vertex_group_assign_new()
        triangle.vertex_groups[0].name = self.root_bone
        bpy.ops.object.mode_set(mode="OBJECT")

        bpy.ops.object.modifier_add(type="ARMATURE")
        triangle.modifiers["Armature"].object = armature
        triangle.parent = armature

        material_ = None
        mat_name = f"{armature.name}__01__No_Draw__physProxyNoDraw"

        if mat_name in bpy.data.materials:
            material_ = bpy.data.materials[mat_name]
        else:
            material_ = bpy.data.materials.new(mat_name)

        # Direct and safe material assignment without using context-sensitive operators
        if len(triangle.data.materials) == 0:
            triangle.data.materials.append(material_)
        else:
            triangle.data.materials[0] = material_

        # Safely unlinks No_Draw triangle and handles view layer assignment fallback
        if len(triangle.users_collection) > 0:
            for c in list(triangle.users_collection):
                c.objects.unlink(triangle)

        linked = False
        for c in armature.users_collection:
            if not utils.is_export_node(c):
                c.objects.link(triangle)
                linked = True
                break

        # Fallback: if the skeleton resides strictly inside CryExportNodes,
        # link to the first collection anyway to prevent view layer orphan errors
        if not linked:
            if len(armature.users_collection) > 0:
                armature.users_collection[0].objects.link(triangle)
            else:
                context.view_layer.active_layer_collection.collection.objects.link(
                    triangle
                )

        utils.set_active(triangle)
        return {"FINISHED"}


class BCRY_OT_physicalize_skeleton(bpy.types.Operator):
    """Create smart physical skeleton and proxies based on mesh vertex weights."""

    bl_label = "Smart Physicalize Skeleton"
    bl_idname = "bcry.physicalize_skeleton"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    use_smart_radius: BoolProperty(
        name="Smart Skin-Based Radius",
        default=True,
        description="Auto-calculate proxy thickness from mesh vertex weights.",
    )
    padding_factor: FloatProperty(
        name="Thickness Padding",
        default=1.1,
        min=0.5,
        max=2.0,
        description="Multiplier for auto-calculated thickness.",
    )

    physic_skeleton: BoolProperty(
        name="Physic Skeleton", default=True, description="Creates physic skeleton."
    )
    physic_proxies: BoolProperty(
        name="Physic Proxies", default=True, description="Creates physic proxies."
    )
    physic_proxy_settings: BoolProperty(
        name="Physic Proxy Settings",
        default=True,
        description="Fill physic proxy settings to default.",
    )
    physic_ik_settings: BoolProperty(
        name="IK Settings", default=True, description="Fill IK settings to default."
    )
    radius_torso: FloatProperty(name="Torso Radius", default=0.12, min=0.01)
    radius_head: FloatProperty(name="Head Radius", default=0.1, min=0.01)
    radius_arm: FloatProperty(name="Arm Radius", default=0.04, min=0.01)
    radius_leg: FloatProperty(name="Leg Radius", default=0.05, min=0.01)
    radius_foot: FloatProperty(name="Foot Radius", default=0.05, min=0.01)
    radius_other: FloatProperty(name="Other Radius", default=0.05, min=0.01)

    physic_materials: BoolProperty(
        name="Create Physic Materials",
        default=True,
        description="Creates materials for bone proxies.",
    )
    physic_alpha: FloatProperty(
        name="Physic Alpha",
        default=0.2,
        min=0.0,
        max=1.0,
        step=1.0,
        description="Set physic proxy alpha value.",
    )
    use_single_material: BoolProperty(
        name="Use Single Material",
        default=False,
        description="Use single material for all bone proxies.",
    )

    def invoke(self, context, event):
        armature = context.active_object
        if not armature or armature.type != "ARMATURE":
            self.report({"ERROR"}, "Please select an Armature object!")
            return {"CANCELLED"}
        group = utils.get_chr_node_from_skeleton(armature)
        if not group:
            self.report(
                {"ERROR"},
                "Your armature has to has a primitive mesh which added to a CHR node!",
            )
            return {"CANCELLED"}
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        layout = self.layout
        col = layout.column()

        box = col.box()
        box.label(text="Smart Generation:")
        box.prop(self, "use_smart_radius")
        if self.use_smart_radius:
            box.prop(self, "padding_factor")

        box = col.box()
        box.label(text="Fallback Sizes (Manual):")
        box.prop(self, "radius_torso")
        box.prop(self, "radius_head")
        box.prop(self, "radius_arm")
        box.prop(self, "radius_leg")
        box.prop(self, "radius_foot")
        box.prop(self, "radius_other")

        col.separator()
        col.prop(self, "physic_materials")
        col.prop(self, "physic_alpha")
        col.prop(self, "use_single_material")

    def execute(self, context):
        x = context.view_layer.layer_collection
        context.view_layer.active_layer_collection = x

        armature = context.active_object
        if armature is None or armature.type != "ARMATURE":
            self.report({"ERROR"}, "Select an armature object.")
            return {"CANCELLED"}
        if not armature.users_collection:
            self.report({"ERROR"}, "Armature is not linked to any collection.")
            return {"CANCELLED"}
        original_mode = armature.mode
        original_pose_position = armature.data.pose_position
        armature_collection = armature.users_collection[0]
        materials = {}

        # Identify skinned mesh automatically to load vertex coordinates
        skinned_mesh = utils.get_chr_object_from_skeleton(armature)
        if self.use_smart_radius and not skinned_mesh:
            self.report(
                {"WARNING"}, "No skinned mesh found! Falling back to manual sizes."
            )
            self.use_smart_radius = False

        bone_verts_ws = {}
        if self.use_smart_radius:
            bcPrint("Analyzing skin weights for smart physicalization...")
            mesh_matrix = skinned_mesh.matrix_world
            v_groups = skinned_mesh.vertex_groups

            for v in skinned_mesh.data.vertices:
                v_ws = mesh_matrix @ v.co
                for g in v.groups:
                    if g.weight > 0.15:
                        vg_name = v_groups[g.group].name
                        if vg_name not in bone_verts_ws:
                            bone_verts_ws[vg_name] = []
                        bone_verts_ws[vg_name].append(v_ws)

        collection = utils.get_chr_node_from_skeleton(armature)
        if collection is None:
            self.report(
                {"ERROR"},
                "Your armature has to has a primitive mesh which added to a CHR node!",
            )
            return {"CANCELLED"}
        self.__create_materials(armature, materials)
        armature.data.pose_position = "REST"

        # Set viewport mode to OBJECT to ensure safe material block creation
        bpy.ops.object.mode_set(mode="OBJECT")

        for p_bone in armature.pose.bones:
            # Updated bone selection property mapping for Blender 5.0+
            if not p_bone.select:
                continue

            if self.physic_proxies:
                name = f"{p_bone.name}_boneGeometry"
                bone_type = utils.get_bone_type(p_bone)
                bone_name = p_bone.name

                radius = 0.0
                if self.use_smart_radius and bone_name in bone_verts_ws:
                    head_ws = armature.matrix_world @ p_bone.head
                    tail_ws = armature.matrix_world @ p_bone.tail
                    radius = utils.calc_optimal_bone_radius(
                        head_ws, tail_ws, bone_verts_ws[bone_name]
                    )
                    radius *= self.padding_factor

                if radius <= 0.001:
                    radius = getattr(self, f"radius_{bone_type}", self.radius_other)

                # A re-run replaces the previous proxy instead of leaving a
                # `.001` duplicate that clear/export would miss.
                existing_proxy = bpy.data.objects.get(name)
                if (
                    existing_proxy is not None
                    and existing_proxy.type == "MESH"
                    and existing_proxy.parent == armature
                    and existing_proxy.parent_bone == bone_name
                ):
                    bpy.data.objects.remove(existing_proxy, do_unlink=True)

                # Build geometry through BMesh dynamically
                mesh_data = bpy.data.meshes.new(name)
                object_ = bpy.data.objects.new(name, mesh_data)
                collection.objects.link(object_)

                bm = bmesh.new()
                bone_len = max(p_bone.bone.length, 0.01)
                is_box = bone_type in ("torso", "pelvis")

                if is_box:
                    bmesh.ops.create_cube(bm, size=1.0)
                    bmesh.ops.scale(
                        bm, vec=(radius * 2, bone_len, radius * 2), verts=bm.verts
                    )
                    bmesh.ops.translate(bm, vec=(0, bone_len / 2, 0), verts=bm.verts)
                else:
                    bmesh.ops.create_cone(
                        bm,
                        cap_ends=True,
                        cap_tris=False,
                        segments=12,
                        radius1=radius,
                        radius2=radius,
                        depth=bone_len,
                    )
                    rot_mat = mathutils.Matrix.Rotation(math.radians(-90), 4, "X")
                    trans_mat = mathutils.Matrix.Translation((0, bone_len / 2, 0))
                    bmesh.ops.transform(bm, matrix=trans_mat @ rot_mat, verts=bm.verts)

                bm.to_mesh(mesh_data)
                bm.free()

                # Align to local bone transformations
                object_.matrix_world = armature.matrix_world @ p_bone.bone.matrix_local

                for c in list(object_.users_collection):
                    if c != collection:
                        c.objects.unlink(object_)

                object_.show_transparent = True
                object_.show_wire = True

                if self.physic_materials:
                    mat = None
                    if self.use_single_material:
                        mat = materials["single"]
                    else:
                        mat = materials[utils.get_bone_material_type(p_bone, bone_type)]

                    mat.alpha_threshold = self.physic_alpha

                    # Direct and safe material assignment without using context-sensitive operators
                    if len(object_.data.materials) == 0:
                        object_.data.materials.append(mat)
                    else:
                        object_.data.materials[0] = mat

                    if not object_.data.uv_layers:
                        object_.data.uv_layers.new()

                object_.select_set(False)

                if self.physic_proxy_settings:
                    if bone_type == "spine" or bone_type == "head":
                        p_bone["phys_proxy"] = "sphere"
                    elif (
                        bone_type == "arm" or bone_type == "leg" or bone_type == "foot"
                    ):
                        p_bone["phys_proxy"] = "capsule"
                    else:
                        p_bone["phys_proxy"] = "capsule"

                    p_bone["Spring"] = (0.0, 0.0, 0.0)
                    p_bone["Spring Tension"] = (1.0, 1.0, 1.0)
                    p_bone["Damping"] = (1.0, 1.0, 1.0)

                    hips_list = ["hips", "pelvis"]
                    if utils.is_in_list(p_bone.name, hips_list):
                        p_bone["Damping"] = (0.0, 0.0, 0.0)

                if self.physic_ik_settings:
                    self.__set_ik(p_bone)

                # Keep bone relationships parented in export pass
                object_.parent = armature
                object_.parent_type = "BONE"
                object_.parent_bone = bone_name
                object_.matrix_parent_inverse = p_bone.bone.matrix_local.inverted()

        if self.physic_skeleton:
            bpy.ops.object.mode_set(mode="OBJECT")
            context.view_layer.objects.active = armature
            armature.select_set(True)
            # Detect the duplicate by identity instead of assuming `.001`:
            # a pre-existing `<name>_Phys` or `<name>.001` object would
            # otherwise silently redirect the rename.
            preexisting = set(bpy.data.objects)
            bpy.ops.object.duplicate()
            duplicates = [obj for obj in bpy.data.objects if obj not in preexisting]
            physic_armature = next(
                (obj for obj in duplicates if obj.type == "ARMATURE"), None
            )
            if physic_armature is None:
                self.report({"ERROR"}, "Failed to duplicate the armature.")
                return {"CANCELLED"}
            bpy.ops.object.mode_set(mode="EDIT")
            bpy.ops.armature.select_all(action="INVERT")
            bpy.ops.armature.delete()
            bpy.ops.object.mode_set(mode="OBJECT")

            physic_name = f"{armature.name}_Phys"
            # Remove a stale physic skeleton from a previous run first so
            # this run replaces it instead of producing `<name>_Phys.001`.
            stale_phys = bpy.data.objects.get(physic_name)
            if (
                stale_phys is not None
                and stale_phys is not physic_armature
                and stale_phys.type == "ARMATURE"
            ):
                bpy.data.objects.remove(stale_phys, do_unlink=True)
            armature.select_set(False)
            location = armature.location.copy()
            location.x -= 1.63

            physic_armature.name = physic_name
            physic_armature.data.name = physic_name
            if physic_armature.users_collection:
                physic_armature.users_collection[0].objects.unlink(physic_armature)
            armature_collection.objects.link(physic_armature)

            physic_armature.select_set(True)
            context.view_layer.objects.active = physic_armature

            physic_armature.location = location
            physic_armature.display_type = "WIRE"

            for bone in physic_armature.data.bones:
                utils.make_physic_bone(bone)

            physic_armature.select_set(False)

        self.__set_primitive_mesh_material(armature, materials, skinned_mesh)

        armature.select_set(True)
        context.view_layer.objects.active = armature

        # Restore the original viewport mode and pose display instead of
        # unconditionally forcing POSE mode / pose_position.
        bpy.ops.object.mode_set(mode=original_mode)
        armature.data.pose_position = original_pose_position

        return {"FINISHED"}

    def __check_parent_relations(self, armature, physic_armature):
        for phys_bone in physic_armature.pose.bones:
            if not phys_bone.parent:
                bone_name = phys_bone.name[:-5]
                bone = armature.pose.bones[bone_name]
                while True:
                    if bone.parent is None:
                        break

                    bone = bone.parent
                    phys_bone_name = f"{bone.name}_Phys"
                    if phys_bone_name in physic_armature.pose.bones:
                        phys_edit_bone = physic_armature.data.edit_bones[phys_bone.name]
                        phys_parent_edit_bone = physic_armature.data.edit_bones[
                            phys_bone_name
                        ]
                        phys_edit_bone.parent = phys_parent_edit_bone
                        break

    def __set_primitive_mesh_material(self, armature, materials, skinned_mesh=None):
        # Prefer the mesh that was actually found for radius analysis;
        # `get_chr_object_from_skeleton` returns the first CHR child, which
        # may be an unrelated helper object.
        object_ = skinned_mesh or utils.get_chr_object_from_skeleton(armature)
        if object_ is None or object_.type != "MESH":
            return
        object_.select_set(True)
        bpy.context.view_layer.objects.active = object_
        mat = None
        if self.use_single_material:
            mat = materials["single"]
        else:
            mat = materials["primitive"]

        if object_.material_slots:
            object_.material_slots[0].material = mat
        else:
            bpy.ops.object.material_slot_add()
            if object_.material_slots:
                object_.material_slots[0].material = mat

        object_.select_set(False)

    def __create_materials(self, armature, materials):
        if self.use_single_material:
            single_material_name = f"{armature.name}__01__proxy_bones__physProxyNoDraw"
            if single_material_name in bpy.data.materials:
                materials["single"] = bpy.data.materials[single_material_name]
            else:
                materials["single"] = bpy.data.materials.new(single_material_name)

            materials["single"].diffuse_color = (0.016, 0.016, 0.016, 0.5)
            return

        mat_names = {
            "primitive": f"{armature.name}__01__No_Draw__physProxyNoDraw",
            "larm": f"{armature.name}__02__Skel_Arm_Left__physProxyNoDraw",
            "rarm": f"{armature.name}__03__Skel_Arm_Right__physProxyNoDraw",
            "lleg": f"{armature.name}__04__Skel_Leg_Left__physProxyNoDraw",
            "rleg": f"{armature.name}__05__Skel_Leg_Right__physProxyNoDraw",
            "torso": f"{armature.name}__06__Skel_Torso__physProxyNoDraw",
            "head": f"{armature.name}__07__Skel_Head__physProxyNoDraw",
            "lfoot": f"{armature.name}__08__Skel_Foot_Left__physProxyNoDraw",
            "rfoot": f"{armature.name}__09__Skel_Foot_Right__physProxyNoDraw",
        }

        for key, value in mat_names.items():
            if value in bpy.data.materials:
                materials[key] = bpy.data.materials[value]
            else:
                materials[key] = bpy.data.materials.new(value)

        materials["larm"].diffuse_color = (0.800, 0.008, 0.019, 0.5)
        materials["rarm"].diffuse_color = (1.000, 0.774, 0.013, 0.5)
        materials["lleg"].diffuse_color = (0.023, 0.114, 1.000, 0.5)
        materials["rleg"].diffuse_color = (0.013, 1.000, 0.048, 0.5)
        materials["torso"].diffuse_color = (0.016, 0.016, 0.016, 0.5)
        materials["head"].diffuse_color = (0.000, 0.450, 0.464, 0.5)
        materials["lfoot"].diffuse_color = (1.000, 0.000, 0.632, 0.5)
        materials["rfoot"].diffuse_color = (1.000, 0.32, 0.093, 0.5)

    def __set_ik(self, bone):
        if utils.is_in_list(bone.name, ["spine"]):
            bone.lock_ik_x = False
            bone.lock_ik_y = False
            bone.lock_ik_z = False
            bone.ik_min_x = math.radians(-18)
            bone.ik_min_y = math.radians(-18)
            bone.ik_min_z = math.radians(-18)
            bone.ik_max_x = math.radians(18)
            bone.ik_max_y = math.radians(18)
            bone.ik_max_z = math.radians(18)

        elif utils.is_in_list(bone.name, ["head"]):
            bone.lock_ik_x = False
            bone.lock_ik_y = False
            bone.lock_ik_z = False
            bone.ik_min_x = math.radians(-30)
            bone.ik_min_y = math.radians(-70)
            bone.ik_min_z = math.radians(-20)
            bone.ik_max_x = math.radians(30)
            bone.ik_max_y = math.radians(70)
            bone.ik_max_z = math.radians(20)

        elif utils.is_in_list(bone.name, ["upperarm"]):
            bone.lock_ik_x = False
            bone.lock_ik_y = True
            bone.lock_ik_z = False
            bone.ik_min_x = math.radians(-60)
            bone.ik_min_y = math.radians(-180)
            bone.ik_min_z = math.radians(
                -90 if utils.is_in_list(bone.name, ["left", ".l"]) else -140
            )
            bone.ik_max_x = math.radians(120)
            bone.ik_max_y = math.radians(180)
            bone.ik_max_z = math.radians(
                140 if utils.is_in_list(bone.name, ["left", ".l"]) else 90
            )

        elif utils.is_in_list(bone.name, ["forearm"]):
            bone.lock_ik_x = False
            bone.lock_ik_y = True
            bone.lock_ik_z = True
            bone.ik_min_x = math.radians(-34)
            bone.ik_min_y = math.radians(-180)
            bone.ik_min_z = math.radians(-180)
            bone.ik_max_x = math.radians(120)
            bone.ik_max_y = math.radians(180)
            bone.ik_max_z = math.radians(180)

        elif utils.is_in_list(bone.name, ["thigh"]):
            bone.lock_ik_x = False
            bone.lock_ik_y = True
            bone.lock_ik_z = False
            bone.ik_min_x = math.radians(-90)
            bone.ik_min_y = math.radians(-180)
            bone.ik_min_z = math.radians(
                -90 if utils.is_in_list(bone.name, ["left", ".l"]) else -60
            )
            bone.ik_max_x = math.radians(80)
            bone.ik_max_y = math.radians(180)
            bone.ik_max_z = math.radians(
                60 if utils.is_in_list(bone.name, ["left", ".l"]) else 90
            )

        elif utils.is_in_list(bone.name, ["calf"]):
            bone.lock_ik_x = False
            bone.lock_ik_y = True
            bone.lock_ik_z = True
            bone.ik_min_x = math.radians(0)
            bone.ik_min_y = math.radians(-180)
            bone.ik_min_z = math.radians(-180)
            bone.ik_max_x = math.radians(120)
            bone.ik_max_y = math.radians(180)
            bone.ik_max_z = math.radians(180)

        elif utils.is_in_list(bone.name, ["foot"]):
            bone.lock_ik_x = False
            bone.lock_ik_y = False
            bone.lock_ik_z = False
            bone.ik_min_x = math.radians(-60)
            bone.ik_min_y = math.radians(-4)
            bone.ik_min_z = math.radians(-30)
            bone.ik_max_x = math.radians(15)
            bone.ik_max_y = math.radians(4)
            bone.ik_max_z = math.radians(30)

        else:
            bone.lock_ik_x = False
            bone.lock_ik_y = False
            bone.lock_ik_z = False
            bone.ik_min_x = math.radians(-180)
            bone.ik_min_y = math.radians(-180)
            bone.ik_min_z = math.radians(-180)
            bone.ik_max_x = math.radians(180)
            bone.ik_max_y = math.radians(180)
            bone.ik_max_z = math.radians(180)


class BCRY_OT_clear_skeleton_physics(bpy.types.Operator):
    """Clear physics from selected skeleton."""

    bl_label = "Clear Skeleton Physics"
    bl_idname = "bcry.clear_skeleton_physics"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    physic_skeleton: BoolProperty(
        name="Remove Physic Skeleton",
        default=True,
        description="Removes physic skeleton.",
    )
    physic_proxies: BoolProperty(
        name="Clear Physic Proxies", default=True, description="Clears physic proxies."
    )

    def invoke(self, context, event):
        armature = context.active_object
        if armature is None or armature.type != "ARMATURE":
            self.report({"ERROR"}, "You have to select a armature object!")
            return {"CANCELLED"}
        group = utils.get_chr_node_from_skeleton(armature)
        if not group:
            self.report(
                {"ERROR"},
                "Your armature has to has a primitive mesh which added to a CHR node!",
            )
            return {"CANCELLED"}
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        layout = self.layout
        col = layout.column()
        col.label(text="Dephysicalize Options:")
        col.prop(self, "physic_skeleton")
        col.prop(self, "physic_proxies")
        col.separator()
        col.separator()

    def execute(self, context):
        armature = context.active_object
        if armature is None or armature.type != "ARMATURE":
            self.report({"ERROR"}, "Select an armature object.")
            return {"CANCELLED"}

        physic_name = f"{armature.name}_Phys"
        group = utils.get_chr_node_from_skeleton(armature)
        original_active = context.view_layer.objects.active
        original_selected = list(context.selected_objects)
        original_mode = armature.mode

        objects_to_remove = []
        if self.physic_proxies and group:
            for object_ in group.objects:
                if utils.is_bone_geometry(object_):
                    objects_to_remove.append(object_)
        if self.physic_skeleton:
            physic_armature = bpy.data.objects.get(physic_name)
            if physic_armature is not None and physic_armature.type == "ARMATURE":
                objects_to_remove.append(physic_armature)

        # De-duplicate without deleting arbitrary currently selected scene data.
        unique_objects = {obj.name: obj for obj in objects_to_remove}.values()
        try:
            if armature.mode != "OBJECT":
                bpy.ops.object.mode_set(mode="OBJECT")
            for obj in unique_objects:
                bpy.data.objects.remove(obj, do_unlink=True)
        finally:
            # Restore selection/active/mode without retaining removed objects.
            context.view_layer.objects.active = armature
            for obj in context.view_layer.objects:
                obj.select_set(False)
            for obj in original_selected:
                if obj.name in bpy.data.objects:
                    obj.select_set(True)
            active_to_restore = (
                original_active
                if original_active is not None
                and original_active.name in bpy.data.objects
                else armature
            )
            context.view_layer.objects.active = active_to_restore
            if original_mode != "OBJECT" and armature.name in bpy.data.objects:
                context.view_layer.objects.active = armature
                armature.select_set(True)
                _restore_object_mode(original_mode)
                context.view_layer.objects.active = active_to_restore
        return {"FINISHED"}


def _restore_object_mode(mode):
    """Restore an object mode, logging (not hiding) a failure."""
    try:
        bpy.ops.object.mode_set(mode=mode)
    except RuntimeError as mode_error:
        bcPrint(f"Could not restore mode {mode!r}: {mode_error}", "warning")
        return False
    return True


def _align_bone_roll(bone, z_axis):
    """Align edit-bone roll, logging (not hiding) a failure."""
    try:
        bone.align_roll(z_axis.normalized())
    except (ValueError, TypeError) as align_error:
        bcPrint(
            f"Could not align roll for bone {bone.name!r}: {align_error}",
            "warning",
        )
        return False
    return True


def _load_bone_orientations(armature):
    raw = armature.get("bcry_bone_orientations")
    if not isinstance(raw, str):
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError) as parse_error:
        bcPrint(
            "Could not parse stored bone orientations on "
            f"{getattr(armature, 'name', armature)!r}: {parse_error}; "
            "ignoring them",
            "warning",
        )
        return None
    return data if isinstance(data, dict) else None


def _normalize_bone_name(name):
    return " ".join(name.replace("_", " ").lower().split())


def _strip_blender_suffix(name):
    return re.sub(r"\.\d{3}$", "", name)


def _find_source_chr(armature, explicit_path=""):
    if explicit_path:
        candidate = Path(explicit_path).expanduser().resolve()
        return candidate if candidate.is_file() else None

    stored = armature.get("bcry_source_chr")
    if stored:
        candidate = Path(stored).expanduser().resolve()
        if candidate.is_file():
            return candidate

    name = _strip_blender_suffix(armature.name) + ".chr"
    roots = []
    if bpy.data.filepath:
        roots.append(Path(bpy.data.filepath).resolve().parent)
    try:
        from ..core.config import Configuration

        if Configuration.game_dir:
            roots.append(Path(Configuration.game_dir).expanduser().resolve())
    except (ImportError, OSError, ValueError, TypeError) as config_error:
        bcPrint(
            f"Could not read game directory while searching for {name!r}: "
            f"{config_error}",
            "warning",
        )

    for root in roots:
        if not root.is_dir():
            continue
        direct = root / name
        if direct.is_file():
            return direct
        for index, candidate in enumerate(root.rglob(name)):
            if candidate.is_file():
                return candidate
            if index > 50000:
                break
    return None


def _orientations_from_chr(chr_path):
    from ..importer import cryengine_import as ci

    bones = ci._read_bones(Path(chr_path))
    return ci.build_bone_orientations(bones)


HELPER_TOKENS = (
    "aim",
    "target",
    "ik",
    "blend",
    "camera",
    "look",
    "hud",
    "plane",
    "weight",
    "fix",
    "twist",
    "parentframe",
    "nub",
    "helper",
    "dummy",
    "eye",
    "fcl",
)
PREFERRED_CHAINS = (
    ("pelvis", ("spine",)),
    ("spine", ("spine1",)),
    ("spine1", ("spine2", "neck")),
    ("spine2", ("spine3", "neck")),
    ("spine3", ("neck",)),
    ("neck", ("head",)),
    ("upperarm", ("forearm",)),
    ("forearm", ("hand",)),
    ("thigh", ("calf",)),
    ("calf", ("foot",)),
)


def _choose_anatomical_child(edit_bone):
    """Pick the child the bone should point at.

    The current bone axis is intentionally *not* required to align with
    the chosen child: this fallback exists precisely for bones whose axis
    was scrambled (e.g. by a bad retarget), so alignment is only a
    tie-breaker. Preferred anatomical chains win first, then the nearest
    child, then alignment with the current axis.
    """
    axis = edit_bone.tail - edit_bone.head
    if axis.length < 1e-5:
        axis = Vector((0.0, 0.0, 1.0))
    else:
        axis.normalize()
    parent_name = _normalize_bone_name(edit_bone.name)

    best_child = None
    best_key = None
    for child in edit_bone.children:
        child_name = _normalize_bone_name(child.name)
        if any(token in child_name for token in HELPER_TOKENS):
            continue
        direction = child.head - edit_bone.head
        distance = direction.length
        if distance < 1e-5:
            continue
        preferred = any(
            parent_token in parent_name
            and any(token in child_name for token in child_tokens)
            for parent_token, child_tokens in PREFERRED_CHAINS
        )
        alignment = axis.dot(direction.normalized())
        # Preferred chain > nearest child > current-axis alignment.
        # The smallest key wins, so a preferred chain must come first (0).
        key = (0 if preferred else 1, distance, -alignment)
        if best_key is None or key < best_key:
            best_key = key
            best_child = child
    return best_child


def _apply_orientations(armature, orientations, preserve_length=True):
    """Apply CryEngine axes while preserving current bone lengths by default."""
    normalized = {
        _normalize_bone_name(name): data
        for name, data in orientations.items()
        if isinstance(data, dict)
    }
    restored = 0
    bpy.ops.object.mode_set(mode="OBJECT")
    bpy.ops.object.select_all(action="DESELECT")
    armature.select_set(True)
    bpy.context.view_layer.objects.active = armature
    bpy.ops.object.mode_set(mode="EDIT")

    for bone in armature.data.edit_bones:
        data = orientations.get(bone.name) or normalized.get(
            _normalize_bone_name(bone.name)
        )
        if not isinstance(data, dict):
            continue
        try:
            axis = Vector(data.get("axis", ()))
            length = float(data.get("length", 0.0))
            z_axis = Vector(data.get("z", ()))
        except (ValueError, TypeError) as orient_error:
            bcPrint(
                "Could not parse stored orientation for bone "
                f"{getattr(bone, 'name', bone)!r}: {orient_error}; skipping it",
                "warning",
            )
            continue
        current_length = (bone.tail - bone.head).length
        if preserve_length and current_length > 1e-5:
            length = current_length
        if axis.length < 1e-5 or length <= 0.0:
            continue
        axis.normalize()
        bone.tail = bone.head + axis * length
        if z_axis.length > 1e-5:
            _align_bone_roll(bone, z_axis)
        restored += 1

    bpy.ops.object.mode_set(mode="OBJECT")
    return restored


def _apply_topology_orientations(armature):
    """Conservative fallback: rotate to anatomical child, preserve bone length."""
    changed = 0
    bpy.ops.object.mode_set(mode="OBJECT")
    bpy.ops.object.select_all(action="DESELECT")
    armature.select_set(True)
    bpy.context.view_layer.objects.active = armature
    bpy.ops.object.mode_set(mode="EDIT")

    for bone in armature.data.edit_bones:
        length = (bone.tail - bone.head).length
        if length < 1e-5:
            continue
        child = _choose_anatomical_child(bone)
        if child is None:
            continue
        current = (bone.tail - bone.head).normalized()
        target = (child.head - bone.head).normalized()
        if current.dot(target) > 0.85:
            continue
        z_axis = bone.matrix.to_3x3() @ Vector((0.0, 0.0, 1.0))
        bone.tail = bone.head + target * length
        if z_axis.length > 1e-5:
            _align_bone_roll(bone, z_axis)
        changed += 1

    bpy.ops.object.mode_set(mode="OBJECT")
    return changed


class BCRY_OT_fix_bone_orientations(bpy.types.Operator):
    """Restore CryEngine bone axes from metadata, source .chr, or anatomy."""

    bl_label = "Fix Bone Orientations"
    bl_idname = "bcry.fix_bone_orientations"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    chr_file: StringProperty(
        name="Source CHR",
        description="Optional .chr file used to recover exact CryEngine bone axes",
        default="",
        subtype="FILE_PATH",
    )
    use_topology_fallback: BoolProperty(
        name="Topology Fallback",
        description="When no .chr is available, align conservatively using child bones",
        default=True,
    )
    preserve_bone_length: BoolProperty(
        name="Preserve Bone Length",
        description="Restore only bone direction/roll; keep current bone length",
        default=True,
    )

    def execute(self, context):
        armatures = [obj for obj in context.selected_objects if obj.type == "ARMATURE"]
        if not armatures:
            active_object = context.active_object
            if active_object and active_object.type == "ARMATURE":
                armatures = [active_object]
        if not armatures:
            self.report({"ERROR"}, "Please select your skeleton (armature) first!")
            return {"CANCELLED"}

        exact = 0
        topology = 0
        exact_from_chr = []
        fallback = []
        for obj in armatures:
            orientations = _load_bone_orientations(obj)
            if orientations is None:
                chr_path = _find_source_chr(obj, self.chr_file)
                if chr_path is not None:
                    try:
                        orientations = _orientations_from_chr(chr_path)
                        exact_from_chr.append(obj.name)
                    except (OSError, RuntimeError, ValueError, struct.error):
                        orientations = None
            if orientations is not None:
                exact += _apply_orientations(
                    obj,
                    orientations,
                    preserve_length=self.preserve_bone_length,
                )
                continue

            fallback.append(obj.name)
            if self.use_topology_fallback:
                topology += _apply_topology_orientations(obj)

        if exact:
            names = ", ".join(exact_from_chr)
            extra = f" from {names}" if names else ""
            self.report({"INFO"}, f"Restored {exact} CryEngine bone axes{extra}.")
        if topology:
            self.report({"WARNING"}, f"Topology fallback adjusted {topology} bone(s).")
        if fallback and not topology:
            self.report(
                {"WARNING"},
                "No CryEngine axes available for: "
                + ", ".join(fallback)
                + ". Select a Source CHR for exact restore.",
            )
        return {"FINISHED"}


class BCRY_OT_prepare_biped_skeleton(bpy.types.Operator):
    """Parent mesh and correct bone names to double underscores for legacy Crysis/CryEngine skeletons"""

    bl_label = "Prepare Biped Skeleton"
    bl_idname = "bcry.prepare_biped_skeleton"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    def get_corrected_bone_name(self, old_name):
        if not old_name.startswith(("Bip01_", "Bip01__")):
            return old_name

        ik_suffixes = ["Hand2PistolPos", "Hand2Pocket", "Hand2RiflePos", "Hand2Weapon"]
        ik_types = ["IKBlend", "IKTarget"]

        is_ik = False
        matched_suffix = ""
        matched_type = ""
        for suffix in ik_suffixes:
            if suffix in old_name:
                for ik_type in ik_types:
                    if ik_type in old_name:
                        is_ik = True
                        matched_suffix = suffix
                        matched_type = ik_type
                        break
                if is_ik:
                    break

        if is_ik:
            side = "L" if f"L{matched_suffix}" in old_name else "R"
            return f"Bip01__{side}{matched_suffix}_{matched_type}"
        else:
            normalized = old_name.replace("__", "_")
            parts = normalized.split("_")
            return "__".join(parts)

    def execute(self, context):
        obj = context.active_object

        if not obj or obj.type != "ARMATURE":
            for item in context.scene.objects:
                if item.type == "ARMATURE":
                    obj = item
                    context.view_layer.objects.active = obj
                    obj.select_set(True)
                    break

        if not obj or obj.type != "ARMATURE":
            self.report(
                {"ERROR"}, "Please select your Armature (Skeleton) object first!"
            )
            return {"CANCELLED"}

        if obj is not context.active_object:
            self.report({"INFO"}, f"Using armature '{obj.name}' from the scene.")
        bcPrint(f"Targeting Armature for cleanup: {obj.name}")

        candidates = [
            item
            for col in obj.users_collection
            for item in col.objects
            if item.type == "MESH" and not item.name.endswith("_boneGeometry")
        ]
        mesh_obj = next(
            (
                item
                for item in candidates
                if any(
                    modifier.type == "ARMATURE" and modifier.object is obj
                    for modifier in item.modifiers
                )
            ),
            None,
        )
        if mesh_obj is None:
            mesh_obj = next((item for item in candidates if item.parent is obj), None)
        if mesh_obj is None and candidates:
            mesh_obj = candidates[0]

        if mesh_obj:
            mesh_world = mesh_obj.matrix_world.copy()
            mesh_obj.parent = obj
            mesh_obj.parent_type = "ARMATURE"
            mesh_obj.matrix_parent_inverse = obj.matrix_world.inverted_safe()
            mesh_obj.matrix_world = mesh_world

            armature_mod = None
            for mod in mesh_obj.modifiers:
                if mod.type == "ARMATURE":
                    armature_mod = mod
                    break
            if not armature_mod:
                armature_mod = mesh_obj.modifiers.new(name="Armature", type="ARMATURE")

            armature_mod.object = obj

        bpy.ops.object.mode_set(mode="EDIT")
        replacements = [
            (bone, self.get_corrected_bone_name(bone.name))
            for bone in obj.data.edit_bones
        ]
        used_names = set()
        for index, (bone, _corrected) in enumerate(replacements):
            bone.name = f"__bcry_biped_{index}"
        for bone, corrected in replacements:
            candidate = corrected
            suffix = 1
            while candidate in used_names:
                candidate = f"{corrected}_{suffix:03d}"
                suffix += 1
            used_names.add(candidate)
            bone.name = candidate
        bpy.ops.object.mode_set(mode="OBJECT")

        return {"FINISHED"}


classes = (
    BCRY_OT_edit_inverse_kinematics,
    BCRY_OT_apply_animation_scale,
    BCRY_OT_add_root_bone,
    BCRY_OT_add_locator_locomotion,
    BCRY_OT_add_primitive_mesh,
    BCRY_OT_physicalize_skeleton,
    BCRY_OT_clear_skeleton_physics,
    BCRY_OT_fix_bone_orientations,
    BCRY_OT_prepare_biped_skeleton,
)
