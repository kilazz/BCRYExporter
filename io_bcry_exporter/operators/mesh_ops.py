# ------------------------------------------------------------------------------
# Name:        operators/mesh_ops.py
# Purpose:     All operator classes related to geometry, decals, flowmap and mesh edits
# ------------------------------------------------------------------------------
import math
from typing import ClassVar

import bmesh
import bpy
import mathutils
from bpy.props import BoolProperty, EnumProperty, FloatProperty, IntProperty

from .. import utils

# Modular package imports
from ..core.logger import bcPrint
from ..utils.scene_state import _attach_restoration_errors, _restore_step
from .export_ops import _report_operator_cancelled


class BCRY_OT_apply_transforms(bpy.types.Operator):
    """Click to apply transforms on selected objects."""

    bl_label = "Apply Transforms"
    bl_idname = "bcry.apply_transforms"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    loc: BoolProperty(name="Location", default=False)
    rot: BoolProperty(name="Rotation", default=True)
    scale: BoolProperty(name="Scale", default=True)

    def execute(self, context):
        snapshots = []

        def restore_transforms():
            restoration_errors = []
            for object_index, (obj, saved) in enumerate(snapshots):

                def restore_transform(obj=obj, saved=saved):
                    obj.rotation_mode = saved["rotation_mode"]
                    obj.matrix_parent_inverse = saved["matrix_parent_inverse"]
                    obj.location = saved["location"]
                    obj.rotation_euler = saved["rotation_euler"]
                    obj.rotation_quaternion = saved["rotation_quaternion"]
                    obj.rotation_axis_angle = saved["rotation_axis_angle"]
                    obj.scale = saved["scale"]
                    obj.matrix_basis = saved["matrix_basis"]

                _restore_step(
                    f"restore object {object_index} transform",
                    restore_transform,
                    restoration_errors,
                )

                mesh = saved.get("mesh")
                if mesh is None:
                    continue

                original_vertices = saved.get("original_vertices", [])
                _restore_step(
                    f"restore object {object_index} rest mesh",
                    lambda mesh=mesh, original_vertices=original_vertices: restore_mesh(
                        mesh, original_vertices
                    ),
                    restoration_errors,
                )

                original_shape_keys = saved.get("original_shape_keys", [])
                key_blocks = (
                    list(mesh.shape_keys.key_blocks)
                    if mesh.shape_keys is not None
                    else []
                )
                for key_index, originals in enumerate(original_shape_keys):
                    if key_index >= len(key_blocks):
                        continue
                    key_block = key_blocks[key_index]

                    def restore_key(key_block=key_block, originals=originals):
                        for key_vertex, original in zip(key_block.data, originals):
                            key_vertex.co = original

                    _restore_step(
                        f"restore object {object_index} shape key {key_index}",
                        restore_key,
                        restoration_errors,
                    )

                _restore_step(
                    f"restore object {object_index} mesh update",
                    mesh.update,
                    restoration_errors,
                )

            # Restore world transforms only after parents + local transforms are restored.
            for object_index, (obj, saved) in enumerate(snapshots):
                _restore_step(
                    f"restore object {object_index} world transform",
                    lambda obj=obj, saved=saved: setattr(
                        obj, "matrix_world", saved["matrix_world"]
                    ),
                    restoration_errors,
                )
            return restoration_errors

        def restore_mesh(mesh, original_vertices):
            for vertex, original in zip(mesh.vertices, original_vertices):
                vertex.co = original

        def restore_on_cancelled(message):
            restoration_errors = restore_transforms()
            cancellation = RuntimeError(str(message))
            _attach_restoration_errors(cancellation, restoration_errors)
            rendered_message = "\n".join(
                [str(message), *getattr(cancellation, "__notes__", [])]
            )
            return _report_operator_cancelled(self, rendered_message)

        try:
            selected = list(context.selected_objects) if context is not None else []
            if not selected:
                return _report_operator_cancelled(self, "No Object Selected.")
            if context.mode != "OBJECT":
                return _report_operator_cancelled(
                    self, "Select one or more objects in OBJECT mode."
                )

            for obj in selected:
                if obj is None:
                    continue
                mesh = obj.data if obj.type == "MESH" else None
                original_shape_keys = []
                if mesh is not None and mesh.shape_keys is not None:
                    original_shape_keys = [
                        [key_vertex.co.copy() for key_vertex in key_block.data]
                        for key_block in mesh.shape_keys.key_blocks
                    ]
                snapshots.append(
                    (
                        obj,
                        {
                            "matrix_world": obj.matrix_world.copy(),
                            "matrix_basis": obj.matrix_basis.copy(),
                            "matrix_parent_inverse": obj.matrix_parent_inverse.copy(),
                            "location": obj.location.copy(),
                            "rotation_mode": obj.rotation_mode,
                            "rotation_euler": obj.rotation_euler.copy(),
                            "rotation_quaternion": obj.rotation_quaternion.copy(),
                            "rotation_axis_angle": list(obj.rotation_axis_angle),
                            "scale": obj.scale.copy(),
                            "mesh": mesh,
                            "original_vertices": [
                                vertex.co.copy() for vertex in mesh.vertices
                            ]
                            if mesh is not None
                            else [],
                            "original_shape_keys": original_shape_keys,
                        },
                    )
                )

            message = "Applying object transforms."
            result = bpy.ops.object.transform_apply(
                location=self.loc, rotation=self.rot, scale=self.scale
            )
            if result is None:
                return restore_on_cancelled(
                    "Blender returned no result when applying transforms."
                )
            if not isinstance(result, (set, list, tuple, frozenset)):
                return restore_on_cancelled(
                    "Blender returned invalid result when applying transforms."
                )
            if "CANCELLED" in result or "FINISHED" not in result:
                return restore_on_cancelled("Blender refused to apply transforms.")
            self.report({"INFO"}, message)
        except BaseException as exception:  # noqa: BLE001 - preserve original
            restoration_errors = restore_transforms()
            _attach_restoration_errors(exception, restoration_errors)
            rendered_message = "\n".join(
                [str(exception), *getattr(exception, "__notes__", [])]
            )
            return _report_operator_cancelled(self, rendered_message)

        return {"FINISHED"}

    def invoke(self, context, event):
        return self.execute(context)


