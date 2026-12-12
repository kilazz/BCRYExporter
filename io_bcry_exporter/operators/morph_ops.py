# ------------------------------------------------------------------------------
# Name:        operators/morph_ops.py
# Purpose:     CryMorphTools port for Blender shape keys
# ------------------------------------------------------------------------------

from typing import ClassVar

import bpy
from bpy.props import BoolProperty, EnumProperty, StringProperty
from mathutils import kdtree

from .. import utils
from ..core.logger import bcPrint
from ..utils.scene_state import _attach_restoration_errors, _restore_step


def _copy_custom_normals(base_mesh, target_mesh):
    """Copy custom split normals, logging (not hiding) a failure."""
    if not base_mesh.has_custom_normals:
        return True
    try:
        target_mesh.normals_split_custom_set(
            [tuple(normal.vector) for normal in base_mesh.corner_normals]
        )
    except (AttributeError, RuntimeError, ValueError) as normals_error:
        bcPrint(
            f"Could not copy custom normals: {normals_error}",
            "warning",
        )
        return False
    return True


def _copy_mesh_data(base_mesh, target_mesh, coords):
    """Copy faces, UVs, colors and material slots from base mesh."""
    target_mesh.from_pydata(
        [tuple(co) for co in coords],
        [],
        [tuple(polygon.vertices) for polygon in base_mesh.polygons],
    )
    target_mesh.update()

    for source_layer in base_mesh.uv_layers:
        layer = target_mesh.uv_layers.new(name=source_layer.name)
        for index, data in enumerate(source_layer.data):
            if index < len(layer.data):
                layer.data[index].uv = data.uv

    for source_attr in base_mesh.color_attributes:
        if source_attr.domain not in {"CORNER", "POINT"}:
            continue
        target_attr = target_mesh.color_attributes.new(
            name=source_attr.name,
            type=source_attr.data_type,
            domain=source_attr.domain,
        )
        for index, data in enumerate(source_attr.data):
            if index >= len(target_attr.data):
                break
            if source_attr.data_type == "BYTE_COLOR":
                target_attr.data[index].color = data.color
            else:
                target_attr.data[index].color = data.color

    for index, source_edge in enumerate(base_mesh.edges):
        if index < len(target_mesh.edges):
            target_edge = target_mesh.edges[index]
            target_edge.use_edge_sharp = source_edge.use_edge_sharp
            target_edge.use_seam = source_edge.use_seam

    _copy_custom_normals(base_mesh, target_mesh)

    for material in base_mesh.materials:
        target_mesh.materials.append(material)
    for target_poly, source_poly in zip(target_mesh.polygons, base_mesh.polygons):
        target_poly.material_index = source_poly.material_index
        target_poly.use_smooth = source_poly.use_smooth
    target_mesh.update()


def _export_node_for(base):
    """Return the CryExportNode collection that holds `base`, if any."""
    for candidate in bpy.data.collections:
        if not utils.is_export_node(candidate):
            continue
        if any(item == candidate for item in base.users_collection):
            return candidate
        if any(
            any(child == item for item in base.users_collection)
            for child in candidate.children
        ):
            return candidate
    return None


def _make_target_object(base, coords, name, collection, use_helper=False):
    safe_name = utils.replace_invalid_rc_characters(name) or "Morph"
    mesh = bpy.data.meshes.new(safe_name + "_Mesh")
    _copy_mesh_data(base.data, mesh, coords)
    mesh.update()

    # Reuse an existing generated object with the same name instead of
    # creating `name.001`, `name.002`, ... outputs.
    obj = bpy.data.objects.get(safe_name)
    if obj is not None and obj.type == "MESH":
        previous_mesh = obj.data
        # Never destroy an original mesh datablock just because an output
        # name collides. Only prune meshes created by earlier BCRY outputs.
        was_generated_output = obj.get("cryengine_morph_name") == name
        obj.data = mesh
        if previous_mesh.users == 0 and was_generated_output:
            bpy.data.meshes.remove(previous_mesh)
    else:
        obj = bpy.data.objects.new(safe_name, mesh)
    if obj.name not in collection.objects:
        collection.objects.link(obj)
    # Register the morph output next to the base so the user can export it
    # right away. Morph tools only add links, they never move the base.
    export_node = _export_node_for(base)
    if export_node is not None and obj.name not in export_node.objects:
        export_node.objects.link(obj)
    obj.matrix_world = base.matrix_world.copy()
    if use_helper:
        helper = bpy.data.objects.get(f"Dummy_{name}")
        if helper is not None:
            obj.matrix_world = helper.matrix_world.copy()
    # Morph meshes keep the base topology, so vertex weights still match.
    if len(mesh.vertices) == len(base.data.vertices):
        group_lookup = {
            group.index: obj.vertex_groups.new(name=group.name)
            for group in base.vertex_groups
        }
        for vertex in base.data.vertices:
            for element in vertex.groups:
                target_group = group_lookup.get(element.group)
                if target_group is not None and element.weight > 0.0:
                    target_group.add([vertex.index], element.weight, "REPLACE")
    obj["cryengine_morph_name"] = name
    return obj


