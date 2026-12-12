# ------------------------------------------------------------------------------
# Name:        exporter/materials.py
# Purpose:     Material compiler, texture encoders, and CryEngine .mtl writers
# ------------------------------------------------------------------------------

import os
import re
from collections import OrderedDict
from xml.dom.minidom import Document

import bpy
from mathutils import Color

from .. import utils

# Modular package imports
from ..core import exceptions
from ..core.logger import bcPrint
from ..engine.compiler import RCInstance
from ..utils.scene_state import _attach_restoration_errors, _restore_step

_SKELETON_PLACEHOLDER_NAME = "placeholder"


def is_skeleton_only_group(group):
    """True for a .chr group with an armature but no real mesh."""
    if utils.get_node_type(group) != "chr":
        return False
    objects = list(getattr(group, "objects", []) or [])
    if not any(obj.type == "ARMATURE" for obj in objects):
        return False
    return not any(obj.type == "MESH" and not utils.is_fakebone(obj) for obj in objects)


def skeleton_placeholder_material_name(group):
    """Exported material name for the placeholder mesh of a skeleton .chr."""
    node_name = utils.get_node_name(group)
    return f"{node_name}__01__{_SKELETON_PLACEHOLDER_NAME}__physNone"


def skeleton_placeholder_material_names(only_node=None):
    """Placeholder material names for every skeleton-only .chr group."""
    names = []
    for group in utils.get_export_nodes():
        if only_node and group.name != only_node:
            continue
        if is_skeleton_only_group(group):
            names.append(skeleton_placeholder_material_name(group))
    return names


def placeholder_material(material_name):
    """Create a plain Blender material for the skeleton placeholder mesh."""
    material = bpy.data.materials.new(name=material_name)
    material.use_nodes = True
    material.diffuse_color = (0.5, 0.5, 0.5, 1.0)
    return material


class CrytekMaterialExporter:
    """Manages COLLADA XML material descriptions and maps texture dependencies."""

    def __init__(self, config):
        self._config = config
        self._doc = Document()
        self._materials = get_materials(
            getattr(config, "export_selected_nodes", False),
            include_textures=getattr(config, "include_material_textures", True),
            only_node=getattr(config, "only_node_name", None),
        )
        self._register_skeleton_placeholders()

    def _register_skeleton_placeholders(self):
        """Register the placeholder material of each skeleton-only .chr group."""
        for name in skeleton_placeholder_material_names(
            getattr(self._config, "only_node_name", None)
        ):
            if name not in self._materials:
                self._materials[name] = placeholder_material(name)
        self._materials = sort_materials_by_names(self._materials)

    def generate_materials(self):
        """Triggers the automated write process for external CryEngine .mtl files."""
        generate_mtl_files(self._config, self._materials)

    def get_materials_for_object(self, object_, group=None):
        """Collects materials matched specifically to the active object's material slots."""
        return OrderedDict(self.get_material_slots_for_object(object_, group).values())

    def get_material_slots_for_object(self, object_, group=None):
        """Maps actual material slot indices to (material, exported name) pairs.

        With a group, names are scoped to that group (one mesh can be in a
        .chr group and in its own .skin group, each with its own .mtl).
        Fallback order: group-scoped name, then the first name registered
        for the material (single-group scenes keep working unchanged).
        """
        if (
            group is not None
            and utils.get_node_type(group) == "chr"
            and is_skeleton_only_group(group)
        ):
            placeholder = skeleton_placeholder_material_name(group)
            if placeholder in self._materials:
                return OrderedDict({0: (self._materials[placeholder], placeholder)})

        names = {}
        if group is not None:
            prefix = f"{utils.get_node_name(group)}__"
            for name, material in self._materials.items():
                if name.startswith(prefix):
                    names.setdefault(material, name)
        for name, material in self._materials.items():
            names.setdefault(material, name)
        object_name = getattr(object_, "name", "<unnamed>")
        result = OrderedDict()
        for index, slot in enumerate(object_.material_slots or []):
            material = slot.material
            if material is None:
                raise exceptions.BCryException(
                    f"Mesh {object_name!r} material slot {index} is empty."
                )
            if material not in names:
                raise exceptions.BCryException(
                    f"Mesh {object_name!r} material slot {index} has no exportable material."
                )
            result[index] = (material, names[material])
        return result

    def export_library_images(self, library_images):
        """Assembles the COLLADA <library_images> element linking external engine textures."""
        images = []
        for node in utils.get_export_nodes():
            # Iterate over values() instead of keys to prevent string object crashes
            for material in self._materials.values():
                for image in get_textures(material):
                    if image:
                        images.append(image)

        self._write_texture_nodes(list(set(images)), library_images)

    def _write_texture_nodes(self, images, library_images):
        """Writes COLLADA XML image nodes and initiates asynchronous DDS conversion passes."""
        for image in images:
            image_node = self._doc.createElement("image")
            image_node.setAttribute("id", image.name)
            image_node.setAttribute("name", image.name)

            init_form = self._doc.createElement("init_from")
            path = get_image_path_for_game(image, self._config.game_dir)
            path_node = self._doc.createTextNode(path)
            init_form.appendChild(path_node)
            image_node.appendChild(init_form)
            library_images.appendChild(image_node)

        if self._config.convert_textures:
            convert_image_to_dds(images, self._config)

    def export_library_effects(self, library_effects):
        """Assembles standard COLLADA Phong-effects elements for active material profiles."""
        for material_name, material in self._materials.items():
            self._export_library_effects_material(
                material, material_name, library_effects
            )

    def _export_library_effects_material(
        self, material, material_name, library_effects
    ):
        images = get_textures(material)

        effect_node = self._doc.createElement("effect")
        effect_node.setAttribute("id", f"{material_name}_fx")
        profile_node = self._doc.createElement("profile_COMMON")
        self._write_surface_and_sampler(images, profile_node)

        technique_common = self._doc.createElement("technique")
        technique_common.setAttribute("sid", "common")

        self._write_phong_node(material, images, technique_common)
        profile_node.appendChild(technique_common)

        extra = self._create_double_sided_extra("GOOGLEEARTH")
        profile_node.appendChild(extra)
        effect_node.appendChild(profile_node)

        extra = self._create_double_sided_extra("MAX3D")
        effect_node.appendChild(extra)
        library_effects.appendChild(effect_node)

    def _write_surface_and_sampler(self, images, profile_node):
        """Defines surface parameters and 2D texture samplers inside the XML DOM tree."""
        for image in images:
            if image is None:
                continue

            surface = self._doc.createElement("newparam")
            surface.setAttribute("sid", f"{image.name}-surface")
            surface_node = self._doc.createElement("surface")
            surface_node.setAttribute("type", "2D")

            init_from_node = self._doc.createElement("init_from")
            temp_node = self._doc.createTextNode(image.name)
            init_from_node.appendChild(temp_node)
            surface_node.appendChild(init_from_node)
            surface.appendChild(surface_node)

            sampler = self._doc.createElement("newparam")
            sampler.setAttribute("sid", f"{image.name}-sampler")
            sampler_node = self._doc.createElement("sampler2D")

            source_node = self._doc.createElement("source")
            temp_node = self._doc.createTextNode(f"{image.name}-surface")
            source_node.appendChild(temp_node)
            sampler_node.appendChild(source_node)
            sampler.appendChild(sampler_node)

            profile_node.appendChild(surface)
            profile_node.appendChild(sampler)

    def _write_phong_node(self, material, images, parent_node):
        """Assembles standard Phong geometric lighting nodes mapping textures to shaders."""
        phong = self._doc.createElement("phong")

        emission = self._create_color_node(material, "emission")
        ambient = self._create_color_node(material, "ambient")

        # images is the deduplicated owned-texture list (may be short
        # or empty); index defensively instead of assuming [diffuse,
        # specular, normal] slots.
        diffuse_image = get_diffuse_texture(material)
        specular_image = get_specular_texture(material)

        if diffuse_image:
            diffuse = self._create_texture_node(diffuse_image.name, "diffuse")
        else:
            diffuse = self._create_color_node(material, "diffuse")

        if specular_image:
            specular = self._create_texture_node(specular_image.name, "specular")
        else:
            specular = self._create_color_node(material, "specular")

        shininess = self._create_attribute_node(material, "shininess")
        index_refraction = self._create_attribute_node(material, "index_refraction")

        phong.appendChild(emission)
        phong.appendChild(ambient)
        phong.appendChild(diffuse)
        phong.appendChild(specular)
        phong.appendChild(shininess)
        phong.appendChild(index_refraction)

        normal_image = get_normal_texture(material)
        if normal_image:
            normal = self._create_texture_node(normal_image.name, "normal")
            phong.appendChild(normal)

        parent_node.appendChild(phong)

    def _create_color_node(self, material, type_):
        """Appends color nodes to shader parameters."""
        node = self._doc.createElement(type_)
        color = self._doc.createElement("color")
        color.setAttribute("sid", type_)
        col = get_material_color(material, type_)
        color_text = self._doc.createTextNode(str(col))
        color.appendChild(color_text)
        node.appendChild(color)
        return node

    def _create_texture_node(self, image_name, type_):
        """Appends active texture parameters to shader layouts."""
        node = self._doc.createElement(type_)
        texture = self._doc.createElement("texture")
        texture.setAttribute("texture", f"{image_name}-sampler")
        node.appendChild(texture)
        return node

    def _create_attribute_node(self, material, type_):
        """Appends numeric float values to shader structures."""
        node = self._doc.createElement(type_)
        float_node = self._doc.createElement("float")
        float_node.setAttribute("sid", type_)
        val = get_material_attribute(material, type_)
        value = self._doc.createTextNode(val)
        float_node.appendChild(value)
        node.appendChild(float_node)
        return node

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

    def export_library_materials(self, library_materials):
        """Assembles standard COLLADA <library_materials> elements linking back to effects."""
        for material_name in self._materials:
            material_element = self._doc.createElement("material")
            material_element.setAttribute("id", material_name)

            instance_effect = self._doc.createElement("instance_effect")
            instance_effect.setAttribute("url", f"#{material_name}_fx")
            material_element.appendChild(instance_effect)
            library_materials.appendChild(material_element)


