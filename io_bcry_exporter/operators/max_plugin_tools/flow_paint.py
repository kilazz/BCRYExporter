# ------------------------------------------------------------------------------
# Name:        operators/max_plugin_tools/flow_paint.py
# Purpose:     Blender FlowPaint operator matching MaxPluginTools controls
# ------------------------------------------------------------------------------
import math
from contextlib import suppress
from typing import ClassVar

import bpy
from bpy.props import BoolProperty, EnumProperty, FloatProperty
from bpy_extras import view3d_utils
from mathutils import Vector

from ...utils.mesh_attributes import set_active_color
from .overlay import ViewportOverlay

FLOW_LAYER = "Col"


def _falloff_value(distance_ratio, falloff):
    t = max(0.0, min(1.0, distance_ratio))
    if falloff == "CONSTANT":
        return 1.0
    if falloff == "LINEAR":
        return 1.0 - t
    if falloff == "SHARP":
        return (1.0 - t) * (1.0 - t)
    if falloff == "ROOT":
        return 1.0 - math.sqrt(t)
    # Smooth / Hermite falloff used by Blender-style painters.
    return 1.0 - (3.0 * t * t - 2.0 * t * t * t)


def _mirror_world_point(point, center, reflection):
    """Reflect a world point around the painted object's world center."""
    return Vector(
        (
            center.x + (point.x - center.x) * reflection.x,
            center.y + (point.y - center.y) * reflection.y,
            center.z + (point.z - center.z) * reflection.z,
        )
    )


def _mirror_world_direction(direction, reflection):
    """Reflect a world-space direction across the object's world axes."""
    return Vector(
        (
            direction.x * reflection.x,
            direction.y * reflection.y,
            direction.z * reflection.z,
        )
    )


def _get_flow_layer(mesh):
    attr = mesh.color_attributes.get(FLOW_LAYER)
    if attr is None:
        attr = mesh.color_attributes.new(
            name=FLOW_LAYER, type="BYTE_COLOR", domain="CORNER"
        )
    elif attr.domain != "CORNER":
        # Keep one corner layer; do not create a new `.001` layer per call.
        attr = mesh.color_attributes.get(FLOW_LAYER + "_CORNER")
        if attr is None or attr.domain != "CORNER":
            attr = mesh.color_attributes.new(
                name=FLOW_LAYER + "_CORNER", type="BYTE_COLOR", domain="CORNER"
            )
    return set_active_color(mesh, attr)


def _snapshot_color_layer(attr):
    return [tuple(item.color) for item in attr.data]


def _restore_color_layer(attr, snapshot):
    for item, color in zip(attr.data, snapshot):
        item.color = color


def _flow_draw():
    obj = bpy.context.active_object
    if obj is None or obj.type != "MESH":
        return
    mesh = obj.data
    layer_name = _FLOW_DRAW_CONFIG.get("layer_name", FLOW_LAYER)
    attr = mesh.color_attributes.get(layer_name)
    if attr is None or attr.domain != "CORNER" or not len(attr.data):
        return
    display_length = _FLOW_DRAW_CONFIG["display_length"]
    if display_length <= 0.0:
        return
    try:
        import gpu
        from gpu_extras.batch import batch_for_shader
    except ImportError:
        return

    if not mesh.uv_layers:
        return  # calc_tangents needs a UV map
    matrix = obj.matrix_world
    normal_matrix = matrix.inverted_safe().transposed().to_3x3()
    positions = []
    try:
        mesh.calc_tangents()
        mesh.update()
        for poly in mesh.polygons:
            for loop_index in poly.loop_indices:
                if loop_index >= len(attr.data):
                    continue
                loop = mesh.loops[loop_index]
                vert_index = loop.vertex_index
                start = matrix @ mesh.vertices[vert_index].co
                color = attr.data[loop_index].color
                dx = -(
                    float(color[0]) * 2.0 - 1.0
                )  # FLIP_FLOW_X, matching MaxPluginTools
                dy = float(color[1]) * 2.0 - 1.0
                tangent = (normal_matrix @ loop.tangent).normalized()
                normal = (normal_matrix @ loop.normal).normalized()
                bitangent = (normal.cross(tangent)).normalized()
                direction = tangent * dx + bitangent * dy
                if direction.length > 0.000001:
                    direction.normalize()
                else:
                    direction = Vector((0.0, 0.0, 0.0))
                positions.extend(
                    (tuple(start), tuple(start + direction * display_length))
                )
    except (RuntimeError, ValueError, TypeError, AttributeError):
        return
    finally:
        with suppress(RuntimeError, ValueError, TypeError, AttributeError):
            mesh.free_tangents()
    if not positions:
        return
    try:
        shader = gpu.shader.from_builtin("UNIFORM_COLOR")
        batch = batch_for_shader(shader, "LINES", {"pos": positions})
        shader.bind()
        color = (
            1.0,
            0.75,
            0.1,
            max(0.0, min(1.0, _FLOW_DRAW_CONFIG["opacity"])),
        )
        shader.uniform_float("color", color)
        try:
            old_blend = gpu.state.blend_get()
        except (RuntimeError, ValueError, TypeError, AttributeError):
            old_blend = None
        try:
            with suppress(RuntimeError, ValueError, TypeError, AttributeError):
                gpu.state.blend_set("ALPHA")
            batch.draw(shader)
        finally:
            with suppress(RuntimeError, ValueError, TypeError, AttributeError):
                if old_blend is not None:
                    gpu.state.blend_set(old_blend)
    except (RuntimeError, ValueError, TypeError, AttributeError, IndexError):
        pass  # A failed overlay draw must not break the viewport.


