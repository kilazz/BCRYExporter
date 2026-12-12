# ------------------------------------------------------------------------------
# Name:        utils/export_node.py
# Purpose:     Export node resolution, COLLADA XML generators, and scene filters
# ------------------------------------------------------------------------------

import math
import os
import random
import re
import tempfile
from xml.dom.minidom import Document, parseString

import bpy

# Import custom core modules and sibling utils
from ..core import exceptions
from ..core.logger import bcPrint
from .math import floats_to_string, strings_to_string


def select_all():
    """Selects all objects in the current Blender scene."""
    for object_ in bpy.data.objects:
        object_.select_set(True)


def deselect_all():
    """Deselects all objects in the current Blender scene."""
    for object_ in bpy.data.objects:
        object_.select_set(False)


def set_active(object_):
    """Sets the active object in the viewport context."""
    bpy.context.view_layer.objects.active = object_


def get_xsi_filetype_value(node):
    """Maps the export node extension/type to an XSI custom property integer representation."""
    node_type = get_node_type(node)
    if node_type == "cgf":
        return "1"
    elif node_type == "chr":
        return "4"
    elif node_type == "cga":
        return "18"
    elif node_type == "skin":
        return "32"
    elif node_type in ("i_caf", "anm"):
        return "64"
    else:
        return "1"


def get_geometry_name(group, object_):
    """Generates the standardized, unique COLLADA geometry ID for a given mesh object."""
    node_name = get_node_name(group)
    if is_bone_geometry(object_):
        return f"{node_name}_{object_.name}"
    elif is_lod_geometry(object_):
        return f"{node_name}_{changed_lod_name(object_.name)}"
    else:
        return f"{node_name}_{object_.name}_geometry"


def clean_file(just_selected=False):
    """Pre-processes active object names to sanitize characters for the CryEngine Resource Compiler."""
    for node in get_export_nodes(just_selected):
        node_name = get_node_name(node)
        nodetype = get_node_type(node)
        sanitized_name = replace_invalid_rc_characters(node_name)
        # A fully invalid name must not become '.cgf' or an empty object name.
        if sanitized_name:
            node.name = f"{sanitized_name}.{nodetype}"

        for object_ in node.objects:
            sanitized_object = replace_invalid_rc_characters(object_.name)
            if sanitized_object:
                object_.name = sanitized_object
            try:
                sanitized_data = replace_invalid_rc_characters(object_.data.name)
            except AttributeError:
                sanitized_data = ""
            if sanitized_data:
                object_.data.name = sanitized_data

            if object_.type == "ARMATURE":
                for bone in object_.data.bones:
                    sanitized_bone = replace_invalid_rc_characters(bone.name)
                    if sanitized_bone:
                        bone.name = sanitized_bone


def replace_invalid_rc_characters(string):
    """Sanitizes names of meshes, bones, and textures to prevent Resource Compiler parser errors."""
    string = string.strip()
    string = "__".join(string.split())

    character_map = {
        "a": "àáâå",
        "c": "ç",
        "e": "èéêë",
        "i": "ìíîïı",
        "l": "ł",
        "n": "ñ",
        "o": "òóô",
        "u": "ùúû",
        "y": "ÿ",
        "ss": "ß",
        "ae": "äæ",
        "oe": "ö",
        "ue": "ü",
    }

    # Perform character replacements
    for good, bad in character_map.items():
        for char in bad:
            string = string.replace(char, good)
            string = string.replace(char.upper(), good.upper())

    # Eliminate invalid characters; retain periods, underscores, and dollar signs.
    string = re.sub("[^.A-Za-z0-9_$]", "", string)
    string = re.sub(r"\.+", ".", string).strip(".")
    if not string:
        return string

    reserved_names = {"CON", "PRN", "AUX", "NUL"}
    reserved_names.update(f"COM{index}" for index in range(1, 10))
    reserved_names.update(f"LPT{index}" for index in range(1, 10))
    if string.split(".", 1)[0].upper() in reserved_names:
        return f"_{string}"
    return string


def fix_weights():
    """Forces normalizations across all vertex weights to prevent CryEngine rigging errors."""
    for object_ in get_type("skins"):
        override_ctx = override(object_)
        try:
            with bpy.context.temp_override(**override_ctx):
                bpy.ops.object.vertex_group_normalize_all(lock_active=False)
        except (RuntimeError, ValueError, TypeError, AttributeError) as e:
            raise exceptions.BCryException(
                f"Failed to normalize weights. Please fix weightless vertices: {e}"
            ) from e

    bcPrint("Rig weights normalized.")


# ------------------------------------------------------------------------------
# Export Nodes Parsing
# ------------------------------------------------------------------------------


def get_export_nodes(just_selected=False):
    """Retrieves all registered CryExportNode collections containing active meshes."""
    export_nodes = []

    if just_selected:
        return __get_selected_nodes()

    export_nodes_collection = bpy.data.collections.get("cry_export_nodes")
    if export_nodes_collection is not None:
        for collection in bpy.data.collections:
            if is_export_node(collection) and len(collection.objects) > 0:
                export_nodes.append(collection)

    bcPrint(f"Export nodes parsed: {len(export_nodes)}")
    return export_nodes


def get_mesh_export_nodes(just_selected=False):
    """Filters CryExportNode collections to return only geometry-related structures."""
    export_nodes = []
    ALLOWED_NODE_TYPES = ("cgf", "cga", "chr", "skin")
    for node in get_export_nodes(just_selected):
        if get_node_type(node) in ALLOWED_NODE_TYPES:
            export_nodes.append(node)

    return export_nodes