# ------------------------------------------------------------------------------
# Material Utils & Helper Functions (Formerly material_utils.py)
# ------------------------------------------------------------------------------


def generate_mtl_files(config, materials=None):
    """Generate material files transactionally, restoring outputs on any error."""
    include_textures = getattr(config, "include_material_textures", True)
    if materials is None:
        materials = get_materials(
            config.export_selected_nodes,
            include_textures=include_textures,
        )

    output_directory = os.path.dirname(config.filepath)
    output_targets = [
        os.path.join(output_directory, f"{node}.mtl")
        for node in get_material_groups(materials)
    ]
    original_outputs = {}
    for filepath in output_targets:
        if not os.path.lexists(filepath):
            original_outputs[filepath] = None
            continue
        if os.path.islink(filepath) or not os.path.isfile(filepath):
            raise exceptions.BCryException(
                f"Material output is not a regular file: {filepath!r}."
            )
        with open(filepath, "rb") as material_file:
            original_outputs[filepath] = material_file.read()

    try:
        return _generate_mtl_files(config, materials)
    except BaseException as original_exception:
        restoration_errors = []
        for output_index, filepath in enumerate(output_targets):
            original_output = original_outputs[filepath]

            def remove_created(filepath=filepath):
                if os.path.isfile(filepath) or os.path.islink(filepath):
                    os.remove(filepath)

            def restore_original(filepath=filepath, original_output=original_output):
                with open(filepath, "wb") as material_file:
                    material_file.write(original_output)

            _restore_step(
                f"restore material output {output_index}",
                remove_created if original_output is None else restore_original,
                restoration_errors,
            )
        _attach_restoration_errors(original_exception, restoration_errors)
        raise


def _generate_mtl_files(config, materials):
    """Generates verified CryEngine material templates (.mtl)."""
    include_textures = getattr(config, "include_material_textures", True)
    output_directory = os.path.dirname(config.filepath)
    generated_files = []
    for node in get_material_groups(materials):
        doc = Document()
        parent_material = doc.createElement("Material")
        parent_material.setAttribute("MtlFlags", "524544")
        parent_material.setAttribute("vertModifType", "0")

        sub_material = doc.createElement("SubMaterials")
        parent_material.appendChild(sub_material)
        set_public_params(doc, None, parent_material)

        bcPrint(f"'{node}' material is being processed...")

        for material_name, material in materials.items():
            if material_name.split("__")[0] != node:
                continue

            write_material_information(material_name)

            material_node = doc.createElement("Material")
            set_material_attributes(material, material_name, material_node)
            if include_textures:
                add_textures(doc, material, material_node, config)
            elif config.convert_textures:
                convert_image_to_dds(get_textures(material), config)
            set_public_params(doc, material, material_node)

            sub_material.appendChild(material_node)

        doc.appendChild(parent_material)

        filename = f"{node}.mtl"
        filepath = os.path.join(output_directory, filename)
        utils.generate_xml(filepath, doc, overwrite=True, ind=1)
        utils.clear_xml_header(filepath)
        generated_files.append(filepath)

        bcPrint(f"'{filename}' material file has been generated.")

    if not generated_files:
        # A skeleton-only .chr node (armature, no meshes) has no
        # materials of its own: write one empty library named after the
        # node so RC still finds the material file it looks for next to
        # the .chr, and the export does not fail on materials alone.
        for group in utils.get_mesh_export_nodes():
            node_stem = utils.get_node_name(group)
            if not any(o.type == "ARMATURE" for o in group.objects):
                continue
            doc = Document()
            parent_material = doc.createElement("Material")
            parent_material.setAttribute("MtlFlags", "524544")
            parent_material.setAttribute("vertModifType", "0")
            sub_material = doc.createElement("SubMaterials")
            parent_material.appendChild(sub_material)
            set_public_params(doc, None, parent_material)
            doc.appendChild(parent_material)
            filepath = os.path.join(output_directory, f"{node_stem}.mtl")
            utils.generate_xml(filepath, doc, overwrite=True, ind=1)
            utils.clear_xml_header(filepath)
            generated_files.append(filepath)
            bcPrint(f"'{node_stem}.mtl' material file has been generated.")
        if not generated_files:
            raise exceptions.BCryException("No material files were generated.")

    for filepath in generated_files:
        if not os.path.isfile(filepath) or os.path.getsize(filepath) == 0:
            raise exceptions.BCryException(
                f"Generated material file is missing or empty: {filepath!r}."
            )
        with open(filepath, encoding="utf-8") as material_file:
            contents = material_file.read()
        if "<Material" not in contents or "<SubMaterials" not in contents:
            raise exceptions.BCryException(
                f"Generated material file has no CryEngine material data: {filepath!r}."
            )

    return generated_files


