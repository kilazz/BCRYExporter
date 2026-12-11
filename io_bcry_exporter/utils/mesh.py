# ------------------------------------------------------------------------------
# Name:        utils/mesh.py
# Purpose:     Mesh evaluations, BMesh helpers, normal arrays, and cleanups
# ------------------------------------------------------------------------------

import sys

import bmesh
import bpy

from .scene_state import _attach_restoration_errors, _restore_step

_export_meshes = {}


def _restore_original_active(original_active):
    view_layer = bpy.context.view_layer
    if view_layer is not None:
        view_layer.objects.active = original_active


def _pop_cache_entry(object_):
    states = _export_meshes.get(object_)
    if not states:
        return
    states.pop()
    if not states:
        _export_meshes.pop(object_, None)


def _pop_and_clear_cache_entry(object_):
    states = _export_meshes.get(object_)
    if not states:
        return
    mesh_owner, _mesh = states.pop()
    if states:
        return
    _export_meshes.pop(object_, None)
    mesh_owner.to_mesh_clear()


def get_bmesh(object_, apply_modifiers=False):
    """Retrieves a BMesh representation of a mesh object."""
    view_layer = bpy.context.view_layer
    original_active = view_layer.objects.active if view_layer is not None else None

    mesh_owner = None
    bmesh_ = None
    had_previous = bool(_export_meshes.get(object_))
    mesh_created = False
    cache_appended = False
    try:
        if view_layer is not None:
            view_layer.objects.active = object_
        if apply_modifiers:
            view_layer.update()
            depsgraph = bpy.context.evaluated_depsgraph_get()
            mesh_owner = object_.evaluated_get(depsgraph)
        else:
            mesh_owner = object_
        mesh = mesh_owner.to_mesh()
        mesh_created = True
        _export_meshes.setdefault(object_, []).append((mesh_owner, mesh))
        cache_appended = True
        bmesh_ = bmesh.new()
        bmesh_.from_mesh(mesh)
        _restore_original_active(original_active)
        return bmesh_
    except BaseException as exception:
        restoration_errors = []
        if bmesh_ is not None:
            _restore_step("BMesh cleanup", bmesh_.free, restoration_errors)
        if cache_appended:
            _restore_step(
                "mesh cache cleanup",
                lambda: _pop_cache_entry(object_),
                restoration_errors,
            )
        elif not had_previous:
            _restore_step(
                "mesh cache cleanup",
                lambda: _export_meshes.pop(object_, None),
                restoration_errors,
            )
        if mesh_created and not had_previous:
            _restore_step(
                "temporary mesh cleanup", mesh_owner.to_mesh_clear, restoration_errors
            )
        # With an outer cache owner, inner temporary meshes are cleared last.
        _restore_step(
            "original active object",
            lambda: _restore_original_active(original_active),
            restoration_errors,
        )
        _attach_restoration_errors(exception, restoration_errors)
        raise


def clear_bmesh(object_, bmesh_):
    """Disposes of allocated BMesh + temporary mesh; source modifiers stay intact."""
    caller_exception = sys.exc_info()[1]
    restoration_errors = []
    bmesh_error = None
    try:
        bmesh_.free()
    except BaseException as exception:  # noqa: BLE001 - preserve original
        bmesh_error = exception

    _restore_step(
        "temporary mesh cleanup",
        lambda: _pop_and_clear_cache_entry(object_),
        restoration_errors,
    )

    if caller_exception is not None:
        if bmesh_error is not None:
            restoration_errors.insert(0, ("BMesh cleanup", bmesh_error))
        _attach_restoration_errors(caller_exception, restoration_errors)
        return
    if bmesh_error is not None:
        _attach_restoration_errors(bmesh_error, restoration_errors)
        raise bmesh_error
    if restoration_errors:
        raise restoration_errors[0][1]


def get_export_mesh(object_):
    """Returns the cached evaluated mesh for the object."""
    states = _export_meshes.get(object_)
    return states[-1][1] if states else object_.data


