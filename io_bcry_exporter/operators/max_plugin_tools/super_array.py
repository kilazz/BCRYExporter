# ------------------------------------------------------------------------------
# Name:        operators/max_plugin_tools/super_array.py
# Purpose:     Blender port of CryEngine MaxPluginTools SuperArray
# ------------------------------------------------------------------------------
import math
import random
from typing import ClassVar

import bpy
from bpy.props import (
    BoolProperty,
    BoolVectorProperty,
    EnumProperty,
    FloatProperty,
    FloatVectorProperty,
    IntProperty,
    StringProperty,
)
from mathutils import Euler, Matrix, Vector

from ...utils.mesh_attributes import set_active_color

SAFETY_MAX_COPIES = 100


def _random_axis_value(rng, minimum, maximum, positive, negative, distribution, axis):
    rand_float = rng.random()
    invert = rng.getrandbits(1) == 0
    if not positive[axis] and not negative[axis]:
        return 0.0
    low = minimum[axis]
    high = maximum[axis]
    if not all(math.isfinite(value) for value in (low, high, distribution)):
        return 0.0
    if distribution <= 0.0:
        return 0.0
    if low > high:
        low, high = high, low
    value = (rand_float**distribution) * (high - low) + low
    if (negative[axis] and not positive[axis]) or (
        positive[axis] and negative[axis] and invert
    ):
        value *= -1.0
    return value


def _random_rotation(rng, props):
    values = []
    for axis in range(3):
        values.append(
            _random_axis_value(
                rng,
                props["rotation_min"],
                props["rotation_max"],
                props["rotation_positive"],
                props["rotation_negative"],
                props["rotation_distribution"],
                axis,
            )
        )
    return Vector(values)


def _random_offset(rng, props):
    values = []
    for axis in range(3):
        values.append(
            _random_axis_value(
                rng,
                props["offset_min"],
                props["offset_max"],
                props["offset_positive"],
                props["offset_negative"],
                props["offset_distribution"],
                axis,
            )
        )
    return Vector(values)


def _random_scale(scale_rng, flip_rng, props):
    distribution = float(props["scale_distribution"])
    bounds = (*props["scale_min"], *props["scale_max"])
    if distribution <= 0.0 or not all(math.isfinite(value) for value in bounds):
        return Vector((1.0, 1.0, 1.0))
    if not math.isfinite(distribution):
        return Vector((1.0, 1.0, 1.0))

    output = []
    for axis in range(3):
        low = float(props["scale_min"][axis])
        high = float(props["scale_max"][axis])
        if low > high:
            low, high = high, low
        rand_float = scale_rng.random()
        value = (rand_float**distribution) * (high - low) + low
        output.append(value)

    # Max calls flip random for all axes before checking user checkboxes.
    flip_random = [flip_rng.getrandbits(1) == 0 for _ in range(3)]
    if flip_random[0] and props["flip_x"]:
        output[0] *= -1.0
    if flip_random[1] and props["flip_y"]:
        output[1] *= -1.0
    if flip_random[2] and props["flip_z"]:
        output[2] *= -1.0
    return Vector(output)


def _source_color_value(mesh, poly, attr, loop_slot, vert_index):
    if attr is None or not len(poly.loop_indices):
        return (1.0, 1.0, 1.0, 1.0)
    source_loop = poly.loop_indices[loop_slot]
    index = vert_index if attr.domain == "POINT" else source_loop
    if index >= len(attr.data):
        return (1.0, 1.0, 1.0, 1.0)
    return tuple(attr.data[index].color)