def write_material_information(material_name):
    """Outputs material diagnostic data to the Blender console during processing."""
    parts = material_name.split("__")
    if len(parts) < 4:
        bcPrint(f"Material: '{material_name}'")
        return
    bcPrint(
        f"Subname: '{parts[2]}'  -  Index: '{parts[1]}'  -  Physics Type: '{parts[3]}'"
    )


def get_material_groups(materials):
    """Extracts unique parent material names out of compiled submesh dictionary lists."""
    material_groups = []
    for material_name in materials:
        group_name = material_name.split("__")[0]
        if group_name not in material_groups:
            material_groups.append(group_name)

    return material_groups


def sort_materials_by_names(unordered_materials):
    """Sorts compiled materials list alphabetically based on structural suffix hashes."""
    materials = OrderedDict()
    for material_name in sorted(unordered_materials):
        materials[material_name] = unordered_materials[material_name]

    return materials


def get_materials(just_selected=False, include_textures=True, only_node=None):
    """Extracts all active materials matched across geometries inside export collection bounds."""
    materials = OrderedDict()
    material_counter = {}

    groups = utils.get_mesh_export_nodes(just_selected)
    if only_node:
        groups = [group for group in groups if group.name == only_node]
    for group in groups:
        material_counter[group.name] = 0
        for object_ in group.objects:
            if object_.type != "MESH":
                continue

            for i in range(len(object_.material_slots)):
                slot = object_.material_slots[i]
                material = slot.material
                if material is None:
                    continue

                node_name = utils.get_node_name(group)
                node, index, name, physics = get_material_parts(
                    node_name, material.name
                )
                if index == 0:
                    # Numbered names are group-scoped: the same Blender
                    # material in a .chr group and in its own .skin
                    # group needs one exported name (and .mtl) per group,
                    # otherwise the .skin group references a material
                    # that only exists in the .chr group's .mtl and RC
                    # refuses the whole document.
                    if (group.name, material.name) in material_counter.setdefault(
                        "_seen", set()
                    ):
                        continue
                    material_counter["_seen"].add((group.name, material.name))
                    material_counter[group.name] += 1
                    index = material_counter[group.name]
                material_name = f"{node}__{index:02d}__{name}__{physics}"
                if material_name not in materials:
                    materials[material_name] = material

    return sort_materials_by_names(materials)


def _socket_value(input_socket):
    """Constant value of a socket, following simple constant source nodes.

    Linked inputs win over `default_value` when the source is a plain
    constant producer (Value, RGB, MixRGB with Fac 0/1, Combine Color).
    Texture/image links are not constants and return the default.
    """
    if input_socket is None:
        return None
    if not input_socket.links:
        return input_socket.default_value
    source = input_socket.links[0].from_node
    output = input_socket.links[0].from_socket
    try:
        if source.type == "VALUE":
            return output.default_value
        if source.type == "RGB":
            return source.outputs["Color"].default_value
        if source.type in ("MIX", "MIX_RGB"):
            fac = (
                source.inputs["Factor"].default_value
                if "Factor" in source.inputs
                else source.inputs[0].default_value
            )
            # MixRGB: Fac 0 -> Color1, Fac 1 -> Color2 (constant halves only)
            try:
                fac_value = float(fac)
            except (TypeError, ValueError):
                return input_socket.default_value
            if fac_value <= 0.0:
                return source.inputs[1].default_value
            if fac_value >= 1.0:
                return source.inputs[2].default_value
            return input_socket.default_value
        if source.type == "COMBINE_COLOR":
            return output.default_value
    except (
        KeyError,
        IndexError,
        AttributeError,
        TypeError,
        ValueError,
    ) as socket_error:
        bcPrint(
            f"Could not resolve constant socket value: {socket_error}",
            "debug",
        )
        return input_socket.default_value
    return input_socket.default_value


def _clamp01(value):
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError) as error:
        bcPrint(
            f"Could not parse material value {value!r} as a number ({error}); "
            "using 0.0",
            "warning",
        )
        return 0.0


def _color3(value, fallback=(1.0, 1.0, 1.0)):
    try:
        return (float(value[0]), float(value[1]), float(value[2]))
    except (TypeError, IndexError, KeyError) as exc:
        raise TypeError(f"Unsupported color value: {value!r}") from exc


def _stashed_color(material, prop):
    """Parse an 'r,g,b' material custom property, or None."""
    raw = material.get(prop) if material else None
    if not raw:
        return None
    try:
        parts = [float(part) for part in str(raw).split(",")]
    except (TypeError, ValueError):
        return None
    return tuple(parts[:3]) if len(parts) >= 3 else None


def _tint_multiply_color(bsdf):
    """MTL Diffuse tint from the importer MixRGB MULTIPLY, if present."""
    socket = bsdf.inputs.get("Base Color") if hasattr(bsdf.inputs, "get") else None
    if socket is None or not socket.links:
        return None
    seen = set()
    stack = [socket.links[0].from_node]
    while stack:
        node = stack.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        if (
            node.type in ("MIX_RGB", "MIX")
            and getattr(node, "blend_type", "") == "MULTIPLY"
        ):
            for name in ("Color2", "B"):
                inp = node.inputs.get(name) if hasattr(node.inputs, "get") else None
                if inp is not None and not inp.links:
                    value = inp.default_value
                    try:
                        return (float(value[0]), float(value[1]), float(value[2]))
                    except (TypeError, IndexError):
                        return None
            return None
        for inp in getattr(node, "inputs", []):
            for link in getattr(inp, "links", []):
                stack.append(link.from_node)
    return None


def _specular_tint_gray(bsdf):
    """MTL Specular gray from the RGBToBW scaling Math constant."""
    socket = None
    for name in ("Specular IOR Level", "Specular"):
        candidate = bsdf.inputs.get(name) if hasattr(bsdf.inputs, "get") else None
        if candidate is not None and candidate.links:
            socket = candidate
            break
    if socket is None:
        return None
    node = socket.links[0].from_node
    if getattr(node, "operation", "") != "MULTIPLY":
        return None
    for inp in node.inputs:
        if not inp.links:
            try:
                return max(0.0, min(1.0, float(inp.default_value)))
            except (TypeError, ValueError):
                continue
    return None