def bcry_split_modifier(object_):
    """Replaces Blender's 'Smooth by Angle' node group with an equivalent EDGE_SPLIT modifier.

    This ensures smooth normals are preserved correctly on export.
    """
    has_smooth_by_angle_modifier = False
    split_angle = 0
    use_edge_angle = False
    use_edge_sharp = False

    for modifier in list(object_.modifiers):
        # 'Smooth by Angle' is an Essential geometry node group, matched by prefix
        if modifier.name.startswith("Smooth by Angle"):
            use_edge_angle = True
            use_edge_sharp = not modifier["Socket_1"]
            split_angle = modifier["Input_1"]
            has_smooth_by_angle_modifier = True
            object_.modifiers.remove(modifier)
            break

    if has_smooth_by_angle_modifier:
        edge_split_modifier = object_.modifiers.new("BCRY_EDGE_SPLIT", "EDGE_SPLIT")
        edge_split_modifier.use_edge_angle = use_edge_angle
        edge_split_modifier.use_edge_sharp = use_edge_sharp
        edge_split_modifier.split_angle = split_angle


def remove_bcry_split_modifier(object_):
    """Cleans up the temporary EDGE_SPLIT modifier and restores the original node modifier."""
    edge_split_modifier = object_.modifiers.get("BCRY_EDGE_SPLIT")
    if edge_split_modifier:
        active_object = bpy.context.active_object
        bpy.context.view_layer.objects.active = object_

        # Restore the native geometry node group
        bpy.ops.object.modifier_add_node_group(
            asset_library_type="ESSENTIALS",
            asset_library_identifier="",
            relative_asset_identifier="geometry_nodes\\smooth_by_angle.blend\\NodeTree\\Smooth by Angle",
        )

        for modifier in object_.modifiers:
            if modifier.name.startswith("Smooth by Angle"):
                modifier.name = "Smooth by Angle"
                modifier["Input_1"] = edge_split_modifier.split_angle
                modifier["Socket_1"] = not edge_split_modifier.use_edge_sharp
                bpy.context.view_layer.objects.active = active_object
                break

        object_.modifiers.remove(edge_split_modifier)


def get_tessfaces(bmesh_):
    """Calculate loop triangles and map them to face-index-aligned arrays."""
    bmesh_.faces.ensure_lookup_table()
    # Blender 5.2 returns the triangle list; older builds store it on BMesh.
    triangles = bmesh_.calc_loop_triangles()
    if triangles is None:
        triangles = getattr(bmesh_, "loop_triangles", ())

    tessfaces = [[] for _face in bmesh_.faces]
    for triangle in triangles:
        face_index = triangle[0].face.index
        if 0 <= face_index < len(tessfaces):
            tessfaces[face_index].append([loop.vert.index for loop in triangle])

    return tessfaces


def _loop_normal(loop):
    normal = loop.calc_normal()
    if normal.length < 1e-8:
        normal = loop.vert.normal.copy()
    if normal.length > 1e-8:
        normal.normalize()
    return normal


def get_custom_normals(bmesh_, use_edge_angle, split_angle):
    """Return per-corner custom/smooth normals for every face loop."""
    return [
        component
        for face in bmesh_.faces
        for loop in face.loops
        for component in _loop_normal(loop)
    ]


def get_normal_array(bmesh_, use_edge_angle, use_edge_sharp, split_angle):
    """Return per-corner normals; Blender already contains evaluated splitting."""
    return get_custom_normals(bmesh_, use_edge_angle, split_angle)


def check_sharp_edges(vertex, current_face, previous_face, target_face):
    """Helper recursion to identify split border edges."""
    for trans_edge in current_face.edges:
        if trans_edge in vertex.link_edges:
            for neighbor_face in trans_edge.link_faces:
                if neighbor_face == current_face or neighbor_face == previous_face:
                    continue
                if trans_edge.smooth:
                    if neighbor_face == target_face:
                        return True
                    else:
                        new_previous_face = current_face
                        return check_sharp_edges(
                            vertex, neighbor_face, new_previous_face, target_face
                        )

    return False


def remove_unused_meshes():
    """Removes orphan meshes with 0 users to free system memory."""
    for mesh in bpy.data.meshes:
        if mesh.users == 0:
            bpy.data.meshes.remove(mesh)


def remove_unused_actions():
    """Cleans up temporary animation actions containing the '+bcry' tag."""
    for action in bpy.data.actions:
        if "+bcry" in action.name:
            bpy.data.actions.remove(action)
