# ------------------------------------------------------------------------------
# Name:        operators/max_plugin_tools/abnormals.py
# Purpose:     Blender port of CryEngine MaxPluginTools abNormals / Abnormals
# ------------------------------------------------------------------------------
import math
from contextlib import suppress
from typing import ClassVar

import bmesh
import bpy
from bpy.props import (
    BoolProperty,
    EnumProperty,
    FloatProperty,
    FloatVectorProperty,
    IntProperty,
)

from ...core.logger import bcPrint
from ...utils.mesh_attributes import get_color_attribute, set_active_color
from .overlay import ViewportOverlay


def _restore_object_mode(mode):
    """Restore an object mode, logging (not hiding) a failure."""
    try:
        bpy.ops.object.mode_set(mode=mode)
    except RuntimeError as mode_error:
        bcPrint(f"Could not restore mode {mode!r}: {mode_error}", "warning")
        return False
    return True


ABNORMALS_GROUPS = {
    "1": 0.1,
    "2": 0.2,
    "3": 0.3,
    "4": 1.0,
}
ABNORMALS_GROUP_VALUES = tuple(ABNORMALS_GROUPS.values())

LEGACY_GROUP_COLORS = (
    (103.0 / 255.0, 158.0 / 255.0, 33.0 / 255.0),
    (249.0 / 255.0, 183.0 / 255.0, 0.0 / 255.0),
    (234.0 / 255.0, 80.0 / 255.0, 28.0 / 255.0),
    (0.0 / 255.0, 133.0 / 255.0, 191.0 / 255.0),
)

CHANNEL_ITEMS = (
    ("VERTEX_COLOR", "Vertex Color", "Save or load groups in a color attribute"),
    (
        "VERTEX_ILLUMINATION",
        "Vertex Illumination",
        "Save or load groups in vertex illumination",
    ),
    ("VERTEX_ALPHA", "Vertex Alpha", "Save or load groups in vertex alpha"),
    ("UV", "UV Channel", "Save or load groups in a UV channel"),
)
LOAD_CHANNEL_ITEMS = (("NONE", "None", "Do not load existing groups"),) + CHANNEL_ITEMS

ABNORMALS_LAYER = "Abnormals"
ILLUMINATION_LAYER = "VertexIllumination"
ALPHA_LAYER = "Alpha"

COLOR_VALUE_TOLERANCE = 0.05
_SAVED_CHANNELS = {"VERTEX_COLOR", "VERTEX_ILLUMINATION", "VERTEX_ALPHA", "UV"}


def _safe_channel(value, fallback):
    """Reject corrupt saved channel names instead of trusting user data."""
    return value if isinstance(value, str) and value in _SAVED_CHANNELS else fallback


def _safe_uv_channel(value, fallback):
    try:
        return max(1, min(int(value), 99))
    except (TypeError, ValueError, OverflowError):
        return fallback


_ABNORMALS_OVERLAY = {
    "show": False,
    "opacity": 1.0,
    "colors": [
        color[:] if isinstance(color, list) else list(color)
        for color in LEGACY_GROUP_COLORS
    ],
}