def set_material_attributes(material, material_name, material_node):
    """Maps custom physical material parameters to target XML properties.

    Principled values are read through `_socket_value`, so simple
    constant node chains (Value/RGB/MixRGB) override the socket defaults.
    Specular comes from Specular IOR Level scaled by Metallic; Emissive
    from Emission Color scaled by Emission Strength. Without nodes the
    classic material properties are used.
    """
    material_node.setAttribute("Name", get_material_name(material_name))
    material_node.setAttribute(
        "MtlFlags", str(material.get("cryengine_MtlFlags", "524416") or "524416")
    )

    shader = str(material.get("cryengine_shader", "") or "") or "Illum"
    if "physProxyNoDraw" == get_material_physic(material_name):
        shader = "Nodraw"

    material_node.setAttribute("Shader", shader)
    imported_gen_mask = str(material.get("cryengine_GenMask", "") or "")
    imported_string_mask = str(material.get("cryengine_StringGenMask", "") or "")
    material_node.setAttribute("GenMask", imported_gen_mask or "60400000")
    # CE 5.7 reads the names in `StringGenMask` and builds the mask itself, so
    # unknown names cost the feature and an empty result clears the mask. The
    # shipped 5.7 materials name the bump and gloss maps this way.
    gen_tokens = []
    if get_normal_texture(material) is not None:
        gen_tokens.append("%BUMP_MAP")
    if get_specular_texture(material) is not None:
        gen_tokens.append("%GLOSS_MAP")
    gen_tokens.append("%SUBSURFACE_SCATTERING")
    material_node.setAttribute(
        "StringGenMask", imported_string_mask or "".join(gen_tokens)
    )
    # CryEngine surface types are named `mat_<name>` (see the shipped
    # C3/EngineAssets materials). When the BCRY material name carries
    # such a name, write it as the SurfaceType instead of leaving it
    # empty; plain names keep the empty default.
    surface_type = ""
    parsed_name = get_material_name(material_name)
    if parsed_name.startswith("mat_"):
        surface_type = parsed_name
    elif material.get("cryengine_SurfaceType"):
        surface_type = str(material["cryengine_SurfaceType"])
    material_node.setAttribute("SurfaceType", surface_type)
    material_node.setAttribute("MatTemplate", "")

    emissive = None
    glow_amount = None
    specular = Color((1.0, 1.0, 1.0))
    use_default = True
    bsdf = None
    # `use_nodes` is deprecated and is scheduled for removal in Blender 6.0.
    if getattr(material, "use_nodes", True) and material.node_tree:
        bsdf = material.node_tree.nodes.get("Principled BSDF")
    if bsdf is not None:

        def sock(name, default=None):
            socket = bsdf.inputs.get(name) if hasattr(bsdf.inputs, "get") else None
            if socket is None:
                try:
                    socket = bsdf.inputs[name]
                except KeyError:
                    return default
            value = _socket_value(socket)
            return default if value is None else value

        diffuse = Color(_color3(sock("Base Color", (1.0, 1.0, 1.0))))
        # Imported materials multiply the diffuse texture by the MTL
        # Diffuse tint through a MixRGB MULTIPLY whose Color2 is a
        # constant. The texture link hides that constant (sock returns
        # the 0.5 default), so recover the tint factor from the chain.
        tint = _tint_multiply_color(bsdf)
        if tint is not None:
            diffuse = Color(tint)
        elif get_diffuse_texture(material) is not None:
            # Texture-driven Base Color. When the socket carries a
            # meaningful constant default (user-authored material with
            # a texture plugged in), that constant is the tint. Only
            # when the default is the meaningless 0-all grey of a
            # linked MixRGB output (imported materials) does the
            # stashed MTL Diffuse (or white) apply.
            base_socket = (
                bsdf.inputs.get("Base Color") if hasattr(bsdf.inputs, "get") else None
            )
            source_type = ""
            if base_socket is not None and base_socket.links:
                source_type = base_socket.links[0].from_node.type
            default_rgb = tuple(diffuse)
            is_meaningless_default = all(
                component == 0.5 for component in default_rgb
            ) and source_type in ("MIX_RGB", "MIX")
            if is_meaningless_default:
                stashed = _stashed_color(material, "cryengine_mtl_diffuse")
                diffuse = Color(stashed if stashed is not None else (1.0, 1.0, 1.0))
        roughness = _clamp01(sock("Roughness", 0.5))
        opacity = _clamp01(sock("Alpha", 1.0))
        shininess = (1.0 - roughness) * 255.0

        specular_level = _clamp01(sock("Specular IOR Level", 0.5))
        metallic = _clamp01(sock("Metallic", 0.0))
        tint = sock("Specular Tint", (1.0, 1.0, 1.0))
        try:
            tint_rgb = _color3(tint, (1.0, 1.0, 1.0))
        except TypeError as tint_error:
            bcPrint(
                f"Could not read Specular Tint value {tint!r}: {tint_error}; "
                "using white",
                "warning",
            )
            tint_rgb = (1.0, 1.0, 1.0)
        # Dielectrics use the IOR level; metals reflect in the base color.
        base = (diffuse.r, diffuse.g, diffuse.b)
        spec_rgb = tuple(
            (tint_rgb[i] * specular_level + base[i] * metallic) for i in range(3)
        )
        spec_rgb = tuple(max(0.0, min(1.0, v)) for v in spec_rgb)
        specular = Color(spec_rgb)
        # Imported specular tint: the Math constant scaling the
        # RGBToBW specular gray (tint_gray = max MTL Specular). When a
        # specular texture branch exists, that constant IS the MTL
        # Specular value; Specular IOR Level is texture-driven then.
        spec_tint_gray = _specular_tint_gray(bsdf)
        if spec_tint_gray is not None:
            specular = Color((spec_tint_gray, spec_tint_gray, spec_tint_gray))
        else:
            stashed_spec = _stashed_color(material, "cryengine_mtl_specular")
            if stashed_spec is not None and get_specular_texture(material) is None:
                specular = Color(stashed_spec)

        # Emission Strength can exceed 1 (CryEngine glow migrates to
        # Emittance = pow(glow*2,2)*10, e.g. glow 0.2 -> 1.6). Clamping
        # to 1.0 silently dimmed every glowing material on export.
        # Keep the value, clamp only at a sane ceiling matching import.
        try:
            emission_strength = max(
                0.0, min(32.0, float(sock("Emission Strength", 0.0)))
            )
        except (TypeError, ValueError):
            emission_strength = 0.0
        emission_color = sock("Emission Color", (0.0, 0.0, 0.0))
        try:
            er, eg, eb = _color3(emission_color, (0.0, 0.0, 0.0))
        except TypeError as emission_error:
            bcPrint(
                f"Could not read Emission Color value {emission_color!r}: "
                f"{emission_error}; using black",
                "warning",
            )
            er = eg = eb = 0.0
        emitted = (
            er * emission_strength,
            eg * emission_strength,
            eb * emission_strength,
        )
        if max(emitted) > 0.0:
            emissive = Color(emitted)
            # Invert the CE 5.7 glow migration (strength = (glow*2)^2*10)
            # so round-tripped glow materials keep GlowAmount in the MTL.
            if emission_strength > 1.0:
                glow_amount = (emission_strength / 10.0) ** 0.5 / 2.0
        use_default = False

    if use_default:
        diffuse = Color(
            (
                material.diffuse_color[0],
                material.diffuse_color[1],
                material.diffuse_color[2],
            )
        )
        specular = Color((1.0, 1.0, 1.0))
        opacity = material.diffuse_color[3]
        shininess = (1.0 - material.roughness) * 255.0

    material_node.setAttribute("Diffuse", color_to_xml_string(diffuse))
    material_node.setAttribute("Specular", color_to_xml_string(specular))
    if emissive is not None:
        material_node.setAttribute("Emissive", color_to_xml_string(emissive))
        if glow_amount is not None:
            material_node.setAttribute("GlowAmount", repr(float(glow_amount)))
    material_node.setAttribute("Opacity", str(opacity))
    material_node.setAttribute("Shininess", str(shininess))
    if material.get("cryengine_HeatAmountScaled"):
        material_node.setAttribute(
            "HeatAmountScaled", str(material["cryengine_HeatAmountScaled"])
        )
    material_node.setAttribute(
        "vertModifType", str(material.get("cryengine_vertModifType", "0") or "0")
    )
    material_node.setAttribute("LayerAct", "1")