def _key_blocks(obj, morph_filter=""):
    if not obj.data.shape_keys:
        return []
    if morph_filter is None:
        return []
    if not isinstance(morph_filter, str):
        raise TypeError("morph_filter must be a string.")
    requested = [name.strip() for name in morph_filter.split(",") if name.strip()]
    blocks = []
    basis = _basis_key(obj)
    for key in obj.data.shape_keys.key_blocks:
        if key == basis:
            continue
        if requested and key.name not in requested:
            continue
        blocks.append(key)
    return blocks


def _basis_key(obj):
    keys = list(obj.data.shape_keys.key_blocks)
    if not keys:
        return None

    # Basis is identified by its relative-key links, not by its display name.
    for key in keys:
        if any(other != key and other.relative_key == key for other in keys):
            return key
    for key in keys:
        if key.relative_key == key:
            return key
    return keys[0] if keys[0].name == "Basis" else None


def _ensure_shape_keys(obj):
    if obj.data.shape_keys is None:
        obj.shape_key_add(name="Basis", from_mix=False)
    return obj.data.shape_keys


def _vertex_uvs(mesh):
    """Return one UV per vertex from the active UV layer, or None."""
    if not getattr(mesh, "uv_layers", None):
        return None
    layer = mesh.uv_layers.active
    if layer is None:
        return None
    uvs = [None] * len(mesh.vertices)
    for loop in mesh.loops:
        if uvs[loop.vertex_index] is None:
            uvs[loop.vertex_index] = layer.data[loop.index].uv.copy()
    if any(uv is None for uv in uvs):
        return None
    return uvs


def _transfer_coords(source, target, nearest=False, match_by_uv=False):
    source_keys = source.data.shape_keys
    if source_keys is None:
        return {}
    basis = _basis_key(source)
    if basis is None:
        return {}
    # Shape keys are stored in object-local space. Match and transfer in the
    # target-local space so different object transforms do not skew deltas.
    source_to_target = target.matrix_world.inverted_safe() @ source.matrix_world
    source_base = [source_to_target @ point.co for point in basis.data]
    source_uvs = _vertex_uvs(source.data) if match_by_uv else None
    target_uvs = _vertex_uvs(target.data) if match_by_uv else None
    uv_tree = None
    if match_by_uv and source_uvs is not None and target_uvs is not None:
        uv_tree = kdtree.KDTree(len(source_uvs))
        for index, uv in enumerate(source_uvs):
            uv_tree.insert((uv.x, uv.y, 0.0), index)
        uv_tree.balance()
    result = {}
    for key in source_keys.key_blocks:
        if key == basis:
            continue
        if (
            len(key.data) == len(target.data.vertices)
            and not nearest
            and uv_tree is None
        ):
            result[key.name] = [
                vertex.co + (source_to_target @ key.data[index].co - source_base[index])
                for index, vertex in enumerate(target.data.vertices)
            ]
            result[key.name] = [co.copy() for co in result[key.name]]
            continue
        if not source_base:
            continue
        if uv_tree is not None and len(source_uvs) == len(source_base):
            tree = uv_tree
            space_base = source_uvs
        else:
            tree = kdtree.KDTree(len(source_base))
            for index, co in enumerate(source_base):
                tree.insert(co, index)
            tree.balance()
            space_base = source_base
        target_base = [vertex.co.copy() for vertex in target.data.vertices]
        coords = []
        for index, co in enumerate(target_base):
            query = (
                (target_uvs[index].x, target_uvs[index].y, 0.0)
                if space_base is source_uvs
                else co
            )
            _found, source_index, _distance = tree.find(query)
            delta = (
                source_to_target @ key.data[source_index].co - source_base[source_index]
            )
            coords.append(co + delta)
        result[key.name] = coords
    return result


