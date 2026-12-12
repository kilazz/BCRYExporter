# ------------------------------------------------------------------------------
# Name:        operators/proxy_ops.py
# Purpose:     All operator classes related to physics proxies, joints, and UDPs
# ------------------------------------------------------------------------------

from typing import ClassVar

import bmesh
import bpy
from bpy.props import (
    BoolProperty,
    EnumProperty,
    FloatProperty,
    StringProperty,
)
from mathutils import Matrix, Quaternion, Vector

from .. import utils

# Modular package imports
from ..core.logger import bcPrint
from ..engine import constants, udp
from ..utils.scene_state import _attach_restoration_errors, _restore_step
from .export_ops import _report_operator_cancelled

# ------------------------------------------------------------------------------
# Branching Helpers (Local to Proxy Context)
# ------------------------------------------------------------------------------


def get_vertex_data():
    """Helper to collect absolute coordinates of selected mesh vertices in Edit mode."""
    old_mode = bpy.context.active_object.mode
    bpy.ops.object.mode_set(mode="OBJECT")
    selected_vert_coordinates = [
        i.co for i in bpy.context.active_object.data.vertices if i.select
    ]
    bpy.ops.object.mode_set(mode=old_mode)
    return selected_vert_coordinates


def name_branch(is_new_branch):
    """Generates unique names for vegetation branch and joint helper elements."""
    highest_branch_number = 0
    highest_joint_number = {}
    for obj in bpy.data.objects:
        if (obj.type == "EMPTY") and ("branch" in obj.name):
            branch_components = obj.name.split("_")
            if branch_components:
                branch_name = branch_components[0]
                branch_number = int(branch_name[6:])
                joint_number = int(branch_components[1])
                if branch_number > highest_branch_number:
                    highest_branch_number = branch_number
                    highest_joint_number[branch_number] = joint_number
                highest_joint_number[branch_number] = max(
                    highest_joint_number[branch_number], joint_number
                )
    if highest_branch_number != 0:
        if is_new_branch:
            return f"branch{highest_branch_number + 1}_1"
        else:
            return f"branch{highest_branch_number}_{highest_joint_number[highest_branch_number] + 1}"
    else:
        return "branch1_1"


# ------------------------------------------------------------------------------
# Operators
# ------------------------------------------------------------------------------


def _restore_udp_key(object_, key, existed, value):
    if existed:
        object_[key] = value
    elif key in object_:
        del object_[key]