def set_public_params(doc, material, material_node):
    """Write PublicParams, restoring imported values when present.

    Imported materials carry the full original parameter set in
    ``cryengine_public_params_json`` (DetailDiffuseScale,
    DetailBumpScale, DetailGlossScale, IndirectColor, SSSIndex, ...).
    Restore it verbatim so a round trip keeps the detail scales and
    tint; otherwise fall back to the historical defaults.
    """
    public_params = doc.createElement("PublicParams")
    restored = None
    raw = material.get("cryengine_public_params_json") if material else None
    if raw:
        try:
            import json as _json

            parsed = _json.loads(str(raw))
            if isinstance(parsed, dict) and parsed:
                restored = parsed
        except (TypeError, ValueError) as parse_error:
            bcPrint(
                f"Could not parse stored public params for "
                f"'{getattr(material, 'name', material)}': {parse_error}; "
                "using defaults",
                "warning",
            )
    if restored:
        for key in sorted(restored):
            public_params.setAttribute(str(key), str(restored[key]))
        public_params.setAttribute("EmittanceMapGamma", "1")
    else:
        public_params.setAttribute("EmittanceMapGamma", "1")
        public_params.setAttribute("SSSIndex", "0")
        public_params.setAttribute("IndirectColor", "0.25, 0.25, 0.25")
    material_node.appendChild(public_params)


def _append_texmod_for_image(doc, material, image, texture_node):
    """Write TexMod from the texture node owning `image`, if any."""
    if material is None or getattr(material, "node_tree", None) is None:
        return
    for node in material.node_tree.nodes:
        if node.type == "TEX_IMAGE" and getattr(node, "image", None) is image:
            _append_texmod(doc, node, texture_node)
            return


def _append_texmod(doc, tex_node, texture_node):
    """Write the TexMod tiling stored on an imported texture node."""
    mods = {
        str(key)[len("cryengine_texmod_") :]: value
        for key, value in tex_node.items()
        if str(key).startswith("cryengine_texmod_")
    }
    if not mods:
        return
    tex_mod = doc.createElement("TexMod")
    for key in sorted(mods):
        tex_mod.setAttribute(str(key), str(mods[key]))
    texture_node.appendChild(tex_mod)


def add_textures(doc, material, material_node, config):
    """Assembles the actual XML texture node hierarchy mapped to the material."""
    textures_node = doc.createElement("Textures")

    diffuse = get_diffuse_texture(material)
    specular = get_specular_texture(material)
    normal = get_normal_texture(material)

    if diffuse:
        texture_node = doc.createElement("Texture")
        texture_node.setAttribute("Map", "Diffuse")
        path = get_image_path_for_game(diffuse, config.game_dir, material)
        texture_node.setAttribute("File", path)
        _append_texmod_for_image(doc, material, diffuse, texture_node)
        textures_node.appendChild(texture_node)
        bcPrint(f"Diffuse Path: {path}.")
    else:
        if "physProxyNoDraw" != get_material_physic(material.name):
            texture_node = doc.createElement("Texture")
            texture_node.setAttribute("Map", "Diffuse")
            path = "%engine%/engineassets/textures/white.dds"
            texture_node.setAttribute("File", path)
            textures_node.appendChild(texture_node)
            bcPrint(f"Diffuse Path: {path}.")

    if specular:
        texture_node = doc.createElement("Texture")
        texture_node.setAttribute("Map", "Specular")
        path = get_image_path_for_game(specular, config.game_dir, material)
        texture_node.setAttribute("File", path)
        textures_node.appendChild(texture_node)
        bcPrint(f"Specular Path: {path}.")

    emissive = _find_linked_texture(material, "emissive")
    if emissive:
        texture_node = doc.createElement("Texture")
        texture_node.setAttribute("Map", "Emissive")
        path = get_image_path_for_game(emissive, config.game_dir, material)
        texture_node.setAttribute("File", path)
        textures_node.appendChild(texture_node)
        bcPrint(f"Emissive Path: {path}.")

    if normal:
        texture_node = doc.createElement("Texture")
        texture_node.setAttribute("Map", "Normal")
        path = get_image_path_for_game(normal, config.game_dir, material)
        texture_node.setAttribute("File", path)
        textures_node.appendChild(texture_node)
        bcPrint(f"Normal Path: {path}.")

    # Every other texture node owned by the material (Detail,
    # Heightmap, Custom/[1] Custom, Opacity) must survive the round
    # trip too: write each remaining image node once, with its TexMod.
    written_paths = {
        t.getAttribute("File") for t in textures_node.getElementsByTagName("Texture")
    }
    extra_images = []
    for tex_node in _image_texture_nodes(material):
        image = tex_node.image
        if not is_valid_image(image):
            continue
        map_name = str(tex_node.get("cryengine_texture_map", "") or "")
        if not map_name:
            map_name = _wired_channel(material, tex_node) or ""
            map_name = {
                "diffuse": "Diffuse",
                "specular": "Specular",
                "normal": "Normal",
                "emissive": "Emissive",
            }.get(map_name, "")
        if not map_name:
            # Unwired user texture: keep by node label prefix if any.
            map_name = str(tex_node.label or "").split(" (")[0].strip() or "Custom"
        path = get_image_path_for_game(image, config.game_dir, material)
        if path in written_paths:
            continue
        written_paths.add(path)
        extra_images.append(image)
        texture_node = doc.createElement("Texture")
        texture_node.setAttribute("Map", map_name)
        texture_node.setAttribute("File", path)
        _append_texmod(doc, tex_node, texture_node)
        textures_node.appendChild(texture_node)

    if config.convert_textures:
        convert_image_to_dds(
            [diffuse, specular, normal, emissive] + extra_images, config
        )
    # Deduplicate Map entries: if the standard pass wrote an image
    # under a channel it does not belong to (duplicate path), keep the
    # first occurrence per (Map, File) and drop exact duplicates.
    seen_entries = set()
    for tex_el in list(textures_node.getElementsByTagName("Texture")):
        key = (tex_el.getAttribute("Map"), tex_el.getAttribute("File"))
        if key in seen_entries:
            textures_node.removeChild(tex_el)
        else:
            seen_entries.add(key)

    material_node.appendChild(textures_node)


def convert_image_to_dds(images, config):
    """Spawns an RCInstance subprocess to convert images asynchronously to DDS."""
    converter = RCInstance(config)
    converter.convert_tif(images)