class BCRY_OT_bake_morphs(bpy.types.Operator):
    """Bake shape keys to CryEngine morph target meshes."""

    bl_label = "Bake Morphs"
    bl_idname = "bcry.bake_morphs"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    morph_filter: StringProperty(
        name="Morphs",
        description="Comma-separated shape key names; empty bakes all non-basis keys",
        default="",
    )
    collection_name: StringProperty(name="Collection", default="")
    align_to_helpers: BoolProperty(name="Align to Dummy Helpers", default=True)

    def execute(self, context):
        base = context.active_object if context is not None else None
        if base is None or base.type != "MESH":
            self.report({"ERROR"}, "Select a mesh with shape keys.")
            return {"CANCELLED"}
        morph_filter = getattr(self, "morph_filter", "")
        collection_name = getattr(self, "collection_name", "")
        if not isinstance(morph_filter, str):
            self.report({"ERROR"}, "Morph filter must be a string.")
            return {"CANCELLED"}
        if not isinstance(collection_name, str):
            self.report({"ERROR"}, "Collection name must be a string.")
            return {"CANCELLED"}
        keys = _key_blocks(base, morph_filter)
        if not keys:
            self.report({"ERROR"}, "No matching shape keys found.")
            return {"CANCELLED"}

        original_objects = {id(obj) for obj in bpy.data.objects}
        original_meshes = {id(mesh) for mesh in bpy.data.meshes}
        original_materials = {id(material) for material in bpy.data.materials}
        original_images = {id(image) for image in bpy.data.images}
        original_collections = {id(collection) for collection in bpy.data.collections}

        def restore_created_data():
            restoration_errors = []

            def remove_created(collection_name, original_ids, remove):
                for item in list(getattr(bpy.data, collection_name)):
                    if id(item) in original_ids:
                        continue
                    remove(item)

            _restore_step(
                "remove created morph objects",
                lambda: remove_created(
                    "objects",
                    original_objects,
                    lambda obj: bpy.data.objects.remove(obj, do_unlink=True),
                ),
                restoration_errors,
            )
            _restore_step(
                "remove created morph meshes",
                lambda: remove_created(
                    "meshes", original_meshes, bpy.data.meshes.remove
                ),
                restoration_errors,
            )
            _restore_step(
                "remove created morph materials",
                lambda: remove_created(
                    "materials", original_materials, bpy.data.materials.remove
                ),
                restoration_errors,
            )
            _restore_step(
                "remove created morph images",
                lambda: remove_created(
                    "images", original_images, bpy.data.images.remove
                ),
                restoration_errors,
            )
            _restore_step(
                "remove created morph collections",
                lambda: remove_created(
                    "collections", original_collections, bpy.data.collections.remove
                ),
                restoration_errors,
            )
            return restoration_errors

        try:
            name = collection_name.strip() or f"Morphs_{base.name}"
            collection = bpy.data.collections.get(name)
            if collection is None:
                collection = bpy.data.collections.new(name)
                context.scene.collection.children.link(collection)
            for key in keys:
                coords = [point.co.copy() for point in key.data]
                _make_target_object(
                    base,
                    coords,
                    f"{base.name}_{key.name}",
                    collection,
                    use_helper=self.align_to_helpers,
                )
        except BaseException as exception:  # noqa: BLE001 - preserve original
            restoration_errors = restore_created_data()
            _attach_restoration_errors(exception, restoration_errors)
            rendered_message = "\n".join(
                [str(exception), *getattr(exception, "__notes__", [])]
            )
            self.report({"ERROR"}, rendered_message)
            return {"CANCELLED"}

        self.report({"INFO"}, f"Baked {len(keys)} morph target(s).")
        return {"FINISHED"}