class BCRY_OT_feet_on_floor(bpy.types.Operator):
    """Places mesh on grid floor."""

    bl_label = "Feet on Floor"
    bl_idname = "bcry.feet_on_floor"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    z_offset: FloatProperty(
        name="Z Offset",
        default=0.0,
        step=0.1,
        precision=3,
        description="Z offset for center of object.",
    )

    def execute(self, context):
        try:
            if (
                context is None
                or not context.selected_objects
                or context.mode != "OBJECT"
            ):
                return _report_operator_cancelled(
                    self, "Select one or more objects in OBJECT mode."
                )

            selected_objects = list(context.selected_objects)
            view_layer = context.view_layer
            original_active = view_layer.objects.active if view_layer else None
            original_selected = list(context.selected_objects)
            original_mode = (
                original_active.mode if original_active is not None else "OBJECT"
            )
            scene = context.scene
            cursor = scene.cursor
            original_cursor_location = cursor.location.copy()
            original_cursor_rotation = cursor.rotation_euler.copy()
            original_cursor_matrix = (
                cursor.matrix.copy() if hasattr(cursor, "matrix") else None
            )

            object_states = {}
            for obj in selected_objects:
                if obj is None:
                    continue
                mesh_vertices = None
                if obj.type == "MESH" and obj.data is not None:
                    mesh_vertices = [vertex.co.copy() for vertex in obj.data.vertices]
                object_states[obj.name] = {
                    "matrix_local": obj.matrix_local.copy(),
                    "matrix_basis": obj.matrix_basis.copy(),
                    "matrix_world": obj.matrix_world.copy(),
                    "matrix_parent_inverse": obj.matrix_parent_inverse.copy(),
                    "location": obj.location.copy(),
                    "rotation_mode": obj.rotation_mode,
                    "rotation_euler": obj.rotation_euler.copy(),
                    "rotation_quaternion": obj.rotation_quaternion.copy(),
                    "scale": obj.scale.copy(),
                    "mesh_vertices": mesh_vertices,
                }

            try:
                for obj in selected_objects:
                    if obj is None:
                        continue
                    ctx = utils.override(obj, active=True, selected=True)
                    # Blender 5.2 context.temp_override.
                    with context.temp_override(**ctx):
                        _require_blender_success(
                            bpy.ops.object.origin_set(
                                type="ORIGIN_GEOMETRY", center="BOUNDS"
                            ),
                            f"Could not set origin for {obj.name!r}.",
                        )
                        _require_blender_success(
                            bpy.ops.view3d.snap_cursor_to_selected(),
                            f"Could not snap cursor to {obj.name!r}.",
                        )
                        x, y, z = scene.cursor.location
                        z = obj.location.z - obj.dimensions.z / 2 - self.z_offset
                        scene.cursor.location = mathutils.Vector((x, y, z))
                        _require_blender_success(
                            bpy.ops.object.origin_set(type="ORIGIN_CURSOR"),
                            f"Could not move origin for {obj.name!r}.",
                        )
                        scene.cursor.location = mathutils.Vector((0, 0, 0))
                        _require_blender_success(
                            bpy.ops.view3d.snap_selected_to_cursor(),
                            f"Could not snap {obj.name!r} to cursor.",
                        )
            except BaseException as original_exception:
                restoration_errors = []
                for name, saved in object_states.items():
                    obj = bpy.data.objects.get(name)
                    if obj is None:
                        continue

                    def restore_object(obj=obj, saved=saved):
                        obj.rotation_mode = saved["rotation_mode"]
                        obj.matrix_parent_inverse = saved["matrix_parent_inverse"]
                        obj.matrix_basis = saved["matrix_basis"]
                        if saved["mesh_vertices"] is not None and obj.data is not None:
                            for vertex, coordinate in zip(
                                obj.data.vertices, saved["mesh_vertices"]
                            ):
                                vertex.co = coordinate
                            obj.data.update()

                    _restore_step(
                        f"object {name!r} transforms + mesh",
                        restore_object,
                        restoration_errors,
                    )
                for label, restoration_error in restoration_errors:
                    try:
                        original_exception.add_note(
                            f"Restoration failed for {label}: "
                            f"{type(restoration_error).__name__}: {restoration_error}"
                        )
                    except Exception:  # noqa: BLE001,S110 - preserve original
                        pass
                raise
            finally:
                cursor.location = original_cursor_location
                if hasattr(cursor, "rotation_euler"):
                    cursor.rotation_euler = original_cursor_rotation
                if original_cursor_matrix is not None and hasattr(cursor, "matrix"):
                    try:
                        cursor.matrix = original_cursor_matrix
                    except (RuntimeError, ValueError, TypeError, AttributeError):
                        pass
                _restore_object_selection(context, original_selected, original_active)
                if original_mode != "OBJECT" and original_active is not None:
                    bpy.ops.object.mode_set(mode=original_mode)
        except (
            RuntimeError,
            ValueError,
            TypeError,
            AttributeError,
            KeyError,
            IndexError,
            OSError,
            OverflowError,
        ) as exception:
            return _report_operator_cancelled(self, exception)

        return {"FINISHED"}

    def invoke(self, context, event):
        return self.execute(context)