_FLOW_DRAW_CONFIG = {"display_length": 1.0, "opacity": 1.0}
_FLOW_PAINT_VIEWPORT = ViewportOverlay(_flow_draw)


class BCRY_OT_flow_paint_full(bpy.types.Operator):
    """Paint tangent-space flow vectors with Max-style falloff and display controls."""

    bl_label = "FlowPaint"
    bl_idname = "bcry.flow_paint_full"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    brush_size: FloatProperty(name="Brush Size", default=0.2, min=0.01, max=5.0)
    brush_strength: FloatProperty(name="Strength", default=0.5, min=0.01, max=1.0)
    falloff: EnumProperty(
        name="Falloff",
        items=(
            ("SMOOTH", "Smooth", ""),
            ("CONSTANT", "Constant", ""),
            ("LINEAR", "Linear", ""),
            ("SHARP", "Sharp", ""),
            ("ROOT", "Root", ""),
        ),
        default="SMOOTH",
    )
    display_length: FloatProperty(
        name="Display Length", default=1.0, min=0.0, max=999999.0
    )
    overlay_opacity: FloatProperty(
        name="Overlay Opacity", default=1.0, min=0.0, max=1.0
    )
    mirror_x: BoolProperty(name="Mirror X", default=False)
    mirror_y: BoolProperty(name="Mirror Y", default=False)
    mirror_z: BoolProperty(name="Mirror Z", default=False)
    legacy_mode: BoolProperty(default=False, options={"HIDDEN"})

    def _start_modal(self, context):
        self.obj = context.active_object
        self.prev_mode = self.obj.mode
        if self.prev_mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        mesh = self.obj.data
        self.tangents_ready = False
        try:
            mesh.calc_tangents()
            self.tangents_ready = True
        except (RuntimeError, ValueError, TypeError, AttributeError) as exc:
            self.report({"WARNING"}, f"Need UV map for correct flow painting: {exc}")
        original_active_color = mesh.color_attributes.active_color
        self.original_color_name = (
            original_active_color.name if original_active_color is not None else None
        )
        color_layer = _get_flow_layer(mesh)
        self.color_layer_name = color_layer.name
        self.painting = False
        self.last_hit = None
        self.stroke_backup = None
        _FLOW_DRAW_CONFIG["display_length"] = self.display_length
        _FLOW_DRAW_CONFIG["opacity"] = self.overlay_opacity
        _FLOW_DRAW_CONFIG["layer_name"] = color_layer.name
        _FLOW_PAINT_VIEWPORT.show()
        context.window_manager.modal_handler_add(self)
        if context.area:
            context.area.header_text_set(
                "FlowPaint: Left drag paint. Right click cancel stroke. ESC exit. "
                "PaintOptions can set falloff, size, strength, display length, mirror."
            )

    def invoke(self, context, event):
        if context.active_object is None or context.active_object.type != "MESH":
            self.report({"ERROR"}, "Please select a mesh object.")
            return {"CANCELLED"}
        self._start_modal(context)
        return {"RUNNING_MODAL"}

    def _finish(self, context):
        if self.prev_mode != "OBJECT":
            bpy.ops.object.mode_set(mode=self.prev_mode)
        if getattr(self, "tangents_ready", False) and self.obj and self.obj.data:
            self.tangents_ready = False
            with suppress(RuntimeError, ValueError, TypeError, AttributeError):
                self.obj.data.free_tangents()
        original_color = None
        if getattr(self, "original_color_name", None) and self.obj and self.obj.data:
            original_color = self.obj.data.color_attributes.get(
                self.original_color_name
            )
        if original_color is not None:
            set_active_color(self.obj.data, original_color)
        _FLOW_PAINT_VIEWPORT.hide()
        _FLOW_PAINT_VIEWPORT.tag_redraw()
        if context.area:
            context.area.header_text_set(None)
            context.area.tag_redraw()

    def _cancel_stroke(self):
        if not self.painting or self.stroke_backup is None:
            return
        color_layer = self.obj.data.color_attributes.get(self.color_layer_name)
        if color_layer is not None:
            _restore_color_layer(color_layer, self.stroke_backup)
            self.obj.data.update()
        self.painting = False
        self.stroke_backup = None
        self.last_hit = None

    def _paint_direction(self, context, hit_pos_world, brush_dir):
        if not getattr(self, "tangents_ready", False):
            return  # loop tangents are unavailable without a UV map
        mesh = self.obj.data
        color_layer = mesh.color_attributes.get(self.color_layer_name)
        if color_layer is None:
            color_layer = _get_flow_layer(mesh)
            self.color_layer_name = color_layer.name
        if color_layer.domain != "CORNER":
            return

        matrix = self.obj.matrix_world
        normal_matrix = matrix.inverted_safe().transposed().to_3x3()
        brush_radius = self.brush_size

        for poly in mesh.polygons:
            for loop_index in poly.loop_indices:
                if loop_index >= len(color_layer.data):
                    continue
                loop = mesh.loops[loop_index]
                vert_index = loop.vertex_index
                vert_world = matrix @ mesh.vertices[vert_index].co
                distance = (vert_world - hit_pos_world).length
                if distance > brush_radius:
                    continue

                # Local tangents and normals follow the inverse transpose.
                tangent = (normal_matrix @ loop.tangent).normalized()
                normal = (normal_matrix @ loop.normal).normalized()
                bitangent = (normal.cross(tangent)).normalized()
                tangent.normalize()
                dx = brush_dir.dot(tangent)
                dy = brush_dir.dot(bitangent)
                len_2d = math.sqrt(dx * dx + dy * dy)
                if len_2d <= 0.01:
                    continue
                dx /= len_2d
                dy /= len_2d
                if not self.legacy_mode:
                    dx = -dx  # FLIP_FLOW_X, matching MaxPluginTools; FLIP_FLOW_Y is disabled there

                target_r = (dx + 1.0) / 2.0
                target_g = (dy + 1.0) / 2.0
                current_color = color_layer.data[loop_index].color
                target_b = 0.5 if self.legacy_mode else current_color[2]
                target_alpha = 1.0 if self.legacy_mode else current_color[3]
                target_color = (target_r, target_g, target_b, target_alpha)
                falloff = _falloff_value(
                    distance / max(brush_radius, 0.000001), self.falloff
                )
                strength = max(0.0, min(1.0, self.brush_strength * falloff))
                color_layer.data[loop_index].color = tuple(
                    current_color[channel] * (1.0 - strength)
                    + target_color[channel] * strength
                    for channel in range(4)
                )
        mesh.update()

    def paint_stroke(self, context, x, y):
        region = context.region
        rv3d = context.region_data
        coord = (x, y)
        view_vector = view3d_utils.region_2d_to_vector_3d(region, rv3d, coord)
        ray_origin = view3d_utils.region_2d_to_origin_3d(region, rv3d, coord)
        matrix_inv = self.obj.matrix_world.inverted()
        ray_origin_local = matrix_inv @ ray_origin
        ray_target_local = matrix_inv @ (ray_origin + view_vector)
        ray_direction_local = (ray_target_local - ray_origin_local).normalized()
        success, hit_pos, _hit_normal, _face_index = self.obj.ray_cast(
            ray_origin_local, ray_direction_local
        )
        if not success:
            return

        hit_pos_world = self.obj.matrix_world @ hit_pos
        if self.last_hit is None:
            self.last_hit = hit_pos_world
            return
        brush_dir = hit_pos_world - self.last_hit
        if brush_dir.length < 0.001:
            return
        self.last_hit = hit_pos_world
        brush_dir.normalize()

        self._paint_direction(context, hit_pos_world, brush_dir)
        mirrors = (
            (self.mirror_x, Vector((-1.0, 1.0, 1.0))),
            (self.mirror_y, Vector((1.0, -1.0, 1.0))),
            (self.mirror_z, Vector((1.0, 1.0, -1.0))),
        )
        object_center = self.obj.matrix_world.to_translation().copy()
        for enabled, reflection in mirrors:
            if not enabled:
                continue
            mirrored_hit = _mirror_world_point(hit_pos_world, object_center, reflection)
            mirrored_dir = _mirror_world_direction(brush_dir, reflection)
            if mirrored_dir.length > 0.000001:
                mirrored_dir.normalize()
            self._paint_direction(context, mirrored_hit, mirrored_dir)

    def modal(self, context, event):
        if context.area:
            context.area.tag_redraw()
        if event.type == "MOUSEMOVE":
            if self.painting:
                self.paint_stroke(context, event.mouse_region_x, event.mouse_region_y)
            return {"RUNNING_MODAL"}
        if event.type == "LEFTMOUSE":
            if event.value == "PRESS":
                self.painting = True
                self.last_hit = None
                color_layer = self.obj.data.color_attributes.get(self.color_layer_name)
                self.stroke_backup = (
                    _snapshot_color_layer(color_layer)
                    if color_layer is not None
                    else None
                )
                self.paint_stroke(context, event.mouse_region_x, event.mouse_region_y)
            else:
                self.painting = False
                self.stroke_backup = None
            return {"RUNNING_MODAL"}
        if event.type == "RIGHTMOUSE":
            if event.value != "PRESS":
                return {"RUNNING_MODAL"}
            if self.painting:
                self._cancel_stroke()
                return {"RUNNING_MODAL"}
            self._finish(context)
            return {"FINISHED"}
        if event.type == "ESC":
            if self.stroke_backup is not None:
                self.painting = True
                self._cancel_stroke()
            else:
                self._cancel_stroke()
            self._finish(context)
            return {"CANCELLED"}
        return {"RUNNING_MODAL"}