class BCRY_OT_extract_morph(bpy.types.Operator):
    """Add selected morph meshes as shape keys on the active mesh."""

    bl_label = "Extract Morph"
    bl_idname = "bcry.extract_morph"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    remove_source: BoolProperty(name="Remove Source Objects", default=False)

    def execute(self, context):
        base = context.active_object if context is not None else None
        sources = [
            obj
            for obj in ((context.selected_objects if context is not None else []) or [])
            if obj is not None and obj != base and obj.type == "MESH"
        ]
        if base is None or base.type != "MESH" or not sources:
            self.report({"ERROR"}, "Select base mesh first, then morph meshes.")
            return {"CANCELLED"}
        original_shape_keys = base.data.shape_keys
        original_key_names = (
            {key.name for key in original_shape_keys.key_blocks}
            if original_shape_keys is not None
            else set()
        )
        original_key_coordinates = (
            [
                (key.name, [vertex.co.copy() for vertex in key.data])
                for key in original_shape_keys.key_blocks
            ]
            if original_shape_keys is not None
            else []
        )

        try:
            keys = _ensure_shape_keys(base)
            existing_names = {key.name for key in keys.key_blocks}
            inverse = base.matrix_world.inverted_safe()
            depsgraph = context.evaluated_depsgraph_get()
            added = 0
            sources_to_remove = []
            for source in sources:
                source_data = source.data
                if source.modifiers or source_data.shape_keys is not None:
                    evaluated = source.evaluated_get(depsgraph)
                    if evaluated is not None and evaluated.type == "MESH":
                        source_data = evaluated.data
                if len(source_data.vertices) != len(base.data.vertices):
                    self.report(
                        {"WARNING"},
                        f"Skipping '{source.name}': vertex count mismatch.",
                    )
                    continue
                if source.name in existing_names:
                    self.report(
                        {"WARNING"},
                        f"Skipping '{source.name}': shape key already exists.",
                    )
                    continue
                key = base.shape_key_add(name=source.name, from_mix=False)
                for index, vertex in enumerate(source_data.vertices):
                    key.data[index].co = inverse @ (source.matrix_world @ vertex.co)
                existing_names.add(key.name)
                added += 1
                if self.remove_source:
                    sources_to_remove.append(source)
            for source in sources_to_remove:
                bpy.data.objects.remove(source, do_unlink=True)
        except BaseException as exception:  # noqa: BLE001 - preserve original
            restoration_errors = []
            current_keys = base.data.shape_keys

            def restore_original_keys():
                if current_keys is None:
                    return
                for key_name, coordinates in original_key_coordinates:
                    key = current_keys.key_blocks.get(key_name)
                    if key is None:
                        continue
                    for key_vertex, original in zip(key.data, coordinates):
                        key_vertex.co = original

            def remove_created_keys():
                if current_keys is None:
                    return
                for key in list(current_keys.key_blocks):
                    if key.name in original_key_names:
                        continue
                    base.shape_key_remove(key)

            _restore_step(
                "restore original shape keys", restore_original_keys, restoration_errors
            )
            _restore_step(
                "remove created shape keys", remove_created_keys, restoration_errors
            )
            _restore_step("update shape keys", base.data.update, restoration_errors)
            _attach_restoration_errors(exception, restoration_errors)
            rendered_message = "\n".join(
                [str(exception), *getattr(exception, "__notes__", [])]
            )
            self.report({"ERROR"}, rendered_message)
            return {"CANCELLED"}

        self.report({"INFO"}, f"Added {added} shape key(s).")
        return {"FINISHED"}