class BCRY_OT_generate_lods(bpy.types.Operator):
    """Generate LOD meshes for selected object."""

    bl_label = "Generate LOD Meshes"
    bl_idname = "bcry.generate_lod_meshes"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    lod_count: IntProperty(
        name="LOD Count",
        default=2,
        min=1,
        max=5,
        step=1,
        description="LOD count to generate.",
    )

    decimate_ratio: FloatProperty(
        name="Decimate Ratio",
        default=0.5,
        min=0.001,
        max=1.000,
        precision=3,
        step=0.1,
        description="Decimate ratio for LODs.",
    )

    view_offset: FloatProperty(
        name="View Offset",
        default=1.5,
        precision=3,
        description="View offset in scene.",
    )

    def draw(self, context):
        layout = self.layout
        col = layout.column()
        col.prop(self, "lod_count")
        col.prop(self, "decimate_ratio")
        col = layout.column()
        col.prop(self, "view_offset")
        col.separator()

    def execute(self, context):
        object_ = context.active_object
        if object_ is None or object_.type != "MESH" or object_.mode != "OBJECT":
            self.report({"ERROR"}, "Select a mesh in OBJECT mode.")
            return {"CANCELLED"}

        ALLOWED_NODE_TYPES = ("cgf", "cga", "skin")
        if not any(
            utils.is_export_node(collection)
            and utils.get_node_type(collection) in ALLOWED_NODE_TYPES
            for collection in object_.users_collection
        ):
            self.report({"ERROR"}, "Mesh must be in a CGF/CGA/SKIN CryExportNode.")
            return {"CANCELLED"}

        base_name = object_.name
        if utils.is_lod_geometry(object_):
            self.report({"ERROR"}, "Generate LODs from the base mesh, not a LOD.")
            return {"CANCELLED"}

        generated_names = [
            f"{base_name}_LOD{index}" for index in range(1, self.lod_count + 1)
        ]
        collisions = [
            name
            for name in generated_names
            if name in bpy.data.objects or name in bpy.data.meshes
        ]
        if collisions:
            self.report({"ERROR"}, f"LOD name collision: {', '.join(collisions)}")
            return {"CANCELLED"}

        original_selected = list(context.selected_objects)
        original_active = context.view_layer.objects.active
        original_location = object_.location.copy()
        source_collections = list(object_.users_collection) or [
            context.scene.collection
        ]
        created = []

        try:
            for index in range(1, self.lod_count + 1):
                lod_name = generated_names[index - 1]
                lod = object_.copy()
                lod.data = object_.data.copy()
                lod.name = lod_name
                lod.data.name = lod_name
                lod.location.x += self.view_offset * index
                lod.matrix_parent_inverse = object_.matrix_parent_inverse.copy()
                lod.parent = object_.parent
                for collection in source_collections:
                    collection.objects.link(lod)

                decimate = lod.modifiers.new(name="BCRY_LOD_DECIMATE", type="DECIMATE")
                # Every LOD is generated from base; per-LOD ratio is explicit.
                decimate.ratio = max(0.001, min(1.0, self.decimate_ratio**index))
                created.append(lod)
        except (
            RuntimeError,
            ValueError,
            TypeError,
            AttributeError,
            KeyError,
            IndexError,
            OSError,
            OverflowError,
        ) as original_exception:
            restoration_errors = []
            for lod_index, lod in enumerate(list(created)):

                def remove_created_lod(lod=lod):
                    data = lod.data
                    bpy.data.objects.remove(lod, do_unlink=True)
                    if data is not None and data.users == 0:
                        bpy.data.meshes.remove(data)

                _restore_step(
                    f"remove created LOD {lod_index}",
                    remove_created_lod,
                    restoration_errors,
                )
            _restore_step(
                "original object location",
                lambda: setattr(object_, "location", original_location),
                restoration_errors,
            )
            _restore_step(
                "original scene selection + active",
                lambda: _restore_object_selection(
                    context, original_selected, original_active
                ),
                restoration_errors,
            )
            for label, restoration_error in restoration_errors:
                try:
                    original_exception.add_note(
                        f"Restoration failed for {label}: "
                        f"{type(restoration_error).__name__}: {restoration_error}"
                    )
                except Exception:  # noqa: BLE001,S110 - preserve original
                    pass
            return _report_operator_cancelled(self, original_exception)

        _restore_object_selection(context, original_selected, original_active)
        return {"FINISHED"}

    def invoke(self, context, event):
        if (
            context.object is None
            or context.object.type != "MESH"
            or context.object.mode != "OBJECT"
        ):
            self.report({"ERROR"}, "Select a mesh in OBJECT mode.")
            return {"CANCELLED"}
        return context.window_manager.invoke_props_dialog(self)


def _mesh_scan_state(context, obj):
    mesh = obj.data
    return {
        "original_active": context.view_layer.objects.active
        if context.view_layer
        else None,
        "original_selected": list(context.selected_objects),
        "original_vertex_selection": [vert.select for vert in mesh.vertices],
        "original_edge_selection": [edge.select for edge in mesh.edges],
        "original_face_selection": [face.select for face in mesh.polygons],
        "original_mesh_select_mode": tuple(context.tool_settings.mesh_select_mode)
        if context.tool_settings
        else (True, False, False),
    }