class BCRY_OT_add_proxy(bpy.types.Operator):
    """Add proxy to selected mesh."""

    bl_label = "Add Proxy"
    bl_idname = "bcry.add_proxy"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    type_: StringProperty()
    child_: BoolProperty()
    errorReport = None

    def execute(self, context):
        if context is None:
            return _report_operator_cancelled(self, "No context.")

        selected_objects = list(context.selected_objects)
        if not selected_objects:
            return _report_operator_cancelled(self, "No objects selected.")

        save_objs = []
        active_object = bpy.context.active_object
        original_objects = list(bpy.data.objects)
        original_materials = list(bpy.data.materials)
        original_selected = list(context.selected_objects)
        original_cursor = bpy.context.scene.cursor.location.copy()
        original_mode = getattr(context, "mode", "OBJECT")
        object_snapshots = []
        original_exception = None

        def snapshot_object(obj):
            snapshot = {
                "matrix_world": obj.matrix_world.copy(),
                "matrix_basis": obj.matrix_basis.copy(),
                "matrix_parent_inverse": obj.matrix_parent_inverse.copy(),
                "location": obj.location.copy(),
                "rotation_mode": obj.rotation_mode,
                "rotation_euler": obj.rotation_euler.copy(),
                "rotation_quaternion": obj.rotation_quaternion.copy(),
                "rotation_axis_angle": list(obj.rotation_axis_angle),
                "scale": obj.scale.copy(),
                "vertices": [vertex.co.copy() for vertex in obj.data.vertices],
                "shape_keys": [],
            }
            if obj.data.shape_keys is not None:
                snapshot["shape_keys"] = [
                    [key_vertex.co.copy() for key_vertex in key_block.data]
                    for key_block in obj.data.shape_keys.key_blocks
                ]
            object_snapshots.append((obj, snapshot))

        def restore_created_state():
            restoration_errors = []

            def restore_object(obj, saved):
                obj.rotation_mode = saved["rotation_mode"]
                obj.matrix_parent_inverse = saved["matrix_parent_inverse"]
                obj.location = saved["location"]
                obj.rotation_euler = saved["rotation_euler"]
                obj.rotation_quaternion = saved["rotation_quaternion"]
                obj.rotation_axis_angle = saved["rotation_axis_angle"]
                obj.scale = saved["scale"]
                obj.matrix_basis = saved["matrix_basis"]
                for vertex, original in zip(obj.data.vertices, saved["vertices"]):
                    vertex.co = original
                key_blocks = (
                    list(obj.data.shape_keys.key_blocks)
                    if obj.data.shape_keys is not None
                    else []
                )
                for key_block, originals in zip(key_blocks, saved["shape_keys"]):
                    for key_vertex, original in zip(key_block.data, originals):
                        key_vertex.co = original
                obj.data.update()
                obj.matrix_world = saved["matrix_world"]

            for obj, saved in object_snapshots:
                _restore_step(
                    f"restore object {obj.name!r} origin + mesh",
                    lambda obj=obj, saved=saved: restore_object(obj, saved),
                    restoration_errors,
                )

            def remove_created_objects():
                for obj in list(bpy.data.objects):
                    if obj in original_objects:
                        continue
                    bpy.data.objects.remove(obj, do_unlink=True)

            _restore_step(
                "remove created proxy objects",
                remove_created_objects,
                restoration_errors,
            )

            def remove_created_materials():
                for material in list(bpy.data.materials):
                    if material in original_materials:
                        continue
                    bpy.data.materials.remove(material)

            _restore_step(
                "remove created proxy materials",
                remove_created_materials,
                restoration_errors,
            )

            def restore_scene_state():
                bpy.context.scene.cursor.location = original_cursor
                if context.mode != original_mode:
                    bpy.ops.object.mode_set(mode=original_mode)
                for obj in bpy.data.objects:
                    obj.select_set(False)
                for obj in original_selected:
                    if obj is not None and obj.name in bpy.data.objects:
                        obj.select_set(True)
                utils.set_active(active_object)

            _restore_step(
                "restore cursor + selection + active + mode",
                restore_scene_state,
                restoration_errors,
            )
            return restoration_errors

        def cancelled(message, error=None):
            restoration_errors = restore_created_state()
            cancellation = error if error is not None else RuntimeError(str(message))
            _attach_restoration_errors(cancellation, restoration_errors)
            rendered_message = "\n".join(
                [str(message), *getattr(cancellation, "__notes__", [])]
            )
            return _report_operator_cancelled(self, rendered_message)

        try:
            for obj in selected_objects:
                if obj is None or obj.type != "MESH":
                    return cancelled("Only mesh objects can receive proxies.")
                snapshot_object(obj)
                result = self.__add_proxy(obj)
                if result == {"CANCELLED"}:
                    return cancelled("Add proxy was cancelled.")
                if result is not None and result != {"FINISHED"}:
                    return cancelled("Add proxy did not report success.")
                save_objs.append(obj)

            for obj in save_objs:
                obj.select_set(True)
            if active_object is not None:
                utils.set_active(active_object)

            message = f"Adding {self.type_} proxy to active object"
            self.report({"INFO"}, message)
        except BaseException as exception:  # noqa: BLE001 - preserve original
            original_exception = exception
            restoration_errors = restore_created_state()
            _attach_restoration_errors(original_exception, restoration_errors)
            rendered_message = "\n".join(
                [str(exception), *getattr(exception, "__notes__", [])]
            )
            return _report_operator_cancelled(self, rendered_message)

        return {"FINISHED"}

    def __add_proxy(self, object_):
        exportNode = None
        for collection in object_.users_collection:
            if utils.is_export_node(collection):
                if exportNode is None:
                    exportNode = collection
                else:
                    self.report(
                        {"ERROR"}, f"Object {object_.name} is in multiple export nodes!"
                    )
                    return {"CANCELLED"}
        if exportNode is None:
            self.report({"ERROR"}, f"Object {object_.name} is not in any export node!")
            return {"CANCELLED"}

        # The source's world placement must be captured first: its local
        # `location`/`rotation_euler`/`dimensions` lose parent
        # rotation/scale and quaternion/axis-angle orientation, which is
        # exactly what made proxies land in the wrong place/size.
        bpy.context.view_layer.update()
        source_world = object_.matrix_world.copy()
        source_dimensions = object_.dimensions.copy()
        if source_dimensions.length < 1e-8:
            self.report({"ERROR"}, f"Object {object_.name} has no size for a proxy.")
            return {"CANCELLED"}

        # Build a unit cube directly in the space the proxy will live in:
        # world space for a standalone proxy (geometry baked, identity
        # object transform), or the source's local space for a child
        # proxy (unit cube scaled to the source's local dimensions, so
        # object bounds match the source bounds under the same parent).
        bound_box = bpy.data.objects.new(
            f"{object_.name}_{self.type_}-proxy", bpy.data.meshes.new("ProxyCube")
        )
        object_.users_collection[0].objects.link(bound_box)
        bound_box.display_type = "WIRE"
        bm = bmesh.new()
        bmesh.ops.create_cube(bm, size=1.0)
        bm.to_mesh(bound_box.data)
        bm.free()
        if not bound_box.data.uv_layers:
            bound_box.data.uv_layers.new()

        if self.child_:
            # The proxy is parented to the source with identity local
            # TRS, so it must be sized in the source's *local* space:
            # the bound_box extent of the source mesh itself (independent
            # of parent/world rotation and scale), not world dimensions.
            bb = [Vector(corner) for corner in object_.bound_box]
            local_size = Vector(
                (
                    max(c.x for c in bb) - min(c.x for c in bb),
                    max(c.y for c in bb) - min(c.y for c in bb),
                    max(c.z for c in bb) - min(c.z for c in bb),
                )
            )
            if local_size.length < 1e-8:
                local_size = source_dimensions.copy()
            bound_box.scale = local_size
            bound_box.parent = object_
            bound_box.matrix_parent_inverse = Matrix.Identity(4)
            bound_box.location = (0, 0, 0)
            bound_box.rotation_mode = "QUATERNION"
            bound_box.rotation_quaternion = Quaternion((1.0, 0.0, 0.0, 0.0))
        else:
            # Standalone: bake the world placement into the geometry and
            # keep an identity object transform.
            bound_box.matrix_world = source_world
            bound_box.dimensions = source_dimensions
            bpy.ops.object.select_all(action="DESELECT")
            bound_box.select_set(True)
            utils.set_active(bound_box)
            bpy.ops.object.transform_apply(location=True, rotation=True, scale=True)
            bpy.context.view_layer.update()
            # Re-assert exact placement/size after baking.
            bound_box.matrix_world = Matrix.Identity(4)
            bound_box.dimensions = source_dimensions

        name = f"{utils.get_node_name(exportNode)}__99__proxy__physProxyNoDraw"
        if name in bpy.data.materials:
            proxy_material = bpy.data.materials[name]
        else:
            proxy_material = bpy.data.materials.new(name)
        if len(bound_box.data.materials) == 0:
            bound_box.data.materials.append(proxy_material)
        else:
            bound_box.data.materials[0] = proxy_material

        bound_box["phys_proxy"] = self.type_

        bpy.ops.object.select_all(action="DESELECT")
        bound_box.select_set(True)
        utils.set_active(bound_box)
        return {"FINISHED"}

    def invoke(self, context, event):
        if context is None:
            return _report_operator_cancelled(self, "No context.")
        if (
            context.object is None
            or context.object.type != "MESH"
            or context.object.mode != "OBJECT"
        ):
            self.report({"ERROR"}, "Select a mesh in OBJECT mode.")
            return {"CANCELLED"}
        return self.execute(context)