class BCRY_OT_transfer_morphs(bpy.types.Operator):
    """Transfer shape keys from active mesh to selected meshes."""

    bl_label = "Transfer Morphs"
    bl_idname = "bcry.transfer_morphs"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    nearest: BoolProperty(name="Nearest Vertex Fallback", default=True)
    match_by_uv: BoolProperty(
        name="Match by UV",
        description="Match vertices by UV coordinates instead of position (uses the active UV layers)",
        default=False,
    )
    overwrite_existing: BoolProperty(
        name="Overwrite Existing Keys",
        description="Replace target shape keys that already have the same name",
        default=False,
    )

    def execute(self, context):
        source = context.active_object if context is not None else None
        targets = [
            obj
            for obj in ((context.selected_objects if context is not None else []) or [])
            if obj is not None and obj != source and obj.type == "MESH"
        ]
        if source is None or source.type != "MESH" or not targets:
            self.report({"ERROR"}, "Select source mesh first, then target meshes.")
            return {"CANCELLED"}
        if source.data.shape_keys is None:
            self.report({"ERROR"}, "Source mesh has no shape keys.")
            return {"CANCELLED"}
        original_target_states = []
        for target in targets:
            target_keys = target.data.shape_keys
            original_target_states.append(
                (
                    target,
                    (
                        {key.name for key in target_keys.key_blocks}
                        if target_keys is not None
                        else set()
                    ),
                    (
                        [
                            (
                                key.name,
                                [vertex.co.copy() for vertex in key.data],
                            )
                            for key in target_keys.key_blocks
                        ]
                        if target_keys is not None
                        else []
                    ),
                )
            )

        try:
            added = 0
            for target in targets:
                coords_map = _transfer_coords(
                    source,
                    target,
                    nearest=self.nearest,
                    match_by_uv=getattr(self, "match_by_uv", False),
                )
                keys = _ensure_shape_keys(target)
                existing = {key.name for key in keys.key_blocks}
                for name, coords in coords_map.items():
                    key = keys.key_blocks.get(name)
                    if key is None:
                        key = target.shape_key_add(name=name, from_mix=False)
                    elif name in existing and not self.overwrite_existing:
                        continue
                    for index, co in enumerate(coords):
                        if index < len(key.data):
                            key.data[index].co = co
                    added += 1
        except BaseException as exception:  # noqa: BLE001 - preserve original
            restoration_errors = []
            reversed_states = list(reversed(original_target_states))
            for target_index, (
                target,
                original_names,
                original_coordinates,
            ) in enumerate(reversed_states):
                current_keys = target.data.shape_keys

                def restore_original_keys(
                    current_keys=current_keys,
                    original_coordinates=original_coordinates,
                ):
                    if current_keys is None:
                        return
                    for key_name, coordinates in original_coordinates:
                        key = current_keys.key_blocks.get(key_name)
                        if key is None:
                            continue
                        for key_vertex, original in zip(key.data, coordinates):
                            key_vertex.co = original

                def remove_created_keys(
                    target=target,
                    current_keys=current_keys,
                    original_names=original_names,
                ):
                    if current_keys is None:
                        return
                    for key in list(current_keys.key_blocks):
                        if key.name in original_names:
                            continue
                        target.shape_key_remove(key)

                def update_mesh(target=target):
                    target.data.update()

                _restore_step(
                    f"restore original shape keys on target {target_index}",
                    restore_original_keys,
                    restoration_errors,
                )
                _restore_step(
                    f"remove created shape keys on target {target_index}",
                    remove_created_keys,
                    restoration_errors,
                )
                _restore_step(
                    f"update shape keys on target {target_index}",
                    update_mesh,
                    restoration_errors,
                )
            _attach_restoration_errors(exception, restoration_errors)
            rendered_message = "\n".join(
                [str(exception), *getattr(exception, "__notes__", [])]
            )
            self.report({"ERROR"}, rendered_message)
            return {"CANCELLED"}

        self.report({"INFO"}, f"Transferred {added} shape key(s).")
        return {"FINISHED"}


class BCRY_OT_lod_morphs(bpy.types.Operator):
    """Bake base-mesh morphs onto selected LOD meshes."""

    bl_label = "LOD Morphs"
    bl_idname = "bcry.lod_morphs"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    def execute(self, context):
        if context is None:
            self.report({"ERROR"}, "No context.")
            return {"CANCELLED"}
        return bpy.ops.bcry.transfer_morphs(nearest=True)