def get_textures(material):
    """Gathers all mapped texture channels for the material.

    Includes every owned texture node image (detail/height/custom
    included), deduplicated, so RC conversion covers the full set
    that add_textures writes to the MTL.
    """
    images = []
    seen = set()
    for candidate in (
        get_diffuse_texture(material),
        get_specular_texture(material),
        get_normal_texture(material),
        _find_linked_texture(material, "emissive"),
    ):
        if candidate is not None and id(candidate) not in seen:
            seen.add(id(candidate))
            images.append(candidate)
    for node in _image_texture_nodes(material):
        image = node.image
        if image is not None and is_valid_image(image) and id(image) not in seen:
            seen.add(id(image))
            images.append(image)
    return images


def _image_texture_nodes(material):
    if material.node_tree is None:
        return []
    return [node for node in material.node_tree.nodes if node.type == "TEX_IMAGE"]


# Principled BSDF socket -> texture channel. Link-based lookup wins over
# the historical name scan so correctly wired materials work regardless
# of auto-generated node/image names ("Image Texture.001" etc.).
_PRINCIPLED_TEXTURE_SOCKETS = {
    "diffuse": ("Base Color",),
    "specular": ("Specular IOR Level", "Specular Tint", "Roughness"),
    "normal": ("Normal", "Coat Normal"),
    "emissive": ("Emission Color", "Emission"),
}


def _find_linked_texture(material, channel):
    """Find the image wired into the Principled socket for `channel`."""
    sockets = _PRINCIPLED_TEXTURE_SOCKETS.get(channel, ())
    if material.node_tree is None or not sockets:
        return None
    for node in material.node_tree.nodes:
        if node.type != "BSDF_PRINCIPLED":
            continue
        for input_socket in node.inputs:
            if input_socket.name not in sockets or not input_socket.links:
                continue
            source = input_socket.links[0].from_node
            if source.type == "TEX_IMAGE" and is_valid_image(source.image):
                return source.image
            # Imported materials wire diffuse through tint/detail MixRGB
            # chains (and specular through RGBToBW/Math). Walk the chain
            # back to its image instead of giving up at the first node.
            if channel in ("diffuse", "emissive"):
                image = _trace_chain_image(source)
                if image is not None:
                    return image
            # Imported CryEngine specular maps reach Roughness through
            # RGBToBW -> Math...; detail-gloss also feeds Roughness (via
            # SeparateColor), so prefer a chain through RGBToBW. Walk
            # that chain back to the image.
            if channel == "specular":
                # Importer-tagged Specular node wins: chain tracing
                # cannot tell the specular branch from the detail
                # gloss branch (both end in Multiply nodes).
                for tagged_node in _nodes_with_map(material, "Specular"):
                    tagged_image = getattr(tagged_node, "image", None)
                    if tagged_image is not None and is_valid_image(tagged_image):
                        diffuse_image = _find_linked_texture(material, "diffuse")
                        if tagged_image is not diffuse_image:
                            return tagged_image
            if channel == "specular" and input_socket.name == "Roughness":
                image = _trace_specular_image(source, prefer_rgbtobw=True)
                if image is not None:
                    diffuse_image = _find_linked_texture(material, "diffuse")
                    if diffuse_image is None or image is not diffuse_image:
                        return image
                # Fallback: the image reached through an RGBToBW node
                # anywhere in the chain (covers imported chains where
                # detail-gloss sits in front of the specular branch).
                # _trace_image_via_rgbtobw stops at SeparateColor (the
                # detail branch), so walk every input explicitly.
                # Prefer the RGBToBW branch (specular reflectance);
                # the Alpha-branch (gloss) match is last resort only
                # when no RGBToBW image exists in the chain.
                via_bw = _trace_any_rgbtobw_image(source, prefer_alpha=False)
                if via_bw is None:
                    via_bw = _trace_any_rgbtobw_image(source, prefer_alpha=True)
                if via_bw is not None:
                    diffuse_image = _find_linked_texture(material, "diffuse")
                    if via_bw is not diffuse_image:
                        return via_bw
            if source.type == "NORMAL_MAP" and source.inputs.get("Color"):
                color_link = source.inputs["Color"].links
                if color_link and color_link[0].from_node.type == "TEX_IMAGE":
                    image = color_link[0].from_node.image
                    if is_valid_image(image):
                        return image
    return None


def _trace_specular_image(node, _depth=0, prefer_rgbtobw=False):
    """Walk a Roughness driver chain back to its source image, if any.

    With prefer_rgbtobw, only chains passing an RGBToBW node count as
    specular (the importer feeds the specular map that way, while the
    detail-gloss term feeds Roughness through a SeparateColor node
    that sits nearer the output). Without it, the first image found
    walking the chain wins.
    """
    if prefer_rgbtobw:
        return _trace_image_via_rgbtobw(node)
    if _depth > 10 or node is None:
        return None
    node_type = getattr(node, "type", "")
    if node_type == "TEX_IMAGE":
        image = getattr(node, "image", None)
        return image if is_valid_image(image) else None
    inputs = getattr(node, "inputs", None)
    if inputs is None:
        return None
    for socket in inputs:
        links = getattr(socket, "links", None)
        if links:
            image = _trace_specular_image(links[0].from_node, _depth + 1)
            if image is not None:
                return image
    return None


def _trace_image_via_rgbtobw(node, _depth=0):
    """Find an image reached through an RGBToBW node in this chain."""
    if _depth > 12 or node is None:
        return None
    node_type = getattr(node, "type", "")
    if node_type == "TEX_IMAGE":
        image = getattr(node, "image", None)
        return image if is_valid_image(image) else None
    if node_type == "SEPARATE_COLOR":
        # Detail terms enter via SeparateColor; never specular.
        return None
    inputs = getattr(node, "inputs", None)
    if inputs is None:
        return None
    for socket in inputs:
        links = getattr(socket, "links", None)
        if not links:
            continue
        source = links[0].from_node
        if source.type == "RGBTOBW":
            image = _trace_specular_image(source)
            if image is not None:
                return image
        else:
            image = _trace_image_via_rgbtobw(source, _depth + 1)
            if image is not None:
                return image
    return None


def _trace_chain_image(node, _depth=0):
    """Walk a color chain back to a TEX_IMAGE, skipping utility nodes.

    Used for diffuse/emissive: tint-multiply and detail-add MixRGB
    nodes sit between the diffuse texture and Base Color in imported
    materials, so a direct TEX_IMAGE check misses the texture.
    """
    if _depth > 12 or node is None:
        return None
    node_type = getattr(node, "type", "")
    if node_type == "TEX_IMAGE":
        image = getattr(node, "image", None)
        return image if is_valid_image(image) else None
    inputs = getattr(node, "inputs", None)
    if inputs is None:
        return None
    for socket in inputs:
        links = getattr(socket, "links", None)
        if not links:
            continue
        image = _trace_chain_image(links[0].from_node, _depth + 1)
        if image is not None:
            return image
    return None


def _reference_path_for_image(material, image):
    """Source texture path for an in-memory image (imported normals)."""
    if material is None or getattr(material, "node_tree", None) is None:
        return ""
    for node in material.node_tree.nodes:
        if node.type != "TEX_IMAGE":
            continue
        node_image = getattr(node, "image", None)
        if node_image is not image and (
            node_image is None or node_image.name != getattr(image, "name", None)
        ):
            continue
        reference = str(node.get("cryengine_texture_reference", "") or "")
        if reference:
            return reference
    return ""