def _restore_mesh_scan(context, obj, state):
    restoration_errors = []
    mesh = None

    def load_mesh():
        nonlocal mesh
        mesh = obj.data

    _restore_step("restore mesh data access", load_mesh, restoration_errors)

    def restore_vertex_selection():
        for vertex, selected in zip(mesh.vertices, state["original_vertex_selection"]):
            vertex.select = selected

    def restore_edge_selection():
        for edge, selected in zip(mesh.edges, state["original_edge_selection"]):
            edge.select = selected

    def restore_face_selection():
        for face, selected in zip(mesh.polygons, state["original_face_selection"]):
            face.select = selected

    def restore_scene_selection():
        if context.view_layer:
            for original_obj in context.selected_objects:
                original_obj.select_set(False)
            for original_obj in state["original_selected"]:
                if original_obj is not None:
                    original_obj.select_set(True)
            context.view_layer.objects.active = state["original_active"]

    _restore_step(
        "restore original vertex selection",
        restore_vertex_selection,
        restoration_errors,
    )
    _restore_step(
        "restore original edge selection", restore_edge_selection, restoration_errors
    )
    _restore_step(
        "restore original face selection", restore_face_selection, restoration_errors
    )
    _restore_step("restore mesh update", lambda: mesh.update(), restoration_errors)

    def restore_mesh_select_mode():
        if context.tool_settings:
            context.tool_settings.mesh_select_mode = state["original_mesh_select_mode"]

    _restore_step(
        "restore original mesh_select_mode",
        restore_mesh_select_mode,
        restoration_errors,
    )
    _restore_step(
        "restore scene selection + active", restore_scene_selection, restoration_errors
    )
    return restoration_errors


def _clear_mesh_vertex_selection(mesh):
    for vertex in mesh.vertices:
        vertex.select = False
    for edge in mesh.edges:
        edge.select = False
    for face in mesh.polygons:
        face.select = False


def _validate_mesh_scan_context(operator, context):
    try:
        active_object = context.active_object if context is not None else None
    except (
        RuntimeError,
        ValueError,
        TypeError,
        AttributeError,
        KeyError,
        IndexError,
        OSError,
    ) as exception:
        return _report_operator_cancelled(operator, exception)
    if active_object is None:
        return _report_operator_cancelled(operator, "No active object selected.")
    if active_object.type != "MESH":
        return _report_operator_cancelled(operator, "Select a mesh.")
    if active_object.data is None:
        return _report_operator_cancelled(operator, "Mesh has no data.")
    if context.mode != "OBJECT":
        return _report_operator_cancelled(operator, "Select a mesh in OBJECT mode.")
    return None


def _mesh_scan_exception(operator, context, obj, state, exception):
    restoration_errors = _restore_mesh_scan(context, obj, state)
    _attach_restoration_errors(exception, restoration_errors)
    return _report_operator_cancelled(operator, exception)


class BCRY_OT_find_degenerate_faces(bpy.types.Operator):
    """Select vertices belonging to degenerate (zero-area) faces."""

    bl_label = "Find Degenerate Faces"
    bl_idname = "bcry.find_degenerate_faces"

    area_epsilon = 0.000001

    def execute(self, context):
        invalid = _validate_mesh_scan_context(self, context)
        if invalid is not None:
            return invalid

        obj = context.active_object
        mesh = obj.data
        state = _mesh_scan_state(context, obj)
        try:
            _clear_mesh_vertex_selection(mesh)
            if context.tool_settings:
                context.tool_settings.mesh_select_mode = (True, False, False)
            bcPrint("Locating degenerate faces.")
            degenerate_count = 0

            for poly in mesh.polygons:
                if poly.area < self.area_epsilon:
                    bcPrint("Found a degenerate face.")
                    degenerate_count += 1
                    for vertex_index in poly.vertices:
                        bcPrint("Selecting face vertices.")
                        mesh.vertices[vertex_index].select = True
            mesh.update()

            if degenerate_count > 0:
                self.report({"WARNING"}, f"Found {degenerate_count} degenerate faces")
            else:
                self.report({"INFO"}, "No degenerate faces found")
        except (
            RuntimeError,
            ValueError,
            TypeError,
            AttributeError,
            KeyError,
            IndexError,
            OSError,
        ) as exception:
            return _mesh_scan_exception(self, context, obj, state, exception)

        return {"FINISHED"}

    def invoke(self, context, event):
        invalid = _validate_mesh_scan_context(self, context)
        if invalid is not None:
            return invalid
        return self.execute(context)


class BCRY_OT_find_multiface_lines(bpy.types.Operator):
    """Select vertices on edges shared by three or more faces."""

    bl_label = "Find Lines with 3+ Faces."
    bl_idname = "bcry.find_multiface_lines"

    def execute(self, context):
        invalid = _validate_mesh_scan_context(self, context)
        if invalid is not None:
            return invalid

        obj = context.active_object
        mesh = obj.data
        state = _mesh_scan_state(context, obj)
        try:
            _clear_mesh_vertex_selection(mesh)
            if context.tool_settings:
                context.tool_settings.mesh_select_mode = (True, False, False)
            bcPrint("Locating multi-face lines.")

            bm = bmesh.new()
            try:
                bm.from_mesh(mesh)
                multi_face_edges = [
                    edge for edge in bm.edges if len(edge.link_faces) > 2
                ]
                for edge in multi_face_edges:
                    bcPrint("Found a multi-face line")
                    for vert in edge.verts:
                        bcPrint("Selecting line vertices.")
                        mesh.vertices[vert.index].select = True
            finally:
                bm.free()
            mesh.update()

            if multi_face_edges:
                self.report(
                    {"WARNING"}, f"Found {len(multi_face_edges)} multi-face line(s)"
                )
            else:
                self.report({"INFO"}, "No multi-face lines found")
        except (
            RuntimeError,
            ValueError,
            TypeError,
            AttributeError,
            KeyError,
            IndexError,
            OSError,
        ) as exception:
            return _mesh_scan_exception(self, context, obj, state, exception)

        return {"FINISHED"}

    def invoke(self, context, event):
        invalid = _validate_mesh_scan_context(self, context)
        if invalid is not None:
            return invalid
        return self.execute(context)