class BCRY_OT_mirror_morphs(bpy.types.Operator):
    """Mirror shape-key deformation while preserving vertex indices."""

    bl_label = "Mirror Morphs"
    bl_idname = "bcry.mirror_morphs"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    axis: EnumProperty(
        name="Axis",
        items=(("X", "X", ""), ("Y", "Y", ""), ("Z", "Z", "")),
        default="X",
    )
    direction: EnumProperty(
        name="Direction",
        items=(("R_TO_L", "Right to Left", ""), ("L_TO_R", "Left to Right", "")),
        default="R_TO_L",
    )
    morph_filter: StringProperty(name="Morphs", default="")
    create_new: BoolProperty(name="Create New Keys", default=True)

    def execute(self, context):
        obj = context.active_object if context is not None else None
        if obj is None or obj.type != "MESH" or obj.data.shape_keys is None:
            self.report({"ERROR"}, "Select a mesh with shape keys.")
            return {"CANCELLED"}
        axes = {"X": 0, "Y": 1, "Z": 2}
        axis = getattr(self, "axis", "X")
        direction = getattr(self, "direction", "R_TO_L")
        morph_filter = getattr(self, "morph_filter", "")
        if axis not in axes:
            self.report({"ERROR"}, f"Invalid mirror axis: {axis!r}.")
            return {"CANCELLED"}
        if direction not in {"R_TO_L", "L_TO_R"}:
            self.report({"ERROR"}, f"Invalid mirror direction: {direction!r}.")
            return {"CANCELLED"}
        if not isinstance(morph_filter, str):
            self.report({"ERROR"}, "Morph filter must be a string.")
            return {"CANCELLED"}
        axis_index = axes[axis]
        basis = _basis_key(obj)
        if basis is None:
            self.report({"ERROR"}, "Shape keys have no basis key.")
            return {"CANCELLED"}
        base_coords = [point.co.copy() for point in basis.data]
        source_sign = 1.0 if direction == "R_TO_L" else -1.0
        target_sign = -source_sign

        source_indices = [
            index
            for index, co in enumerate(base_coords)
            if co[axis_index] * source_sign > 1e-6
        ]
        target_indices = [
            index
            for index, co in enumerate(base_coords)
            if co[axis_index] * target_sign > 1e-6
        ]
        if not source_indices or not target_indices:
            self.report({"ERROR"}, "No vertices found on the source/target side.")
            return {"CANCELLED"}

        tree = kdtree.KDTree(len(target_indices))
        for local_index, vertex_index in enumerate(target_indices):
            tree.insert(base_coords[vertex_index], local_index)
        tree.balance()

        original_key_names = {key.name for key in obj.data.shape_keys.key_blocks}
        original_key_coordinates = [
            (key.name, [vertex.co.copy() for vertex in key.data])
            for key in obj.data.shape_keys.key_blocks
        ]
        create_new = getattr(self, "create_new", True)
        if not isinstance(create_new, bool):
            self.report({"ERROR"}, "Create New Keys must be a boolean.")
            return {"CANCELLED"}
        if create_new:
            for key in _key_blocks(obj, morph_filter):
                output_name = f"{key.name}_{direction}"
                if output_name in original_key_names:
                    self.report(
                        {"ERROR"},
                        f"Shape key '{output_name}' already exists; "
                        "rejecting repeated mirror output.",
                    )
                    return {"CANCELLED"}

        try:
            changed = 0
            for key in _key_blocks(obj, morph_filter):
                deltas = {}
                for source_index in source_indices:
                    reflected = base_coords[source_index].copy()
                    reflected[axis_index] *= -1.0
                    _co, local_index, _distance = tree.find(reflected)
                    target_index = target_indices[local_index]
                    delta = (
                        key.data[source_index].co - basis.data[source_index].co
                    ).copy()
                    delta[axis_index] *= -1.0
                    deltas[target_index] = basis.data[target_index].co + delta

                if create_new:
                    output = obj.shape_key_add(
                        name=f"{key.name}_{direction}", from_mix=False
                    )
                    for index in range(len(output.data)):
                        output.data[index].co = basis.data[index].co
                else:
                    output = key
                for index, co in deltas.items():
                    output.data[index].co = co
                changed += 1
        except BaseException as exception:  # noqa: BLE001 - preserve original
            restoration_errors = []
            current_keys = obj.data.shape_keys

            def restore_original_keys():
                if current_keys is None:
                    return
                for key_name, coordinates in original_key_coordinates:
                    key = current_keys.key_blocks.get(key_name)
                    if key is None:
                        continue
                    for key_vertex, original in zip(key.data, coordinates):
                        key_vertex.co = original

            def remove_created_keys():
                if current_keys is None:
                    return
                for key in list(current_keys.key_blocks):
                    if key.name in original_key_names:
                        continue
                    obj.shape_key_remove(key)

            _restore_step(
                "restore original shape keys", restore_original_keys, restoration_errors
            )
            _restore_step(
                "remove created shape keys", remove_created_keys, restoration_errors
            )
            _restore_step("update shape keys", obj.data.update, restoration_errors)
            _attach_restoration_errors(exception, restoration_errors)
            rendered_message = "\n".join(
                [str(exception), *getattr(exception, "__notes__", [])]
            )
            self.report({"ERROR"}, rendered_message)
            return {"CANCELLED"}

        self.report({"INFO"}, f"Mirrored {changed} shape key(s).")
        return {"FINISHED"}