def get_anm_export_nodes(just_selected=False):
    """Return `.anm` nodes.

    RC builds an `.anm` only from a document that also holds the meshes it
    animates, so these nodes get their own DAE and their own RC call.
    """
    return [
        node for node in get_export_nodes(just_selected) if get_node_type(node) == "anm"
    ]


def get_scene_export_nodes(just_selected=False):
    """Return every node that writes geometry into the visual scene."""
    return get_mesh_export_nodes(just_selected) + get_anm_export_nodes(just_selected)


def get_chr_node_from_skeleton(armature):
    """Identifies the skeletal .chr export group linked to the active armature."""
    for child in armature.children:
        for collection in child.users_collection:
            if collection.name.endswith(".chr"):
                return collection
    return None


def get_chr_object_from_skeleton(armature):
    """Locates the skin/mesh associated with the parent bone of a skeletal node.

    Bone-geometry proxies (`<bone>_boneGeometry`) are children of the
    armature in the same `.chr` collection, so prefer a real skinned mesh
    (an Armature modifier pointing at this armature, or a mesh that is not
    a bone proxy) over the first CHR child.
    """
    candidates = [
        child
        for child in armature.children
        if any(
            collection.name.endswith(".chr") for collection in child.users_collection
        )
    ]
    for child in candidates:
        if child.type != "MESH" or is_bone_geometry(child):
            continue
        if any(
            modifier.type == "ARMATURE" and modifier.object == armature
            for modifier in child.modifiers
        ):
            return child
    for child in candidates:
        if child.type == "MESH" and not is_bone_geometry(child):
            return child
    return candidates[0] if candidates else None


def get_chr_names(just_selected=False):
    """Returns a list of all active skeletal CHR node names."""
    chr_names = []
    for node in get_export_nodes(just_selected):
        if get_node_type(node) == "chr":
            chr_names.append(get_node_name(node))

    return chr_names


def get_animation_export_nodes(just_selected=False):
    """Extract skeletal animation node targets (`.i_caf`).

    `.anm` nodes are geometry with transform animation: RC writes them from
    the document that also holds their meshes, so the geometry pass owns them.
    """
    export_nodes = []
    ALLOWED_NODE_TYPES = ("i_caf",)

    if just_selected:
        return [
            collection
            for collection in __get_selected_nodes()
            if len(collection.objects) > 0
            and get_node_type(collection) in ALLOWED_NODE_TYPES
        ]

    export_nodes_collection = bpy.data.collections.get("cry_export_nodes")
    if export_nodes_collection is not None:
        for collection in bpy.data.collections:
            if (
                is_export_node(collection)
                and len(collection.objects) > 0
                and get_node_type(collection) in ALLOWED_NODE_TYPES
            ):
                export_nodes.append(collection)

    return export_nodes


def __get_selected_nodes():
    """Identifies active export node collections based on active selection states."""
    export_nodes = []
    for obj in bpy.context.selected_objects:
        for group in obj.users_collection:
            if is_export_node(group) and group not in export_nodes:
                export_nodes.append(group)

    return export_nodes


def get_type(type_):
    """Dispatcher to isolate structural object categories during active export passes."""
    dispatch = {
        "objects": __get_objects,
        "geometry": __get_geometry,
        "controllers": __get_controllers,
        "skins": __get_skins,
        "fakebones": __get_fakebones,
        "bone_geometry": __get_bone_geometry,
    }
    return list(set(dispatch[type_]()))


def _get_armature_for_object(object_):
    """Internal helper to identify connected armature via parent or modifier."""
    if object_.parent is not None and object_.parent.type == "ARMATURE":
        return object_.parent
    for mod in object_.modifiers:
        if mod.type == "ARMATURE" and mod.object:
            return mod.object
    return None


def __get_objects():
    items = []
    for group in get_export_nodes():
        items.extend(group.objects)
    return items


def __get_geometry():
    items = []
    for object_ in get_type("objects"):
        if object_.type == "MESH" and not object_.get("fakebone"):
            items.append(object_)
    return items


def __get_controllers():
    items = []
    for object_ in get_type("objects"):
        if not (is_bone_geometry(object_) or object_.get("fakebone")):
            arm = _get_armature_for_object(object_)
            if arm:
                items.append(arm)
    return items


def __get_skins():
    items = []
    for object_ in get_type("objects"):
        if object_.type == "MESH" and not (
            is_bone_geometry(object_) or object_.get("fakebone")
        ):
            arm = _get_armature_for_object(object_)
            if arm:
                items.append(object_)
    return items


def __get_fakebones():
    return [obj for obj in bpy.data.objects if obj.get("fakebone")]


def __get_bone_geometry():
    items = []
    for object_ in get_type("objects"):
        if is_bone_geometry(object_):
            items.append(object_)
    return items


def is_export_node(node):
    """Identifies if a collection is a valid BCRY CryExportNode."""
    if node is None:
        return False
    extensions = (".cgf", ".cga", ".chr", ".skin", ".anm", ".i_caf")
    export_node_collection = bpy.data.collections.get("cry_export_nodes")
    return bool(
        node.name.endswith(extensions)
        and export_node_collection is not None
        and any(child == node for child in export_node_collection.children)
    )


def are_duplicate_nodes():
    """Return True when two export nodes would write the same output file.

    `X.cga` and `X.anm` are a normal pair, so compare the full names, and
    ignore case because Windows output folders are case-insensitive.
    """
    node_names = [group.name.casefold() for group in get_export_nodes()]
    unique_node_names = set(node_names)
    return len(unique_node_names) < len(node_names)