class BCRY_OT_add_mesh_proxy(bpy.types.Operator):
    """Click to add proxy to selected mesh."""

    bl_label = "Add Mesh Proxy"
    bl_idname = "bcry.add_mesh_proxy"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    child_: BoolProperty()
    separate_: BoolProperty()

    def execute(self, context):
        if context is None:
            return _report_operator_cancelled(self, "No context.")

        active_check = context.active_object
        if active_check is None or active_check.type != "MESH":
            return _report_operator_cancelled(self, "Select a mesh object.")
        if context.mode not in ("OBJECT", "EDIT", "EDIT_MESH"):
            return _report_operator_cancelled(
                self, "Select a mesh in OBJECT or EDIT mode."
            )
        if context.mode == "EDIT_MESH":
            return _report_operator_cancelled(
                self,
                "Separate-mesh proxy creation is disabled: mesh separation cannot be rolled back safely.",
            )

        selected_objects = list(context.selected_objects)
        if not selected_objects:
            return _report_operator_cancelled(self, "No objects selected.")

        save_objs = []
        active_object = bpy.context.active_object
        original_mode = getattr(context, "mode", "OBJECT")
        save_mode = "EDIT" if original_mode == "EDIT" else "OBJECT"
        original_objects = list(bpy.data.objects)
        original_materials = list(bpy.data.materials)
        original_selected = list(context.selected_objects)

        def restore_created_state():
            restoration_errors = []

            def remove_created_objects():
                for obj in list(bpy.data.objects):
                    if obj in original_objects:
                        continue
                    bpy.data.objects.remove(obj, do_unlink=True)

            _restore_step(
                "remove created mesh proxy objects",
                remove_created_objects,
                restoration_errors,
            )

            def remove_created_materials():
                for material in list(bpy.data.materials):
                    if material in original_materials:
                        continue
                    bpy.data.materials.remove(material)

            _restore_step(
                "remove created mesh proxy materials",
                remove_created_materials,
                restoration_errors,
            )

            def restore_selection_mode():
                for obj in bpy.data.objects:
                    obj.select_set(False)
                for obj in original_selected:
                    if obj is not None and obj.name in bpy.data.objects:
                        obj.select_set(True)
                utils.set_active(active_object)
                if getattr(context, "mode", None) != original_mode:
                    bpy.ops.object.mode_set(mode=original_mode)

            _restore_step(
                "restore original selection + active + mode",
                restore_selection_mode,
                restoration_errors,
            )
            return restoration_errors

        def cancelled(message, exception=None):
            restoration_errors = restore_created_state()
            cancellation = (
                exception if exception is not None else RuntimeError(str(message))
            )
            _attach_restoration_errors(cancellation, restoration_errors)
            rendered_message = "\n".join(
                [str(message), *getattr(cancellation, "__notes__", [])]
            )
            return _report_operator_cancelled(self, rendered_message)

        try:
            for obj in selected_objects:
                if obj is None or obj.type != "MESH":
                    return cancelled("Only mesh objects can receive mesh proxies.")
                self.__add_object_proxy(obj)
                save_objs.append(obj)

            for obj in save_objs:
                obj.select_set(True)
            if active_object is not None:
                utils.set_active(active_object)
            bpy.ops.object.mode_set(mode=save_mode)

            message = "Adding mesh proxy to active object"
            self.report({"INFO"}, message)
        except BaseException as exception:  # noqa: BLE001 - preserve original
            return cancelled(str(exception), exception)

        return {"FINISHED"}

    def __add_object_proxy(self, object_):
        bpy.ops.object.select_all(action="DESELECT")
        object_.select_set(True)
        utils.set_active(object_)

        bpy.ops.object.duplicate()
        mesh_collision = bpy.context.active_object
        mesh_collision.name = f"{object_.name}_mesh-proxy"
        mesh_collision.display_type = "WIRE"

        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_all(action="SELECT")
        bpy.ops.mesh.mark_sharp(clear=True)
        bpy.ops.mesh.mark_seam(clear=True)
        bpy.ops.mesh.select_all(action="DESELECT")
        bpy.ops.object.mode_set(mode="OBJECT")

        mesh_collision.data.materials.clear()
        name = "proxy"
        if name in bpy.data.materials:
            proxy_material = bpy.data.materials[name]
        else:
            proxy_material = bpy.data.materials.new(name)

        mesh_collision.data.materials.append(proxy_material)
        mesh_collision["phys_proxy"] = "notaprim"

        if self.child_:
            mesh_collision.parent = object_
            mesh_collision.location = (0, 0, 0)
            mesh_collision.rotation_euler = (0, 0, 0)
            mesh_collision.scale = (1, 1, 1)

        if self.separate_:
            bpy.ops.object.mode_set(mode="EDIT")
            bpy.ops.mesh.select_all(action="SELECT")
            bpy.ops.mesh.separate(type="LOOSE")
            bpy.ops.object.mode_set(mode="OBJECT")

        bpy.ops.object.select_all(action="DESELECT")

    def __add_separate_proxy(self, object_):
        bpy.ops.object.mode_set(mode="OBJECT")
        bpy.ops.object.select_all(action="DESELECT")
        object_.select_set(True)

        if any(v.select for v in object_.data.vertices):
            bpy.ops.object.mode_set(mode="EDIT")
            bpy.ops.mesh.duplicate()
            bpy.ops.mesh.separate(type="SELECTED")
            bpy.ops.object.mode_set(mode="OBJECT")
        else:
            return

        object_.select_set(False)
        mesh_collision = bpy.context.selected_objects[0]
        utils.set_active(mesh_collision)

        mesh_collision.name = f"{object_.name}_mesh-proxy"
        mesh_collision.display_type = "WIRE"

        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_all(action="SELECT")
        bpy.ops.mesh.mark_sharp(clear=True)
        bpy.ops.mesh.mark_seam(clear=True)
        bpy.ops.mesh.select_all(action="DESELECT")
        bpy.ops.object.mode_set(mode="OBJECT")

        mesh_collision.data.materials.clear()
        name = "proxy"
        if name in bpy.data.materials:
            proxy_material = bpy.data.materials[name]
        else:
            proxy_material = bpy.data.materials.new(name)

        mesh_collision.data.materials.append(proxy_material)
        mesh_collision["phys_proxy"] = "notaprim"
        bpy.ops.object.select_all(action="DESELECT")

        if self.child_:
            mesh_collision.parent = object_
            mesh_collision.location = (0, 0, 0)
            mesh_collision.rotation_euler = (0, 0, 0)
            mesh_collision.scale = (1, 1, 1)

    def invoke(self, context, event):
        if (
            context is None
            or context.object is None
            or context.object.type != "MESH"
            or context.object.mode not in ["OBJECT", "EDIT"]
        ):
            return _report_operator_cancelled(
                self, "Select a mesh in OBJECT or EDIT mode."
            )
        return self.execute(context)