def _abnormals_draw():
    if not _ABNORMALS_OVERLAY["show"]:
        return
    obj = bpy.context.active_object
    if obj is None or obj.type != "MESH":
        return
    mesh = obj.data
    attr = get_color_attribute(mesh, ABNORMALS_LAYER)
    if attr is None or attr.domain not in ("CORNER", "POINT") or not len(attr.data):
        return

    try:
        import gpu
        from gpu_extras.batch import batch_for_shader
    except ImportError:
        return

    mesh.calc_loop_triangles()
    mesh.update()
    matrix = obj.matrix_world
    batches = [[], [], [], []]
    for tri in mesh.loop_triangles:
        if not tri.loops:
            continue
        data_index = _color_data_index(mesh, attr, tri.loops[0])
        if data_index >= len(attr.data):
            continue
        value = _read_color_value(attr, data_index)
        group_index = min(
            range(4), key=lambda index: abs(ABNORMALS_GROUP_VALUES[index] - value)
        )
        points = [matrix @ mesh.vertices[vert_index].co for vert_index in tri.vertices]
        batches[group_index].extend(tuple(point) for point in points)
    if not any(batches):
        return

    shader = gpu.shader.from_builtin("UNIFORM_COLOR")
    opacity = max(0.0, min(1.0, float(_ABNORMALS_OVERLAY["opacity"])))
    try:
        old_depth_test = gpu.state.depth_test_get()
    except (RuntimeError, ValueError, TypeError, AttributeError):
        old_depth_test = None
    try:
        old_blend = gpu.state.blend_get()
    except (RuntimeError, ValueError, TypeError, AttributeError):
        old_blend = None
    try:
        with suppress(RuntimeError, ValueError, TypeError, AttributeError):
            gpu.state.depth_test_set("LESS_EQUAL")
            gpu.state.blend_set("ALPHA")
        for group_index, positions in enumerate(batches):
            if not positions:
                continue
            color = list(_ABNORMALS_OVERLAY["colors"][group_index])[:3]
            color.append(opacity)
            batch = batch_for_shader(shader, "TRIS", {"pos": positions})
            shader.bind()
            shader.uniform_float("color", color)
            batch.draw(shader)
    except (RuntimeError, ValueError, TypeError, AttributeError, IndexError):
        pass  # A failed overlay draw must not break the viewport.
    finally:
        with suppress(RuntimeError, ValueError, TypeError, AttributeError):
            if old_depth_test is not None:
                gpu.state.depth_test_set(old_depth_test)
            if old_blend is not None:
                gpu.state.blend_set(old_blend)


_ABNORMALS_VIEWPORT = ViewportOverlay(_abnormals_draw)


def _abnormals_set_overlay(operator):
    _ABNORMALS_OVERLAY["show"] = bool(operator.show_normals)
    _ABNORMALS_OVERLAY["opacity"] = float(operator.overlay_opacity)
    _ABNORMALS_OVERLAY["colors"] = [
        list(operator.color_group_1),
        list(operator.color_group_2),
        list(operator.color_group_3),
        list(operator.color_clear),
    ]
    if _ABNORMALS_OVERLAY["show"]:
        _ABNORMALS_VIEWPORT.show()
    else:
        _ABNORMALS_VIEWPORT.hide()
    _ABNORMALS_VIEWPORT.tag_redraw()


def _get_uv_layer(mesh, channel, create=False, name="AbnormalsUV"):
    channel = max(1, min(int(channel), 99))
    index = channel - 1
    if index < len(mesh.uv_layers):
        return mesh.uv_layers[index]
    if not create:
        return None
    layer = None
    attempts = 0
    while len(mesh.uv_layers) < index + 1 and attempts <= index + 1:
        attempts += 1
        before = len(mesh.uv_layers)
        created = mesh.uv_layers.new(
            name=name if len(mesh.uv_layers) == 0 else name + str(len(mesh.uv_layers))
        )
        if created is None and len(mesh.uv_layers) == before:
            break
        if len(mesh.uv_layers) == index + 1:
            layer = created
    return mesh.uv_layers[index] if index < len(mesh.uv_layers) else layer


def _read_color_value(attr, index, channel="VERTEX_COLOR"):
    color = attr.data[index].color
    if channel == "VERTEX_ALPHA":
        # The Alpha layer stores the group in its alpha component; RGB is
        # derived display data and must not be averaged into the value.
        return float(color[3])
    return sum(color[:3]) / 3.0


def _color_data_index(mesh, attr, loop_index):
    """Map a corner loop index to the attribute index for its domain."""
    if getattr(attr, "domain", "CORNER") == "POINT":
        return mesh.loops[loop_index].vertex_index
    return loop_index