def get_node_name(node):
    """Strips file extensions to return the actual clean export node name."""
    node_type = get_node_type(node)
    return node.name[: -(len(node_type) + 1)]


def get_node_type(node):
    """Returns the type/extension of a registered export node."""
    node_components = node.name.split(".")
    return node_components[-1]


def is_visual_scene_node_writed(object_, group):
    """Asserts if the given mesh target qualifies as a COLLADA Scene Node entry."""
    if is_bone_geometry(object_):
        return False
    return object_.parent is None or object_.type in ("MESH", "EMPTY")


def is_there_a_parent_releation(object_, group):
    """Asserts the presence of parent hierarchies within the scope of the export group."""
    while object_.parent:
        if is_object_in_group(object_.parent, group) and object_.parent.type in (
            "MESH",
            "EMPTY",
        ):
            return True
        else:
            return is_there_a_parent_releation(object_.parent, group)
    return False


def is_object_in_group(object_, group):
    """Verifies if the given object is linked to the specified group collection."""
    for obj in group.objects:
        if object_.name == obj.name:
            return True
    return False


def is_dummy(object_):
    """Identifies if the Blender object acts as a dummy/null helper (Empty node)."""
    return object_.type == "EMPTY"


# ------------------------------------------------------------------------------
# Animation Specific Node Parsers
# ------------------------------------------------------------------------------


def get_animation_id(group):
    """Generates the unique string key matching the CGA/CHR animation track hierarchy."""
    node_name = get_node_name(group)
    return f"{node_name}-{node_name}"


def get_geometry_animation_file_name(collection):
    """Resolves correct CGA geometry animation tracks (.anm)."""
    node_name = get_node_name(collection)
    cga_node = find_cga_node_from_anm_node(collection)
    cga_name = get_node_name(cga_node) if cga_node else collection.objects[0].name
    return f"{cga_name}_{node_name}.anm"


def get_cryasset_animation_file_name(collection):
    """Resolves CryEngine's secondary .cryasset tracker files matching .anm tracks."""
    node_name = get_node_name(collection)
    cga_node = find_cga_node_from_anm_node(collection)
    cga_name = get_node_name(cga_node) if cga_node else collection.objects[0].name
    return f"{cga_name}_{node_name}.anm.cryasset"


def find_cga_node_from_anm_node(anm_group):
    """Finds CGA node assignments associated with custom animation tracks."""
    for object_ in anm_group.objects:
        for group in object_.users_collection:
            if get_node_type(group) == "cga":
                return group
    return None


# ------------------------------------------------------------------------------
# Levels of Detail (LODs)
# ------------------------------------------------------------------------------

_LOD_NAME_PATTERN = re.compile(r"^(?P<base>.+)_LOD(?P<index>[1-9][0-9]*)$")


def _lod_match(object_name):
    return _LOD_NAME_PATTERN.match(object_name)


def is_lod_geometry(object_):
    """Verifies if the object represents a numeric Level of Detail mesh step."""
    if _lod_match(object_.name) is None:
        return False
    for group in object_.users_collection:
        if get_node_type(group) in ("chr", "skin"):
            return False
    return True


def is_has_lod(object_):
    """Asserts if the target mesh has active numeric LOD structures associated with it."""
    for group in object_.users_collection:
        if get_node_type(group) in ("chr", "skin"):
            return False
    for obj in bpy.data.objects:
        match = _lod_match(obj.name)
        if match is not None and match.group("base") == object_.name:
            return True
    return False


def changed_lod_name(lod_name):
    """Transforms strict `X_LODn` names into `_lodn_X` geometry names."""
    match = _lod_match(lod_name)
    if match is None:
        raise ValueError(f"Invalid LOD name: {lod_name!r}")
    return f"_lod{match.group('index')}_{match.group('base')}"


def lod_node_name(lod_name):
    """Builds the `$lodn_X` node name that CryEngine reads as a LOD step.

    `CGF_NODE_NAME_LOD_PREFIX` is `$lod` and `CStatObj` takes the level from
    `atoi(node->name + 4)`, so a node without the prefix is drawn as a plain
    sub-object at every distance.
    """
    match = _lod_match(lod_name)
    if match is None:
        raise ValueError(f"Invalid LOD name: {lod_name!r}")
    return f"$lod{match.group('index')}_{match.group('base')}"


def get_lod_geometries(object_):
    """Retrieves numeric LODs for object_, sorted by numeric LOD index."""
    lods = []
    for obj in bpy.data.objects:
        match = _lod_match(obj.name)
        if match is not None and match.group("base") == object_.name:
            lods.append((int(match.group("index")), obj.name, obj))
    lods.sort(key=lambda item: (item[0], item[1]))
    return [obj for _index, _name, obj in lods]


# ------------------------------------------------------------------------------
# Physics / Skeletal Helpers
# ------------------------------------------------------------------------------


def get_bone_geometry(bone):
    """Extracts mesh references mapped as physical proxies for structural skeleton rigging."""
    bone_name = bone.name
    bone_name = bone_name.removesuffix("_Phys")
    return bpy.data.objects.get(f"{bone_name}_boneGeometry", None)


def is_bone_geometry(object_):
    """Verifies if the mesh is a bone proxy physics helper."""
    return object_.type == "MESH" and object_.name.endswith("_boneGeometry")


