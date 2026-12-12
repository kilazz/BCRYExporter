# ------------------------------------------------------------------------------
# Name:        operators/max_plugin_tools/geom_decal.py
# Purpose:     Blender port of CryEngine MaxPluginTools GeomDecal
# ------------------------------------------------------------------------------
import math
from typing import ClassVar

import bmesh
import bpy
from bpy.props import (
    BoolProperty,
    FloatProperty,
    FloatVectorProperty,
    IntProperty,
    StringProperty,
)
from mathutils import Matrix, Vector


def _apply_modifier(obj, name):
    with bpy.context.temp_override(
        object=obj,
        active_object=obj,
        selected_objects=[obj],
        selected_editable_objects=[obj],
    ):
        result = bpy.ops.object.modifier_apply(modifier=name)
    if "FINISHED" not in result:
        raise RuntimeError(f"Could not apply modifier '{name}' to '{obj.name}'.")


def _create_temp_projector(projector, projection_size):
    """Create a temporary cube projector with explicit Max-style size."""
    location, rotation, _scale = projector.matrix_world.decompose()
    matrix = Matrix.LocRotScale(location, rotation, Vector(projection_size))
    temp_mesh = bpy.data.meshes.new("GeomDecal_TempProjectorMesh")
    bm = bmesh.new()
    try:
        bmesh.ops.create_cube(bm, size=1.0)
        bm.to_mesh(temp_mesh)
    finally:
        bm.free()
    temp_mesh.update()
    temp_obj = bpy.data.objects.new("GeomDecal_TempProjector", temp_mesh)
    bpy.context.collection.objects.link(temp_obj)
    temp_obj.matrix_world = matrix
    temp_obj.hide_viewport = True
    temp_obj.hide_render = True
    return temp_obj


def _projector_bounds(projector):
    if projector.data.vertices:
        minimum = Vector(
            (
                min(vertex.co.x for vertex in projector.data.vertices),
                min(vertex.co.y for vertex in projector.data.vertices),
                min(vertex.co.z for vertex in projector.data.vertices),
            )
        )
        maximum = Vector(
            (
                max(vertex.co.x for vertex in projector.data.vertices),
                max(vertex.co.y for vertex in projector.data.vertices),
                max(vertex.co.z for vertex in projector.data.vertices),
            )
        )
    else:
        minimum = Vector((-0.5, -0.5, -0.5))
        maximum = Vector((0.5, 0.5, 0.5))
    return minimum, maximum


def _filter_by_angle(obj, projector, angle_cutoff):
    proj_z_world = projector.matrix_world.to_3x3() @ Vector((0.0, 0.0, 1.0))
    if proj_z_world.length > 0.000001:
        proj_z_world.normalize()
    else:
        proj_z_world = Vector((0.0, 0.0, 1.0))
    cos_cutoff = math.cos(math.radians(max(0.0, min(90.0, angle_cutoff))))
    # Normals transform with the inverse transpose, not with the matrix itself.
    obj_normal_3x3 = obj.matrix_world.inverted_safe().transposed().to_3x3()

    bm = bmesh.new()
    try:
        bm.from_mesh(obj.data)
        faces_to_delete = []
        for face in bm.faces:
            face_normal_world = (obj_normal_3x3 @ face.normal).normalized()
            if face_normal_world.dot(proj_z_world) < cos_cutoff:
                faces_to_delete.append(face)
        if faces_to_delete:
            bmesh.ops.delete(bm, geom=faces_to_delete, context="FACES")
            bm.to_mesh(obj.data)
            obj.data.update()
    finally:
        bm.free()


