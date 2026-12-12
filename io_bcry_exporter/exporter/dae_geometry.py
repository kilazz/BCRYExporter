# ------------------------------------------------------------------------------
# Name:        exporter/dae_geometry.py
# Purpose:     COLLADA static/skinned geometry compiler and scene graph writer
# ------------------------------------------------------------------------------

import os
from time import process_time
from types import SimpleNamespace

import bpy
from mathutils import Matrix

from .. import utils
from ..core import exceptions
from ..core.logger import bcPrint
from ..engine import udp
from ..engine.compiler import RCInstance
from .dae_base import CrytekDaeExporterBase
from .materials import (
    is_skeleton_only_group,
    skeleton_placeholder_material_name,
)


def _merge_chrparams_directives(primary, stored_values):
    """Merge export-setting directives with imported ones.

    Primary (user) entries come first and win; stored entries are
    appended when non-empty and not already present. Empty values
    are dropped.
    """
    merged = [entry.strip() for entry in (primary or ()) if str(entry).strip()]
    for entry in stored_values or ():
        value = str(entry).strip()
        if value and value not in merged:
            merged.append(value)
    return merged


def _chrparams_stored_metadata(armature):
    """Return chrparams sections stashed by the importer, or {}.

    The importer stores limb IK, ADIK targets, Lod joint lists and
    AnimationList directives as JSON on the armature
    (`bcry_chrparams_json`); broken JSON logs a warning and is
    ignored so the auto-built sections still export.
    """
    if armature is None:
        return {}
    try:
        raw = armature.get("bcry_chrparams_json")
    except (AttributeError, TypeError, RuntimeError, ValueError) as error:
        bcPrint(
            f"Could not read chrparams metadata from {armature!r}: {error}",
            "warning",
        )
        return {}
    if not raw:
        return {}
    import json as _json

    try:
        data = _json.loads(str(raw))
    except (TypeError, ValueError) as error:
        bcPrint(
            f"Ignoring broken chrparams metadata on {armature.name!r}: {error}",
            "warning",
        )
        return {}
    return data if isinstance(data, dict) else {}


def _first_chrparams_entry(value):
    """Return the first non-empty line of a multi-line chrparams setting."""
    entries = utils.chrparams_entries(value)
    return entries[0] if entries else ""


def output_directory_glob(directory, filename):
    """Yield paths in `directory` whose name matches `filename` case-insensitively."""
    import glob as _glob

    exact = os.path.join(directory, filename)
    if os.path.isfile(exact):
        yield exact
        return
    stem = os.path.splitext(filename)[0]
    suffix = os.path.splitext(filename)[1]
    for candidate in _glob.glob(os.path.join(directory, f"{stem}*{suffix}")):
        if os.path.basename(candidate).casefold() == filename.casefold():
            yield candidate


def _snapshot_export_names(just_selected=False):
    """Snapshot source names that `clean_file()` may rename."""
    groups = list(utils.get_export_nodes(just_selected))
    collections = {id(group): (group, group.name) for group in groups}
    objects = {}
    data_blocks = {}
    bones = {}

    for group in groups:
        for obj in group.objects:
            objects[id(obj)] = (obj, obj.name)
            if obj.data is not None:
                data_blocks[id(obj.data)] = (obj.data, obj.data.name)
            if obj.type == "ARMATURE" and obj.data is not None:
                armature_bones = {
                    id(bone): (bone, bone.name) for bone in obj.data.bones
                }
                bones.update(armature_bones)

    return {
        "collections": list(collections.values()),
        "objects": list(objects.values()),
        "data": list(data_blocks.values()),
        "bones": list(bones.values()),
    }


def _restore_export_names(snapshot):
    """Restore names, temporarily clearing collisions before restoring originals."""
    renamed = [
        (item, name, key) for key, entries in snapshot.items() for item, name in entries
    ]
    if not renamed:
        return

    # Free every current name first, preserving existing `.001` collision states.
    for item, _name, key in renamed:
        if key == "data":
            item.name = f"__bcry_restore_data_{id(item):x}"
        else:
            item.name = f"__bcry_restore_{id(item):x}"

    for item, name, _key in renamed:
        item.name = name


def _batch_detected_bone_filter(bpy_module):
    """Return the batch-detected bone name from the scene, or None.

    Batch export (E01) stores the filename-detected bone in
    ``scene["bcry_batch_detected_bone"]``. When set, bone lists are
    restricted to the subtree rooted at that bone so only the
    detected bone (+ descendants) is written; otherwise the full
    skeleton is written as before.
    """
    try:
        value = bpy_module.context.scene.get("bcry_batch_detected_bone")
    except (AttributeError, TypeError, RuntimeError, ValueError) as error:
        bcPrint(
            f"Could not read batch-detected bone name: {error}",
            "warning",
        )
        return None
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _filter_bone_subtree(bones, detected_name):
    """Keep only the bone whose name matches `detected_name` (casefolded
    substring match in the spirit of `_detect_bone`), plus its subtree.
    Returns the filtered root list (empty when nothing matches).
    """
    if not detected_name:
        return list(bones)
    needle = detected_name.casefold()
    stack = list(bones)
    while stack:
        bone = stack.pop(0)
        if needle in bone.name.casefold():
            return [bone]
        stack.extend(bone.children)
    return []