def _nodes_with_map(material, map_name):
    """Texture nodes the importer tagged with a CryEngine map name."""
    found = []
    if material is None or not hasattr(material, "node_tree") or not material.node_tree:
        return found
    for node in material.node_tree.nodes:
        if getattr(node, "type", "") != "TEX_IMAGE":
            continue
        tagged = node.get("cryengine_texture_map") if hasattr(node, "get") else None
        if tagged and str(tagged).casefold() == map_name.casefold():
            found.append(node)
    return found


def _trace_any_rgbtobw_image(node, _depth=0, prefer_alpha=False):
    """Find an image reached through any RGBToBW in a node chain.

    Unlike _trace_image_via_rgbtobw this walks all inputs (the
    imported Roughness driver is a Math tree combining the detail
    gloss factor with the specular smoothness factor; the specular
    branch is a sibling, not an ancestor). Imported gloss now comes
    from the specular texture Alpha socket, so a TEX_IMAGE feeding
    a Math MULTIPLY through its Alpha output also counts.
    """
    if _depth > 14 or node is None:
        return None
    node_type = getattr(node, "type", "")
    if node_type == "RGBTOBW":
        return _trace_specular_image(node)
    if node_type == "TEX_IMAGE" and prefer_alpha:
        return getattr(node, "image", None)
    inputs = getattr(node, "inputs", None)
    if inputs is None:
        return None
    for socket in inputs:
        links = getattr(socket, "links", None)
        if not links:
            continue
        image = _trace_any_rgbtobw_image(links[0].from_node, _depth + 1, prefer_alpha)
        if image is not None:
            return image
    return None


def _find_image_texture(material, name_part, default_name=None):
    """Find an image by Principled link first, then by name convention."""
    channel = name_part.casefold()
    linked = _find_linked_texture(material, channel)
    if linked is not None:
        return linked
    # CryEngine normal-map naming tokens in addition to the channel word.
    name_tokens = (channel,)
    if channel == "normal":
        name_tokens = ("normal", "bump", "_ddn", "_ddna", "ddn")
    for node in _image_texture_nodes(material):
        node_name = node.name.casefold()
        image_name = node.image.name.casefold() if node.image is not None else ""
        image_path = node.image.filepath.casefold() if node.image else ""
        if any(
            token in node_name or token in image_name or token in image_path
            for token in name_tokens
        ) and is_valid_image(node.image):
            # A normal-map-named image wired to Base Color must not be
            # reported as the normal map (and vice versa).
            if _is_wired_to_other_channel(material, node, channel):
                continue
            return node.image
        if (
            default_name is not None
            and node.name == default_name
            and is_valid_image(node.image)
        ):
            return node.image
    return None


def _wired_channel(material, tex_node):
    """Channel `tex_node` is wired into on a Principled BSDF, or None."""
    channel_sockets = {
        socket: channel
        for channel, sockets in _PRINCIPLED_TEXTURE_SOCKETS.items()
        for socket in sockets
    }
    for node in material.node_tree.nodes:
        if node.type != "BSDF_PRINCIPLED":
            continue
        for input_socket in node.inputs:
            if input_socket.name not in channel_sockets or not input_socket.links:
                continue
            source = input_socket.links[0].from_node
            if source.type == tex_node.type and source.name == tex_node.name:
                return channel_sockets[input_socket.name]
    return None


def _is_wired_to_other_channel(material, tex_node, channel="normal"):
    """True when `tex_node` feeds a Principled socket of another channel."""
    wired = _wired_channel(material, tex_node)
    return wired is not None and wired != channel


def get_diffuse_texture(material):
    """Gathers diffuse/albedo texture channels, logging exception context."""
    try:
        return _find_image_texture(material, "diffuse", default_name="Image Texture")
    except (AttributeError, RuntimeError, ValueError, TypeError, OSError) as e:
        mat_name = getattr(material, "name", str(material))
        bcPrint(f"Failed to fetch diffuse texture for '{mat_name}': {e}", "warning")
    return None


def get_specular_texture(material):
    """Gathers specular texture channels, logging exception context."""
    try:
        return _find_image_texture(material, "specular")
    except (AttributeError, RuntimeError, ValueError, TypeError, OSError) as e:
        mat_name = getattr(material, "name", str(material))
        bcPrint(f"Failed to fetch specular texture for '{mat_name}': {e}", "warning")
    return None


def get_normal_texture(material):
    """Gathers normal/bump texture channels, logging exception context."""
    try:
        return _find_image_texture(material, "normal")
    except (AttributeError, RuntimeError, ValueError, TypeError, OSError) as e:
        mat_name = getattr(material, "name", str(material))
        bcPrint(f"Failed to fetch normal texture for '{mat_name}': {e}", "warning")
    return None


def _color_components(color):
    if isinstance(color, (float, int)):
        return color, color, color
    if hasattr(color, "r") and hasattr(color, "g") and hasattr(color, "b"):
        return color.r, color.g, color.b
    try:
        return color[0], color[1], color[2]
    except (TypeError, IndexError, KeyError) as exc:
        raise TypeError(f"Unsupported color value: {color!r}") from exc


def color_to_string(color, a):
    """Formates color and alpha parameters to an XML text representation."""
    r, g, b = _color_components(color)
    return f"{r:f} {g:f} {b:f} {a:f}"


def color_to_xml_string(color):
    """Formates standard Color vector maps to XML parameter attributes."""
    r, g, b = _color_components(color)
    return f"{r:f},{g:f},{b:f}"


def get_material_counter():
    """Generates standard material dictionaries parsed against CryExportNode collections."""
    material_counter = {}
    for collection in bpy.data.collections:
        if utils.is_export_node(collection):
            material_counter[collection.name] = 0
    return material_counter


def get_material_physics():
    """Builds a map linking active material names to custom physical tags."""
    physics_properties = {}
    for material in bpy.data.materials:
        properties = extract_bcry_properties(material.name)
        if properties and properties.get("Physics"):
            physics_properties[properties["Name"]] = properties.get("Physics")
    return physics_properties


def get_materials_per_group(collection):
    """Gathers all assigned materials matched within a registered collection."""
    materials = []
    if collection in bpy.data.collections:
        for obj in bpy.data.collections[collection].objects:
            if obj.type == "MESH":
                for material in obj.data.materials:
                    if material is not None and material.name not in materials:
                        materials.append(material.name)
    return materials


def get_material_color(material, type_):
    """Formats custom diffuse/emission channels to standard COLLADA floats."""
    color = 0.0
    alpha = 1.0

    if type_ == "emission" or type_ == "ambient":
        color = 0.0
    elif type_ == "diffuse":
        col = material.diffuse_color
        color = Color((col[0], col[1], col[2]))
        alpha = col[3]
    elif type_ == "specular":
        color = 1.0

    return color_to_string(color, alpha)


def get_material_attribute(material, type_):
    """Converts viewport float limits to standard XML text properties."""
    val = 0.0
    if type_ == "shininess":
        val = (1.0 - material.roughness) * 255.0
    elif type_ == "index_refraction":
        val = material.diffuse_color[3]

    return str(val)