def _reproject_uvs(obj, target, projector, tiling, offset):
    mesh = obj.data
    if not mesh.vertices:
        return
    if not mesh.uv_layers:
        mesh.uv_layers.new(name="UVMap")
    uv_layer = mesh.uv_layers.active or mesh.uv_layers[0]

    target_world = target.matrix_world
    projector_inv = projector.matrix_world.inverted()
    proj_min, proj_max = _projector_bounds(projector)
    size_x = max(0.000001, proj_max.x - proj_min.x)
    size_y = max(0.000001, proj_max.y - proj_min.y)
    tiling_u, tiling_v = tiling
    offset_u, offset_v = offset

    for poly in mesh.polygons:
        for loop_index in poly.loop_indices:
            if loop_index >= len(uv_layer.data):
                continue
            vertex_index = mesh.loops[loop_index].vertex_index
            output_local = mesh.vertices[vertex_index].co
            output_world = target_world @ output_local
            projector_local = projector_inv @ output_world
            u = (projector_local.x - proj_min.x) / size_x * tiling_u + offset_u
            v = (projector_local.y - proj_min.y) / size_y * tiling_v + offset_v
            uv_layer.data[loop_index].uv = (u, v)
    mesh.update()


def _copy_uv_values(source_mesh, output_mesh, output_layer):
    """Copy per-loop UVs from source to output where loop counts match.

    After a Boolean the loop counts usually differ, so this only seeds the
    layer when counts match exactly; otherwise the layer stays zero-filled
    but present under the source name.
    """
    source_layer = source_mesh.uv_layers.active
    if source_layer is None and source_mesh.uv_layers:
        source_layer = source_mesh.uv_layers[0]
    if source_layer is None:
        return
    if len(source_layer.data) != len(output_layer.data):
        return
    for source_data, output_data in zip(source_layer.data, output_layer.data):
        output_data.uv = tuple(source_data.uv)