class BCRY_OT_add_breakable_joint(bpy.types.Operator):
    """Add a dummy helper breakable joint to 3D cursor position."""

    bl_label = "Add Breakable Joint"
    bl_idname = "bcry.add_breakable_joint"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    draw_size: FloatProperty(
        name="Joint Size", default=0.1, description="Breakable Joint Size"
    )

    is_limit: BoolProperty(
        name="Use Limit Property",
        default=True,
        description="Enable joint limit parameters.",
    )
    limit: FloatProperty(
        name="Limit", default=10.0, description=constants.DESCRIPTIONS["limit"]
    )

    is_bend: BoolProperty(
        name="Use Bend Property", description="Enable joint bending properties."
    )
    bend: FloatProperty(name="Bend", description=constants.DESCRIPTIONS["bend"])

    is_twist: BoolProperty(
        name="Use Twist Property", description="Enable joint twisting limits."
    )
    twist: FloatProperty(name="Twist", description=constants.DESCRIPTIONS["twist"])

    is_pull: BoolProperty(
        name="Use Pull Property", description="Enable joint tension pull constants."
    )
    pull: FloatProperty(name="Pull", description=constants.DESCRIPTIONS["pull"])

    is_push: BoolProperty(
        name="Use Push Property", description="Enable joint push factors."
    )
    push: FloatProperty(name="Push", description=constants.DESCRIPTIONS["push"])

    is_shift: BoolProperty(
        name="Use Shift Property", description="Enable shifting threshold properties."
    )
    shift: FloatProperty(name="Shift", description=constants.DESCRIPTIONS["shift"])

    player_can_break: BoolProperty(
        name="Player can break", description=constants.DESCRIPTIONS["player_can_break"]
    )
    gameplay_critical: BoolProperty(
        name="Gameplay critical",
        description=constants.DESCRIPTIONS["gameplay_critical"],
    )

    object_ = None
    collection_ = None

    def execute(self, context):
        if context is None:
            return _report_operator_cancelled(self, "No context.")
        if getattr(self, "object_", None) is None:
            return _report_operator_cancelled(self, "No active helper selected.")
        if getattr(self, "collection_", None) is None:
            return _report_operator_cancelled(self, "No Cry Export node selected.")

        original_objects = list(bpy.data.objects)
        try:
            bpy.ops.object.empty_add(type="CUBE")
            joint_ = bpy.context.active_object

            joint_.name = utils.get_joint_name(self.object_)
            joint_.parent = self.object_
            if self.collection_ not in joint_.users_collection:
                self.collection_.objects.link(joint_)

            udp.edit_udp(joint_, "limit", self.limit, self.is_limit)
            udp.edit_udp(joint_, "bend", self.bend, self.is_bend)
            udp.edit_udp(joint_, "twist", self.twist, self.is_twist)
            udp.edit_udp(joint_, "pull", self.pull, self.is_pull)
            udp.edit_udp(joint_, "push", self.push, self.is_push)
            udp.edit_udp(joint_, "shift", self.shift, self.is_shift)
            udp.edit_udp(
                joint_, "player_can_break", "player_can_break", self.player_can_break
            )
            udp.edit_udp(
                joint_,
                "gameplay_critical",
                "gameplay_critical",
                self.gameplay_critical,
            )

            joint_.empty_display_size = self.draw_size
        except BaseException as exception:  # noqa: BLE001 - preserve original
            restoration_errors = []
            for obj in list(bpy.data.objects):
                if obj in original_objects:
                    continue

                def remove_created_joint(obj=obj):
                    bpy.data.objects.remove(obj, do_unlink=True)

                _restore_step(
                    "remove created breakable joint",
                    remove_created_joint,
                    restoration_errors,
                )
            _attach_restoration_errors(exception, restoration_errors)
            return _report_operator_cancelled(self, exception)

        return {"FINISHED"}

    def invoke(self, context, event):
        if context is None:
            return _report_operator_cancelled(self, "No context.")
        self.object_ = bpy.context.active_object
        message = (
            "Please select an empty helper assigned to an active BCRY export node."
        )
        if self.object_ is None or self.object_.type != "EMPTY":
            return _report_operator_cancelled(self, message)

        for collection in self.object_.users_collection:
            if (
                utils.is_export_node(collection)
                and utils.get_node_type(collection) == "cgf"
            ):
                self.collection_ = collection
                return context.window_manager.invoke_props_dialog(self)

        return _report_operator_cancelled(self, message)