def get_material_parts(node, material):
    """Decodes standard naming segments to extract hierarchy indices and custom physics tags."""
    VALID_PHYSICS = (
        "physDefault",
        "physProxyNoDraw",
        "physNoCollide",
        "physObstruct",
        "physNone",
    )

    parts = material.split("__")
    count = len(parts)

    group = node
    index = 0
    name = material
    physics = "physNone"

    if count == 1:
        index = 0
    elif count == 2:
        if parts[1] not in VALID_PHYSICS:
            try:
                index = int(parts[0])
                name = parts[1]
            except ValueError:
                bcPrint(
                    f"Material name {material!r} has no numeric index; "
                    "treating it as a plain name",
                    "warning",
                )
                index = 0
                name = material
        else:
            name = parts[0]
            physics = parts[1]
    elif count == 3:
        try:
            index = int(parts[0])
            name = parts[1]
            physics = parts[2]
        except ValueError:
            bcPrint(
                f"Material name {material!r} has no numeric index; "
                "treating it as a plain name",
                "warning",
            )
            index = 0
            name = material
    elif count >= 4:
        group = parts[0]
        try:
            index = int(parts[1])
            name = parts[2]
            physics = parts[3]
        except ValueError:
            bcPrint(
                f"Material name {material!r} has no numeric index; "
                "treating it as a plain name",
                "warning",
            )
            index = 0
            name = material

    name = utils.replace_invalid_rc_characters(name)
    if physics not in VALID_PHYSICS:
        physics = "physNone"

    return group, index, name, physics


def _match_full_bcry_name(material_name):
    pattern = "(.+)__([0-9]+)__(.*)__(phys[A-Za-z0-9]+)"
    match = re.fullmatch(pattern, material_name)
    if match:
        return match
    without_numeric_suffix = re.sub(r"\.[0-9]+$", "", material_name)
    if without_numeric_suffix == material_name:
        return None
    return re.fullmatch(pattern, without_numeric_suffix)


def extract_bcry_properties(material_name):
    """Regex parser to extract property indices from naming strings."""
    full_match = _match_full_bcry_name(material_name)
    if full_match:
        return {
            "ExportNode": full_match[1],
            "Number": int(full_match[2]),
            "Name": full_match[3],
            "Physics": full_match[4],
        }

    number_match = re.fullmatch("([0-9]+)__(.*)", material_name)
    if number_match:
        return {"Number": int(number_match[1]), "Name": number_match[2]}

    phys_pattern = "(.*)__(phys[A-Za-z0-9]+)"
    phys_match = re.fullmatch(phys_pattern, material_name)
    if phys_match is None:
        without_numeric_suffix = re.sub(r"\.[0-9]+$", "", material_name)
        if without_numeric_suffix != material_name:
            phys_match = re.fullmatch(phys_pattern, without_numeric_suffix)
    if phys_match:
        return {"Name": phys_match[1], "Physics": phys_match[2]}

    return None


def remove_bcry_properties(material_name):
    """Removes all BCRY exporter metadata segments to return the clean naming string."""
    properties = extract_bcry_properties(material_name)
    if properties:
        return str(properties["Name"])
    return material_name


def is_bcry_material(material_name):
    """Checks if naming layout contains export groups, indices, and active physics suffixes."""
    return _match_full_bcry_name(material_name) is not None


def is_bcry_material_with_numbers(material_name):
    """Checks if naming layout prefix contains numeric index parameters."""
    return bool(re.fullmatch("[0-9]+__.*", material_name))


def is_bcry_material_with_phys(material_name):
    """Checks if naming layout suffix contains active physical proxy identifiers."""
    without_numeric_suffix = re.sub(r"\.[0-9]+$", "", material_name)
    return bool(re.fullmatch(".*__phys[A-Za-z0-9]+", without_numeric_suffix))


def get_material_name(material_name):
    """Grabs raw material subname from standard format."""
    try:
        return material_name.split("__")[2]
    except IndexError as exception:
        raise exceptions.BCryException(
            "Material naming layout does not match standard BCRY parameters!"
        ) from exception


def get_material_physic(material_name):
    """Grabs active physical material configuration mapped to naming conventions."""
    # Blender adds `.001` to a duplicated material name; keep the physics tag clean.
    without_numeric_suffix = re.sub(r"\.[0-9]+$", "", material_name)
    index = without_numeric_suffix.find("__phys")
    if index != -1:
        return without_numeric_suffix[index + 2 :]

    return "physNone"


def set_material_physic(self, context, phys_name):
    """Action callback to update active material physics properties directly in naming strings."""
    if not phys_name.startswith("__"):
        phys_name = f"__{phys_name}"

    me = getattr(context, "active_object", None) if context is not None else None
    if me is None or me.active_material is None:
        return {"CANCELLED"}

    me.active_material.name = replace_phys_material(me.active_material.name, phys_name)
    return {"FINISHED"}


def replace_phys_material(material_name, phys):
    """Swaps material physical tags."""
    if "__phys" in material_name:
        return re.sub(r"__phys.*", phys, material_name)
    else:
        return f"{material_name}{phys}"


def is_valid_image(image):
    """Checks if a Blender Image object contains usable pixel data.

    File-backed, packed and generated images with data are all usable;
    requiring a `filepath` would silently drop packed/generated textures.
    A file-backed texture whose pixels were never loaded into memory
    (``has_data`` False right after import, the common case for real
    TIF/DDS files) is still usable: its filepath names real pixels on
    disk, and export only needs the path. Treating it as invalid
    dropped every imported diffuse/specular/detail texture.
    """
    try:
        if not image:
            return False
        if image.filepath:
            return True
        return bool(image.has_data)
    except (AttributeError, RuntimeError, ValueError, TypeError, OSError) as error:
        bcPrint(
            f"Could not check image {getattr(image, 'name', image)!r} for pixel "
            f"data: {error}; treating it as invalid",
            "debug",
        )
        return False


def get_image_path_for_game(image, game_dir, material=None):
    """Constructs absolute paths to DDS textures, mapping them relatively inside game root directory.

    A texture on another drive cannot be relative to the game folder;
    return its absolute path instead of raising ``ValueError``.
    Imported CryEngine normal maps are in-memory green-inverted copies
    with no filepath; their source file is kept on the texture node
    (cryengine_texture_reference), resolved through `material` when the
    caller passes it. Without it the path falls back to the image name.
    """
    if not game_dir or not os.path.isdir(game_dir):
        raise exceptions.NoGameDirectorySelected()

    raw_path = image.filepath if getattr(image, "filepath", "") else ""
    if not raw_path and material is not None and getattr(image, "name", ""):
        raw_path = _reference_path_for_image(material, image)
    if raw_path:
        image_path = os.path.normpath(bpy.path.abspath(raw_path))
    else:
        image_path = os.path.normpath(
            os.path.join(game_dir, image.name if image else "texture")
        )
    image_path = f"{os.path.splitext(image_path)[0]}.dds"
    try:
        image_path = os.path.relpath(image_path, game_dir)
    except ValueError:
        pass
    return image_path.replace(os.sep, "/")