class BCRY_OT_super_array(bpy.types.Operator):
    """Generate a randomized SuperArray from one mesh or a selected mesh pool."""

    bl_label = "SuperArray"
    bl_idname = "bcry.super_array"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    copy_type: EnumProperty(
        name="Copies",
        items=(
            ("DISTANCE", "Distance", "Create copies to a total distance"),
            ("COUNT", "Count", "Create a fixed number of copies"),
        ),
        default="COUNT",
    )
    copy_distance: FloatProperty(name="Distance", default=100.0, min=0.0, max=999999.0)
    copy_distance_exact: BoolProperty(
        name="Exact",
        default=False,
        description="Scale generated output to exact total span along Copy Direction",
    )
    copy_count: IntProperty(name="Count", default=10, min=1, max=SAFETY_MAX_COPIES)
    copy_direction: EnumProperty(
        name="Direction",
        items=(("X", "X", ""), ("Y", "Y", ""), ("Z", "Z", "")),
        default="X",
    )
    spacing_type: EnumProperty(
        name="Spacing",
        items=(("BOUNDS", "By Bound", ""), ("PIVOT", "By Pivot", "")),
        default="BOUNDS",
    )
    spacing_pivot: FloatProperty(
        name="Pivot Spacing", default=10.0, min=0.0001, max=999999.0
    )
    spacing_bounds: FloatProperty(
        name="Bounds Spacing", default=0.0, min=-999.0, max=999999.0
    )
    node_pool_from_selection: BoolProperty(
        name="Mesh Pool From Selection", default=True
    )
    pool_seed: IntProperty(name="Pool Seed", default=1, min=0)
    master_seed: IntProperty(name="Master Seed", default=1, min=0)

    base_rotation: FloatVectorProperty(
        name="Base Rotation",
        size=3,
        default=(0.0, 0.0, 0.0),
        min=-360.0,
        max=360.0,
        subtype="EULER",
    )
    incremental_rotation: FloatVectorProperty(
        name="Incremental Rotation",
        size=3,
        default=(0.0, 0.0, 0.0),
        min=-360.0,
        max=360.0,
        subtype="EULER",
    )
    random_rotation_min: FloatVectorProperty(
        name="Random Rotation Min",
        size=3,
        default=(0.0, 0.0, 0.0),
        min=0.0,
        max=360.0,
        subtype="EULER",
    )
    random_rotation_max: FloatVectorProperty(
        name="Random Rotation Max",
        size=3,
        default=(0.0, 0.0, 0.0),
        min=0.0,
        max=360.0,
        subtype="EULER",
    )
    random_rotation_positive: BoolVectorProperty(
        name="Positive", size=3, default=(True, True, True)
    )
    random_rotation_negative: BoolVectorProperty(
        name="Negative", size=3, default=(True, True, True)
    )
    random_rotation_distribution: FloatProperty(
        name="Random Rotation Distribution", default=1.0, min=0.01, max=100.0
    )
    random_rotation_seed: IntProperty(name="Random Rotation Seed", default=1, min=0)

    random_scale_min: FloatVectorProperty(
        name="Random Scale Min", size=3, default=(1.0, 1.0, 1.0), min=0.0, max=100.0
    )
    random_scale_max: FloatVectorProperty(
        name="Random Scale Max", size=3, default=(1.0, 1.0, 1.0), min=0.0, max=100.0
    )
    random_scale_distribution: FloatProperty(
        name="Random Scale Distribution", default=1.0, min=0.01, max=100.0
    )
    random_scale_seed: IntProperty(name="Random Scale Seed", default=1, min=0)
    random_flip_x: BoolProperty(name="Flip X", default=False)
    random_flip_y: BoolProperty(name="Flip Y", default=False)
    random_flip_z: BoolProperty(name="Flip Z", default=False)
    random_flip_seed: IntProperty(name="Random Flip Seed", default=1, min=0)

    random_offset_min: FloatVectorProperty(
        name="Random Offset Min",
        size=3,
        default=(0.0, 0.0, 0.0),
        min=0.0,
        max=9999.0,
        subtype="TRANSLATION",
    )
    random_offset_max: FloatVectorProperty(
        name="Random Offset Max",
        size=3,
        default=(0.0, 0.0, 0.0),
        min=0.0,
        max=9999.0,
        subtype="TRANSLATION",
    )
    random_offset_positive: BoolVectorProperty(
        name="Positive", size=3, default=(True, True, True)
    )
    random_offset_negative: BoolVectorProperty(
        name="Negative", size=3, default=(True, True, True)
    )
    random_offset_distribution: FloatProperty(
        name="Random Offset Distribution", default=1.0, min=0.01, max=100.0
    )
    random_offset_seed: IntProperty(name="Random Offset Seed", default=1, min=0)

    output_name: StringProperty(name="Output Name", default="SuperArray")

    def execute(self, context):
        if context.mode != "OBJECT":
            self.report({"ERROR"}, "Select one or more meshes in OBJECT mode.")
            return {"CANCELLED"}

        if self.copy_type == "DISTANCE" and self.copy_distance <= 0.0:
            self.report({"ERROR"}, "Copy distance must be greater than zero.")
            return {"CANCELLED"}

        active = context.active_object
        selected_pool = [obj for obj in context.selected_objects if obj.type == "MESH"]
        if not selected_pool:
            if active is not None and active.type == "MESH":
                selected_pool = [active]
            else:
                self.report({"ERROR"}, "Select at least one mesh.")
                return {"CANCELLED"}
        if active in selected_pool:
            selected_pool.remove(active)
            selected_pool.insert(0, active)
        if not self.node_pool_from_selection:
            selected_pool = [selected_pool[0]]

        depsgraph = context.evaluated_depsgraph_get()
        pool_meshes = []
        for source in selected_pool:
            source.data.update()
            mesh_data = source.data
            if source.modifiers or (mesh_data.shape_keys is not None):
                evaluated = source.evaluated_get(depsgraph)
                if evaluated is not None and evaluated.type == "MESH":
                    mesh_data = evaluated.data
            pool_meshes.append(mesh_data)
        source0 = selected_pool[0]

        master_random = random.Random(int(self.master_seed))
        pool_random = random.Random(int(self.pool_seed) + master_random.getrandbits(32))
        rotation_random = random.Random(
            int(self.random_rotation_seed) + master_random.getrandbits(32)
        )
        scale_random = random.Random(
            int(self.random_scale_seed) + master_random.getrandbits(32)
        )
        flip_random = random.Random(
            int(self.random_flip_seed) + master_random.getrandbits(32)
        )
        offset_random = random.Random(
            int(self.random_offset_seed) + master_random.getrandbits(32)
        )

        props = {
            "offset_min": tuple(self.random_offset_min),
            "offset_max": tuple(self.random_offset_max),
            "offset_positive": tuple(self.random_offset_positive),
            "offset_negative": tuple(self.random_offset_negative),
            "offset_distribution": float(self.random_offset_distribution),
            "rotation_min": tuple(math.radians(v) for v in self.random_rotation_min),
            "rotation_max": tuple(math.radians(v) for v in self.random_rotation_max),
            "rotation_positive": tuple(self.random_rotation_positive),
            "rotation_negative": tuple(self.random_rotation_negative),
            "rotation_distribution": float(self.random_rotation_distribution),
            "scale_min": tuple(self.random_scale_min),
            "scale_max": tuple(self.random_scale_max),
            "scale_distribution": float(self.random_scale_distribution),
            "flip_x": bool(self.random_flip_x),
            "flip_y": bool(self.random_flip_y),
            "flip_z": bool(self.random_flip_z),
        }
        base_rotation = Vector(math.radians(v) for v in self.base_rotation)
        incremental_rotation = Vector(
            math.radians(v) for v in self.incremental_rotation
        )
        direction = {"X": 0, "Y": 1, "Z": 2}[self.copy_direction]

        out_vertices = []
        out_faces = []
        out_uvs = []
        out_colors = []
        has_uvs = any(source_mesh.uv_layers for source_mesh in pool_meshes)
        has_colors = any(source_mesh.color_attributes for source_mesh in pool_meshes)
        out_material_indices = []
        out_materials = []
        material_maps = []

        for source_mesh in pool_meshes:
            mapping = {}
            for old_index, material in enumerate(source_mesh.materials):
                if material is None:
                    mapping[old_index] = 0
                    continue
                if material not in out_materials:
                    out_materials.append(material)
                mapping[old_index] = out_materials.index(material)
            material_maps.append(mapping)

        previous_base_pos = 0.0
        i = 0

        while i < SAFETY_MAX_COPIES:
            output_max_previous = max(
                (point[direction] for point in out_vertices), default=0.0
            )
            source_index = pool_random.getrandbits(31) % len(pool_meshes)
            source_mesh = pool_meshes[source_index]
            source_uv = source_mesh.uv_layers.active if has_uvs else None
            source_color = (
                source_mesh.color_attributes.active_color if has_colors else None
            )
            material_map = material_maps[source_index]

            random_scale = _random_scale(scale_random, flip_random, props)
            random_rotation = _random_rotation(rotation_random, props)
            rotation = incremental_rotation * i + base_rotation + random_rotation
            rotation_matrix = Euler(rotation, "XYZ").to_matrix().to_4x4()
            scale_matrix = Matrix.Diagonal(
                (random_scale.x, random_scale.y, random_scale.z, 1.0)
            )
            rotation_scale = rotation_matrix @ scale_matrix

            if source_mesh.vertices:
                transformed_source_vertices = [
                    rotation_scale @ vertex.co for vertex in source_mesh.vertices
                ]
                current_min = Vector(
                    (
                        min(v.x for v in transformed_source_vertices),
                        min(v.y for v in transformed_source_vertices),
                        min(v.z for v in transformed_source_vertices),
                    )
                )
            else:
                current_min = Vector((0.0, 0.0, 0.0))

            offset = Vector((0.0, 0.0, 0.0))
            if i > 0:
                if self.spacing_type == "BOUNDS":
                    offset[direction] = (
                        output_max_previous
                        + self.spacing_bounds
                        - current_min[direction]
                    )
                else:
                    offset[direction] = previous_base_pos + self.spacing_pivot
            previous_base_pos = offset[direction]
            offset += _random_offset(offset_random, props)
            local_transform = Matrix.Translation(offset) @ rotation_scale
            flip = random_scale.x * random_scale.y * random_scale.z < 0.0

            vertex_start = len(out_vertices)
            out_vertices.extend(
                local_transform @ vertex.co for vertex in source_mesh.vertices
            )

            for poly in source_mesh.polygons:
                source_vert_indices = list(poly.vertices)
                source_loop_indices = list(poly.loop_indices)
                face = list(source_vert_indices)
                face_uvs = []
                face_colors = []
                for slot, source_loop in enumerate(source_loop_indices):
                    if not has_uvs and not has_colors:
                        break
                    if source_uv is not None and source_loop < len(source_uv.data):
                        uv = source_uv.data[source_loop].uv
                        face_uvs.append((uv[0], uv[1]))
                    else:
                        face_uvs.append((0.0, 0.0))
                    if slot < len(source_vert_indices):
                        face_colors.append(
                            _source_color_value(
                                source_mesh,
                                poly,
                                source_color,
                                slot,
                                source_vert_indices[slot],
                            )
                        )
                if flip:
                    face.reverse()
                    face_uvs.reverse()
                    face_colors.reverse()
                out_faces.append([vertex_start + index for index in face])
                if has_uvs:
                    out_uvs.extend(face_uvs)
                if has_colors:
                    out_colors.extend(face_colors)
                out_material_indices.append(material_map.get(poly.material_index, 0))

            i += 1
            if self.copy_type == "COUNT" and i >= int(self.copy_count):
                break
            if self.copy_type == "DISTANCE":
                output_max = max(
                    (point[direction] for point in out_vertices), default=0.0
                )
                if output_max >= self.copy_distance:
                    break

        if not out_vertices:
            self.report({"ERROR"}, "No source mesh data found.")
            return {"CANCELLED"}

        if self.copy_type == "DISTANCE" and self.copy_distance_exact:
            axis = direction
            values = [point[axis] for point in out_vertices]
            current_length = max(values) - min(values)
            if current_length > 0.000001:
                desired_scale = self.copy_distance / current_length
                origin_min = min(values)
                out_vertices = [
                    Vector(
                        point[k]
                        if k != axis
                        else origin_min + (point[axis] - origin_min) * desired_scale
                        for k in range(3)
                    )
                    for point in out_vertices
                ]

        out_mesh = bpy.data.meshes.new(self.output_name + "_Mesh")
        out_mesh.from_pydata([tuple(point) for point in out_vertices], [], out_faces)
        out_mesh.update()
        if has_uvs and out_uvs:
            uv_layer = out_mesh.uv_layers.new(name="UVMap")
            for loop_index, uv in enumerate(out_uvs):
                if loop_index < len(uv_layer.data):
                    uv_layer.data[loop_index].uv = uv
        if has_colors and out_colors:
            color_attr = out_mesh.color_attributes.new(
                name="Color", type="BYTE_COLOR", domain="CORNER"
            )
            for loop_index, color in enumerate(out_colors):
                if loop_index < len(color_attr.data):
                    color_attr.data[loop_index].color = color
            set_active_color(out_mesh, color_attr)
        for material in out_materials:
            out_mesh.materials.append(material)
        for poly, material_index in zip(out_mesh.polygons, out_material_indices):
            if out_materials:
                poly.material_index = max(
                    0, min(material_index, len(out_materials) - 1)
                )
            poly.use_smooth = True
        out_mesh.update()

        collection = (
            source0.users_collection[0]
            if source0.users_collection
            else context.collection
        )
        out_obj = bpy.data.objects.new(self.output_name, out_mesh)
        out_obj.matrix_world = source0.matrix_world.copy()
        collection.objects.link(out_obj)
        out_obj.select_set(True)
        context.view_layer.objects.active = out_obj
        self.report(
            {"INFO"},
            f"Created SuperArray output with {len(out_vertices)} vertices and {len(out_faces)} faces.",
        )
        return {"FINISHED"}


classes = (BCRY_OT_super_array,)