class CrytekDaeExporter(CrytekDaeExporterBase):
    """COLLADA Exporter class specializing in static, animated, and skinned geometries."""

    def __init__(self, config, node_types=None, only_node=None):
        super().__init__(config)
        # The `.anm` pass runs in its own document: RC rejects two export nodes
        # that animate nodes with the same id inside one COLLADA file.
        self._node_types = node_types or ("cgf", "cga", "chr", "skin")
        # One export node per document when set (see `_export_geometry_nodes`):
        # RC builds one material library per scene, so several chr/skin
        # groups sharing meshes in one DAE lose their material subsets.
        self._only_node = only_node
        # Shape-key target geometries written by `_export_library_geometries`,
        # keyed by (export node, mesh object name); `_process_bones` reads it.
        self._morph_targets = {}

    def _export_nodes(self):
        """Return export nodes that this pass writes."""
        nodes = [
            node
            for node in utils.get_export_nodes(self._config.export_selected_nodes)
            if utils.get_node_type(node) in self._node_types
        ]
        if self._only_node is not None:
            nodes = [node for node in nodes if node.name == self._only_node]
        return nodes

    def export(self):
        """Executes the complete geometry compilation pass writing DAE structures to disk."""
        self._prepare_for_export()
        self._snapshot_origin_transforms()

        root_element = self._doc.createElement("collada")
        root_element.setAttribute(
            "xmlns", "http://www.collada.org/2005/11/COLLADASchema"
        )
        root_element.setAttribute("version", "1.4.1")
        self._doc.appendChild(root_element)

        # Populate COLLADA boilerplate
        self._create_file_header(root_element)

        if self._config.generate_materials:
            self._m_exporter.generate_materials()

        self._export_library_cameras(root_element)
        self._export_library_lights(root_element)
        self._export_library_images(root_element)
        self._export_library_effects(root_element)
        self._export_library_materials(root_element)

        # Export geometry nodes
        self._export_library_geometries(root_element)

        utils.add_fakebones()
        try:
            self._export_library_controllers(root_element)
            self._export_library_animation_clips_and_animations(root_element)
            self._export_library_visual_scenes(root_element)
        except RuntimeError as e:
            bcPrint(f"RuntimeError during scene graph export: {e}", "error")
            raise
        finally:
            utils.remove_fakebones()

        self._export_scene(root_element)

        # Trigger RC compiler
        converter = RCInstance(self._config)
        converter.convert_dae(self._doc)

        if "anm" not in self._node_types:
            self._write_scripts()

    def _prepare_for_export(self):
        """Sanitizes names, checks material slots and normalizes vertex weights."""
        for group in self._export_nodes():
            for object_ in group.objects:
                if object_.type != "MESH":
                    continue
                if object_.data.polygons:
                    if not object_.material_slots:
                        raise exceptions.BCryException(
                            f"Mesh {object_.name!r} has no material slot."
                        )
                    for index, slot in enumerate(object_.material_slots):
                        if slot.material is None:
                            raise exceptions.BCryException(
                                f"Mesh {object_.name!r} has empty material slot {index + 1}."
                            )
                for polygon in object_.data.polygons:
                    index = polygon.material_index
                    if (
                        index < 0
                        or index >= len(object_.material_slots)
                        or object_.material_slots[index].material is None
                    ):
                        raise exceptions.BCryException(
                            f"Mesh {object_.name!r} has faces using empty material slot {index + 1}."
                        )

        utils.clean_file(self._config.export_selected_nodes)

        if self._config.fix_weights:
            utils.fix_weights()

    def _write_scripts(self):
        """Triggers standard base configurations on complete operations.

        Per-node passes (chr/skin groups exported one document at a
        time) skip sidecars entirely: `_export_geometry_nodes` writes
        them once with the main config, which sees every group.
        """
        config = self._config
        if getattr(config, "is_geometry_node_pass", False):
            return
        filepath = utils.strip_extension_from_path(config.filepath)

        model_name = ""
        for group in self._export_nodes():
            # The CDF Model must name the skeleton .chr; a skin group
            # is a part, never the character model itself.
            if utils.get_node_type(group) == "chr":
                model_name = utils.get_node_name(group)
                break
        if not model_name:
            for group in self._export_nodes():
                if utils.get_node_type(group) in ("chr", "skin"):
                    model_name = utils.get_node_name(group)
                    break
        folder = os.path.basename(os.path.dirname(os.path.abspath(config.filepath)))

        if config.make_chrparams:
            chrparams_path = f"{filepath}.chrparams"
            armature = None
            for group in self._export_nodes():
                if utils.get_node_type(group) != "chr":
                    continue
                try:
                    armature = utils.get_armature_from_node(group)
                except RuntimeError as error:
                    bcPrint(
                        f"Cannot build chrparams sections for {group.name!r}: {error}",
                        "warning",
                    )
                    continue
                break
            if armature is None and self._export_nodes():
                for group in self._export_nodes():
                    if utils.get_node_type(group) != "skin":
                        continue
                    try:
                        armature = utils.get_armature_from_node(group)
                    except RuntimeError as error:
                        bcPrint(
                            f"Cannot build chrparams sections for {group.name!r}: {error}",
                            "warning",
                        )
                        continue
                    break
            joint_levels = (
                utils.chrparams_joint_levels_for_armature(armature)
                if armature is not None
                else ()
            )
            limb_ik = (
                utils.chrparams_limb_ik_for_armature(armature)
                if armature is not None
                else ()
            )
            adik_targets = utils.chrparams_adik_targets_for_armature(armature)
            stored = _chrparams_stored_metadata(armature)
            if stored:
                # Imported chrparams win over the auto-built sections:
                # handles and joint lists survive the round trip.
                if stored.get("limb_ik"):
                    limb_ik = stored["limb_ik"]
                if stored.get("adik_targets"):
                    adik_targets = stored["adik_targets"]
                if stored.get("joint_levels"):
                    joint_levels = [
                        (int(level), list(names))
                        for level, names in stored["joint_levels"]
                    ]
            # AnimationList directives: export settings first, then
            # ones stashed by the importer; stored values only fill
            # fields the user left empty.
            includes = _merge_chrparams_directives(
                utils.chrparams_entries(getattr(config, "chrparams_include", "")),
                stored.get("includes") if stored else None,
            )
            anim_events = _merge_chrparams_directives(
                [_first_chrparams_entry(getattr(config, "chrparams_anim_events", ""))],
                [stored.get("anim_events")]
                if stored and stored.get("anim_events")
                else None,
            )
            anim_events = anim_events[0] if anim_events else ""
            tracks_databases = _merge_chrparams_directives(
                utils.chrparams_entries(
                    getattr(config, "chrparams_tracks_databases", "")
                ),
                stored.get("tracks_databases") if stored else None,
            )
            chr_contents = utils.generate_file_contents(
                "chrparams",
                folder=folder,
                joint_levels=joint_levels,
                limb_ik=limb_ik,
                adik_targets=adik_targets,
                includes=includes,
                anim_events=anim_events,
                tracks_databases=tracks_databases,
            )
            utils.generate_file(chrparams_path, chr_contents, overwrite=True)

        if config.make_cdf:
            cdf_path = f"{filepath}.cdf"
            output_directory = os.path.dirname(os.path.abspath(config.filepath))
            skin_files = []
            for group in self._export_nodes():
                if utils.get_node_type(group) != "skin":
                    continue
                candidate = os.path.join(output_directory, group.name)
                if not os.path.isfile(candidate):
                    matches = sorted(
                        output_directory_glob(output_directory, group.name)
                    )
                    candidate = matches[0] if matches else candidate
                skin_files.append(candidate)
            cdf_contents = utils.generate_file_contents(
                "cdf",
                name=model_name,
                attachments=utils.cdf_attachment_records(),
                skin_files=skin_files,
                game_dir=getattr(config, "game_dir", ""),
            )
            utils.generate_file(cdf_path, cdf_contents, overwrite=True)

    def write_scripts_only(self):
        """Write the .cdf/.chrparams sidecars without a DAE document."""
        self._write_scripts()

    # ------------------------------------------------------------------------------
    # Library Geometries
    # ------------------------------------------------------------------------------

    def _export_library_geometries(self, parent_element):
        """Assembles the primary geometric meshes library, building normal/UV streams.

        Skinned meshes with shape keys also get one target geometry per
        non-basis key, right after the base geometry. The Resource
        Compiler reads the target positions from those geometries and
        names each morph after the geometry `name` attribute, so the
        target name is the sanitized shape key name.
        """
        libgeo = self._doc.createElement("library_geometries")
        parent_element.appendChild(libgeo)
        self._morph_targets = {}
        self._skeleton_placeholders = {}
        self._write_skeleton_placeholder_geometries(libgeo)

        written_geometries = set()
        self._geometry_name_by_pointer = {}
        for collection in self._export_nodes():
            for object_ in collection.objects:
                if object_.type != "MESH":
                    continue
                # One mesh can sit in several groups (a .chr plus its
                # .skin parts). Write its geometry once and let every
                # group reference the single id; RC rejects a document
                # where the same geometry appears under two names.
                geometry_key = object_.as_pointer()
                if geometry_key in written_geometries:
                    continue
                written_geometries.add(geometry_key)

                apply_modifiers = self._config.apply_modifiers
                if utils.get_node_type(collection) in ("chr", "skin"):
                    apply_modifiers = False

                bmesh_ = None
                try:
                    bmesh_ = utils.get_bmesh(object_, apply_modifiers)
                    geometry_node = self._doc.createElement("geometry")
                    geometry_name = utils.get_geometry_name(collection, object_)
                    self._geometry_name_by_pointer[object_.as_pointer()] = geometry_name
                    geometry_node.setAttribute("id", geometry_name)
                    mesh_node = self._doc.createElement("mesh")

                    bcPrint(f'"{object_.name}" object is being processed...')

                    start_time = process_time()
                    self._write_positions(bmesh_, mesh_node, geometry_name)
                    bcPrint(f"Positions written: {process_time() - start_time:.4f}s")

                    start_time = process_time()
                    self._write_normals(object_, bmesh_, mesh_node, geometry_name)
                    bcPrint(f"Normals written: {process_time() - start_time:.4f}s")

                    start_time = process_time()
                    self._write_uvs(object_, bmesh_, mesh_node, geometry_name)
                    bcPrint(f"UVs written: {process_time() - start_time:.4f}s")

                    start_time = process_time()
                    self._write_vertex_colors(object_, bmesh_, mesh_node, geometry_name)
                    bcPrint(f"Colors written: {process_time() - start_time:.4f}s")

                    start_time = process_time()
                    self._write_vertices(mesh_node, geometry_name)
                    bcPrint(f"Vertices written: {process_time() - start_time:.4f}s")

                    start_time = process_time()
                    self._write_triangle_list(object_, bmesh_, mesh_node, geometry_name)
                    bcPrint(
                        f"Triangle list written: {process_time() - start_time:.4f}s"
                    )

                    extra = self._create_double_sided_extra("MAYA")
                    mesh_node.appendChild(extra)
                    geometry_node.appendChild(mesh_node)
                    libgeo.appendChild(geometry_node)

                    targets = self._morph_target_geometries(
                        libgeo, collection, object_, bmesh_
                    )
                    if targets:
                        self._morph_targets[(id(collection), object_.name)] = targets
                finally:
                    if bmesh_ is not None:
                        utils.clear_bmesh(object_, bmesh_)
                bcPrint(
                    f'"{object_.name}" object complete for node "{collection.name}".'
                )

    def _skeleton_placeholder(self, group):
        """Return (geometry_name, armature) for a skeleton-only .chr group."""
        stored = getattr(self, "_skeleton_placeholders", {}).get(group.name)
        if stored is not None:
            return stored
        if not is_skeleton_only_group(group):
            return None
        armature = next((obj for obj in group.objects if obj.type == "ARMATURE"), None)
        if armature is None:
            return None
        node_name = utils.get_node_name(group)
        geometry_name = f"{node_name}_placeholder_geometry"
        stored = (geometry_name, armature)
        self._skeleton_placeholders[group.name] = stored
        return stored

    def _write_skeleton_placeholder_geometries(self, libgeo):
        """Write a tiny cube per skeleton-only .chr group.

        RC writes the compiled bone chunk only when a DAE mesh carries
        a skin controller (SetSkinningInfoCGF + CompileToCHR), so a
        pure bone hierarchy compiles to an empty skeleton. The cube
        carries no rendering meaning: its single material is the
        placeholder sub-material written for the group, and `#3` in
        the C3 reference skeleton keeps the same role.
        """
        written = set()
        for collection in self._export_nodes():
            stored = self._skeleton_placeholder(collection)
            if stored is None:
                continue
            geometry_name, _armature = stored
            if (
                geometry_name in written
                or geometry_name
                in getattr(self, "_geometry_name_by_pointer", {}).values()
            ):
                continue
            written.add(geometry_name)

            positions = [
                -0.25,
                -0.25,
                -0.25,
                -0.25,
                -0.25,
                0.25,
                -0.25,
                0.25,
                -0.25,
                -0.25,
                0.25,
                0.25,
                0.25,
                -0.25,
                -0.25,
                0.25,
                -0.25,
                0.25,
                0.25,
                0.25,
                -0.25,
                0.25,
                0.25,
                0.25,
            ]
            normals = [
                -1.0,
                0.0,
                0.0,
                -1.0,
                0.0,
                0.0,
                -1.0,
                0.0,
                0.0,
                -1.0,
                0.0,
                0.0,
                0.0,
                1.0,
                0.0,
                0.0,
                1.0,
                0.0,
                0.0,
                1.0,
                0.0,
                0.0,
                1.0,
                0.0,
                1.0,
                0.0,
                0.0,
                1.0,
                0.0,
                0.0,
                1.0,
                0.0,
                0.0,
                1.0,
                0.0,
                0.0,
                0.0,
                -1.0,
                0.0,
                0.0,
                -1.0,
                0.0,
                0.0,
                -1.0,
                0.0,
                0.0,
                -1.0,
                0.0,
                0.0,
                0.0,
                1.0,
                0.0,
                0.0,
                1.0,
                0.0,
                0.0,
                1.0,
                0.0,
                0.0,
                1.0,
                0.0,
                -1.0,
                0.0,
                0.0,
                -1.0,
                0.0,
                0.0,
                -1.0,
                0.0,
                0.0,
                -1.0,
                0.0,
            ]
            uvs = [
                0.0,
                0.0,
                1.0,
                0.0,
                1.0,
                1.0,
                0.0,
                1.0,
            ] * 3
            tris = [
                0,
                1,
                3,
                0,
                3,
                2,
                2,
                3,
                7,
                2,
                7,
                6,
                6,
                7,
                5,
                6,
                5,
                4,
                4,
                5,
                1,
                4,
                1,
                0,
                0,
                2,
                6,
                0,
                6,
                4,
                1,
                5,
                7,
                1,
                7,
                3,
            ]

            geometry_node = self._doc.createElement("geometry")
            geometry_node.setAttribute("id", geometry_name)
            mesh_node = self._doc.createElement("mesh")
            mesh_node.appendChild(
                utils.write_source(f"{geometry_name}-pos", "float", positions, "XYZ")
            )
            mesh_node.appendChild(
                utils.write_source(f"{geometry_name}-normal", "float", normals, "XYZ")
            )
            mesh_node.appendChild(
                utils.write_source(f"{geometry_name}-uvs", "float", uvs, "ST")
            )
            self._write_vertices(mesh_node, geometry_name)

            material_name = skeleton_placeholder_material_name(collection)
            triangles = self._doc.createElement("triangles")
            triangles.setAttribute("material", material_name)
            triangles.setAttribute("count", str(len(tris) // 3))
            triangles.appendChild(utils.write_input(geometry_name, 0, "vtx", "VERTEX"))
            triangles.appendChild(
                utils.write_input(geometry_name, 1, "normal", "NORMAL")
            )
            triangles.appendChild(
                utils.write_input(geometry_name, 2, "uvs", "TEXCOORD")
            )
            indices = []
            for index in tris:
                indices.extend((index, index, 0))
            p_node = self._doc.createElement("p")
            p_node.appendChild(
                self._doc.createTextNode(" ".join(map(str, indices)) + " ")
            )
            triangles.appendChild(p_node)
            mesh_node.appendChild(triangles)
            mesh_node.appendChild(self._create_double_sided_extra("MAYA"))
            geometry_node.appendChild(mesh_node)
            libgeo.appendChild(geometry_node)

    def _write_skeleton_placeholder_controller(self, library_node, group):
        """Write the skin controller that makes RC emit the bone chunk."""
        stored = self._skeleton_placeholder(group)
        if stored is None:
            return
        geometry_name, armature = stored
        ctrl_id = f"{armature.name}_placeholder"
        if ctrl_id in getattr(self, "_written_placeholder_controllers", set()):
            return
        self._written_placeholder_controllers = getattr(
            self, "_written_placeholder_controllers", set()
        ) | {ctrl_id}

        bones = utils.get_bones(armature)
        if not bones:
            return

        controller_node = self._doc.createElement("controller")
        controller_node.setAttribute("id", ctrl_id)
        skin_node = self._doc.createElement("skin")
        skin_node.setAttribute("source", f"#{geometry_name}")
        controller_node.appendChild(skin_node)

        bind_shape_matrix = self._doc.createElement("bind_shape_matrix")
        utils.write_matrix(Matrix(), bind_shape_matrix)
        skin_node.appendChild(bind_shape_matrix)

        bone_names = [
            self._get_dae_bone_name(bone, group)
            + self._create_ik_properties(bone, armature)
            for bone in bones
        ]
        skin_node.appendChild(
            utils.write_source(f"{ctrl_id}-joints", "IDREF", bone_names, [])
        )

        matrices = []
        for bone in bones:
            pose_bone = armature.pose.bones.get(bone.name)
            if pose_bone is None:
                raise exceptions.BCryException(
                    f"Bone {bone.name!r} of armature {armature.name!r} has no pose "
                    "bone; cannot write its inverse bind matrix."
                )
            matrices.extend(
                utils.matrix_to_array(utils.transform_bone_matrix(pose_bone))
            )
        skin_node.appendChild(
            utils.write_source(f"{ctrl_id}-matrices", "float4x4", matrices, [])
        )

        vertex_count = 8
        skin_node.appendChild(
            utils.write_source(f"{ctrl_id}-weights", "float", [1.0] * vertex_count, [])
        )

        vertex_weights = self._doc.createElement("vertex_weights")
        vertex_weights.setAttribute("count", str(vertex_count))
        vertex_weights.appendChild(utils.write_input(ctrl_id, 0, "joints", "JOINT"))
        vertex_weights.appendChild(utils.write_input(ctrl_id, 1, "weights", "WEIGHT"))
        vcount = self._doc.createElement("vcount")
        vcount.appendChild(
            self._doc.createTextNode("".join("1 " for _ in range(vertex_count)))
        )
        vertex_weights.appendChild(vcount)
        weights_text = "".join(f"0 {index} " for index in range(vertex_count))
        v_node = self._doc.createElement("v")
        v_node.appendChild(self._doc.createTextNode(weights_text))
        vertex_weights.appendChild(v_node)
        skin_node.appendChild(vertex_weights)

        joints = self._doc.createElement("joints")
        joints.appendChild(utils.write_input(ctrl_id, None, "joints", "JOINT"))
        joints.appendChild(
            utils.write_input(ctrl_id, None, "matrices", "INV_BIND_MATRIX")
        )
        skin_node.appendChild(joints)
        library_node.appendChild(controller_node)

    def _morph_keys(self, object_):
        """Return the exportable (non-basis) shape keys of a skinned mesh.

        RC only writes morph targets for characters, so static geometry
        keeps its shape keys out of the COLLADA document. The basis key
        is found by its relative-key links, the same rule the Morph
        Tools use, so a renamed "Basis" still counts as the basis.
        """
        shape_keys = getattr(getattr(object_, "data", None), "shape_keys", None)
        if shape_keys is None:
            return []
        blocks = list(shape_keys.key_blocks)
        if len(blocks) < 2:
            return []
        basis = None
        for block in blocks:
            if any(other != block and other.relative_key == block for other in blocks):
                basis = block
                break
        if basis is None:
            for block in blocks:
                if block.relative_key == block:
                    basis = block
                    break
        if basis is None and blocks[0].name == "Basis":
            basis = blocks[0]
        if basis is None:
            bcPrint(
                f"Mesh {object_.name!r} has shape keys but no basis key; "
                "morph targets are skipped.",
                "warning",
            )
            return []
        if len(basis.data) != len(object_.data.vertices):
            bcPrint(
                f"Mesh {object_.name!r} shape key {basis.name!r} does not "
                "match the vertex count; morph targets are skipped.",
                "warning",
            )
            return []
        keys = []
        for block in blocks:
            if block == basis:
                continue
            if len(block.data) != len(object_.data.vertices):
                bcPrint(
                    f"Mesh {object_.name!r} shape key {block.name!r} does not "
                    "match the vertex count; morph target is skipped.",
                    "warning",
                )
                continue
            if not utils.replace_invalid_rc_characters(block.name):
                bcPrint(
                    f"Mesh {object_.name!r} shape key {block.name!r} has no "
                    "usable name; morph target is skipped.",
                    "warning",
                )
                continue
            keys.append(block)
        return keys

    def _morph_target_geometries(self, libgeo, collection, object_, bmesh_):
        """Write one target geometry per shape key; return their names.

        Only positions differ from the base geometry: RC reads the
        target vertex positions and diffs them against the base, so
        normals, UVs and faces are copied from the base stream layout.
        """
        if utils.get_node_type(collection) not in ("chr", "skin"):
            return []
        if utils.is_bone_geometry(object_) or utils.is_fakebone(object_):
            return []
        keys = self._morph_keys(object_)
        if not keys:
            return []

        base_name = utils.get_geometry_name(collection, object_)
        targets = []
        for key in keys:
            morph_name = utils.replace_invalid_rc_characters(key.name)
            target_name = f"{base_name}_morph_{morph_name}"
            float_positions = []
            for point in key.data:
                float_positions.extend(point.co)
            if len(float_positions) != 3 * len(bmesh_.verts):
                bcPrint(
                    f"Mesh {object_.name!r} shape key {key.name!r} does not "
                    "match the exported vertex count; morph target is skipped.",
                    "warning",
                )
                continue
            geometry_node = self._doc.createElement("geometry")
            geometry_node.setAttribute("id", target_name)
            geometry_node.setAttribute("name", morph_name)
            mesh_node = self._doc.createElement("mesh")
            source = utils.write_source(
                f"{target_name}-pos", "float", float_positions, "XYZ"
            )
            mesh_node.appendChild(source)
            self._write_vertices(mesh_node, target_name)
            self._write_triangle_list(object_, bmesh_, mesh_node, target_name)
            extra = self._create_double_sided_extra("MAYA")
            mesh_node.appendChild(extra)
            geometry_node.appendChild(mesh_node)
            libgeo.appendChild(geometry_node)
            targets.append(target_name)
        return targets

    def _write_positions(self, bmesh_, mesh_node, geometry_name):
        """Extracts and writes absolute vertex coordinates."""
        float_positions = []
        for vertex in bmesh_.verts:
            float_positions.extend(vertex.co)

        id_ = f"{geometry_name}-pos"
        source = utils.write_source(id_, "float", float_positions, "XYZ")
        mesh_node.appendChild(source)

    def _write_normals(self, object_, bmesh_, mesh_node, geometry_name):
        """Assembles face-vertex normals, matching active split parameters."""
        use_edge_angle = False
        split_angle = 0
        use_edge_sharp = False

        for modifier in object_.modifiers:
            if modifier.type == "EDGE_SPLIT" and modifier.show_viewport:
                use_edge_angle |= modifier.use_edge_angle
                use_edge_sharp |= modifier.use_edge_sharp
                split_angle = modifier.split_angle
                break

        if self._config.custom_normals:
            mesh = utils.get_export_mesh(object_)
            float_normals = [
                component
                for face in bmesh_.faces
                for index in mesh.polygons[face.index].loop_indices
                for component in mesh.corner_normals[index].vector
            ]
        else:
            float_normals = utils.get_normal_array(
                bmesh_, use_edge_angle, use_edge_sharp, split_angle
            )

        id_ = f"{geometry_name}-normal"
        source = utils.write_source(id_, "float", float_normals, "XYZ")
        mesh_node.appendChild(source)

    def _write_uvs(self, object_, bmesh_, mesh_node, geometry_name):
        """Assembles UV maps, ensuring a default channel is generated if missing."""
        uv_layer = bmesh_.loops.layers.uv.active
        if object_.data.uv_layers.active is None:
            bcPrint(
                f"Object {object_.name} lacks a UV map, generating default layout...",
                "warning",
            )
            uv_layer = bmesh_.loops.layers.uv.new()

        float_uvs = []
        for face in bmesh_.faces:
            for loop in face.loops:
                float_uvs.extend(loop[uv_layer].uv)

        id_ = f"{geometry_name}-uvs"
        source = utils.write_source(id_, "float", float_uvs, "ST")
        mesh_node.appendChild(source)

    def _get_vertex_color_layer(self, object_, bmesh_):
        """Resolves the active color attribute, including POINT/CORNER domains."""
        mesh = utils.get_export_mesh(object_)
        attribute = mesh.color_attributes.active_color
        if attribute is None:
            return None
        layers = (
            bmesh_.loops.layers if attribute.domain == "CORNER" else bmesh_.verts.layers
        )
        layers = (
            layers.color if attribute.data_type == "BYTE_COLOR" else layers.float_color
        )
        layer = layers.get(attribute.name)
        if layer is None:
            raise exceptions.BCryException(
                f"Cannot read color attribute {attribute.name!r} on mesh {object_.name!r}."
            )
        return layer, attribute.domain

    def _write_vertex_colors(self, object_, bmesh_, mesh_node, geometry_name):
        """Assembles vertex colors, supporting corner/point and byte/float attributes."""
        float_colors = []
        alpha_found = False

        color_layer = self._get_vertex_color_layer(object_, bmesh_)
        if color_layer is not None:
            active_layer, domain = color_layer
            if active_layer.name.lower() == "alpha":
                alpha_found = True
            for face in bmesh_.faces:
                for loop in face.loops:
                    element = loop if domain == "CORNER" else loop.vert
                    color = element[active_layer]
                    if alpha_found:
                        alpha = (color[0] + color[1] + color[2]) / 3.0
                        float_colors.extend([1.0, 1.0, 1.0, alpha])
                    else:
                        float_colors.extend(color[:3])

        if float_colors:
            id_ = f"{geometry_name}-vcol"
            params = "RGBA" if alpha_found else "RGB"
            source = utils.write_source(id_, "float", float_colors, params)
            mesh_node.appendChild(source)

    def _write_vertices(self, mesh_node, geometry_name):
        """Declares vertices references."""
        vertices = self._doc.createElement("vertices")
        vertices.setAttribute("id", f"{geometry_name}-vtx")
        input = utils.write_input(geometry_name, None, "pos", "POSITION")
        vertices.appendChild(input)
        mesh_node.appendChild(vertices)

    def _write_triangle_list(self, object_, bmesh_, mesh_node, geometry_name):
        """Generates indices representing triangles."""
        tessfaces = utils.get_tessfaces(bmesh_)
        vertex_colors = self._get_vertex_color_layer(object_, bmesh_)
        material_slots = self._m_exporter.get_material_slots_for_object(object_)
        if any(face.material_index not in material_slots for face in bmesh_.faces):
            raise exceptions.BCryException(
                f"Mesh {object_.name!r} has faces without an exportable material."
            )

        for current_material_index, (_, materialname) in material_slots.items():
            # Avoid string concatenation inside tight loop to prevent huge export delays
            triangles_list = []
            triangle_count = 0
            normal_uv_index = 0

            for face in bmesh_.faces:
                norm_uv_indices = {}
                for index in range(len(face.verts)):
                    # Direct integer indexing instead of cast-to-string operations
                    norm_uv_indices[face.verts[index].index] = normal_uv_index + index

                if face.material_index == current_material_index:
                    for tessface in tessfaces[face.index]:
                        triangle_count += 1
                        for vert in tessface:
                            normal_uv = norm_uv_indices[vert]
                            dae_vertex = self._write_vertex_data(
                                vert,
                                normal_uv,
                                normal_uv,
                                vertex_colors,
                            )
                            triangles_list.append(dae_vertex)

                normal_uv_index += len(face.verts)

            if triangle_count == 0:
                continue

            triangle_list = self._doc.createElement("triangles")
            triangle_list.setAttribute("material", materialname)
            triangle_list.setAttribute("count", str(triangle_count))

            inputs = []
            inputs.append(utils.write_input(geometry_name, 0, "vtx", "VERTEX"))
            inputs.append(utils.write_input(geometry_name, 1, "normal", "NORMAL"))
            inputs.append(utils.write_input(geometry_name, 2, "uvs", "TEXCOORD"))
            if vertex_colors is not None:
                inputs.append(utils.write_input(geometry_name, 3, "vcol", "COLOR"))

            for input in inputs:
                triangle_list.appendChild(input)

            p = self._doc.createElement("p")
            p_text = self._doc.createTextNode("".join(triangles_list))
            p.appendChild(p_text)

            triangle_list.appendChild(p)
            mesh_node.appendChild(triangle_list)

    def _write_vertex_data(self, vert, normal, _uv, vertex_colors):
        """Assembles structured triangle index components."""
        if vertex_colors is not None:
            return f"{vert:d} {normal:d} {_uv:d} {_uv:d} "
        else:
            return f"{vert:d} {normal:d} {_uv:d} "

    def _create_double_sided_extra(self, profile):
        """Forces double-sided rendering parameters inside target profile structures."""
        extra = self._doc.createElement("extra")
        technique = self._doc.createElement("technique")
        technique.setAttribute("profile", profile)

        double_sided = self._doc.createElement("double_sided")
        double_sided_value = self._doc.createTextNode("1")
        double_sided.appendChild(double_sided_value)

        technique.appendChild(double_sided)
        extra.appendChild(technique)
        return extra

    # ------------------------------------------------------------------------------
    # Library Controllers (Bone Matrices, Bindings, Skinned Weights)
    # ------------------------------------------------------------------------------

    def _export_library_controllers(self, parent_element):
        """Assembles <library_controllers> managing skinned bone dependencies."""
        library_node = self._doc.createElement("library_controllers")

        ALLOWED_NODE_TYPES = ("chr", "skin")
        written_controllers = set()
        for collection in self._export_nodes():
            node_type = utils.get_node_type(collection)
            if node_type in ALLOWED_NODE_TYPES:
                for object_ in collection.objects:
                    if utils.is_fakebone(object_):
                        continue
                    # A mesh in a .chr group and in its own .skin group
                    # gets ONE skin controller (id is group-independent).
                    ctrl_key = object_.as_pointer()
                    if ctrl_key in written_controllers:
                        continue
                    written_controllers.add(ctrl_key)
                    if not utils.is_bone_geometry(object_):
                        armature = utils.get_armature_for_object(object_)
                        if armature is not None:
                            self._process_bones(
                                library_node, collection, object_, armature
                            )
                if utils.get_node_type(collection) == "chr":
                    self._write_skeleton_placeholder_controller(
                        library_node, collection
                    )
        parent_element.appendChild(library_node)

    def _process_bones(self, parent_node, group, object_, armature):
        """Binds a mesh object with its tracking armature skeletal layout.

        When the mesh carries shape keys, a morph controller over the
        same base geometry is written first and the skin references
        that controller: RC copies the morph targets into the skin
        controller, which is how a `.chr`/`.skin` gains its morphs.
        """
        id_ = f"{armature.name}_{object_.name}"
        skin_source = getattr(self, "_geometry_name_by_pointer", {}).get(
            object_.as_pointer()
        ) or utils.get_geometry_name(group, object_)
        morph_map = getattr(self, "_morph_targets", {})
        targets = morph_map.get((id(group), object_.name)) or next(
            (v for (k2, n2), v in morph_map.items() if n2 == object_.name), []
        )
        if targets:
            morph_id = f"{id_}_morph"
            morph_controller = self._doc.createElement("controller")
            morph_controller.setAttribute("id", morph_id)
            morph_node = self._doc.createElement("morph")
            morph_node.setAttribute("source", f"#{skin_source}")
            targets_node = self._doc.createElement("targets")
            input_node = utils.write_input(morph_id, None, "targets", "MORPH_TARGET")
            # `write_input` builds `#{morph_id}-targets`; the accessor
            # below is stored under that id, so the reference matches.
            targets_node.appendChild(input_node)
            morph_node.appendChild(targets_node)
            morph_controller.appendChild(morph_node)
            morph_source = utils.write_source(
                f"{morph_id}-targets", "IDREF", list(targets), []
            )
            morph_controller.appendChild(morph_source)
            parent_node.appendChild(morph_controller)
            skin_source = morph_id

        controller_node = self._doc.createElement("controller")
        parent_node.appendChild(controller_node)
        controller_node.setAttribute("id", id_)

        skin_node = self._doc.createElement("skin")
        skin_node.setAttribute("source", f"#{skin_source}")
        controller_node.appendChild(skin_node)

        bind_shape_matrix = self._doc.createElement("bind_shape_matrix")
        utils.write_matrix(Matrix(), bind_shape_matrix)
        skin_node.appendChild(bind_shape_matrix)

        self._process_bone_joints(object_, armature, skin_node, group)
        self._process_bone_matrices(object_, armature, skin_node)
        self._process_bone_weights(object_, armature, skin_node)

        joints = self._doc.createElement("joints")
        input = utils.write_input(id_, None, "joints", "JOINT")
        joints.appendChild(input)
        input = utils.write_input(id_, None, "matrices", "INV_BIND_MATRIX")
        joints.appendChild(input)
        skin_node.appendChild(joints)

    def _process_bone_joints(self, _object, armature, skin_node, group):
        """Populates custom JOINT bone name arrays."""
        bones = utils.get_bones(armature)
        id_ = f"{armature.name}_{_object.name}-joints"
        bone_names = []
        for bone in bones:
            # Match _write_bone_list: physic bones carry IK limit suffixes there.
            bone_name = self._get_dae_bone_name(
                bone, group
            ) + self._create_ik_properties(bone, _object)
            bone_names.append(bone_name)
        source = utils.write_source(id_, "IDREF", bone_names, [])
        skin_node.appendChild(source)

    def _process_bone_matrices(self, _object, armature, skin_node):
        """Calculates and writes bone inverse bind transform matrices."""
        bone_matrices = []
        bones = utils.get_bones(armature)
        for bone in bones:
            pose_bone = armature.pose.bones.get(bone.name)
            if pose_bone is None:
                raise exceptions.BCryException(
                    f"Bone {bone.name!r} of armature {armature.name!r} has no pose "
                    "bone; cannot write its inverse bind matrix."
                )
            bone_matrix = utils.transform_bone_matrix(pose_bone)
            bone_matrices.extend(utils.matrix_to_array(bone_matrix))

        id_ = f"{armature.name}_{_object.name}-matrices"
        source = utils.write_source(id_, "float4x4", bone_matrices, [])
        skin_node.appendChild(source)

    def _process_bone_weights(self, _object, armature, skin_node):
        """Assembles skinned bone vertex weight indices."""
        bones = utils.get_bones(armature)
        group_weights = []

        # Performance optimization - replace slow string concatenation loops
        # with high-performance list structures to support highly complex meshes.
        vw_list = []
        vgroups_lengths_list = []
        vertex_count = 0
        bone_list = {bone.name: i for i, bone in enumerate(bones)}

        for vertex in _object.data.vertices:
            vertex_group_count = 0
            for group in vertex.groups:
                group_name = _object.vertex_groups[group.group].name
                if group.weight == 0 or group_name not in bone_list:
                    continue
                if vertex_group_count == 8:
                    bcPrint(
                        f"Weight Warning: Exceeded maximum 8 weights limit on {_object.name}!",
                        "warning",
                    )
                    continue
                group_weights.append(group.weight)
                vw_list.append(f"{bone_list[group_name]} {vertex_count} ")
                vertex_count += 1
                vertex_group_count += 1

            vgroups_lengths_list.append(f"{vertex_group_count} ")

        # Compile flat output streams
        vw = "".join(vw_list)
        vgroups_lengths = "".join(vgroups_lengths_list)

        id_ = f"{armature.name}_{_object.name}-weights"
        source = utils.write_source(id_, "float", group_weights, [])
        skin_node.appendChild(source)

        vertex_weights = self._doc.createElement("vertex_weights")
        vertex_weights.setAttribute("count", str(len(_object.data.vertices)))

        id_base = f"{armature.name}_{_object.name}"
        input = utils.write_input(id_base, 0, "joints", "JOINT")
        vertex_weights.appendChild(input)
        input = utils.write_input(id_base, 1, "weights", "WEIGHT")
        vertex_weights.appendChild(input)

        vcount = self._doc.createElement("vcount")
        vcount_text = self._doc.createTextNode(vgroups_lengths)
        vcount.appendChild(vcount_text)
        vertex_weights.appendChild(vcount)

        v = self._doc.createElement("v")
        v_text = self._doc.createTextNode(vw)
        v.appendChild(v_text)
        vertex_weights.appendChild(v)

        skin_node.appendChild(vertex_weights)

    # ------------------------------------------------------------------------------
    # Library Animations (Placeholder for static geometry compiling)
    # ------------------------------------------------------------------------------

    def _export_library_animation_clips_and_animations(self, parent_element):
        """Write the transform clips next to the geometry they animate.

        RC writes `.anm` only from a document that carries both the meshes and
        the `<animation_clip>`, so the geometry pass owns those nodes. RC also
        embeds the first clip of a `.cga` into the asset itself. The skeletal
        animation pass handles the `.i_caf` nodes.
        """
        libanmcl = self._doc.createElement("library_animation_clips")
        libanm = self._doc.createElement("library_animations")
        parent_element.appendChild(libanmcl)
        parent_element.appendChild(libanm)

        scene = bpy.context.scene
        initial_range = (scene.frame_start, scene.frame_end, scene.frame_current)
        try:
            for group in self._export_nodes():
                # RC embeds the first clip of a `.cga` into the asset itself.
                if utils.get_node_type(group) not in ("anm", "cga"):
                    continue
                object_ = group.objects[0] if group.objects else None
                frame_start, frame_end = utils.get_animation_node_range(
                    object_,
                    utils.get_node_name(group),
                    initial_range[0],
                    initial_range[1],
                )
                scene.frame_start = frame_start
                scene.frame_end = frame_end
                animated = self._animation_writer()._export_library_animation_clips_and_animations(
                    libanmcl, libanm, group
                )
                if not animated and utils.get_node_type(group) == "anm":
                    # RC writes no `.anm` for a clip without tracks.
                    raise exceptions.BCryException(
                        f"Export node {group.name!r} has no animated objects. "
                        "Add keyframes to the objects inside the node."
                    )
        finally:
            scene.frame_start, scene.frame_end, frame = initial_range
            scene.frame_set(frame)

    def _animation_writer(self):
        """Return a track writer that shares this document.

        The transform track code lives in the skeletal animation exporter; the
        import stays local because that module imports this one.
        """
        from .dae_animation import CrytekDaeAnimationExporter

        writer = CrytekDaeAnimationExporter(self._config)
        writer._doc = self._doc
        return writer

    # ------------------------------------------------------------------------------
    # Library Visual Scenes (Visual Node Hierarchy Graph)
    # ------------------------------------------------------------------------------

    def _export_library_visual_scenes(self, parent_element):
        """Assembles <library_visual_scenes> building standard hierarchy layouts."""
        current_element = self._doc.createElement("library_visual_scenes")
        visual_scene = self._doc.createElement("visual_scene")
        visual_scene.setAttribute("id", "scene")
        visual_scene.setAttribute("name", "scene")
        current_element.appendChild(visual_scene)
        parent_element.appendChild(current_element)

        if self._export_nodes():
            if utils.are_duplicate_nodes():
                bpy.ops.bcry.display_error(
                    "INVOKE_DEFAULT",
                    message="Export Aborted: Multiple export nodes share identical names.",
                )
                raise exceptions.BCryException("Duplicate node names found!")

            for group in self._export_nodes():
                self._write_export_node(group, visual_scene)

    def _write_export_node(self, group, visual_scene):
        """Creates parent CryExportNode layout references."""
        if not self._config.export_for_lumberyard:
            node_name = f"CryExportNode_{utils.get_node_name(group)}"
            node = self._doc.createElement("node")
            node.setAttribute("id", node_name)
            node.setIdAttribute("id")
        else:
            node_name = f"{utils.get_node_name(group)}"
            node = self._doc.createElement("node")
            node.setAttribute("id", node_name)
            node.setAttribute("LumberyardExportNode", "1")
            node.setIdAttribute("id")

        root_objects = []
        for object_ in group.objects:
            if utils.is_visual_scene_node_writed(object_, group):
                root_objects.append(object_)

        node = self._write_visual_scene_node(root_objects, node, group)

        extra = self._create_cryengine_extra(group)
        node.appendChild(extra)
        visual_scene.appendChild(node)

    def _get_origin_matrix(self, object_, origin_objects):
        """Returns the object's transform relative to its exported root object."""
        ancestor = object_
        origin = object_
        while ancestor is not None:
            if (
                ancestor in origin_objects
                and ancestor.type in ("MESH", "EMPTY")
                and not utils.is_bone_geometry(ancestor)
                and not utils.is_fakebone(ancestor)
            ):
                origin = ancestor
            ancestor = ancestor.parent

        worlds = getattr(self, "_origin_world_matrices", None)
        if worlds is None:
            matrix = object_.matrix_world.copy()
            matrix.translation -= origin.matrix_world.translation
        else:
            matrix = worlds[object_].copy()
            matrix.translation -= worlds[origin].translation
        return matrix

    def _snapshot_origin_transforms(self):
        """Captures world matrices before bone helpers modify object frames."""
        bpy.context.view_layer.update()
        self._origin_world_matrices = {}
        for group in self._export_nodes():
            if utils.get_node_type(group) != "cgf":
                continue
            for object_ in group.objects:
                for candidate in [object_, *utils.get_lod_geometries(object_)]:
                    self._origin_world_matrices[candidate] = (
                        candidate.matrix_world.copy()
                    )

    def _write_object_transforms(
        self, object_, node, origin_objects=None, parent_object=None
    ):
        """Writes absolute transforms, or CGF root-relative transforms."""
        if origin_objects is None:
            self._write_transforms(object_, node)
            return

        matrix = self._get_origin_matrix(object_, origin_objects)
        if parent_object is not None:
            parent_matrix = self._get_origin_matrix(parent_object, origin_objects)
            try:
                matrix = parent_matrix.inverted() @ matrix
            except ValueError as error:
                raise exceptions.BCryException(
                    f"Cannot preserve the relative transform of {object_.name!r}: "
                    f"export parent {parent_object.name!r} has zero scale."
                ) from error

        location, rotation, scale = matrix.decompose()
        reconstructed = Matrix.LocRotScale(location, rotation, scale)
        largest_axis = max(abs(value) for row in matrix.to_3x3() for value in row)
        tolerance = 1e-5 * max(1.0, largest_axis)
        if any(
            abs(matrix[row][column] - reconstructed[row][column]) > tolerance
            for row in range(4)
            for column in range(4)
        ):
            raise exceptions.BCryException(
                f"Cannot preserve the relative transform of {object_.name!r}: "
                "shear is not supported by Resource Compiler. "
                "Apply parent rotation/scale before exporting."
            )
        self._write_transforms(object_, node, matrix)

    def _write_visual_scene_node(self, objects, parent_node, group):
        """Iterates and builds layout nodes for mesh objects (with parent-independent armature resolver)."""
        for object_ in objects:
            if (
                (object_.type == "MESH" or object_.type == "EMPTY")
                and not utils.is_fakebone(object_)
                and not utils.is_lod_geometry(object_)
                and not utils.is_there_a_parent_releation(object_, group)
            ):
                prop_name = object_.name
                node_type = utils.get_node_type(group)
                if node_type in ("chr", "skin"):
                    prop_name = (
                        f"{object_.name}{self._create_properties_name(object_, group)}"
                    )

                node = self._doc.createElement("node")
                node.setAttribute("id", prop_name)
                node.setAttribute("name", prop_name)
                node.setIdAttribute("id")

                origin_objects = None
                if node_type == "cgf":
                    origin_objects = set(group.objects)
                    origin_objects.update(utils.get_lod_geometries(object_))
                self._write_object_transforms(object_, node, origin_objects)

                if not utils.is_dummy(object_):
                    ALLOWED_NODE_TYPES = ("cgf", "cga", "chr", "skin", "anm")
                    if node_type in ALLOWED_NODE_TYPES:
                        instance = self._create_instance(group, object_)
                        if instance is not None:
                            node.appendChild(instance)

                udp_extra = self._create_user_defined_property(object_)
                if udp_extra is not None:
                    node.appendChild(udp_extra)

                parent_node.appendChild(node)

                if utils.is_has_lod(object_):
                    for lod in utils.get_lod_geometries(object_):
                        self._write_lods(lod, node, group, origin_objects, object_)

                armature = utils.get_armature_for_object(object_)
                if node_type in ("chr", "skin") and armature:
                    # Root the bone hierarchy at the CryExportNode root, not
                    # inside the first skinned mesh node: RC builds the
                    # skeleton from controller joint lists for every node
                    # in the scene, but `FindRootBones` looks up roots by
                    # full scene path, and bones nested under a mesh node
                    # never match, so `.chr` comes out without a bone chunk.
                    # One skeleton per armature per group (see dedup).
                    written = getattr(self, "_bone_lists_written", None)
                    if written is None:
                        written = self._bone_lists_written = set()
                    key = (group.name, armature.as_pointer())
                    if key not in written:
                        written.add(key)
                        detected = _batch_detected_bone_filter(bpy)
                        self._write_bone_list(
                            _filter_bone_subtree(
                                utils.get_root_bones(armature), detected
                            ),
                            object_,
                            parent_node,
                            group,
                        )
                        armature_physic = utils.get_armature_physic(armature)
                        if armature_physic:
                            self._write_bone_list(
                                _filter_bone_subtree(
                                    utils.get_root_bones(armature_physic), detected
                                ),
                                armature_physic,
                                parent_node,
                                group,
                            )
                else:
                    self._write_child_objects(object_, node, group, origin_objects)

        self._write_skeleton_placeholder_node(parent_node, group)

        if utils.get_node_type(group) in ("chr", "skin") and not any(
            obj.type == "MESH" and not utils.is_fakebone(obj) for obj in group.objects
        ):
            for object_ in group.objects:
                if object_.type != "ARMATURE":
                    continue
                written = getattr(self, "_bone_lists_written", None)
                if written is None:
                    written = self._bone_lists_written = set()
                key = (group.name, object_.as_pointer())
                if key in written:
                    continue
                written.add(key)
                detected = _batch_detected_bone_filter(bpy)
                self._write_bone_list(
                    _filter_bone_subtree(utils.get_root_bones(object_), detected),
                    object_,
                    parent_node,
                    group,
                )
                armature_physic = utils.get_armature_physic(object_)
                if armature_physic:
                    self._write_bone_list(
                        _filter_bone_subtree(
                            utils.get_root_bones(armature_physic), detected
                        ),
                        armature_physic,
                        parent_node,
                        group,
                    )

        return parent_node

    def _write_child_objects(
        self, parent_object, parent_node, group, origin_objects=None
    ):
        """Builds standard parenting links."""
        for child_object in parent_object.children:
            if utils.is_lod_geometry(child_object):
                continue
            if not utils.is_object_in_group(child_object, group):
                continue

            prop_name = child_object.name
            node = self._doc.createElement("node")
            node.setAttribute("id", prop_name)
            node.setAttribute("name", prop_name)
            node.setIdAttribute("id")

            self._write_object_transforms(
                child_object, node, origin_objects, parent_object
            )

            ALLOWED_NODE_TYPES = ("cgf", "cga", "chr", "skin", "anm")
            if utils.get_node_type(group) in ALLOWED_NODE_TYPES:
                instance = self._create_instance(group, child_object)
                if instance is not None:
                    node.appendChild(instance)

            udp_extra = self._create_user_defined_property(child_object)
            if udp_extra is not None:
                node.appendChild(udp_extra)

            self._write_child_objects(child_object, node, group, origin_objects)
            parent_node.appendChild(node)

        return parent_node

    def _write_lods(
        self, object_, parent_node, group, origin_objects=None, parent_object=None
    ):
        """Assembles visual nodes representing Level of Detail steps."""
        prop_name = utils.lod_node_name(object_.name)
        node_type = utils.get_node_type(group)
        if node_type in ("chr", "skin"):
            prop_name = f"{object_.name}{self._create_properties_name(object_, group)}"

        node = self._doc.createElement("node")
        node.setAttribute("id", prop_name)
        node.setAttribute("name", prop_name)
        node.setIdAttribute("id")

        self._write_object_transforms(object_, node, origin_objects, parent_object)

        ALLOWED_NODE_TYPES = ("cgf", "cga", "chr", "skin")
        if utils.get_node_type(group) in ALLOWED_NODE_TYPES:
            instance = self._create_instance(group, object_)
            if instance is not None:
                node.appendChild(instance)

            udp_extra = self._create_user_defined_property(object_)
            if udp_extra is not None:
                node.appendChild(udp_extra)

            parent_node.appendChild(node)
            return node

    def _write_skeleton_placeholder_node(self, parent_node, group):
        """Write the placeholder mesh node for a skeleton-only .chr group."""
        stored = self._skeleton_placeholder(group)
        if stored is None:
            return
        _geometry_name, armature = stored
        ctrl_id = f"{armature.name}_placeholder"

        prop_name = f"placeholder{self._create_properties_name(armature, group)}"
        node = self._doc.createElement("node")
        node.setAttribute("id", prop_name)
        node.setAttribute("name", prop_name)
        node.setIdAttribute("id")
        instance = self._doc.createElement("instance_controller")
        instance.setAttribute("url", f"#{ctrl_id}")
        instance.appendChild(self._create_bind_material(armature, group))
        node.appendChild(instance)
        parent_node.appendChild(node)

    def _write_bone_list(self, bones, object_, parent_node, group):
        """Create the bone hierarchy under the CryExportNode root node.

        `parent_node` is the node passed in by `_write_visual_scene_node`
        (in the current call sites, the CryExportNode root). Bones must
        NOT be nested inside the skinned mesh node: RC resolves root
        bones by full scene path (`FindRootBones`), so a hierarchy inside
        a mesh node is invisible and the `.chr`/`.skin` gets no bone
        chunk. Appending after the mesh nodes keeps the same hierarchy
        while making the paths match the controller joint ids.
        """
        bone_names = []

        for bone in bones:
            dae_bone_name = self._get_dae_bone_name(bone, group)
            props_ik = self._create_ik_properties(bone, object_)
            bone_name = f"{dae_bone_name}{props_ik}"
            bone_names.append(bone_name)

            node = self._doc.createElement("node")
            node.setAttribute("id", bone_name)
            node.setAttribute("name", bone_name)
            node.setIdAttribute("id")

            fakebone = utils.get_fakebone(bone.name)
            if fakebone is not None:
                self._write_transforms(fakebone, node)

                bone_geometry = utils.get_bone_geometry(bone)
                if bone_geometry is not None:
                    geo_name = utils.get_geometry_name(group, bone_geometry)
                    instance = self._create_bone_instance(bone_geometry, geo_name)
                    node.appendChild(instance)

                    # Избегаем падения на объектах без родителей — берем правильную арматуру
                    armature = utils.get_armature_for_object(object_)
                    if armature:
                        extra = self._create_physic_proxy_for_bone(armature, bone)
                        if extra is not None:
                            node.appendChild(extra)

            elif utils.is_physic_bone(bone):
                bone_geometry = utils.get_bone_geometry(bone)
                if fakebone is not None:
                    self._write_transforms(fakebone, node)

            parent_node.appendChild(node)

            if bone.children:
                self._write_bone_list(bone.children, object_, node, group)

    def _create_bone_instance(self, bone_geometry, geometry_name):
        """Binds structural mesh nodes onto skeletal bones."""
        instance = self._doc.createElement("instance_geometry")
        instance.setAttribute("url", f"#{geometry_name}")
        bm = self._doc.createElement("bind_material")
        tc = self._doc.createElement("technique_common")

        for mat in bone_geometry.material_slots:
            im = self._doc.createElement("instance_material")
            im.setAttribute("symbol", mat.name)
            im.setAttribute("target", f"#{mat.name}")

            bvi = self._doc.createElement("bind_vertex_input")
            bvi.setAttribute("semantic", "UVMap")
            bvi.setAttribute("input_semantic", "TEXCOORD")
            bvi.setAttribute("input_set", "0")
            im.appendChild(bvi)
            tc.appendChild(im)

        bm.appendChild(tc)
        instance.appendChild(bm)
        return instance

    def _create_physic_proxy_for_bone(self, object_, bone):
        """Creates standard profiles mapping joint limits parameters."""
        pose_bone = object_.pose.bones.get(bone.name)
        if pose_bone is None or "phys_proxy" not in pose_bone:
            return None
        bone_phys = pose_bone["phys_proxy"]
        bcPrint(f"Bone proxy configured: {bone.name} -> {bone_phys}")

        extra = self._doc.createElement("extra")
        techcry = self._doc.createElement("technique")
        techcry.setAttribute("profile", "CryEngine")
        prop2 = self._doc.createElement("properties")

        cryprops = self._doc.createTextNode(f"phys_proxy={bone_phys}")
        prop2.appendChild(cryprops)
        techcry.appendChild(prop2)
        extra.appendChild(techcry)
        return extra

    def _create_instance(self, group, object_):
        """Binds mesh layouts either as static helpers or rigged controllers."""
        armature = utils.get_armature_for_object(object_)
        node_type = utils.get_node_type(group)
        instance = None

        if armature and node_type in ("chr", "skin"):
            instance = self._doc.createElement("instance_controller")
            instance.setAttribute("url", f"#{armature.name}_{object_.name}")
        elif object_.name[:6] != "_joint" and object_.type == "MESH":
            instance = self._doc.createElement("instance_geometry")
            canonical = getattr(self, "_geometry_name_by_pointer", {}).get(
                object_.as_pointer()
            )
            instance.setAttribute(
                "url", f"#{canonical or utils.get_geometry_name(group, object_)}"
            )

        if instance is not None:
            bind_material = self._create_bind_material(object_, group)
            instance.appendChild(bind_material)
            return instance

    def _create_cryengine_extra(self, node):
        """Generates standard CryEngine-specific XML file type tags."""
        extra = self._doc.createElement("extra")
        technique = self._doc.createElement("technique")
        technique.setAttribute("profile", "CryEngine")
        properties = self._doc.createElement("properties")
        property_lines = []

        ALLOWED_NODE_TYPES = ("cgf", "cga", "chr", "skin", "anm")
        if utils.is_export_node(node):
            node_type = utils.get_node_type(node)
            if node_type in ALLOWED_NODE_TYPES:
                property_lines.append(f"fileType={node_type}")

            if not getattr(self._config, "merge_all_nodes", False):
                property_lines.append("DoNotMerge")

            if getattr(self._config, "custom_normals", False):
                property_lines.append("UseCustomNormals")

            if getattr(self._config, "use_f32_vertex_format", False):
                property_lines.append("UseF32VertexFormat")

            if getattr(self._config, "eight_weights_per_vertex", False):
                property_lines.append("EightWeightsPerVertex")

            if (
                getattr(self._config, "vcloth_pre_process", False)
                and node_type == "skin"
            ):
                property_lines.append("VClothPreProcess")

            property_lines.append("CustomExportPath=")

        if property_lines:
            properties.appendChild(
                self._doc.createTextNode("\n".join(property_lines) + "\n")
            )

        technique.appendChild(properties)
        extra.appendChild(technique)
        extra.appendChild(self._create_xsi_profile(node))
        return extra

    def _create_user_defined_property(self, object_):
        """Injects custom parameters (UDP) directly to COLLADA visual node tags."""
        extra = self._doc.createElement("extra")
        technique = self._doc.createElement("technique")
        technique.setAttribute("profile", "CryEngine")
        properties = self._doc.createElement("properties")

        udp_list = ""
        boolean_properties = {
            "colltype_player",
            "no_explosion_occlusion",
            "entity",
            "dynamic",
            "no_hit_refinement",
            "player_can_break",
            "gameplay_critical",
            "constraint_collides",
            "notaprim",
            "hull",
            "wheel",
            "other_rendermesh",
        }
        property_aliases = {"consrtaint_maxang": "constraint_maxang"}
        for key in object_.keys():  # noqa: SIM118 - Blender ID properties, not a dict
            if udp.is_user_defined_property(key):
                output_key = property_aliases.get(key, key)
                value = object_[key]
                if output_key in boolean_properties:
                    if (
                        value is True
                        or value == 1
                        or value == output_key
                        or value == key
                    ):
                        value = 1
                    elif value is False or value == 0 or value in ("", None):
                        value = 0
                    elif isinstance(value, str) and value.casefold() in {
                        "1",
                        "true",
                        "yes",
                        key.casefold(),
                        output_key.casefold(),
                    }:
                        value = 1
                    else:
                        value = 0
                value_text = str(value)
                if "\r" in value_text or "\n" in value_text:
                    raise ValueError(
                        f"UDP property {output_key!r} contains a line break; "
                        "cannot emit raw key=value lines safely"
                    )
                udp_list = f"{udp_list}{output_key}={value_text}\n"

        if udp_list:
            node_props = self._doc.createTextNode(udp_list)
            properties.appendChild(node_props)
            technique.appendChild(properties)
            extra.appendChild(technique)
            return extra

        return None

    def _create_helper_for_dummy(self, object_):
        """Assembles dummy spatial tracking properties."""
        extra = self._doc.createElement("extra")
        technique = self._doc.createElement("technique")
        technique.setAttribute("profile", "CryEngine")
        properties = self._doc.createElement("properties")

        prop_node = self._doc.createTextNode("helper_type=dummy")
        properties.appendChild(prop_node)
        technique.appendChild(properties)
        extra.appendChild(technique)
        return extra

    def _create_ik_properties(self, bone, object_):
        """Formats IK lock, limits, tension, and damping attributes (safe for unparented meshes and legacy RCs)."""
        if getattr(self._config, "legacy_rc", False):
            return ""

        props = ""
        if utils.is_physic_bone(bone):
            armature = utils.get_armature_for_object(object_)
            if not armature:
                return ""

            # Physic bones typically have a name ending in "_Phys"
            pose_bone_name = bone.name
            pose_bone_name = pose_bone_name.removesuffix("_Phys")

            pose_bone = armature.pose.bones.get(pose_bone_name)
            if pose_bone is None:
                return ""

            x_ik, y_ik, z_ik = udp.get_bone_ik_max_min(pose_bone)
            damping, spring, spring_tension = udp.get_bone_ik_properties(pose_bone)

            props = utils.join(
                x_ik,
                f"_xdamping={damping[1]}",
                f"_xspringangle={spring[1]}",
                f"_xspringtension={spring_tension[1]}",
                y_ik,
                f"_ydamping={damping[0]}",
                f"_yspringangle={spring[0]}",
                f"_yspringtension={spring_tension[0]}",
                z_ik,
                f"_zdamping={damping[2]}",
                f"_zspringangle={spring[2]}",
                f"_zspringtension={spring_tension[2]}",
            )

        return props


@utils.restore_scene_state
def _require_export_geometry(config):
    """Reject export nodes with no renderable mesh before RC is invoked.

    CryEngine RC rejects a DAE with zero vertices/faces; failing here keeps
    the operator transaction clean and gives a deterministic BCry error.
    """
    groups = list(utils.get_scene_export_nodes(config.export_selected_nodes))
    if not groups:
        raise exceptions.BCryException(
            "No mesh export nodes found for geometry export."
        )

    for group in groups:
        meshes = [
            obj.data
            for obj in group.objects
            if obj.type == "MESH" and obj.data is not None
        ]
        is_skeleton_chr = utils.get_node_type(group) == "chr" and any(
            obj.type == "ARMATURE" and obj.data is not None for obj in group.objects
        )
        if is_skeleton_chr and not meshes:
            bones = [
                bone
                for obj in group.objects
                if obj.type == "ARMATURE"
                for bone in obj.data.bones
            ]
            if bones:
                continue
        if not meshes:
            raise exceptions.BCryException(
                f"Export node {group.name!r} has no mesh objects."
            )
        if not any(len(mesh.polygons) > 0 for mesh in meshes):
            raise exceptions.BCryException(
                f"Export node {group.name!r} has no mesh faces; "
                "CryEngine RC cannot compile an empty mesh."
            )


def save(config):
    """Execution proxy validating paths and invoking exporter."""
    # Fail before any file is written when the target folder cannot take it.
    if getattr(config, "filepath", None):
        utils.check_output_directory(config.filepath)
    if not config.disable_rc and not os.path.isfile(config.rc_path):
        raise exceptions.NoRcSelectedException()
    _require_export_geometry(config)

    name_snapshot = _snapshot_export_names(config.export_selected_nodes)
    try:
        _export_geometry_nodes(config)
        _export_anm_nodes(config)
    finally:
        _restore_export_names(name_snapshot)


def _export_geometry_nodes(config):
    """Compile geometry nodes, one document per export node.

    RC assigns material subsets per scene: two chr/skin groups that
    share meshes must not sit in one DAE (the shared meshes lose their
    subsets in the other group, and RC then fails the conversion).
    Static groups keep the single-document path when there is only one.
    """
    nodes = [
        node
        for node in utils.get_mesh_export_nodes(
            getattr(config, "export_selected_nodes", False)
        )
    ]
    character_nodes = [
        node for node in nodes if utils.get_node_type(node) in ("chr", "skin")
    ]
    if len(character_nodes) > 1:
        stem, extension = os.path.splitext(config.filepath)
        for node in character_nodes:
            node_config = SimpleNamespace(**vars(config))
            # Sidecar files (.cdf/.chrparams) describe the whole
            # character, so only the last per-node pass writes them,
            # under the base export name -- one file per node would
            # bury the character folder in partial copies.
            # Sidecars are written once by the main pass below.
            # A .chr and a .skin group can share one stem (imported
            # single-skin assets register both); the per-node DAE names
            # must differ, or the second pass overwrites the first.
            node_config.filepath = (
                f"{stem}__{utils.get_node_name(node)}__{utils.get_node_type(node)}"
                f"{extension or '.dae'}"
            )
            node_config.is_geometry_node_pass = True
            node_config.only_node_name = node.name
            CrytekDaeExporter(node_config, only_node=node.name).export()
        static_nodes = [
            node for node in nodes if utils.get_node_type(node) not in ("chr", "skin")
        ]
        # One CDF/.chrparams for the whole character, from the main
        # config (which sees every group), after the per-node passes
        # have produced the .chr/.skin files it references.
        CrytekDaeExporter(config).write_scripts_only()

        if static_nodes:
            CrytekDaeExporter(
                config, node_types=tuple(utils.get_node_type(n) for n in static_nodes)
            ).export()
        return
    CrytekDaeExporter(config).export()


def _export_anm_nodes(config):
    """Compile the `.anm` nodes from their own document.

    RC needs the meshes next to the `<animation_clip>`, and it cannot keep two
    export nodes that animate nodes with the same id in one document, so these
    nodes get a second DAE and a second RC call.
    """
    if not utils.get_anm_export_nodes(getattr(config, "export_selected_nodes", False)):
        return

    stem, extension = os.path.splitext(config.filepath)
    anm_config = SimpleNamespace(**vars(config))
    anm_config.filepath = f"{stem}_anm{extension or '.dae'}"
    anm_config.is_anm_pass = True
    CrytekDaeExporter(anm_config, node_types=("anm",)).export()