class BCRY_OT_add_branch(bpy.types.Operator):
    """Click to add a branch at active vertex or first vertex in a set of vertices."""

    bl_label = "Add Branch"
    bl_idname = "bcry.add_branch"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    def execute(self, context):
        if context is None:
            return _report_operator_cancelled(self, "No context.")
        x = context.view_layer.layer_collection
        context.view_layer.active_layer_collection = x

        active_object = context.active_object
        if active_object is None or active_object.type != "MESH":
            return _report_operator_cancelled(self, "Select a mesh object.")
        bpy.ops.object.mode_set(mode="OBJECT")
        selected_vert_coordinates = get_vertex_data()

        if selected_vert_coordinates:
            selected_vert = selected_vert_coordinates[0]
            bpy.ops.object.add(
                radius=0.25,
                type="EMPTY",
                enter_editmode=False,
                align="WORLD",
                location=(selected_vert[0], selected_vert[1], selected_vert[2]),
            )
            empty_object = context.active_object
            empty_object.name = name_branch(True)

            empty_object.users_collection[0].objects.unlink(empty_object)
            active_object.users_collection[0].objects.link(empty_object)
            empty_object.parent = active_object

            utils.set_active(active_object)
            bpy.ops.object.mode_set(mode="EDIT")

            bcPrint("Added new vegetation branch hook.")
        return {"FINISHED"}

    def invoke(self, context, event):
        if (
            context is None
            or context.object is None
            or context.object.type != "MESH"
            or context.object.mode != "EDIT"
            or not get_vertex_data()
        ):
            return _report_operator_cancelled(self, "Select a vertex in EDIT mode.")

        return self.execute(context)


class BCRY_OT_add_branch_joint(bpy.types.Operator):
    """Click to add a branch joint at selected vertex or first vertex in a set of vertices."""

    bl_label = "Add Branch Joint"
    bl_idname = "bcry.add_branch_joint"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    def execute(self, context):
        if context is None:
            return _report_operator_cancelled(self, "No context.")
        active_object = context.active_object
        if active_object is None or active_object.type != "MESH":
            return _report_operator_cancelled(self, "Select a mesh object.")
        bpy.ops.object.mode_set(mode="OBJECT")
        selected_vert_coordinates = get_vertex_data()
        if selected_vert_coordinates:
            selected_vert = selected_vert_coordinates[0]
            bpy.ops.object.add(
                radius=0.25,
                type="EMPTY",
                enter_editmode=False,
                align="WORLD",
                location=(selected_vert[0], selected_vert[1], selected_vert[2]),
            )
            empty_object = context.active_object
            empty_object.name = name_branch(False)
            utils.set_active(active_object)
            bpy.ops.object.mode_set(mode="EDIT")

            bcPrint("Added new vegetation branch joint helper.")
        return {"FINISHED"}

    def invoke(self, context, event):
        if (
            context is None
            or context.object is None
            or context.object.type != "MESH"
            or context.object.mode != "EDIT"
            or not get_vertex_data()
        ):
            return _report_operator_cancelled(self, "Select a vertex in EDIT mode.")

        return self.execute(context)


class BCRY_OT_edit_physic_proxy(bpy.types.Operator):
    """Edit Physic Proxy Properties for selected object."""

    bl_label = "Edit physic proxy properties of active object."
    bl_idname = "bcry.edit_physics_proxy"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    is_proxy: BoolProperty(
        name="Use Physic Proxy",
        description="Enable custom physical proxy primitive variables.",
    )

    info = "Force this proxy to be a {} primitive in the engine."

    proxy_type: EnumProperty(
        name="Physic Proxy",
        items=(
            ("box", "Box", info.format("Box")),
            ("cylinder", "Cylinder", info.format("Cylinder")),
            ("capsule", "Capsule", info.format("Capsule")),
            ("sphere", "Sphere", info.format("Sphere")),
            ("notaprim", "Not a primitive", constants.DESCRIPTIONS["notaprim"]),
        ),
        default="box",
    )

    no_exp_occlusion: BoolProperty(
        name="No Explosion Occlusion",
        description=constants.DESCRIPTIONS["no_exp_occlusion"],
    )
    colltype_player: BoolProperty(
        name="Colltype Player", description=constants.DESCRIPTIONS["colltpye_player"]
    )

    object_ = None

    def invoke(self, context, event):
        if context is None:
            return _report_operator_cancelled(self, "No context.")
        self.object_ = context.active_object
        if self.object_ is None or self.object_.type not in ("MESH", "EMPTY"):
            return _report_operator_cancelled(
                self, "Please select a valid mesh or Empty helper object."
            )

        self.proxy_type, self.is_proxy = udp.get_udp(
            self.object_, "phys_proxy", self.proxy_type, self.is_proxy
        )
        self.no_exp_occlusion = udp.get_udp(
            self.object_, "no_explosion_occlusion", self.no_exp_occlusion
        )
        self.colltype_player = udp.get_udp(
            self.object_, "colltype_player", self.colltype_player
        )

        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        if context is None:
            return _report_operator_cancelled(self, "No context.")
        if self.object_ is None:
            return _report_operator_cancelled(self, "No active object selected.")

        keys = ("phys_proxy", "no_explosion_occlusion", "colltype_player")
        original_values = {}
        for key in keys:
            existed = key in self.object_
            original_values[key] = (existed, self.object_[key] if existed else None)

        try:
            udp.edit_udp(self.object_, "phys_proxy", self.proxy_type, self.is_proxy)
            udp.edit_udp(
                self.object_,
                "no_explosion_occlusion",
                "no_explosion_occlusion",
                self.no_exp_occlusion,
            )
            udp.edit_udp(
                self.object_,
                "colltype_player",
                "colltype_player",
                self.colltype_player,
            )
        except BaseException as exception:  # noqa: BLE001 - preserve original
            restoration_errors = []
            for key in reversed(keys):
                existed, value = original_values[key]
                _restore_step(
                    f"restore physic proxy property {key!r}",
                    lambda key=key, existed=existed, value=value: _restore_udp_key(
                        self.object_, key, existed, value
                    ),
                    restoration_errors,
                )
            _attach_restoration_errors(exception, restoration_errors)
            return _report_operator_cancelled(self, exception)

        return {"FINISHED"}