def _read_group_value(mesh, poly, channel, uv_channel=3):
    first_loop = poly.loop_indices[0] if len(poly.loop_indices) else 0
    if channel == "UV":
        uv = _get_uv_layer(mesh, uv_channel, create=False)
        if uv is None or first_loop >= len(uv.data):
            return 1.0
        return uv.data[first_loop].uv[0]
    if channel == "VERTEX_ILLUMINATION":
        attr = get_color_attribute(mesh, ILLUMINATION_LAYER)
    elif channel == "VERTEX_ALPHA":
        attr = get_color_attribute(mesh, ALPHA_LAYER)
    else:
        attr = get_color_attribute(mesh, ABNORMALS_LAYER)
    if attr is None:
        return 1.0
    data_index = _color_data_index(mesh, attr, first_loop)
    if data_index >= len(attr.data):
        return 1.0
    return _read_color_value(attr, data_index, channel)


def _write_group_value(mesh, poly, channel, value, uv_channel=3):
    value = max(0.0, min(1.0, float(value)))
    if channel == "UV":
        uv = _get_uv_layer(mesh, uv_channel, create=True)
        if uv is None:
            return
        for loop_index in poly.loop_indices:
            if loop_index < len(uv.data):
                uv.data[loop_index].uv = (value, value)
        return

    if channel == "VERTEX_ILLUMINATION":
        layer_name = ILLUMINATION_LAYER
    elif channel == "VERTEX_ALPHA":
        layer_name = ALPHA_LAYER
    else:
        layer_name = ABNORMALS_LAYER
    attr = get_color_attribute(mesh, layer_name, create=True)
    if attr is None:
        return
    if channel == "VERTEX_ALPHA":
        # The Alpha layer stores the group in its alpha component.
        color = (value, value, value, value)
    else:
        color = (value, value, value, 1.0)
    written = set()
    for loop_index in poly.loop_indices:
        data_index = _color_data_index(mesh, attr, loop_index)
        if data_index >= len(attr.data) or data_index in written:
            continue
        attr.data[data_index].color = color
        written.add(data_index)
    set_active_color(mesh, attr)


def _copy_group_map(mesh, source_channel, source_uv, target_channel, target_uv):
    if source_channel == "NONE":
        return
    if source_channel == target_channel and source_uv == target_uv:
        return
    values = [
        _read_group_value(mesh, poly, source_channel, source_uv)
        for poly in mesh.polygons
    ]
    for poly, value in zip(mesh.polygons, values):
        _write_group_value(mesh, poly, target_channel, value, target_uv)


def _match_legacy_color(rgb):
    for group_index, legacy_rgb in enumerate(LEGACY_GROUP_COLORS):
        if all(
            math.isclose(a, b, abs_tol=COLOR_VALUE_TOLERANCE)
            for a, b in zip(rgb, legacy_rgb)
        ):
            return ABNORMALS_GROUPS[str(group_index + 1)]
    return None


def _match_legacy_uv(u, v):
    """Match a legacy UV pair against the red/green legacy palette entries."""
    best_value = None
    best_distance = float("inf")
    for group_index, legacy_rgb in enumerate(LEGACY_GROUP_COLORS):
        distance = max(abs(u - legacy_rgb[0]), abs(v - legacy_rgb[1]))
        if distance <= COLOR_VALUE_TOLERANCE and distance < best_distance:
            best_distance = distance
            best_value = ABNORMALS_GROUPS[str(group_index + 1)]
    return best_value