class BCRY_OT_pose_morph_shape(bpy.types.Operator):
    """Bake current armature-deformed shape into a new shape key."""

    bl_label = "Create Pose Shape"
    bl_idname = "bcry.pose_morph_shape"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    name: StringProperty(name="Shape Name", default="PoseShape")

    def execute(self, context):
        obj = context.active_object if context is not None else None
        if obj is None or obj.type != "MESH":
            self.report({"ERROR"}, "Select a mesh object.")
            return {"CANCELLED"}
        if not any(mod.type == "ARMATURE" for mod in obj.modifiers):
            self.report({"ERROR"}, "Object has no Armature modifier.")
            return {"CANCELLED"}

        name = getattr(self, "name", None)
        if not isinstance(name, str) or not name.strip():
            self.report({"ERROR"}, "Shape name must be a non-empty string.")
            return {"CANCELLED"}
        name = name.strip()

        existing = obj.data.shape_keys
        if existing is not None and any(
            block.name == name for block in existing.key_blocks
        ):
            self.report({"ERROR"}, f"Shape key '{name}' already exists.")
            return {"CANCELLED"}

        original_key_names = (
            {key.name for key in existing.key_blocks} if existing is not None else set()
        )
        original_key_coordinates = (
            [
                (key.name, [vertex.co.copy() for vertex in key.data])
                for key in existing.key_blocks
            ]
            if existing is not None
            else []
        )
        original_key_values = (
            [(key.name, key.value) for key in existing.key_blocks]
            if existing is not None
            else []
        )

        try:
            # Evaluate the rest pose without other shape-key influence.
            saved_values = {}
            if existing is not None:
                for block in existing.key_blocks:
                    saved_values[block.name] = block.value
                    block.value = 0.0
                context.view_layer.update()
            try:
                depsgraph = context.evaluated_depsgraph_get()
                evaluated = obj.evaluated_get(depsgraph)
                eval_mesh = evaluated.to_mesh()
                try:
                    coords = [vertex.co.copy() for vertex in eval_mesh.vertices]
                finally:
                    evaluated.to_mesh_clear()
            finally:
                if existing is not None:
                    for block in existing.key_blocks:
                        if block.name in saved_values:
                            block.value = saved_values[block.name]
                    context.view_layer.update()
            if len(coords) != len(obj.data.vertices):
                raise ValueError("Evaluated mesh vertex count mismatch.")

            _ensure_shape_keys(obj)
            key = obj.shape_key_add(name=name, from_mix=False)
            for index, co in enumerate(coords):
                key.data[index].co = co
        except BaseException as exception:  # noqa: BLE001 - preserve original
            restoration_errors = []
            current_keys = obj.data.shape_keys

            def restore_original_keys():
                if current_keys is None:
                    return
                for key_name, coordinates in original_key_coordinates:
                    key = current_keys.key_blocks.get(key_name)
                    if key is None:
                        continue
                    for key_vertex, original in zip(key.data, coordinates):
                        key_vertex.co = original

            def restore_original_values():
                if current_keys is None:
                    return
                for key_name, value in original_key_values:
                    key = current_keys.key_blocks.get(key_name)
                    if key is not None:
                        key.value = value

            def remove_created_keys():
                if current_keys is None:
                    return
                for key in list(current_keys.key_blocks):
                    if key.name in original_key_names:
                        continue
                    obj.shape_key_remove(key)

            def update_mesh():
                obj.data.update()
                context.view_layer.update()

            _restore_step(
                "restore original pose key coordinates",
                restore_original_keys,
                restoration_errors,
            )
            _restore_step(
                "remove created pose key", remove_created_keys, restoration_errors
            )
            _restore_step(
                "restore original pose key influences",
                restore_original_values,
                restoration_errors,
            )
            _restore_step(
                "update pose key restoration", update_mesh, restoration_errors
            )
            _attach_restoration_errors(exception, restoration_errors)
            rendered_message = "\n".join(
                [str(exception), *getattr(exception, "__notes__", [])]
            )
            self.report({"ERROR"}, rendered_message)
            return {"CANCELLED"}

        self.report({"INFO"}, f"Created pose shape '{name}'.")
        return {"FINISHED"}


classes = (
    BCRY_OT_bake_morphs,
    BCRY_OT_extract_morph,
    BCRY_OT_transfer_morphs,
    BCRY_OT_lod_morphs,
    BCRY_OT_mirror_morphs,
    BCRY_OT_pose_morph_shape,
)