class BCRY_OT_edit_render_mesh(bpy.types.Operator):
    """Edit Render Mesh Properties for selected object."""

    bl_label = "Edit render mesh properties of active object."
    bl_idname = "bcry.edit_render_mesh"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    is_entity: BoolProperty(
        name="Entity", description=constants.DESCRIPTIONS["is_entity"]
    )

    info = "If you want to use {} property. Please enable this."

    is_mass: BoolProperty(name="Use Mass", description=info.format("mass"))
    mass: FloatProperty(name="Mass", description=constants.DESCRIPTIONS["mass"])

    is_density: BoolProperty(name="Use Density", description=info.format("density"))
    density: FloatProperty(
        name="Density", description=constants.DESCRIPTIONS["density"]
    )

    is_pieces: BoolProperty(name="Use Pieces", description=info.format("pieces"))
    pieces: FloatProperty(
        name="Pieces", description=constants.DESCRIPTIONS["pieces"], min=1
    )

    is_dynamic: BoolProperty(
        name="Dynamic", description=constants.DESCRIPTIONS["is_dynamic"]
    )
    no_hit_refinement: BoolProperty(
        name="No Hit Refinement",
        description=constants.DESCRIPTIONS["no_hit_refinement"],
    )
    other_rendermesh: BoolProperty(
        name="Other Rendermesh", description=constants.DESCRIPTIONS["other_rendermesh"]
    )

    hull: BoolProperty(name="Hull", description="Hull for vehicles.")
    wheel: BoolProperty(name="Wheel", description="Wheel for vehicles.")

    object_ = None

    def execute(self, context):
        if context is None:
            return _report_operator_cancelled(self, "No context.")

        object_ = getattr(self, "object_", None)
        if object_ is None:
            return _report_operator_cancelled(self, "No active object selected.")
        if getattr(object_, "type", None) not in ("MESH", "EMPTY"):
            return _report_operator_cancelled(
                self, "Please select a valid mesh or Empty helper object."
            )

        keys = (
            "entity",
            "mass",
            "density",
            "pieces",
            "dynamic",
            "no_hit_refinement",
            "other_rendermesh",
            "hull",
            "wheel",
        )
        original_values = {}
        try:
            for key in keys:
                existed = key in object_
                original_values[key] = (existed, object_[key] if existed else None)

            udp.edit_udp(object_, "entity", "entity", self.is_entity)
            udp.edit_udp(object_, "mass", self.mass, self.is_mass)
            udp.edit_udp(object_, "density", self.density, self.is_density)
            udp.edit_udp(object_, "pieces", self.pieces, self.is_pieces)
            udp.edit_udp(object_, "dynamic", "dynamic", self.is_dynamic)
            udp.edit_udp(
                object_,
                "no_hit_refinement",
                "no_hit_refinement",
                self.no_hit_refinement,
            )
            udp.edit_udp(
                object_, "other_rendermesh", "other_rendermesh", self.other_rendermesh
            )
            udp.edit_udp(object_, "hull", "hull", self.hull)
            udp.edit_udp(object_, "wheel", "wheel", self.wheel)
        except Exception as exception:  # noqa: BLE001 - preserve original
            restoration_errors = []
            for key in reversed(keys):
                if key not in original_values:
                    continue
                existed, value = original_values[key]
                _restore_step(
                    f"restore UDP property {key!r}",
                    lambda key=key, existed=existed, value=value: _restore_udp_key(
                        object_, key, existed, value
                    ),
                    restoration_errors,
                )
            _attach_restoration_errors(exception, restoration_errors)
            return _report_operator_cancelled(self, exception)

        return {"FINISHED"}

    def invoke(self, context, event):
        if context is None:
            return _report_operator_cancelled(self, "No context.")
        self.object_ = context.active_object
        if self.object_ is None or self.object_.type not in ("MESH", "EMPTY"):
            return _report_operator_cancelled(
                self, "Please select a valid mesh or Empty helper object."
            )

        self.mass, self.is_mass = udp.get_udp(
            self.object_, "mass", self.mass, self.is_mass
        )
        self.density, self.is_density = udp.get_udp(
            self.object_, "density", self.density, self.is_density
        )
        self.pieces, self.is_pieces = udp.get_udp(
            self.object_, "pieces", self.pieces, self.is_pieces
        )
        self.no_hit_refinement = udp.get_udp(
            self.object_, "no_hit_refinement", self.no_hit_refinement
        )
        self.other_rendermesh = udp.get_udp(
            self.object_, "other_rendermesh", self.other_rendermesh
        )

        self.is_entity = udp.get_udp(self.object_, "entity", self.is_entity)
        self.is_dynamic = udp.get_udp(self.object_, "dynamic", self.is_dynamic)

        self.hull = udp.get_udp(self.object_, "hull", self.hull)
        self.wheel = udp.get_udp(self.object_, "wheel", self.wheel)

        return context.window_manager.invoke_props_dialog(self)