class BCRY_OT_flow_paint_options(bpy.types.Operator):
    """Edit FlowPaint painter options, then start FlowPaint."""

    bl_label = "PaintOptions"
    bl_idname = "bcry.flow_paint_options"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    brush_size: FloatProperty(name="Brush Size", default=0.2, min=0.01, max=5.0)
    brush_strength: FloatProperty(name="Strength", default=0.5, min=0.01, max=1.0)
    falloff: EnumProperty(
        name="Falloff",
        items=(
            ("SMOOTH", "Smooth", ""),
            ("CONSTANT", "Constant", ""),
            ("LINEAR", "Linear", ""),
            ("SHARP", "Sharp", ""),
            ("ROOT", "Root", ""),
        ),
        default="SMOOTH",
    )
    display_length: FloatProperty(
        name="Display Length", default=1.0, min=0.0, max=999999.0
    )
    overlay_opacity: FloatProperty(
        name="Overlay Opacity", default=1.0, min=0.0, max=1.0
    )
    mirror_x: BoolProperty(name="Mirror X", default=False)
    mirror_y: BoolProperty(name="Mirror Y", default=False)
    mirror_z: BoolProperty(name="Mirror Z", default=False)

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        bpy.ops.bcry.flow_paint_full(
            brush_size=self.brush_size,
            brush_strength=self.brush_strength,
            falloff=self.falloff,
            display_length=self.display_length,
            overlay_opacity=self.overlay_opacity,
            mirror_x=self.mirror_x,
            mirror_y=self.mirror_y,
            mirror_z=self.mirror_z,
        )
        return {"FINISHED"}


def shutdown():
    _FLOW_PAINT_VIEWPORT.shutdown()


classes = (BCRY_OT_flow_paint_full, BCRY_OT_flow_paint_options)