def _convert_legacy_colors(mesh, channel, uv_channel=3):
    if channel == "UV":
        uv = _get_uv_layer(mesh, uv_channel, create=False)
        if uv is None:
            return
        for poly in mesh.polygons:
            for loop_index in poly.loop_indices:
                if loop_index >= len(uv.data):
                    continue
                uv_value = uv.data[loop_index].uv
                group_value = _match_legacy_uv(uv_value[0], uv_value[1])
                if group_value is not None:
                    uv.data[loop_index].uv = (group_value, group_value)
        return

    if channel == "VERTEX_ILLUMINATION":
        layer_name = ILLUMINATION_LAYER
    elif channel == "VERTEX_ALPHA":
        layer_name = ALPHA_LAYER
    else:
        layer_name = ABNORMALS_LAYER
    attr = get_color_attribute(mesh, layer_name)
    if attr is None:
        return
    seen = set()
    for poly in mesh.polygons:
        for loop_index in poly.loop_indices:
            data_index = _color_data_index(mesh, attr, loop_index)
            if data_index >= len(attr.data) or data_index in seen:
                continue
            seen.add(data_index)
            color_srgb = attr.data[data_index].color_srgb
            group_value = _match_legacy_color(tuple(color_srgb[:3]))
            if group_value is not None:
                attr.data[data_index].color = (
                    group_value,
                    group_value,
                    group_value,
                    1.0,
                )


def _propagate_bevel_face_properties(bm, result):
    """Copy smoothing/material/sharp state from source faces to bevel faces.

    ``bmesh.ops.bevel`` with ``material=0`` writes material index 0 onto new
    faces. A chamfer must instead look like the faces it was cut from, so
    each new face inherits the material index and smooth flag of a
    neighbouring original face reached through a shared edge, and edges of
    new faces are kept unsmoothed.
    """
    created_faces = result.get("faces") or []
    if not created_faces:
        return
    created_ids = {id(face) for face in created_faces}
    for face in created_faces:
        linked = []
        for edge in face.edges:
            for link_face in edge.link_faces:
                if link_face is not face and id(link_face) not in created_ids:
                    linked.append(link_face)
        if not linked:
            continue
        source_face = linked[0]
        face.material_index = source_face.material_index
        face.smooth = source_face.smooth
    bm.faces.ensure_lookup_table()
    for face in created_faces:
        for edge in face.edges:
            edge.smooth = False


def _apply_auto_chamfer(mesh, source, method, radius, segments):
    if radius <= 0.0 or segments <= 0:
        return
    if source == "HARD_EDGES":
        source_label = "HARD_EDGES"
    else:
        source_label = "SELECTED_EDGES"

    bm = bmesh.new()
    try:
        bm.from_mesh(mesh)
        bm.verts.ensure_lookup_table()
        bm.edges.ensure_lookup_table()
        bm.faces.ensure_lookup_table()
        if source_label == "HARD_EDGES":
            edges = [edge for edge in bm.edges if not edge.smooth]
        else:
            edges = [edge for edge in bm.edges if edge.select]
        if not edges:
            return

        vmesh_method = "CUTOFF" if method == "QUAD" else "ADJ"
        result = bmesh.ops.bevel(
            bm,
            geom=edges,
            offset=float(radius),
            offset_type="OFFSET",
            segments=max(1, int(segments)),
            profile=0.5,
            affect="EDGES",
            clamp_overlap=True,
            loop_slide=True,
            mark_sharp=False,
            harden_normals=False,
            miter_outer="SHARP",
            miter_inner="SHARP",
            spread=0.0,
            vmesh_method=vmesh_method,
            material=0,
        )
        # Newly created chamfer faces are valid Abnormals geometry; clear them
        # unless a selected source face still supplies its group.
        created_faces = result.get("faces", [])
        if created_faces:
            clear_color = (1.0, 1.0, 1.0, 1.0)
            for layers in (bm.loops.layers.float_color, bm.loops.layers.color):
                color_layer = layers.get(ABNORMALS_LAYER)
                if color_layer is None:
                    continue
                for face in created_faces:
                    for loop in face.loops:
                        loop[color_layer] = clear_color
        # Keep the bevel faces consistent with their source faces: same
        # material, copied sharp/smoothing state, then write back to mesh.
        _propagate_bevel_face_properties(bm, result)
        bm.to_mesh(mesh)
        mesh.update()
    finally:
        bm.free()