def is_physic_bone(bone):
    """Identifies physical rig components."""
    return bone.name.endswith("_Phys")


def make_physic_bone(bone):
    """Renames standard bone channels to register cleanly as physical colliders."""
    if bone.name.endswith(".001"):
        bone.name = bone.name.replace(".001", "_Phys")
    else:
        bone.name = f"{bone.name}_Phys"


def get_armature_physic(armature):
    """Returns the physical skeleton proxy associated with the active armature."""
    physic_name = f"{armature.name}_Phys"
    return bpy.data.objects.get(physic_name, None)


def get_bone_material_type(bone, bone_type):
    """Maps custom physical materials depending on anatomical limb locations."""
    if bone_type in ("leg", "arm", "foot"):
        left_list = ["left", ".l"]
        prefix = "l" if is_in_list(bone.name, left_list) else "r"
        return f"{prefix}{bone_type}"
    elif bone_type == "other":
        return "primitive"
    return bone_type


def get_bone_type(bone):
    """Anatomical bone parser for auto-ragdoll materials mapping."""
    if is_leg_bone(bone):
        return "leg"
    elif is_arm_bone(bone):
        return "arm"
    elif is_torso_bone(bone):
        return "torso"
    elif is_head_bone(bone):
        return "head"
    elif is_foot_bone(bone):
        return "foot"
    else:
        return "other"


def is_leg_bone(bone):
    return is_in_list(bone.name, ["leg", "thigh", "calf"])


def is_arm_bone(bone):
    return is_in_list(bone.name, ["arm", "hand"])


def is_torso_bone(bone):
    return is_in_list(bone.name, ["hips", "pelvis", "spine", "chest", "torso"])


def is_head_bone(bone):
    return is_in_list(bone.name, ["head", "neck"])


def is_foot_bone(bone):
    return is_in_list(bone.name, ["foot", "toe"])


def is_in_list(str_val, list_):
    """Utility to perform case-insensitive substring searches across keylists."""
    for sub in list_:
        if str_val.lower().find(sub) != -1:
            return True
    return False