class BCRY_OT_find_weightless(bpy.types.Operator):
    """Finds out unassigned vertices to any bone."""

    bl_label = "Find Weightless Vertices"
    bl_idname = "bcry.find_weightless"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    weight_epsilon = 0.0001
    message = ""
    vert_count = 0

    def execute(self, context):
        original_vert_count = self.vert_count
        original_message = self.message
        self.vert_count = 0

        object_ = context.active_object if context is not None else None
        if object_ is None or object_.type != "MESH" or object_.data is None:
            self.vert_count = original_vert_count
            self.message = original_message
            return _report_operator_cancelled(self, "Please select a mesh.")

        try:
            armature = utils.get_armature_for_object(object_)
        except (
            RuntimeError,
            ValueError,
            TypeError,
            AttributeError,
            KeyError,
            IndexError,
            OSError,
            OverflowError,
        ) as exception:
            self.vert_count = original_vert_count
            self.message = original_message
            return _report_operator_cancelled(self, exception)
        if armature is None:
            self.vert_count = original_vert_count
            self.message = original_message
            return _report_operator_cancelled(
                self, "Mesh has no parent or modifier Armature."
            )
        if armature.data is None:
            self.vert_count = original_vert_count
            self.message = original_message
            return _report_operator_cancelled(self, "Armature has no data.")

        try:
            original_mode = object_.mode
            original_active = context.view_layer.objects.active
            original_selected = list(context.selected_objects)
            original_vertex_selection = [vert.select for vert in object_.data.vertices]
            original_mesh_select_mode = (
                tuple(context.tool_settings.mesh_select_mode)
                if context.tool_settings
                else (True, False, False)
            )
            bone_names = {bone.name for bone in armature.data.bones}
            vertex_groups = list(object_.vertex_groups)
        except (
            RuntimeError,
            ValueError,
            TypeError,
            AttributeError,
            KeyError,
            IndexError,
            OSError,
            OverflowError,
        ) as exception:
            self.vert_count = original_vert_count
            self.message = original_message
            return _report_operator_cancelled(self, exception)

        try:
            if original_mode != "OBJECT":
                bpy.ops.object.mode_set(mode="OBJECT")
            if context.tool_settings:
                context.tool_settings.mesh_select_mode = (True, False, False)
            for obj in original_selected:
                if obj is not None:
                    obj.select_set(False)
            object_.select_set(True)
            context.view_layer.objects.active = object_

            for vertex in object_.data.vertices:
                vertex.select = False
                if not vertex.groups:
                    vertex.select = True
                    self.vert_count += 1
                    continue
                influence = 0.0
                for group in vertex.groups:
                    group_index = group.group
                    if not isinstance(group_index, int):
                        continue
                    if group_index < 0 or group_index >= len(vertex_groups):
                        continue
                    if not math.isfinite(group.weight) or group.weight <= 1e-12:
                        continue
                    if vertex_groups[group_index].name in bone_names:
                        influence += group.weight
                if influence < self.weight_epsilon:
                    vertex.select = True
                    self.vert_count += 1
            object_.data.update()
        except (
            RuntimeError,
            ValueError,
            TypeError,
            AttributeError,
            KeyError,
            IndexError,
            OSError,
            OverflowError,
        ) as exception:
            restoration_errors = []
            self.vert_count = original_vert_count
            self.message = original_message
            if object_.mode != "OBJECT":
                _restore_step(
                    "restore object mode",
                    lambda: bpy.ops.object.mode_set(mode="OBJECT"),
                    restoration_errors,
                )
            _restore_step(
                "restore original vertex selection",
                lambda: _restore_original_vertex_selection(
                    object_, original_vertex_selection
                ),
                restoration_errors,
            )
            _restore_step(
                "restore mesh update", object_.data.update, restoration_errors
            )
            if original_mode != "OBJECT":
                _restore_step(
                    "restore original mode",
                    lambda: bpy.ops.object.mode_set(mode=original_mode),
                    restoration_errors,
                )
            _restore_step(
                "restore object selection + active",
                lambda: _restore_object_selection(
                    context, original_selected, original_active
                ),
                restoration_errors,
            )
            if context.tool_settings:
                _restore_step(
                    "restore original mesh selection mode",
                    lambda: setattr(
                        context.tool_settings,
                        "mesh_select_mode",
                        original_mesh_select_mode,
                    ),
                    restoration_errors,
                )
            for label, restoration_error in restoration_errors:
                try:
                    exception.add_note(
                        f"Restoration failed for {label}: "
                        f"{type(restoration_error).__name__}: {restoration_error}"
                    )
                except Exception:  # noqa: BLE001,S110 - preserve original
                    pass
            return _report_operator_cancelled(self, exception)

        restoration_errors = []
        if original_mode != "OBJECT":
            _restore_step(
                "restore original mode",
                lambda: bpy.ops.object.mode_set(mode=original_mode),
                restoration_errors,
            )
        _restore_step(
            "restore object selection + active",
            lambda: _restore_object_selection(
                context, original_selected, original_active
            ),
            restoration_errors,
        )
        if context.tool_settings:
            _restore_step(
                "restore original mesh selection mode",
                lambda: setattr(
                    context.tool_settings,
                    "mesh_select_mode",
                    original_mesh_select_mode,
                ),
                restoration_errors,
            )
        if restoration_errors:
            _restore_step(
                "restore original vertex selection after scene failure",
                lambda: (
                    _restore_original_vertex_selection(
                        object_, original_vertex_selection
                    ),
                    object_.data.update(),
                ),
                restoration_errors,
            )
            label, restoration_error = restoration_errors[0]
            return _report_operator_cancelled(
                self,
                "Scene restoration failed for "
                f"{label}: {type(restoration_error).__name__}.",
            )

        if self.vert_count == 0:
            self.message = "Selected mesh has no weightless vertices."
        else:
            self.message = f"Selected mesh has {self.vert_count} weightless vertices."
        self.report({"INFO"}, self.message)
        return {"FINISHED"}

    def invoke(self, context, event):
        if context.object is None or context.object.type != "MESH":
            self.report({"ERROR"}, "Please select a mesh.")
            return {"CANCELLED"}
        if utils.get_armature_for_object(context.object) is None:
            self.report({"ERROR"}, "Mesh has no Armature.")
            return {"CANCELLED"}

        return context.window_manager.invoke_props_dialog(self)