class BCRY_OT_abnormals(bpy.types.Operator):
    """Assign Crytek Abnormals groups, load/save channels, and optional chamfer."""

    bl_label = "Abnormals"
    bl_idname = "bcry.abnormals"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    group_type: EnumProperty(
        name="Abnormal Group",
        items=(
            ("1", "Group 1 (Value: 0.1)", "First hard-surface smoothing group"),
            ("2", "Group 2 (Value: 0.2)", "Second hard-surface smoothing group"),
            ("3", "Group 3 (Value: 0.3)", "Third hard-surface smoothing group"),
            ("4", "Group 4 (Value: 1.0 - Clear)", "Default / cleared smoothing group"),
        ),
        default="4",
    )
    save_to: EnumProperty(
        name="Save Groups To", items=CHANNEL_ITEMS, default="VERTEX_COLOR"
    )
    load_from: EnumProperty(
        name="Load Existing Groups From", items=LOAD_CHANNEL_ITEMS, default="NONE"
    )
    save_uv_channel: IntProperty(name="Save UV Channel", default=3, min=1, max=99)
    load_uv_channel: IntProperty(name="Load UV Channel", default=3, min=1, max=99)
    load_auto: BoolProperty(
        name="Automatic",
        default=True,
        description="Reuse channel recorded by a previous Abnormals operation",
    )
    save_auto: BoolProperty(
        name="Automatic",
        default=True,
        description="Reuse channel recorded by a previous Abnormals operation",
    )
    load_legacy_colors: BoolProperty(
        name="Legacy",
        default=False,
        description="Convert old colored Abnormals groups to scalar values",
    )
    clear_smoothing: BoolProperty(name="Clear Smoothing Groups", default=False)
    auto_chamfer: BoolProperty(name="Chamfer", default=False)
    chamfer_source: EnumProperty(
        name="Source",
        items=(
            ("HARD_EDGES", "Hard Edges", "Chamfer hard/sharp edges"),
            ("SELECTED_EDGES", "Selected Edges", "Chamfer currently selected edges"),
        ),
        default="HARD_EDGES",
    )
    chamfer_method: EnumProperty(
        name="Method",
        items=(
            ("STANDARD", "Standard", "Standard chamfer"),
            ("QUAD", "Quad", "Quad chamfer"),
        ),
        default="STANDARD",
    )
    chamfer_radius: FloatProperty(name="Radius", default=1.0, min=0.0, max=999999.0)
    chamfer_segments: IntProperty(name="Segments", default=1, min=1, max=100)
    show_normals: BoolProperty(name="Show Normals", default=False)
    show_normals_size: FloatProperty(
        name="Show Normals Size", default=1.0, min=0.0, max=999999.0
    )
    overlay_opacity: FloatProperty(
        name="Overlay Opacity", default=1.0, min=0.0, max=1.0
    )
    color_group_1: FloatVectorProperty(
        name="Group 1 Color",
        subtype="COLOR",
        size=3,
        default=LEGACY_GROUP_COLORS[0],
        min=0.0,
        max=1.0,
    )
    color_group_2: FloatVectorProperty(
        name="Group 2 Color",
        subtype="COLOR",
        size=3,
        default=LEGACY_GROUP_COLORS[1],
        min=0.0,
        max=1.0,
    )
    color_group_3: FloatVectorProperty(
        name="Group 3 Color",
        subtype="COLOR",
        size=3,
        default=LEGACY_GROUP_COLORS[2],
        min=0.0,
        max=1.0,
    )
    color_clear: FloatVectorProperty(
        name="Clear Color",
        subtype="COLOR",
        size=3,
        default=LEGACY_GROUP_COLORS[3],
        min=0.0,
        max=1.0,
    )

    def execute(self, context):
        obj = context.active_object
        original_mode = obj.mode if obj is not None else "OBJECT"
        try:
            return self._execute(context)
        finally:
            # A failed chamfer or channel write must not leave the user in OBJECT mode.
            if (
                obj is not None
                and original_mode != "OBJECT"
                and getattr(obj, "mode", "OBJECT") == "OBJECT"
            ):
                _restore_object_mode(original_mode)

    def _execute(self, context):
        obj = context.active_object
        if obj is None or obj.type != "MESH":
            self.report({"ERROR"}, "Please select a mesh object.")
            return {"CANCELLED"}

        original_mode = obj.mode
        if original_mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")

        mesh = obj.data
        mesh.update()
        recorded_channel = _safe_channel(mesh.get("bcry_abnormals_channel", None), None)
        recorded_uv = _safe_uv_channel(
            mesh.get("bcry_abnormals_uv_channel", self.save_uv_channel),
            self.save_uv_channel,
        )
        save_to = (
            recorded_channel if self.save_auto and recorded_channel else self.save_to
        )
        save_uv = (
            recorded_uv if self.save_auto and recorded_uv else self.save_uv_channel
        )
        load_from = (
            recorded_channel
            if self.load_auto and self.load_from == "NONE" and recorded_channel
            else self.load_from
        )
        load_uv = (
            recorded_uv if self.load_auto and recorded_uv else self.load_uv_channel
        )

        if load_from != "NONE":
            if load_from == "VERTEX_COLOR":
                get_color_attribute(mesh, ABNORMALS_LAYER, create=True)
            elif load_from == "VERTEX_ILLUMINATION":
                get_color_attribute(mesh, ILLUMINATION_LAYER, create=True)
            elif load_from == "VERTEX_ALPHA":
                get_color_attribute(mesh, ALPHA_LAYER, create=True)
            elif load_from == "UV":
                _get_uv_layer(mesh, load_uv, create=True)
            _copy_group_map(mesh, load_from, load_uv, save_to, save_uv)

        if self.load_legacy_colors and load_from != "NONE":
            _convert_legacy_colors(mesh, save_to, save_uv)

        if self.clear_smoothing:
            mesh.shade_smooth()
            for edge in mesh.edges:
                edge.use_edge_sharp = False
            for poly in mesh.polygons:
                poly.use_smooth = True

        if self.auto_chamfer:
            _apply_auto_chamfer(
                mesh,
                self.chamfer_source,
                self.chamfer_method,
                self.chamfer_radius,
                self.chamfer_segments,
            )

        if save_to == "UV":
            _get_uv_layer(mesh, save_uv, create=True)
        elif save_to == "VERTEX_ILLUMINATION":
            set_active_color(
                mesh, get_color_attribute(mesh, ILLUMINATION_LAYER, create=True)
            )
        elif save_to == "VERTEX_ALPHA":
            set_active_color(mesh, get_color_attribute(mesh, ALPHA_LAYER, create=True))
        else:
            set_active_color(
                mesh, get_color_attribute(mesh, ABNORMALS_LAYER, create=True)
            )

        value = ABNORMALS_GROUPS[self.group_type]
        faces_updated = 0
        for poly in mesh.polygons:
            if poly.select:
                _write_group_value(mesh, poly, save_to, value, save_uv)
                faces_updated += 1
        mesh.update()
        mesh["bcry_abnormals_channel"] = save_to
        mesh["bcry_abnormals_uv_channel"] = int(save_uv)
        if save_to == "UV":
            mesh["bcry_abnormals_channel_type"] = "UV"
        else:
            mesh["bcry_abnormals_channel_type"] = save_to

        _abnormals_set_overlay(self)

        if self.show_normals:
            for area in bpy.context.screen.areas if bpy.context.screen else []:
                if area.type != "VIEW_3D":
                    continue
                overlay = area.spaces.active.overlay
                overlay.show_face_normals = True
                overlay.show_split_normals = True
                overlay.normals_length = self.show_normals_size
                overlay.vertex_opacity = self.overlay_opacity
                area.tag_redraw()
        else:
            for area in bpy.context.screen.areas if bpy.context.screen else []:
                if area.type == "VIEW_3D":
                    area.spaces.active.overlay.show_face_normals = False
                    area.spaces.active.overlay.show_split_normals = False
                    area.tag_redraw()

        if original_mode != "OBJECT":
            bpy.ops.object.mode_set(mode=original_mode)

        if faces_updated:
            self.report(
                {"INFO"},
                f"Assigned {faces_updated} faces to Abnormal Group {self.group_type} ({value}).",
            )
        else:
            self.report(
                {"WARNING"},
                "No selected faces found. Please select faces in Edit Mode first.",
            )
        return {"FINISHED"}