class BCRY_OT_edit_joint_node(bpy.types.Operator):
    """Edit Joint Node Properties for selected joint."""

    bl_label = "Edit joint node properties of active object."
    bl_idname = "bcry.edit_joint_node"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    is_limit: BoolProperty(
        name="Use Limit Property",
        description="Configure breakable joint threshold parameters.",
    )
    limit: FloatProperty(name="Limit", description=constants.DESCRIPTIONS["limit"])

    is_bend: BoolProperty(
        name="Use Bend Property", description="Configure joint bend allowances."
    )
    bend: FloatProperty(name="Bend", description=constants.DESCRIPTIONS["bend"])

    is_twist: BoolProperty(
        name="Use Twist Property", description="Configure joint twisting parameters."
    )
    twist: FloatProperty(name="Twist", description=constants.DESCRIPTIONS["twist"])

    is_pull: BoolProperty(
        name="Use Pull Property", description="Configure joint tension pull boundaries."
    )
    pull: FloatProperty(name="Pull", description=constants.DESCRIPTIONS["pull"])

    is_push: BoolProperty(
        name="Use Push Property",
        description="Configure joint compression push properties.",
    )
    push: FloatProperty(name="Push", description=constants.DESCRIPTIONS["push"])

    is_shift: BoolProperty(
        name="Use Shift Property", description="Configure spatial shifting boundaries."
    )
    shift: FloatProperty(name="Shift", description=constants.DESCRIPTIONS["shift"])

    player_can_break: BoolProperty(
        name="Player can break", description=constants.DESCRIPTIONS["player_can_break"]
    )
    gameplay_critical: BoolProperty(
        name="Gameplay critical",
        description=constants.DESCRIPTIONS["gameplay_critical"],
    )

    object_ = None

    def execute(self, context):
        if context is None:
            return _report_operator_cancelled(self, "No context.")
        if self.object_ is None:
            return _report_operator_cancelled(self, "No active object selected.")

        keys = (
            "limit",
            "bend",
            "twist",
            "pull",
            "push",
            "shift",
            "player_can_break",
            "gameplay_critical",
        )
        original_values = {}
        for key in keys:
            existed = key in self.object_
            original_values[key] = (existed, self.object_[key] if existed else None)

        try:
            udp.edit_udp(self.object_, "limit", self.limit, self.is_limit)
            udp.edit_udp(self.object_, "bend", self.bend, self.is_bend)
            udp.edit_udp(self.object_, "twist", self.twist, self.is_twist)
            udp.edit_udp(self.object_, "pull", self.pull, self.is_pull)
            udp.edit_udp(self.object_, "push", self.push, self.is_push)
            udp.edit_udp(self.object_, "shift", self.shift, self.is_shift)
            udp.edit_udp(
                self.object_,
                "player_can_break",
                "player_can_break",
                self.player_can_break,
            )
            udp.edit_udp(
                self.object_,
                "gameplay_critical",
                "gameplay_critical",
                self.gameplay_critical,
            )
        except BaseException as exception:  # noqa: BLE001 - preserve original
            restoration_errors = []
            for key in reversed(keys):
                existed, value = original_values[key]
                _restore_step(
                    f"restore joint property {key!r}",
                    lambda key=key, existed=existed, value=value: _restore_udp_key(
                        self.object_, key, existed, value
                    ),
                    restoration_errors,
                )
            _attach_restoration_errors(exception, restoration_errors)
            return _report_operator_cancelled(self, exception)

        return {"FINISHED"}

    def invoke(self, context, event):
        if context is None:
            return _report_operator_cancelled(self, "No context.")
        self.object_ = context.active_object
        if self.object_ is None or self.object_.type not in ("MESH", "EMPTY"):
            self.report({"ERROR"}, "Please select a valid mesh or Empty helper object.")
            return {"CANCELLED"}

        self.limit, self.is_limit = udp.get_udp(
            self.object_, "limit", self.limit, self.is_limit
        )
        self.bend, self.is_bend = udp.get_udp(
            self.object_, "bend", self.bend, self.is_bend
        )
        self.twist, self.is_twist = udp.get_udp(
            self.object_, "twist", self.twist, self.is_twist
        )
        self.pull, self.is_pull = udp.get_udp(
            self.object_, "pull", self.pull, self.is_pull
        )
        self.push, self.is_push = udp.get_udp(
            self.object_, "push", self.push, self.is_push
        )
        self.shift, self.is_shift = udp.get_udp(
            self.object_, "shift", self.shift, self.is_shift
        )
        self.player_can_break = udp.get_udp(
            self.object_, "player_can_break", self.player_can_break
        )
        self.gameplay_critical = udp.get_udp(
            self.object_, "gameplay_critical", self.gameplay_critical
        )

        return context.window_manager.invoke_props_dialog(self)


class BCRY_OT_edit_deformable(bpy.types.Operator):
    """Edit Deformable Properties for selected skeleton mesh."""

    bl_label = "Edit deformable properties of active skeleton mesh."
    bl_idname = "bcry.edit_deformable"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    is_stiffness: BoolProperty(
        name="Use Stiffness",
        description="Enable physical joint stiffness modifications.",
    )
    stiffness: FloatProperty(
        name="Stiffness", description=constants.DESCRIPTIONS["stiffness"], default=10.0
    )

    is_hardness: BoolProperty(
        name="Use Hardness", description="Enable physical joint hardness modifications."
    )
    hardness: FloatProperty(
        name="Hardness", description=constants.DESCRIPTIONS["hardness"], default=10.0
    )

    is_max_stretch: BoolProperty(
        name="Use Max Stretch",
        description="Enable absolute stretch limits on deform elements.",
    )
    max_stretch: FloatProperty(
        name="Max Stretch",
        description=constants.DESCRIPTIONS["max_stretch"],
        default=0.01,
    )

    is_max_impulse: BoolProperty(
        name="Use Max Impulse",
        description="Enable absolute limit on force/impulse tolerances.",
    )
    max_impulse: FloatProperty(
        name="Max Impulse", description=constants.DESCRIPTIONS["max_impulse"]
    )

    is_skin_dist: BoolProperty(
        name="Use Skin Dist", description="Enable custom skinning bounds for joints."
    )
    skin_dist: FloatProperty(
        name="Skin Dist", description=constants.DESCRIPTIONS["skin_dist"]
    )

    is_thickness: BoolProperty(
        name="Use Thickness", description="Enable custom collision boundary scaling."
    )
    thickness: FloatProperty(
        name="Thickness", description=constants.DESCRIPTIONS["thickness"]
    )

    is_explosion_scale: BoolProperty(
        name="Use Explosion Scale",
        description="Scale the impact of explosion forces on soft bodies.",
    )
    explosion_scale: FloatProperty(
        name="Explosion Scale", description=constants.DESCRIPTIONS["explosion_scale"]
    )

    notaprim: BoolProperty(
        name="Is not a primitive", description=constants.DESCRIPTIONS["notaprim"]
    )

    object_ = None

    def invoke(self, context, event):
        if context is None:
            return _report_operator_cancelled(self, "No context.")
        self.object_ = context.active_object
        if self.object_ is None or self.object_.type not in ("MESH", "EMPTY"):
            return _report_operator_cancelled(
                self, "Please select a valid mesh or Empty helper object."
            )

        self.stiffness, self.is_stiffness = udp.get_udp(
            self.object_, "stiffness", self.stiffness, self.is_stiffness
        )
        self.hardness, self.is_hardness = udp.get_udp(
            self.object_, "hardness", self.hardness, self.is_hardness
        )
        self.max_stretch, self.is_max_stretch = udp.get_udp(
            self.object_, "max_stretch", self.max_stretch, self.is_max_stretch
        )
        self.max_impulse, self.is_max_impulse = udp.get_udp(
            self.object_, "max_impulse", self.max_impulse, self.is_max_impulse
        )
        self.skin_dist, self.is_skin_dist = udp.get_udp(
            self.object_, "skin_dist", self.skin_dist, self.is_skin_dist
        )
        self.thickness, self.is_thickness = udp.get_udp(
            self.object_, "thickness", self.thickness, self.is_thickness
        )
        self.explosion_scale, self.is_explosion_scale = udp.get_udp(
            self.object_,
            "explosion_scale",
            self.explosion_scale,
            self.is_explosion_scale,
        )
        self.notaprim = udp.get_udp(self.object_, "notaprim", self.notaprim)

        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        if context is None:
            return _report_operator_cancelled(self, "No context.")
        if self.object_ is None:
            return _report_operator_cancelled(self, "No active object selected.")

        keys = (
            "stiffness",
            "hardness",
            "max_stretch",
            "max_impulse",
            "skin_dist",
            "thickness",
            "explosion_scale",
            "notaprim",
        )
        original_values = {}
        for key in keys:
            existed = key in self.object_
            original_values[key] = (existed, self.object_[key] if existed else None)

        try:
            udp.edit_udp(self.object_, "stiffness", self.stiffness, self.is_stiffness)
            udp.edit_udp(self.object_, "hardness", self.hardness, self.is_hardness)
            udp.edit_udp(
                self.object_, "max_stretch", self.max_stretch, self.is_max_stretch
            )
            udp.edit_udp(
                self.object_, "max_impulse", self.max_impulse, self.is_max_impulse
            )
            udp.edit_udp(self.object_, "skin_dist", self.skin_dist, self.is_skin_dist)
            udp.edit_udp(self.object_, "thickness", self.thickness, self.is_thickness)
            udp.edit_udp(
                self.object_,
                "explosion_scale",
                self.explosion_scale,
                self.is_explosion_scale,
            )
            udp.edit_udp(self.object_, "notaprim", "notaprim", self.notaprim)
        except BaseException as exception:  # noqa: BLE001 - preserve original
            restoration_errors = []
            for key in reversed(keys):
                existed, value = original_values[key]
                _restore_step(
                    f"restore deformable property {key!r}",
                    lambda key=key, existed=existed, value=value: _restore_udp_key(
                        self.object_, key, existed, value
                    ),
                    restoration_errors,
                )
            _attach_restoration_errors(exception, restoration_errors)
            return _report_operator_cancelled(self, exception)

        return {"FINISHED"}