class BCRY_OT_remove_all_weight(bpy.types.Operator):
    """Clear all weight information from selected mesh."""

    bl_label = "Remove All Weight from Selected Vertices"
    bl_idname = "bcry.remove_weight"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    def execute(self, context):
        try:
            object_ = context.active_object if context is not None else None
            if (
                object_ is None
                or object_.type != "MESH"
                or object_.mode != "EDIT"
                or object_.data is None
            ):
                return _report_operator_cancelled(
                    self, "Select mesh vertices in EDIT mode."
                )

            bmesh_ = bmesh.from_edit_mesh(object_.data)
            selected_vertices = [vert for vert in bmesh_.verts if vert.select]
            if not selected_vertices:
                return _report_operator_cancelled(self, "No vertices selected.")

            deform_layer = bmesh_.verts.layers.deform.active
            if deform_layer is None:
                bmesh.update_edit_mesh(object_.data)
                self.report(
                    {"INFO"},
                    f"Cleared weights on {len(selected_vertices)} vertex(es).",
                )
                return {"FINISHED"}

            original_weights = [
                [
                    (group_index, weight)
                    for group_index, weight in vert[deform_layer].items()
                ]
                for vert in bmesh_.verts
            ]
            try:
                for vert in selected_vertices:
                    vert[deform_layer].clear()
                bmesh.update_edit_mesh(object_.data)
            except BaseException as original_exception:
                restoration_errors = []
                for index, (vert, weights) in enumerate(
                    zip(bmesh_.verts, original_weights)
                ):

                    def restore_vertex(vert=vert, weights=weights):
                        vert[deform_layer].clear()
                        for group_index, weight in weights:
                            vert[deform_layer][group_index] = weight

                    _restore_step(
                        f"vertex {index} weights", restore_vertex, restoration_errors
                    )
                _restore_step(
                    "BMesh update after restore",
                    lambda: bmesh.update_edit_mesh(object_.data),
                    restoration_errors,
                )
                for label, restoration_error in restoration_errors:
                    try:
                        original_exception.add_note(
                            f"Restoration failed for {label}: "
                            f"{type(restoration_error).__name__}: {restoration_error}"
                        )
                    except Exception:  # noqa: BLE001,S110 - preserve original
                        pass
                raise

            self.report(
                {"INFO"}, f"Cleared weights on {len(selected_vertices)} vertex(es)."
            )
        except (
            RuntimeError,
            ValueError,
            TypeError,
            AttributeError,
            KeyError,
            IndexError,
            OSError,
            OverflowError,
        ) as exception:
            return _report_operator_cancelled(self, exception)

        return {"FINISHED"}

    def invoke(self, context, event):
        return self.execute(context)


def _restore_original_vertex_selection(obj, original_vertex_selection):
    for index, selected in enumerate(original_vertex_selection):
        if index < len(obj.data.vertices):
            obj.data.vertices[index].select = selected


def _require_blender_success(result, message):
    if result is None or not isinstance(result, (set, list, tuple, frozenset)):
        raise RuntimeError(message)
    if "CANCELLED" in result or "FINISHED" not in result:
        raise RuntimeError(message)


def _check_wrapper_result(operator, result, label):
    if result is None or not isinstance(result, (set, list, tuple, frozenset)):
        return _report_operator_cancelled(operator, f"{label} returned invalid result.")
    if "CANCELLED" in result or "FINISHED" not in result:
        return _report_operator_cancelled(operator, f"{label} was cancelled.")
    return {"FINISHED"}


def _restore_object_selection(context, original_selected, original_active):
    if context is None or context.view_layer is None:
        return
    for object_ in context.selected_objects:
        object_.select_set(False)
    for object_ in original_selected:
        if object_ is not None:
            object_.select_set(True)
    context.view_layer.objects.active = original_active


class BCRY_OT_find_no_uvs(bpy.types.Operator):
    """Find selectable meshes with no UV layers + restore scene on error."""

    bl_label = "Find All Objects with No UV's"
    bl_idname = "bcry.find_no_uvs"

    def execute(self, context):
        if context is None:
            return _report_operator_cancelled(self, "No context.")
        view_layer = context.view_layer
        original_active = view_layer.objects.active if view_layer else None
        original_selected = list(context.selected_objects)

        try:
            for object_ in bpy.data.objects:
                object_.select_set(False)

            found = 0
            for object_ in context.selectable_objects or []:
                if (
                    object_ is not None
                    and object_.type == "MESH"
                    and object_.data is not None
                    and not object_.data.uv_layers
                ):
                    object_.select_set(True)
                    found += 1

            if found:
                self.report({"WARNING"}, f"Found {found} object(s) with no UVs")
            else:
                self.report({"INFO"}, "No meshes without UVs found")
        except (
            RuntimeError,
            ValueError,
            TypeError,
            AttributeError,
            KeyError,
            IndexError,
            OSError,
        ) as exception:
            try:
                _restore_object_selection(context, original_selected, original_active)
            except (RuntimeError, ValueError, TypeError, AttributeError, OSError):
                pass
            return _report_operator_cancelled(self, exception)

        return {"FINISHED"}