class BCRY_OT_select_abnormal_group(bpy.types.Operator):
    """Select faces belonging to an Abnormals group."""

    bl_label = "Select Abnormal Group"
    bl_idname = "bcry.select_abnormal_group"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    group_type: EnumProperty(
        name="Abnormal Group",
        items=(
            ("1", "Group 1 (Value: 0.1)", ""),
            ("2", "Group 2 (Value: 0.2)", ""),
            ("3", "Group 3 (Value: 0.3)", ""),
            ("4", "Group 4 (Value: 1.0 - Clear)", ""),
        ),
        default="4",
    )
    save_to: EnumProperty(name="Channel", items=CHANNEL_ITEMS, default="VERTEX_COLOR")
    uv_channel: IntProperty(name="UV Channel", default=3, min=1, max=99)

    def execute(self, context):
        obj = context.active_object
        if obj is None or obj.type != "MESH":
            self.report({"ERROR"}, "Please select a mesh object.")
            return {"CANCELLED"}
        original_mode = obj.mode
        mesh = obj.data
        try:
            if original_mode != "OBJECT":
                bpy.ops.object.mode_set(mode="OBJECT")
            value = ABNORMALS_GROUPS[self.group_type]
            selected = 0
            for poly in mesh.polygons:
                poly.select = math.isclose(
                    _read_group_value(mesh, poly, self.save_to, self.uv_channel),
                    value,
                    abs_tol=COLOR_VALUE_TOLERANCE,
                )
                if poly.select:
                    selected += 1
            mesh.update()
            self.report(
                {"INFO"},
                f"Selected {selected} face(s) in Abnormal Group {self.group_type}.",
            )
        finally:
            if original_mode != "OBJECT" and getattr(obj, "mode", "OBJECT") == "OBJECT":
                _restore_object_mode(original_mode)
        return {"FINISHED"}


_ADDON_KEYMAPS = []


def register_keymaps():
    """Register Max-style group assignment hotkeys where Blender permits them."""
    window_manager = bpy.context.window_manager
    if window_manager is None or window_manager.keyconfigs.addon is None:
        return
    keyconfig = window_manager.keyconfigs.addon
    keymap = keyconfig.keymaps.new(name="Mesh", space_type="EMPTY")
    for key, group in (("ONE", "1"), ("TWO", "2"), ("THREE", "3"), ("FOUR", "4")):
        item = keymap.keymap_items.new("bcry.abnormals", type=key, value="PRESS")
        item.properties.group_type = group
        _ADDON_KEYMAPS.append((keymap, item))


def shutdown():
    """Remove persistent viewport handlers and keymaps."""
    _ABNORMALS_VIEWPORT.shutdown()
    _ABNORMALS_OVERLAY["show"] = False
    while _ADDON_KEYMAPS:
        keymap, item = _ADDON_KEYMAPS.pop()
        with suppress(RuntimeError, ValueError, TypeError, AttributeError):
            keymap.keymap_items.remove(item)


classes = (
    BCRY_OT_abnormals,
    BCRY_OT_select_abnormal_group,
)