class BCRY_OT_fix_wheel_transforms(bpy.types.Operator):
    """Fix vehicle helper transforms to match bound centers."""

    bl_label = "Fix Wheel Transforms"
    bl_idname = "bcry.fix_wheel_transforms"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    def execute(self, context):
        ob = context.active_object
        if ob is None or ob.type != "MESH" or ob.data is None:
            self.report({"ERROR"}, "Please select a vehicle wheel mesh.")
            return {"CANCELLED"}
        if not ob.data.vertices:
            self.report({"ERROR"}, "Vehicle wheel mesh has no vertices.")
            return {"CANCELLED"}

        coordinates = [vertex.co.copy() for vertex in ob.data.vertices]
        minimum = [min(co[axis] for co in coordinates) for axis in range(3)]
        maximum = [max(co[axis] for co in coordinates) for axis in range(3)]
        local_center = Vector(
            (minimum[axis] + maximum[axis]) * 0.5 for axis in range(3)
        )
        original_matrix_world = ob.matrix_world.copy()
        world_center = original_matrix_world @ local_center

        key_blocks = []
        original_key_coordinates = []
        try:
            shape_keys = ob.data.shape_keys
            key_blocks = list(shape_keys.key_blocks) if shape_keys is not None else []
            original_key_coordinates = [
                [key_vertex.co.copy() for key_vertex in key_block.data]
                for key_block in key_blocks
            ]

            for vertex, original in zip(ob.data.vertices, coordinates):
                vertex.co = original - local_center
            for key_block, originals in zip(key_blocks, original_key_coordinates):
                for key_vertex, original in zip(key_block.data, originals):
                    key_vertex.co = original - local_center

            matrix_world = original_matrix_world.copy()
            matrix_world.translation = world_center
            ob.matrix_world = matrix_world
            ob.data.update()
        except BaseException as original_exception:
            restoration_errors = []

            def restore_mesh_vertices():
                for vertex, original in zip(ob.data.vertices, coordinates):
                    vertex.co = original

            _restore_step(
                "restore mesh vertices", restore_mesh_vertices, restoration_errors
            )
            for key_index, key_block in enumerate(key_blocks):
                if key_index >= len(original_key_coordinates):
                    continue
                originals = original_key_coordinates[key_index]

                def restore_key_block(key_block=key_block, originals=originals):
                    for key_vertex, original in zip(key_block.data, originals):
                        key_vertex.co = original

                _restore_step(
                    f"restore shape key {key_index}",
                    restore_key_block,
                    restoration_errors,
                )
            _restore_step(
                "restore world transform",
                lambda: setattr(ob, "matrix_world", original_matrix_world),
                restoration_errors,
            )
            _restore_step("restore mesh update", ob.data.update, restoration_errors)
            _attach_restoration_errors(original_exception, restoration_errors)
            raise

        return {"FINISHED"}


# Expose classes to operators/__init__.py dynamically
classes = (
    BCRY_OT_add_proxy,
    BCRY_OT_add_mesh_proxy,
    BCRY_OT_add_breakable_joint,
    BCRY_OT_add_branch,
    BCRY_OT_add_branch_joint,
    BCRY_OT_edit_physic_proxy,
    BCRY_OT_edit_render_mesh,
    BCRY_OT_edit_joint_node,
    BCRY_OT_edit_deformable,
    BCRY_OT_fix_wheel_transforms,
)