class BCRY_OT_add_uv_texture(bpy.types.Operator):
    """Add UVs to all meshes without UVs + restore scene/context on failure."""

    bl_label = "Add UV's to Objects"
    bl_idname = "bcry.add_uv_texture"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    def execute(self, context):
        if context is None:
            return _report_operator_cancelled(self, "No context.")

        view_layer = context.view_layer
        original_active = view_layer.objects.active if view_layer else None
        original_selected = list(context.selected_objects)
        original_mode = (
            original_active.mode if original_active is not None else "OBJECT"
        )
        created_uv_layers = []
        created_count = 0
        try:
            if original_mode != "OBJECT":
                bpy.ops.object.mode_set(mode="OBJECT")

            for object_ in bpy.data.objects:
                if (
                    object_ is None
                    or object_.type != "MESH"
                    or object_.data is None
                    or object_.data.uv_layers
                ):
                    continue
                uv_layer = object_.data.uv_layers.new()
                if uv_layer is None:
                    raise RuntimeError(f"Could not add UV map to {object_.name!r}.")
                created_uv_layers.append((object_.data, uv_layer.name))
                created_count += 1
                message = f"Added UV map to {object_.name}"
                self.report({"INFO"}, message)
                bcPrint(message)

            if created_count == 0:
                self.report({"INFO"}, "No meshes without UVs found")
        except (
            RuntimeError,
            ValueError,
            TypeError,
            AttributeError,
            KeyError,
            IndexError,
            OSError,
        ) as exception:
            for mesh, layer_name in reversed(created_uv_layers):
                try:
                    uv_layer = mesh.uv_layers.get(layer_name)
                    if uv_layer is not None:
                        mesh.uv_layers.remove(uv_layer)
                except (RuntimeError, ValueError, TypeError, AttributeError, OSError):
                    pass
            try:
                _restore_object_selection(context, original_selected, original_active)
                if original_mode != "OBJECT" and original_active is not None:
                    bpy.ops.object.mode_set(mode=original_mode)
            except (RuntimeError, ValueError, TypeError, AttributeError, OSError):
                pass
            return _report_operator_cancelled(self, exception)
        else:
            _restore_object_selection(context, original_selected, original_active)
            if original_mode != "OBJECT" and original_active is not None:
                bpy.ops.object.mode_set(mode=original_mode)
            return {"FINISHED"}


class BCRY_OT_remove_unused_vertex_groups(bpy.types.Operator):
    """Remove vertex groups that have no non-zero weights assigned on any vertices."""

    bl_label = "Remove Unused Vertex Groups"
    bl_idname = "bcry.remove_unused_vertex_groups"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    def execute(self, context):
        object_ = context.active_object if context is not None else None
        if object_ is None or object_.type != "MESH" or object_.data is None:
            return _report_operator_cancelled(self, "Select a mesh object.")
        if object_.mode != "OBJECT" and object_.mode != "EDIT":
            return _report_operator_cancelled(
                self, "Select a mesh in OBJECT or EDIT mode."
            )

        original_active = (
            context.view_layer.objects.active if context.view_layer else None
        )
        original_selected = list(context.selected_objects)
        old_mode = object_.mode
        original_groups = []
        original_weights = []
        groups_snapshotted = False
        try:
            if old_mode != "OBJECT":
                bpy.ops.object.mode_set(mode="OBJECT")

            original_groups = [
                (group.name, getattr(group, "lock_weight", False))
                for group in object_.vertex_groups
            ]
            original_weights = [
                [(group.group, group.weight) for group in vertex.groups]
                for vertex in object_.data.vertices
            ]
            groups_snapshotted = True

            used_names = set()
            vertex_groups = list(object_.vertex_groups)
            for vertex in object_.data.vertices:
                for group in vertex.groups:
                    group_index = group.group
                    if not isinstance(group_index, int):
                        continue
                    if group_index < 0 or group_index >= len(vertex_groups):
                        continue
                    if not math.isfinite(group.weight) or abs(group.weight) <= 1e-12:
                        continue
                    used_names.add(vertex_groups[group_index].name)

            removed_count = 0
            for vertex_group in vertex_groups:
                if vertex_group.name in used_names:
                    continue
                if vertex_group.name in object_.vertex_groups:
                    object_.vertex_groups.remove(
                        object_.vertex_groups[vertex_group.name]
                    )
                    removed_count += 1

            self.report({"INFO"}, f"Removed {removed_count} unused vertex group(s).")
        except BaseException as exception:  # noqa: BLE001 - preserve original
            restoration_errors = []

            def restore_vertex_groups():
                for group in list(object_.vertex_groups):
                    object_.vertex_groups.remove(group)
                for name, locked in original_groups:
                    group = object_.vertex_groups.new(name=name)
                    group.lock_weight = locked
                for vertex, weights in zip(object_.data.vertices, original_weights):
                    for group_index, weight in weights:
                        if 0 <= group_index < len(original_groups):
                            group_name = original_groups[group_index][0]
                            object_.vertex_groups[group_name].add(
                                [vertex.index], weight, "REPLACE"
                            )

            if groups_snapshotted:
                _restore_step(
                    "vertex groups and weights",
                    restore_vertex_groups,
                    restoration_errors,
                )
            _restore_step(
                "scene selection + active",
                lambda: _restore_object_selection(
                    context, original_selected, original_active
                ),
                restoration_errors,
            )
            if old_mode != "OBJECT":
                _restore_step(
                    "original mode",
                    lambda: bpy.ops.object.mode_set(mode=old_mode),
                    restoration_errors,
                )
            for label, restoration_error in restoration_errors:
                try:
                    exception.add_note(
                        f"Restoration failed for {label}: "
                        f"{type(restoration_error).__name__}: {restoration_error}"
                    )
                except Exception:  # noqa: BLE001,S110 - preserve original
                    pass
            return _report_operator_cancelled(self, exception)
        else:
            _restore_object_selection(context, original_selected, original_active)
            if old_mode != "OBJECT":
                bpy.ops.object.mode_set(mode=old_mode)
            return {"FINISHED"}


# ------------------------------------------------------------------------------
# CryEngine Decal & FlowMap Tools
# ------------------------------------------------------------------------------