def _coerce_animation_frame(value):
    """Coerce a frame value to int; reject bools/non-numbers."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return round(value)
    return int(value)


def get_animation_node_range(object_, node_name, initial_start, initial_end):
    """Extracts frame limit parameters from custom properties with timeline marker fallback.

    Supports numeric `"<node>_Start"/"<node>_End"` props and marker-name
    props. Invalid combinations (inverted range, mixed types, bools,
    non-finite values) fall back to the scene range with a warning
    instead of propagating garbage frames into the clip.
    """
    fallback = (initial_start, initial_end)

    def warn(reason):
        bcPrint(
            f"Range lookup failed for '{node_name}': {reason}. Using timeline default.",
            "warning",
        )
        return fallback

    try:
        start_frame = object_[f"{node_name}_Start"]
        end_frame = object_[f"{node_name}_End"]
    except (KeyError, TypeError, AttributeError) as e:
        return warn(e)

    # Marker-name form: both strings naming timeline markers.
    if isinstance(start_frame, str) and isinstance(end_frame, str):
        tm = bpy.context.scene.timeline_markers
        if tm.find(start_frame) != -1 and tm.find(end_frame) != -1:
            start_value = tm[start_frame].frame
            end_value = tm[end_frame].frame
            if start_value > end_value:
                return warn(
                    f"marker range {start_frame!r}..{end_frame!r} is inverted "
                    f"({start_value} > {end_value})"
                )
            return start_value, end_value
        return warn(f"markers {start_frame!r}/{end_frame!r} not found")

    # Numeric form: both must coerce to ints in order.
    start_value = _coerce_animation_frame(start_frame)
    end_value = _coerce_animation_frame(end_frame)
    if start_value is None or end_value is None:
        return warn(f"range values {start_frame!r}/{end_frame!r} are not valid frames")
    if start_value > end_value:
        return warn(f"range {start_value}..{end_value} is inverted")
    return start_value, end_value


def get_object_children(parent):
    """Retrieves all direct viewport children objects."""
    return [
        child
        for child in parent.children
        if child.type in {"ARMATURE", "EMPTY", "MESH"}
    ]


def parent(children, parent_obj):
    """Pairs viewport children meshes to a parent controller node."""
    for object_ in children:
        object_.parent = parent_obj


# ------------------------------------------------------------------------------
# Context Overrides
# ------------------------------------------------------------------------------


def get_3d_context(object_):
    """Builds manual UI screen overrides to force-execute operators requiring View3D regions."""
    window = bpy.context.window
    screen = window.screen
    area3d = None
    region3d = None

    for area in screen.areas:
        if area.type == "VIEW_3D":
            area3d = area
            break

    if area3d:
        for region in area3d.regions:
            if region.type == "WINDOW":
                region3d = region
                break

    override_dict = {
        "window": window,
        "screen": screen,
        "area": area3d,
        "region": region3d,
        "object": object_,
    }
    return override_dict


def override(obj, active=True, selected=True):
    """Constructs complex execution dictionary overrides for modern evaluated depsgraphs."""
    ctx = bpy.context.copy()
    for area in bpy.context.screen.areas:
        if area.type == "VIEW_3D":
            ctx["area"] = area
            ctx["region"] = area.regions[-1]
            break

    if active:
        ctx["active_object"] = obj
        ctx["active_base"] = obj
        ctx["object"] = obj

    if selected:
        ctx["selected_objects"] = [obj]
        ctx["selected_bases"] = [obj]
        ctx["selected_editable_objects"] = [obj]
        ctx["selected_editable_bases"] = [obj]

    return ctx


# ------------------------------------------------------------------------------
# Layer / UUID Generator
# ------------------------------------------------------------------------------


def get_guid():
    """Generates standard Microsoft-compliant GUIDs used for editor scene assembly."""
    return f"{{{_random_hex_sector(8)}-{_random_hex_sector(4)}-{_random_hex_sector(4)}-{_random_hex_sector(4)}-{_random_hex_sector(12)}}}"


def _random_hex_sector(length):
    fixed_length_hex_format = f"%0{length}x"
    return fixed_length_hex_format % random.randrange(16**length)


# ------------------------------------------------------------------------------
# Raw COLLADA Writers & File Generators
# ------------------------------------------------------------------------------


def _cdf_float_text(value):
    """Format one CDF float the way shipped CDF files do."""
    return f"{float(value):.9g}"


def _cdf_vector_text(values, count=None):
    values = list(values)
    if count is not None:
        values = (values + [0.0] * count)[:count]
    return ",".join(_cdf_float_text(value) for value in values)


def cdf_attachment_records():
    """Collect CDF attachment records stashed on imported objects.

    The CDF importer stores the full record of every attachment
    (CA_SKIN meshes and CA_BONE sockets alike) as JSON on the created
    object, so a re-export restores the list verbatim. Records are
    keyed by attachment name; duplicates are dropped with a warning.
    """
    import json as _json

    from ..core.logger import bcPrint

    records = {}
    for obj in bpy.data.objects:
        raw = obj.get("cryengine_attachment_record_json")
        if not raw:
            continue
        try:
            record = _json.loads(str(raw))
        except (TypeError, ValueError) as error:
            bcPrint(
                f"Skipping broken CDF attachment record on {obj.name!r}: {error}",
                "warning",
            )
            continue
        name = str(
            record.get("name") or obj.get("cryengine_attachment_name") or obj.name
        )
        if name in records:
            bcPrint(
                f"Duplicate CDF attachment name {name!r}; keeping the first.", "warning"
            )
            continue
        records[name] = record
    return records


def _cdf_path_for_game(filepath, game_dir):
    """Path of an exported file relative to the game folder, forward slashes."""
    if not filepath:
        return ""
    path = str(filepath).replace("\\", "/")
    if game_dir and os.path.isdir(game_dir):
        try:
            relative = os.path.relpath(str(filepath), game_dir)
        except ValueError:
            # Different drives (C: export vs E: game folder): relpath
            # cannot cross drives on Windows; fall back to the file name.
            return os.path.basename(path)
        relative = relative.replace("\\", "/")
        if not relative.startswith(".."):
            return relative
    return os.path.basename(path)


def generate_cdf_contents(
    model_name,
    model_file="",
    material="",
    skin_files=(),
    attachment_records=None,
    game_dir="",
):
    """Build a real CharacterDefinition (.cdf) document.

    `Model` names the exported skeleton .chr. Skin attachments are
    written from `skin_files` (exported .skin paths), one CA_SKIN per
    file named after its stem. When `attachment_records` carry the
    original list from an imported CDF, those records win verbatim:
    skins keep their original binding (re-rooted to the game folder
    when the exported file sits there), and CA_BONE sockets keep their
    bone, position, rotation and flags. Without records the exported
    skins alone form the list, so a hand-made character still gets a
    usable CDF.
    """
    from xml.dom.minidom import Document

    doc = Document()
    root = doc.createElement("CharacterDefinition")
    doc.appendChild(root)

    model = doc.createElement("Model")
    model.setAttribute("File", model_file or f"{model_name}.chr")
    model.setAttribute("Material", material or model_name)
    root.appendChild(model)

    attachment_list = doc.createElement("AttachmentList")
    root.appendChild(attachment_list)

    def add_attachment(attrs):
        node = doc.createElement("Attachment")
        for key, value in attrs:
            if value is None:
                continue
            node.setAttribute(key, str(value))
        attachment_list.appendChild(node)

    skin_by_stem = {}
    for skin_path in skin_files or ():
        # A Windows path must split on backslashes even on Linux, where
        # os.path.basename only knows "/" (CI runners are Linux).
        normalized = str(skin_path).replace("\\", "/")
        stem = os.path.splitext(normalized.rsplit("/", 1)[-1])[0]
        skin_by_stem.setdefault(stem, skin_path)

    # The attachment name of an imported skin usually matches its
    # export node/group name ("upper_body"), while the binding file
    # keeps the original name ("nanosuit_v2_body"): map both ways so
    # the same skin is never written twice.
    def _skin_key_for_record(record):
        name = str(record.get("name") or "").strip()
        if name and name in skin_by_stem:
            return name
        binding = str(record.get("binding") or "")
        stem = (
            os.path.splitext(os.path.basename(binding.replace("\\", "/")))[0]
            if binding
            else ""
        )
        return stem if stem in skin_by_stem else None

    written_skins = set()
    if attachment_records:
        for record in attachment_records.values():
            raw = dict(record.get("raw") or {})
            binding = str(
                record.get("binding") or raw.get("binding") or raw.get("Binding") or ""
            )
            binding_stem = _skin_key_for_record(record)
            if binding and binding_stem in skin_by_stem:
                # The exported skin file may live under the game
                # folder; only rewrite the binding then. Otherwise the
                # original game path still resolves to the same file.
                exported_path = skin_by_stem[binding_stem]
                if game_dir and os.path.isdir(game_dir):
                    try:
                        relative = os.path.relpath(str(exported_path), game_dir)
                    except ValueError:
                        relative = ".."
                    if not relative.startswith(".."):
                        binding = relative.replace("\\", "/")
                written_skins.add(binding_stem)
            attrs = []
            # original attribute order first, then the parsed fields
            seen = set()
            for key in (
                "AName",
                "Type",
                "Rotation",
                "Position",
                "BoneName",
                "Binding",
                "Flags",
                "Material",
                "RelPosition",
                "RelRotation",
            ):
                if key == "Binding":
                    value = binding
                elif key == "AName":
                    value = record.get("name") or raw.get("AName", "")
                elif key == "Type":
                    value = record.get("type") or raw.get("Type", "CA_BONE")
                elif key == "BoneName":
                    value = record.get("bone_name") or raw.get("BoneName", "")
                elif key == "Flags":
                    value = str(record.get("flags", raw.get("Flags", 0)))
                elif key == "Position":
                    value = (
                        _cdf_vector_text(
                            record.get("position") or raw.get("Position", "0,0,0"), 3
                        )
                        if not isinstance(raw.get("Position"), str)
                        else raw.get("Position")
                    )
                elif key == "Rotation":
                    value = (
                        record.get("rotation")
                        if isinstance(record.get("rotation"), (list, tuple))
                        else raw.get("Rotation", "1,0,0,0")
                    )
                    value = (
                        _cdf_vector_text(value, 4)
                        if isinstance(value, (list, tuple))
                        else value
                    )
                elif key == "Material":
                    value = record.get("material") or raw.get("Material", "")
                    if not value:
                        continue
                elif key == "RelPosition":
                    if not record.get("has_rel_position"):
                        continue
                    value = record.get("rel_position")
                    value = (
                        _cdf_vector_text(value, 3)
                        if isinstance(value, (list, tuple))
                        else (value or raw.get("RelPosition", ""))
                    )
                else:  # RelRotation
                    if not record.get("has_rel_rotation"):
                        continue
                    value = record.get("rel_rotation")
                    value = (
                        _cdf_vector_text(value, 4)
                        if isinstance(value, (list, tuple))
                        else (value or raw.get("RelRotation", ""))
                    )
                if value is None or value == "":
                    if key in ("Binding", "BoneName"):
                        value = value or ""
                    else:
                        continue
                attrs.append((key, value))
                seen.add(key)
            for key, value in raw.items():
                if key not in seen and key not in (
                    "AName",
                    "Type",
                    "Binding",
                    "BoneName",
                    "Position",
                    "Rotation",
                    "RelPosition",
                    "RelRotation",
                    "Flags",
                    "Material",
                ):
                    attrs.append((key, value))
            if not any(k == "AName" for k, _v in attrs):
                attrs.insert(0, ("AName", record.get("name", "Attachment")))
            if not any(k == "Type" for k, _v in attrs):
                attrs.insert(1, ("Type", record.get("type", "CA_BONE")))
            add_attachment(attrs)

    for stem, skin_path in skin_by_stem.items():
        if stem in written_skins:
            continue
        add_attachment(
            [
                ("AName", stem),
                ("Type", "CA_SKIN"),
                ("Rotation", "1,0,0,0"),
                ("Position", "0,0,0"),
                ("BoneName", ""),
                ("Binding", _cdf_path_for_game(skin_path, game_dir)),
                ("Flags", "0"),
            ]
        )

    shape = doc.createElement("ShapeDeformation")
    for index in range(8):
        shape.setAttribute(f"COL{index}", "0")
    root.appendChild(shape)

    lines = []

    def render(node, depth):
        indent = " " * depth
        attrs = "".join(f' {key}="{value}"' for key, value in node.attributes.items())
        if not node.childNodes:
            lines.append(f"{indent}<{node.tagName}{attrs}/>")
            return
        lines.append(f"{indent}<{node.tagName}{attrs}>")
        for child in node.childNodes:
            render(child, depth + 1)
        lines.append(f"{indent}</{node.tagName}>")

    render(root, 0)
    return "\n".join(lines) + "\n"


def _chrparams_escape(value):
    """Escape one XML attribute value for the .chrparams writer."""
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def chrparams_entries(value):
    """Split a multi-line setting into non-empty, stripped entries."""
    return [line.strip() for line in str(value or "").splitlines() if line.strip()]


def generate_chrparams_contents(
    folder=".",
    joint_levels=(),
    limb_ik=(),
    adik_targets=(),
    includes=(),
    anim_events="",
    tracks_databases=(),
):
    """Build a complete .chrparams document.

    Sections follow the shipped C3 layout: IK_Definition (Limb IK with
    2BIK plus Animation Driven IK targets), Lod JointLists per level,
    and the AnimationList with the base folder, the optional
    $AnimEventDatabase / $TracksDatabase / $Include directives and the
    wildcard caf mapping. Empty directives are omitted entirely.
    """
    folder = (folder or ".").replace("\\", "/")
    lines = ["<Params>"]

    limb_ik = [entry for entry in limb_ik if entry]
    adik_targets = [entry for entry in adik_targets if entry]
    if limb_ik or adik_targets:
        lines.append("	<IK_Definition>")
        if limb_ik:
            lines.append("		<LimbIK_Definition>")
            for entry in limb_ik:
                lines.append(
                    '			<IK EndEffector="{EndEffector}" Handle="{Handle}" '
                    'Root="{Root}" Solver="{Solver}"/>'.format(
                        EndEffector=_chrparams_escape(entry.get("EndEffector", "")),
                        Handle=_chrparams_escape(entry.get("Handle", "")),
                        Root=_chrparams_escape(entry.get("Root", "")),
                        Solver=_chrparams_escape(entry.get("Solver", "2BIK")),
                    )
                )
            lines.append("		</LimbIK_Definition>")
        if adik_targets:
            lines.append("		<Animation_Driven_IK_Targets>")
            for entry in adik_targets:
                lines.append(
                    '			<ADIKTarget Handle="{Handle}" Target="{Target}" '
                    'Weight="{Weight}"/>'.format(
                        Handle=_chrparams_escape(entry.get("Handle", "")),
                        Target=_chrparams_escape(entry.get("Target", "")),
                        Weight=_chrparams_escape(entry.get("Weight", "")),
                    )
                )
            lines.append("		</Animation_Driven_IK_Targets>")
        lines.append("	</IK_Definition>")

    joint_levels = [
        (int(level), [str(name) for name in names if str(name).strip()])
        for level, names in joint_levels
    ]
    joint_levels = [(level, names) for level, names in joint_levels if names]
    if joint_levels:
        lines.append("	<Lod>")
        for level, names in joint_levels:
            lines.append(f'		<JointList level="{level}">')
            for name in names:
                lines.append(f'			<Joint name="{_chrparams_escape(name)}"/>')
            lines.append("		</JointList>")
        lines.append("	</Lod>")

    lines.append("	<AnimationList>")
    for include in includes or ():
        lines.append(
            f'		<Animation name="$Include" path="{_chrparams_escape(str(include).replace(chr(92), "/"))}"/>'
        )
    events = str(anim_events or "").strip()
    if events:
        lines.append(
            f'		<Animation name="$AnimEventDatabase" path="{_chrparams_escape(events.replace(chr(92), "/"))}"/>'
        )
    for database in tracks_databases or ():
        lines.append(
            f'		<Animation name="$TracksDatabase" path="{_chrparams_escape(str(database).replace(chr(92), "/"))}"/>'
        )
    lines.append(
        f'		<Animation name="#filepath" path="{_chrparams_escape(folder)}"/>'
    )
    lines.append('\t\t<Animation name="*" path="*/*.caf"/>')
    lines.append("	</AnimationList>")
    lines.append("</Params>")
    return "\n".join(lines)


def chrparams_limb_ik_for_armature(armature):
    """Build Limb IK entries for every hand/foot chain of an armature.

    The root of a 2BIK chain is the bone two parents above the
    end effector (shoulder/hip), falling back to the direct parent
    for short rigs. A bone qualifies as an arm end when its name
    contains "hand" and as a leg end when it contains "foot"
    (case-insensitive); chains without a root are skipped.
    """
    if armature is None:
        return []
    bones = list(getattr(armature.data, "bones", ()))

    def _is_side(name, tokens):
        lowered = name.casefold()
        return any(token in lowered for token in tokens)

    entries = []
    for bone in bones:
        lowered = bone.name.casefold()
        if "hand" in lowered:
            kind = "Arm"
        elif "foot" in lowered:
            kind = "Leg"
        else:
            continue
        root = getattr(bone.parent, "parent", None) or bone.parent
        if root is None:
            continue
        side = "Lft" if _is_side(bone.name, (" l ", "_l_", ".l.", "left")) else "Rgt"
        entries.append(
            {
                "EndEffector": bone.name,
                "Handle": f"{side}{kind}01",
                "Root": root.name,
                "Solver": "2BIK",
            }
        )
    return entries


def chrparams_joint_levels_for_armature(armature):
    """Return Lod JointLists for an armature: level 0 plus mesh LODs.

    Level 0 lists every bone. Each `Mesh_LODn` object contributes one
    level whose joints are the vertex groups used by that mesh,
    restricted to bones of this armature; a level identical to the
    previous one is dropped. Levels come back as (level, [names]).
    """
    if armature is None:
        return []
    bone_names = [bone.name for bone in armature.data.bones]
    levels = [(0, list(bone_names))]
    bone_set = set(bone_names)
    by_level = {}
    for obj in bpy.data.objects:
        match = _lod_match(obj.name)
        if match is None:
            continue
        index = int(match.group("index"))
        groups = set()
        for group in getattr(obj, "vertex_groups", ()):
            if group.name in bone_set:
                groups.add(group.name)
        by_level.setdefault(index, set()).update(groups)
    previous = list(bone_names)
    for index in sorted(by_level):
        names = [name for name in bone_names if name in by_level[index]]
        if not names or names == previous:
            continue
        levels.append((index, names))
        previous = names
    return levels


def chrparams_adik_targets_for_armature(armature):
    """Build Animation Driven IK targets for a hand/foot skeleton.

    Each hand/foot end effector gets an ADIKTarget whose Target and
    Weight bones are the conventional `Hand2Weapon_IKTarget` /
    `Hand2Weapon_IKBlend` helpers. Bones that do not exist are not
    invented: a target is emitted only when both helper bones exist
    in the armature and a Limb IK entry handles the same effector.
    """
    if armature is None:
        return []
    bone_names = {bone.name for bone in armature.data.bones}
    handles = {
        entry["EndEffector"]: entry["Handle"]
        for entry in chrparams_limb_ik_for_armature(armature)
    }
    targets = []
    for end_effector, handle in handles.items():
        lowered = end_effector.casefold()
        if "hand" in lowered:
            suffix = "Hand"
        elif "foot" in lowered:
            suffix = "Foot"
        else:
            continue
        target_bone = _find_bone_name(
            bone_names, suffix, ("Weapon_IKTarget", "IKTarget", "2IKTarget")
        )
        weight_bone = _find_bone_name(
            bone_names, suffix, ("Weapon_IKBlend", "IKBlend", "2IKBlend")
        )
        if target_bone is None or weight_bone is None:
            continue
        targets.append({"Handle": handle, "Target": target_bone, "Weight": weight_bone})
    return targets


def _find_bone_name(bone_names, suffix, endings):
    """Find a bone name containing `suffix` and ending with one of `endings`."""
    for name in sorted(bone_names):
        if suffix.casefold() not in name.casefold():
            continue
        for ending in endings:
            if name.endswith(ending):
                return name
    return None


def generate_file_contents(
    type_,
    name="",
    folder=".",
    attachments=None,
    skin_files=(),
    game_dir="",
    joint_levels=(),
    limb_ik=(),
    adik_targets=(),
    includes=(),
    anim_events="",
    tracks_databases=(),
):
    """Returns a valid starter layout for a CryEngine sidecar file.

    CryEngine resolves every entry by name, so the exporter never writes a
    placeholder such as `???`. A `.chrparams` points at the export folder and
    its `.caf` files, the way the shipped Crysis animation folders do. A `.cdf`
    names the exported `.chr` and lists the exported skins (plus any
    attachments restored from an imported CDF).
    """
    folder = (folder or ".").replace("\\", "/")
    if type_ == "chrparams":
        return generate_chrparams_contents(
            folder=folder,
            joint_levels=joint_levels,
            limb_ik=limb_ik,
            adik_targets=adik_targets,
            includes=includes,
            anim_events=anim_events,
            tracks_databases=tracks_databases,
        )
    elif type_ == "cdf":
        return generate_cdf_contents(
            name,
            skin_files=skin_files,
            attachment_records=attachments,
            game_dir=game_dir,
        )


def generate_file(filepath, contents, overwrite=False):
    """Write a text file in one step.

    The text goes to a temporary file in the same folder and then replaces the
    target. A crash or a full disk therefore never leaves a half written file,
    and an existing file stays intact when the write fails.
    """
    if os.path.exists(filepath) and not overwrite:
        return

    folder = os.path.dirname(os.path.abspath(filepath)) or "."
    handle, temp_path = tempfile.mkstemp(prefix=".bcry-", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            file.write(contents)
        os.replace(temp_path, filepath)
    except BaseException:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        raise


def generate_xml(filepath, contents, overwrite=False, ind=4):
    """Resolves standard structured XML formatting via Python minidom DOM nodes."""
    if not os.path.exists(filepath) or overwrite:
        if isinstance(contents, str):
            script = parseString(contents)
        else:
            script = contents
        formatted_contents = script.toprettyxml(indent=" " * ind)
        generate_file(filepath, formatted_contents, overwrite)


def clear_xml_header(filepath):
    """Strips Python xml.dom.minidom default XML headers.

    This matches standard layouts expected by the Resource Compiler.
    """
    with open(filepath, "r", encoding="utf-8") as file:
        lines = file.readlines()

    if not lines or lines[0].find("<?xml version") == -1:
        return filepath

    lines = lines[1:]
    generate_file(filepath, "".join(lines), overwrite=True)


def remove_file(filepath):
    """Deletes a file safely on disk."""
    if os.path.exists(filepath):
        os.remove(filepath)


def write_source(id_, type_, array, params):
    """Assembles a COLLADA XML <source> structure element containing geometry values."""
    doc = Document()
    length = len(array)
    if type_ == "float4x4":
        stride = 16
    elif len(params) == 0:
        stride = 1
    else:
        stride = len(params)
    if length % stride:
        raise ValueError(
            f"Source array {id_!r} has {length} values, not divisible by stride {stride}."
        )
    count = length // stride

    source = doc.createElement("source")
    source.setAttribute("id", id_)

    if type_ == "float4x4":
        source_data = doc.createElement("float_array")
    else:
        source_data = doc.createElement(f"{type_}_array")
    source_data.setAttribute("id", f"{id_}-array")
    source_data.setAttribute("count", str(length))

    try:
        source_data.appendChild(doc.createTextNode(floats_to_string(array)))
    except TypeError:
        source_data.appendChild(doc.createTextNode(strings_to_string(array)))

    technique_common = doc.createElement("technique_common")
    accessor = doc.createElement("accessor")
    accessor.setAttribute("source", f"#{id_}-array")
    accessor.setAttribute("count", str(count))
    accessor.setAttribute("stride", str(stride))

    for param in params:
        param_node = doc.createElement("param")
        param_node.setAttribute("name", param)
        param_node.setAttribute("type", type_)
        accessor.appendChild(param_node)

    if len(params) == 0:
        param_node = doc.createElement("param")
        param_node.setAttribute("type", type_)
        accessor.appendChild(param_node)

    technique_common.appendChild(accessor)
    source.appendChild(source_data)
    source.appendChild(technique_common)

    return source


def write_input(name, offset, type_, semantic):
    """Assembles a COLLADA XML <input> element linking geometric variables."""
    doc = Document()
    id_ = f"{name}-{type_}"
    input_node = doc.createElement("input")

    if offset is not None:
        input_node.setAttribute("offset", str(offset))
    input_node.setAttribute("semantic", semantic)
    input_node.setAttribute("source", f"#{id_}")

    return input_node