class BCRY_OT_geom_decal(bpy.types.Operator):
    """Create projected GeomDecal mesh with UV reprojection and projection controls."""

    bl_label = "GeomDecal"
    bl_idname = "bcry.geom_decal"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    projection_anglecutoff: FloatProperty(
        name="Angle Cutoff", default=90.0, min=0.0, max=90.0
    )
    projection_size: FloatVectorProperty(
        name="Projection Size",
        size=3,
        default=(1.0, 1.0, 1.0),
        min=0.0001,
        max=999999.0,
        subtype="XYZ",
    )
    use_projection_size: BoolProperty(
        name="Use Projection Size",
        default=False,
        description="Create a temporary projector using Projection Size instead of active projector scale",
    )
    node_pool_from_selection: BoolProperty(
        name="Project On All Selected Targets", default=False
    )
    uv_reproject: BoolProperty(
        name="UV Reproject",
        default=True,
        description="Make planar UVs in projection space",
    )
    uv_tiling: FloatVectorProperty(
        name="UV Tiling", size=2, default=(1.0, 1.0), min=0.0, max=1000.0
    )
    uv_offset: FloatVectorProperty(
        name="UV Offset", size=2, default=(0.0, 0.0), min=-9999.0, max=9999.0
    )
    mesh_push: FloatProperty(name="Push", default=0.002, min=0.0, max=1000.0)
    mesh_matid: IntProperty(name="Material ID", default=1, min=1, max=65535)
    output_name: StringProperty(name="Output Name", default="GeomDecal")

    def execute(self, context):
        if context.mode != "OBJECT":
            self.report(
                {"ERROR"}, "Select target mesh first, then projector, in OBJECT mode."
            )
            return {"CANCELLED"}

        projector = context.active_object
        if projector is None or projector.type != "MESH":
            self.report({"ERROR"}, "Active object must be a mesh projector box/cube.")
            return {"CANCELLED"}

        targets = [
            obj
            for obj in context.selected_objects
            if obj.type == "MESH" and obj != projector
        ]
        if not targets:
            self.report(
                {"ERROR"}, "Select target surface mesh object first, then projector."
            )
            return {"CANCELLED"}
        if not self.node_pool_from_selection:
            targets = targets[:1]

        temp_projector = None
        projection_obj = projector
        if self.use_projection_size:
            temp_projector = _create_temp_projector(projector, self.projection_size)
            projection_obj = temp_projector

        original_hide = (projector.hide_viewport, projector.hide_render)
        original_selected = list(context.selected_objects)
        original_active = context.view_layer.objects.active
        outputs = []
        try:
            projector.hide_viewport = True
            projector.hide_render = True
            for target in targets:
                output_mesh = target.data.copy()
                output_obj = bpy.data.objects.new(
                    self.output_name + "_" + target.name
                    if len(targets) > 1
                    else self.output_name,
                    output_mesh,
                )
                output_obj.matrix_world = target.matrix_world.copy()
                output_obj.parent = target
                output_obj.matrix_parent_inverse = target.matrix_world.inverted()
                target_collection = (
                    target.users_collection[0]
                    if target.users_collection
                    else context.collection
                )
                target_collection.objects.link(output_obj)
                outputs.append(output_obj)

                bool_mod = output_obj.modifiers.new(
                    name="GeomDecal_Boolean", type="BOOLEAN"
                )
                bool_mod.operation = "INTERSECT"
                bool_mod.object = projection_obj
                bool_mod.solver = "EXACT"
                _apply_modifier(output_obj, bool_mod.name)
                if not output_mesh.polygons:
                    raise RuntimeError(
                        f"Boolean projection produced no geometry for '{target.name}'."
                    )

                _filter_by_angle(
                    output_obj, projection_obj, self.projection_anglecutoff
                )

                if self.mesh_push > 0.0:
                    displace_mod = output_obj.modifiers.new(
                        name="GeomDecal_Push", type="DISPLACE"
                    )
                    displace_mod.strength = float(self.mesh_push)
                    displace_mod.direction = "NORMAL"
                    _apply_modifier(output_obj, displace_mod.name)

                output_mesh.materials.clear()
                for material in target.data.materials:
                    output_mesh.materials.append(material)
                if output_mesh.materials:
                    material_index = max(
                        0, min(self.mesh_matid - 1, len(output_mesh.materials) - 1)
                    )
                    for face in output_mesh.polygons:
                        face.material_index = material_index

                # Boolean intersection may drop UV topology; if the target
                # had a UV layer, keep a layer under the same name so the
                # output is not silently UV-less when reproject is off.
                if (
                    not self.uv_reproject
                    and target.data.uv_layers
                    and not output_mesh.uv_layers
                ):
                    active_layer = target.data.uv_layers.active
                    if active_layer is not None:
                        source_layer_name = active_layer.name
                    else:
                        source_layer_name = target.data.uv_layers[0].name
                    copied_layer = output_mesh.uv_layers.new(name=source_layer_name)
                    _copy_uv_values(target.data, output_mesh, copied_layer)

                if self.uv_reproject:
                    _reproject_uvs(
                        output_obj,
                        target,
                        projection_obj,
                        self.uv_tiling,
                        self.uv_offset,
                    )
                output_mesh.update()
        except BaseException:
            for output_obj in outputs:
                output_mesh = output_obj.data
                bpy.data.objects.remove(output_obj, do_unlink=True)
                if output_mesh.users == 0:
                    bpy.data.meshes.remove(output_mesh)
            projector.hide_viewport, projector.hide_render = original_hide
            for selected in context.selected_objects:
                selected.select_set(False)
            for selected in original_selected:
                if selected.name in bpy.data.objects:
                    selected.select_set(True)
            if original_active is not None:
                context.view_layer.objects.active = original_active
            raise
        finally:
            projector.hide_viewport, projector.hide_render = original_hide
            if temp_projector is not None:
                temp_mesh = temp_projector.data
                bpy.data.objects.remove(temp_projector, do_unlink=True)
                if temp_mesh.users == 0:
                    bpy.data.meshes.remove(temp_mesh)

        for obj in list(context.selected_objects):
            obj.select_set(False)
        for output_obj in outputs:
            output_obj.select_set(True)
        if outputs:
            context.view_layer.objects.active = outputs[0]
        self.report({"INFO"}, f"Created {len(outputs)} GeomDecal output mesh(es).")
        return {"FINISHED"}


classes = (BCRY_OT_geom_decal,)