class BCRY_OT_create_decal(bpy.types.Operator):
    """Project and clip the active projector volume onto the selected target surface to create a geometrically clean mesh decal"""

    bl_label = "Create Decal"
    bl_idname = "bcry.create_decal"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    projection_anglecutoff: bpy.props.FloatProperty(
        name="Angle Cutoff",
        description="Discard faces slanted beyond this angle (in degrees)",
        default=90.0,
        min=0.0,
        max=90.0,
    )

    push_offset: bpy.props.FloatProperty(
        name="Push Offset",
        description="Distance to displace the decal mesh along its normals to prevent Z-fighting",
        default=0.002,
        min=0.0001,
        max=0.1,
        step=0.01,
        precision=4,
    )

    material_index: bpy.props.IntProperty(
        name="Material ID",
        description="Material slot index (Material ID) to assign to the decal's faces",
        default=1,
        min=1,
        max=65535,
    )

    def execute(self, context):
        """Compatibility wrapper around GeomDecal without UV reprojection."""
        if context is None:
            return _report_operator_cancelled(self, "No context.")

        projector = context.active_object
        if projector is None or projector.type != "MESH" or projector.data is None:
            return _report_operator_cancelled(
                self, "Active object must be a Mesh projector box (cube)."
            )

        selected_objs = [
            obj
            for obj in context.selected_objects
            if obj is not None and obj != projector
        ]
        if not selected_objs or any(obj.type != "MESH" for obj in selected_objs):
            return _report_operator_cancelled(
                self,
                "Select the target surface mesh object first, then select your projector box.",
            )

        target = selected_objs[0]
        if target.data is None:
            return _report_operator_cancelled(self, "Target mesh has no data.")

        try:
            result = bpy.ops.bcry.geom_decal(
                projection_anglecutoff=self.projection_anglecutoff,
                mesh_push=self.push_offset,
                mesh_matid=self.material_index,
                uv_reproject=False,
                output_name=f"Decal_{target.name}",
                node_pool_from_selection=False,
                use_projection_size=False,
            )
        except (
            RuntimeError,
            ValueError,
            TypeError,
            AttributeError,
            KeyError,
            IndexError,
            OSError,
            OverflowError,
        ) as exception:
            return _report_operator_cancelled(self, exception)

        return _check_wrapper_result(self, result, "Create Decal")

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)


class BCRY_OT_flow_paint(bpy.types.Operator):
    """Compatibility wrapper around FlowPaint with original BCRY output."""

    bl_label = "Flow Paint Tool"
    bl_idname = "bcry.flow_paint"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    brush_size: bpy.props.FloatProperty(
        name="Brush Size", default=0.2, min=0.01, max=5.0
    )
    brush_strength: bpy.props.FloatProperty(
        name="Strength", default=0.5, min=0.01, max=1.0
    )

    def execute(self, context):
        active_object = context.active_object if context is not None else None
        if active_object is None or active_object.type != "MESH":
            return _report_operator_cancelled(self, "Please select a mesh object.")

        try:
            # The full operator is modal and has no EXEC path, so invoke it.
            result = bpy.ops.bcry.flow_paint_full(
                "INVOKE_DEFAULT",
                brush_size=self.brush_size,
                brush_strength=self.brush_strength,
                falloff="CONSTANT",
                display_length=0.0,
                overlay_opacity=1.0,
                mirror_x=False,
                mirror_y=False,
                mirror_z=False,
                legacy_mode=True,
            )
        except (
            RuntimeError,
            ValueError,
            TypeError,
            AttributeError,
            KeyError,
            IndexError,
            OSError,
            OverflowError,
        ) as exception:
            return _report_operator_cancelled(self, exception)

        return _check_wrapper_result(self, result, "Flow paint")

    def invoke(self, context, event):
        return self.execute(context)


class BCRY_OT_bake_abnormals(bpy.types.Operator):
    """Assign selected faces to a Crytek Abnormal Group (hard-surface normals)"""

    bl_label = "Assign Abnormal Group"
    bl_idname = "bcry.assign_abnormal_group"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    group_type: EnumProperty(
        name="Abnormal Group",
        items=(
            ("1", "Group 1 (Value: 0.1)", "First hard-surface smoothing group"),
            ("2", "Group 2 (Value: 0.2)", "Second hard-surface smoothing group"),
            ("3", "Group 3 (Value: 0.3)", "Third hard-surface smoothing group"),
            ("4", "Group 4 (Value: 1.0 - Clear)", "Default / Cleared smoothing group"),
        ),
        default="4",
    )

    def execute(self, context):
        """Compatibility wrapper around the full Abnormals operator."""
        active_object = context.active_object if context is not None else None
        if active_object is None or active_object.type != "MESH":
            return _report_operator_cancelled(self, "Select a mesh object.")

        try:
            result = bpy.ops.bcry.abnormals(
                group_type=self.group_type,
                save_to="VERTEX_COLOR",
                load_from="NONE",
                save_auto=False,
                load_auto=False,
                clear_smoothing=False,
                auto_chamfer=False,
                show_normals=False,
            )
        except (
            RuntimeError,
            ValueError,
            TypeError,
            AttributeError,
            KeyError,
            IndexError,
            OSError,
            OverflowError,
        ) as exception:
            return _report_operator_cancelled(self, exception)

        return _check_wrapper_result(self, result, "Abnormals")


# Expose classes to operators/__init__.py dynamically
classes = (
    BCRY_OT_apply_transforms,
    BCRY_OT_feet_on_floor,
    BCRY_OT_generate_lods,
    BCRY_OT_find_degenerate_faces,
    BCRY_OT_find_multiface_lines,
    BCRY_OT_find_weightless,
    BCRY_OT_remove_all_weight,
    BCRY_OT_find_no_uvs,
    BCRY_OT_add_uv_texture,
    BCRY_OT_remove_unused_vertex_groups,
    BCRY_OT_create_decal,
    BCRY_OT_flow_paint,
    BCRY_OT_bake_abnormals,
)
