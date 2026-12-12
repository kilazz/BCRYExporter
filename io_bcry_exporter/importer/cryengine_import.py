# ------------------------------------------------------------------------------
# Name:        importer/cryengine_import.py
# Purpose:     CryEngine CDF/CGA/CGF/CHR/SKIN asset importer (chunk reader,
#              armatures, skins, MTL materials and DDS textures)
#
# Derived from the standalone CryEngine CDF importer script (F:\update-2_2.txt).
# NOTE: the source script has no license header; review licensing before
# distributing this add-on.
# ------------------------------------------------------------------------------

import json
import logging
import math
import os
import re
import struct
import sys
import tempfile
import xml.etree.ElementTree as ET
from array import array
from pathlib import Path

import bpy
from mathutils import Matrix, Quaternion, Vector

from ..utils.scene_state import _attach_restoration_errors, _restore_step
from . import chunk_reader
from .mtl_reader import parse_mtl_color as _parse_mtl_color  # noqa: F401 - legacy alias for tests
from .mtl_reader import parse_mtl_float as _parse_mtl_float  # noqa: F401 - legacy alias for tests
from .mtl_reader import read_mtl as _read_mtl_file

LOGGER = logging.getLogger("bcry.importer")
if not LOGGER.handlers:
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S")
    )
    LOGGER.addHandler(_handler)
LOGGER.setLevel(logging.DEBUG)

CDF_FILE = ""

ASSET_ROOT = ""

BLENDER_UNITS_PER_CRYENGINE_METER = 1.0

# CryEngine AttachmentFlags from CryCommon/CryAnimation/IAttachment.h
FLAGS_ATTACH_HIDE_ATTACHMENT = 1 << 0
FLAGS_ATTACH_PHYSICALIZED_RAYS = 1 << 1
FLAGS_ATTACH_PHYSICALIZED_COLLISIONS = 1 << 2
FLAGS_ATTACH_SW_SKINNING = 1 << 3
FLAGS_ATTACH_RENDER_ONLY_EXISTING_LOD = 1 << 4
FLAGS_ATTACH_LINEAR_SKINNING = 1 << 5
FLAGS_ATTACH_COMPUTE_SKINNING = 1 << 6
FLAGS_ATTACH_EXCLUDE_FROM_NEAREST = 1 << 9
FLAGS_ATTACH_HIDE_MAIN_PASS = 1 << 16
FLAGS_ATTACH_HIDE_SHADOW_PASS = 1 << 17
FLAGS_ATTACH_HIDE_RECURSION = 1 << 18

CDF_ATTACHMENT_TYPES = (
    "CA_BONE",
    "CA_FACE",
    "CA_SKIN",
    "CA_PROX",
    "CA_PROW",
    "CA_VCLOTH",
)

CHUNK_COMPILED_BONES = 0x2000

CHUNK_COMPILED_FACES = 0x2004

CHUNK_COMPILED_SKIN_VERTICES = 0x2005

CHUNK_COMPILED_EXT2INT_MAP = 0x2006

CHUNK_MESH = 0x1000

CHUNK_NODE = 0x100B

CHUNK_MTL_NAME = 0x1014

CHUNK_DATA_STREAM = 0x1016

CHUNK_MESH_SUBSETS = 0x1017

CGF_STREAM_POSITIONS = 0

CGF_STREAM_NORMALS = 1

CGF_STREAM_TEXCOORDS = 2

CGF_STREAM_INDICES = 5

CGF_STREAM_BONEMAPPING = 9

CGF_STREAM_P3S_C4B_T2S = 14

COMPILED_BONE_HEADER_SIZE = 32

COMPILED_SKIN_VERTEX_HEADER_SIZE = 32

COMPILED_BONE_SIZE = 584

COMPILED_SKIN_VERTEX_SIZE = 64

# We only need the first 23 ints. Legacy C3 / MESH_CHUNK_DESC_0800
# chunks are shorter than current MESH_CHUNK_DESC_0801 reserved tails.
MESH_CHUNK_SIZE = 92

NODE_CHUNK_HEADER_SIZE = 204

STREAM_CHUNK_HEADER_SIZE = 24

MAX_SKIN_BONES = 65534

MAX_SKIN_VERTICES = 65535

MAX_SKIN_SUBMATERIALS = 128

CRY_PHYS_GEOM_TYPE_DEFAULT = 0x1000

MESH_IS_EMPTY = 0x0001

TEXTURE_EXTENSIONS = (".tif", ".tiff", ".dds", ".png", ".jpg", ".jpeg", ".tga")

_MATERIAL_IMAGE_CACHE = {}
_MATERIAL_IMAGE_CACHE_LIMIT = 256


def _texture_cache_key(texture_path, *extra):
    """Build a cache key that changes when the file on disk changes."""
    resolved = texture_path.resolve()
    try:
        stat = resolved.stat()
        identity = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        identity = (None, None)
    return (str(resolved), *identity, *extra)


def _cache_material_image(cache_key, image):
    """Store an image and drop the oldest entries beyond the cache limit."""
    _MATERIAL_IMAGE_CACHE[cache_key] = image
    while len(_MATERIAL_IMAGE_CACHE) > _MATERIAL_IMAGE_CACHE_LIMIT:
        oldest_key = next(iter(_MATERIAL_IMAGE_CACHE))
        if oldest_key == cache_key:
            break
        _MATERIAL_IMAGE_CACHE.pop(oldest_key, None)


def import_cga(cga_file, asset_root=None):
    """Import CGA geometry using the shared CGF chunk mesh representation."""
    return import_cgf(cga_file, asset_root)


def import_cgf(cgf_file, asset_root=None, missing_bone_policy=None):
    cgf_path = Path(cgf_file).expanduser().resolve()
    LOGGER.info("=" * 72)
    asset_type = cgf_path.suffix[1:].upper()
    if asset_type not in ("CGA", "CGF"):
        asset_type = "CGF"
    LOGGER.info("Starting CryEngine %s import", asset_type)
    LOGGER.info("%s path: %s", asset_type, cgf_path)
    if not cgf_path.is_file():
        LOGGER.error("%s file does not exist: %s", asset_type, cgf_path)
        raise FileNotFoundError(f"{asset_type} file does not exist: {cgf_path}")
    _configure_file_logging(cgf_path)

    imported_meshes, material_reference = _read_cgf(cgf_path, include_normals=True)
    search_roots = [cgf_path.parent]
    if asset_root:
        search_roots.append(Path(asset_root).expanduser().resolve())
    search_roots.extend(cgf_path.parent.parents)
    mtl_path = _resolve_mtl_path(
        material_reference,
        (cgf_path.with_suffix(".mtl"),),
        search_roots,
    )
    materials = _create_blender_materials(mtl_path, search_roots) if mtl_path else []
    if not materials:
        LOGGER.warning("No matching MTL materials were loaded for %s", cgf_path)
    collection = _create_collection(cgf_path.stem)
    mesh_objects = []
    for node_name, mesh_content, world_matrix in imported_meshes:
        vertices, faces, uvs, face_material_ids, source_normals = mesh_content
        transformed_vertices = []
        for vertex in vertices:
            transformed = world_matrix @ Vector((*vertex, 1.0))
            transformed_vertices.append(tuple(transformed[:3]))
        mesh_data = bpy.data.meshes.new(node_name + "_Mesh")
        mesh_data.from_pydata(transformed_vertices, [], faces)
        mesh_data.update()
        for material in materials:
            mesh_data.materials.append(material)
        if uvs is not None:
            uv_layer = mesh_data.uv_layers.new(name="UVMap")
            for polygon, face in zip(mesh_data.polygons, faces):
                for loop_index, vertex_index in zip(polygon.loop_indices, face):
                    u, v = uvs[vertex_index]
                    # CryEngine stores texture coordinates with a top-left
                    # origin; Blender uses a bottom-left origin.
                    uv_layer.data[loop_index].uv = (u, 1.0 - v)
        for polygon, material_id in zip(mesh_data.polygons, face_material_ids):
            polygon.use_smooth = True
            if materials and 0 <= material_id < len(materials):
                polygon.material_index = material_id
            elif materials and material_id != 0:
                LOGGER.warning(
                    "Mesh '%s' references material slot %d, but its MTL has %d "
                    "material(s); using slot 0",
                    node_name,
                    material_id,
                    len(materials),
                )
                polygon.material_index = 0
        if source_normals is not None:
            normal_matrix = world_matrix.to_3x3().inverted_safe().transposed()
            transformed_normals = []
            for normal in source_normals:
                transformed = normal_matrix @ Vector(normal)
                if transformed.length < 1e-8:
                    transformed_normals = []
                    break
                transformed.normalize()
                transformed_normals.append(transformed)
            if transformed_normals:
                _apply_vertex_normals(mesh_data, transformed_normals)
        mesh_object = bpy.data.objects.new(node_name, mesh_data)
        collection.objects.link(mesh_object)
        mesh_objects.append(mesh_object)

    bpy.ops.object.select_all(action="DESELECT")
    for mesh_object in mesh_objects:
        mesh_object.select_set(True)
    bpy.context.view_layer.objects.active = mesh_objects[0] if mesh_objects else None
    if not mesh_objects:
        bpy.data.collections.remove(collection)
        LOGGER.info("%s contains no renderable mesh chunks: %s", asset_type, cgf_path)
        return []
    LOGGER.info(
        "%s import completed successfully: %d mesh object(s)",
        asset_type,
        len(mesh_objects),
    )
    return mesh_objects


def _create_blender_materials(mtl_path, search_roots=()):
    definitions = _read_mtl(mtl_path)
    return [
        _create_blender_material(definition, mtl_path, search_roots)
        for definition in definitions
    ]


def _normalized_texture_map(map_name):
    """Normalize `Normal Map`, `normal_map` and `Bumpmap` to one key."""
    return re.sub(r"[\s_-]+", "", (map_name or "").casefold())


def _create_blender_material(definition, mtl_path, search_roots):
    material = bpy.data.materials.new(definition["name"])
    material.diffuse_color = (*definition["diffuse"], definition["opacity"])
    material["cryengine_shader"] = definition["shader"] or "Illum"
    for key, value in definition.get("attributes", {}).items():
        material[f"cryengine_{key}"] = value
    # Round-trip stash: full public params + raw attributes, so export
    # can restore Detail*Scale/IndirectColor/GenMask/SurfaceType etc.
    # instead of writing invented defaults (see exporter materials).
    import json as _json

    material["cryengine_public_params_json"] = _json.dumps(
        definition.get("public_params") or {}
    )
    material["cryengine_mtl_diffuse"] = ",".join(
        repr(float(v)) for v in definition.get("diffuse", (1.0, 1.0, 1.0))
    )
    material["cryengine_mtl_specular"] = ",".join(
        repr(float(v)) for v in definition.get("specular", (1.0, 1.0, 1.0))
    )
    # `use_nodes` is deprecated and is scheduled for removal in Blender 6.0.
    if hasattr(material, "use_nodes"):
        material.use_nodes = True
    node_tree = material.node_tree
    if node_tree is None:
        return material
    node_tree.nodes.clear()
    output = node_tree.nodes.new("ShaderNodeOutputMaterial")
    shader = node_tree.nodes.new("ShaderNodeBsdfPrincipled")
    shader.location = (300, 0)
    output.location = (600, 0)
    node_tree.links.new(shader.outputs["BSDF"], output.inputs["Surface"])
    _set_node_input(shader, ("Base Color",), (*definition["diffuse"], 1.0))
    _set_node_input(shader, ("Alpha",), definition["opacity"])
    # CryEngine Shininess IS smoothness on a 0..255 scale
    # (MaterialHelpers -> m_Smoothness -> MatSpecColor.w, and
    # GlossToSpecExp255 = gloss * 255 in the shader). Principled
    # Roughness is its inverse: 1 - Shininess/255. The old
    # sqrt(2/(n+2)) Phong heuristic made Shininess 160 read as
    # Roughness 0.11 instead of 0.37.
    smoothness = min(max(definition["shininess"], 0.0), 255.0) / 255.0
    roughness = 1.0 - smoothness
    _set_node_input(shader, ("Roughness",), min(max(roughness, 0.0), 1.0))
    _set_node_input(
        shader, ("Emission Color", "Emission"), (*definition["emissive"], 1.0)
    )
    # CryEngine glow (GlowAmount) and any emissive color/map light up in
    # Blender through the same Emission inputs.
    glow_amount = float(definition.get("glow_amount", 0.0) or 0.0)
    has_emissive_texture = any(
        name.casefold() in ("emissive", "emittance")
        for name, _ in definition["textures"]
    )
    emissive_color = tuple(definition["emissive"])
    if glow_amount > 0.0 and not any(emissive_color):
        # A glow material without an Emissive color glows with its diffuse
        # tint (e.g. nanosuit "glow": dark red diffuse, GlowAmount 0.2).
        emissive_color = tuple(definition["diffuse"])
    if has_emissive_texture or any(emissive_color):
        _set_node_input(shader, ("Emission Color", "Emission"), (*emissive_color, 1.0))
    # Only emit when there is something to emit: a visible emissive
    # color, an emissive texture, or glow with a diffuse tint to use.
    # (glass has GlowAmount=1 but an essentially black Emissive color;
    # the old code computed strength 32 with a black color.)
    can_emit = (
        has_emissive_texture
        or any(component > 1e-4 for component in emissive_color)
        or (
            glow_amount > 0.0
            and any(component > 1e-4 for component in definition["diffuse"])
        )
    )
    if can_emit:
        if glow_amount > 0.0 and (
            has_emissive_texture
            or any(component > 1e-4 for component in emissive_color)
        ):
            # CryEngine 5.7 migrates legacy GlowAmount to Emittance with
            # a = pow(glow * 2, 2) * 10 (MaterialHelpers.cpp). Principled
            # Emission Strength is linear, so apply the same scale
            # (with a sane clamp) instead of the raw glow value.
            strength = min(max((glow_amount * 2.0) ** 2 * 10.0, 0.0), 32.0)
        else:
            strength = 1.0
        _set_node_input(shader, ("Emission Strength",), strength)
    if definition["opacity"] < 1.0 or any(
        name.casefold() in ("opacity", "alpha") for name, _ in definition["textures"]
    ):
        material.surface_render_method = "DITHERED"
    uv_node = node_tree.nodes.new("ShaderNodeTexCoord")
    uv_node.location = (-900, 0)
    diffuse_texture_nodes = []
    detail_texture_nodes = []
    detail_normal_nodes = []
    normal_map_nodes = []
    height_bump_nodes = []
    specular_nodes = []
    custom_texture_nodes = []
    texture_mods = definition.get("texture_mods") or {}
    detail_diffuse_scale = _mtl_public_float(
        definition, "DetailDiffuseScale", 1.0, 0.0, 1.0
    )
    detail_bump_scale = _mtl_public_float(definition, "DetailBumpScale", 1.0, 0.0, 1.0)
    detail_gloss_scale = _mtl_public_float(
        definition, "DetailGlossScale", 1.0, 0.0, 1.0
    )
    # Detail only applies when the shader enables it: %DETAIL_MAPPING%
    # in the GenMask, or explicit Detail*Scale parameters in the MTL
    # (legacy files). A Detail texture listed without either (for
    # example nanosuit "collar") must stay unconnected.
    detail_enabled = _definition_enables_detail(definition)
    mask_detail_by_alpha = _definition_has_detail_mask(definition)
    # Filled while reading textures: Alpha output of the Diffuse node.
    diffuse_alpha_socket = None

    for index, (map_name, reference) in enumerate(definition["textures"]):
        texture_path = _resolve_material_texture(reference, mtl_path, search_roots)
        if texture_path is None:
            continue
        normalized_map = _normalized_texture_map(map_name)
        color_space = (
            "sRGB"
            if normalized_map in ("diffuse", "emissive", "emittance")
            else "Non-Color"
        )
        reference_key = reference.casefold()
        is_normal_map = (
            normalized_map in ("bumpmap", "normalmap", "normal")
            or "_ddn" in reference_key
            or "_ddna" in reference_key
        )
        try:
            if is_normal_map:
                # CryEngine `_ddn`/`_ddna` normal maps use DirectX (Y-down)
                # convention; Blender's Normal Map node expects OpenGL (Y-up).
                image = _load_normal_map_image(texture_path)
            else:
                image = _load_material_image(texture_path, color_space)
        except RuntimeError:
            LOGGER.exception(
                "Skipping unsupported texture '%s' in material '%s'",
                texture_path,
                definition["name"],
            )
            continue
        texture_node = node_tree.nodes.new("ShaderNodeTexImage")
        texture_node.image = image
        texture_node.label = f"{map_name} ({texture_path.name})"
        texture_node["cryengine_texture_map"] = map_name
        texture_node["cryengine_texture_reference"] = reference
        texture_node["cryengine_texture_suffix"] = _cryengine_texture_suffix(
            map_name, reference, texture_path.name
        )
        texture_node.location = (-650, 300 - index * 260)
        vector_input = uv_node.outputs["UV"]
        tex_mod = texture_mods.get((map_name, reference))
        if tex_mod:
            for mod_key, mod_value in tex_mod.items():
                texture_node[f"cryengine_texmod_{mod_key}"] = mod_value
            vector_input = _add_texmod_mapping(
                node_tree, vector_input, tex_mod, (-900, 300 - index * 260)
            )
        node_tree.links.new(vector_input, texture_node.inputs["Vector"])
        color_output = texture_node.outputs["Color"]

        if normalized_map in ("diffuse", "albedo", "basecolor"):
            diffuse_texture_nodes.append(color_output)
            if diffuse_alpha_socket is None:
                diffuse_alpha_socket = texture_node.outputs.get("Alpha")
        elif normalized_map == "detail":
            detail_texture_nodes.append((color_output, texture_node))
        elif normalized_map in ("bumpmap", "normalmap", "normal"):
            normal_node = node_tree.nodes.new("ShaderNodeNormalMap")
            normal_node.location = (-300, 300 - index * 130)
            node_tree.links.new(color_output, normal_node.inputs["Color"])
            normal_map_nodes.append(normal_node)
        elif normalized_map in ("specular", "spec"):
            # CryEngine Specular is a gloss/specular-power map: bright means
            # a tight, strong highlight. Principled has no such socket, so
            # drive Roughness inversely and tint Specular with the map.
            specular_nodes.append((color_output, texture_node))
        elif normalized_map in ("opacity", "alpha"):
            node_tree.links.new(texture_node.outputs["Alpha"], shader.inputs["Alpha"])
        elif normalized_map in ("emissive", "emittance"):
            emission_socket = shader.inputs.get("Emission Color")
            if emission_socket is None:
                emission_socket = shader.inputs.get("Emission")
            if emission_socket is not None:
                node_tree.links.new(color_output, emission_socket)
        elif normalized_map in ("heightmap", "height"):
            # CryEngine Illum uses Heightmap only for parallax (POM/SPM/
            # OBM UV offsets), never as a normal perturbation. Blender
            # Principled has no POM, so keep the texture as a labelled
            # node instead of faking it with a Bump in the normal chain
            # (which double-lit the surface). A Displacement node is
            # added below, unconnected, for users who want real relief.
            texture_node.label = (
                f"{map_name} ({texture_path.name})"
                " [parallax only in CryEngine - not a bump]"
            )
            height_bump_nodes.append(texture_node)
        elif normalized_map == "custom" or normalized_map.endswith("custom"):
            custom_texture_nodes.append((map_name, texture_node))
        else:
            LOGGER.warning(
                "Material map '%s' in '%s' was loaded but has no Principled "
                "BSDF connection rule",
                map_name,
                definition["name"],
            )
    if diffuse_texture_nodes:
        base_color = diffuse_texture_nodes[0]
        # CryEngine multiplies diffuse textures by the material Diffuse tint.
        if any(abs(component - 1.0) > 1e-6 for component in definition["diffuse"]):
            tint_multiply = node_tree.nodes.new("ShaderNodeMixRGB")
            tint_multiply.blend_type = "MULTIPLY"
            tint_multiply.location = (-50, -60)
            tint_multiply.inputs["Fac"].default_value = 1.0
            tint_multiply.inputs["Color2"].default_value = (
                *definition["diffuse"],
                1.0,
            )
            node_tree.links.new(base_color, tint_multiply.inputs["Color1"])
            base_color = tint_multiply.outputs["Color"]
        for detail_color, detail_node in detail_texture_nodes:
            if not detail_enabled:
                continue
            base_color = _add_detail_diffuse(
                node_tree,
                base_color,
                detail_color,
                detail_node,
                detail_diffuse_scale,
                diffuse_alpha_socket,
                mask_by_diffuse_alpha=mask_detail_by_alpha,
                location=(-50, -300),
            )
        node_tree.links.new(base_color, shader.inputs["Base Color"])
    elif detail_texture_nodes:
        node_tree.links.new(detail_texture_nodes[0][0], shader.inputs["Base Color"])

    # Detail gloss: CryEngine adds detail_alpha * DetailGlossScale to the
    # gloss (fGloss += fGloss * cDetailMap.w), which tightens highlights
    # where the detail map is bright. In Blender terms: lower Roughness.
    # The detail diffuse/bump terms are built by _add_detail_diffuse and
    # _detail_bump_from_map below from the same centered detail sample.
    for detail_color, detail_node in detail_texture_nodes:
        if not detail_enabled or detail_gloss_scale <= 0.0:
            continue
        gloss_add = _detail_gloss_add(
            node_tree,
            detail_color,
            detail_node,
            detail_gloss_scale,
            mask_by_diffuse_alpha=mask_detail_by_alpha,
            diffuse_alpha_socket=diffuse_alpha_socket,
            location=(-300, -900),
        )
        if gloss_add is None:
            continue
        rough_in = node_tree.nodes.new("ShaderNodeMath")
        rough_in.operation = "MULTIPLY"
        rough_in.location = (-150, -1100)
        # Roughness_new = Roughness_cur * (1 - gloss_add), clamped by the
        # shader input range; gloss_add is centered around 0, so areas
        # below the detail mean get rougher, above get smoother.
        inv = node_tree.nodes.new("ShaderNodeMath")
        inv.operation = "SUBTRACT"
        inv.location = (-300, -1100)
        inv.inputs[0].default_value = 1.0
        node_tree.links.new(gloss_add, inv.inputs[1])
        node_tree.links.new(inv.outputs["Value"], rough_in.inputs[1])
        if shader.inputs["Roughness"].links:
            prev = shader.inputs["Roughness"].links[0].from_node
            node_tree.links.new(prev.outputs[0], rough_in.inputs[0])
        else:
            rough_in.inputs[0].default_value = min(max(roughness, 0.0), 1.0)
        for link in list(shader.inputs["Roughness"].links):
            node_tree.links.remove(link)
        node_tree.links.new(rough_in.outputs["Value"], shader.inputs["Roughness"])

    # Detail bump: CryEngine adds the centered detail RG (a tangent-space
    # normal offset, scaled by DetailBumpScale) to the base normal. In
    # Blender, a Bump node built from the detail luminance and chained
    # into the Normal input composes the same effect without replacing
    # the base normal map.
    for detail_color, _detail_node in detail_texture_nodes:
        if not detail_enabled:
            continue
        if not normal_map_nodes and not height_bump_nodes:
            break
        bump = node_tree.nodes.new("ShaderNodeBump")
        bump.location = (-150, -520)
        bump.inputs["Strength"].default_value = detail_bump_scale
        bump_height = detail_color
        if mask_detail_by_alpha and diffuse_alpha_socket is not None:
            # CryEngine multiplies the whole centered detail sample by
            # the diffuse alpha (%ALPHAMASK_DETAILMAP%), so the bump
            # term is masked too. Without this the detail pattern shows
            # exactly where the base texture is transparent.
            masked = node_tree.nodes.new("ShaderNodeMixRGB")
            masked.blend_type = "MULTIPLY"
            masked.location = (-300, -520)
            masked.inputs["Fac"].default_value = 1.0
            node_tree.links.new(detail_color, masked.inputs["Color1"])
            node_tree.links.new(diffuse_alpha_socket, masked.inputs["Color2"])
            bump_height = masked.outputs["Color"]
        node_tree.links.new(bump_height, bump.inputs["Height"])
        detail_normal_nodes.append(bump)

    # Specular map: CryEngine multiplies BOTH the reflectance color
    # and the smoothness by the specular texture
    # (cSpecularMap = MatSpecColor * specTex; smoothness *= specTex.alpha,
    # and spec maps are effectively grayscale). So:
    #   Specular IOR Level = tint_gray * spec_gray
    #   Roughness = 1 - base_smoothness * spec_gray
    # (the old code used Roughness = base_rough * (1 - spec), which
    # matches neither: dark areas must go fully rough, bright areas
    # keep the base roughness.)
    if specular_nodes:
        base_smooth = min(max(1.0 - roughness, 0.0), 1.0)
        spec_color, _spec_node = specular_nodes[0]
        gray = node_tree.nodes.new("ShaderNodeRGBToBW")
        gray.location = (-300, -700)
        node_tree.links.new(spec_color, gray.inputs["Color"])
        # Illum.cfx: gloss/smoothness come from the specular texture
        # ALPHA (fGloss *= smoothnessMap.a), reflectance color from
        # its RGB (cSpecularMap *= specTex.rgb -> PhysicalBRDF
        # SpecCol). Using gray RGB for smoothness made glossy
        # materials whose spec RGB is mid-gray but alpha=1 (nanosuit
        # glass visor) render matte. Smoothness uses Alpha when the
        # specular image has an alpha channel; reflectance keeps gray.
        gloss_socket = gray.outputs["Val"]
        _spec_image = getattr(_spec_node, "image", None)
        if _spec_image is not None and getattr(_spec_image, "alpha_mode", "") in (
            "STRAIGHT",
            "PREMULTIPLIED",
        ):
            _alpha = _spec_node.outputs.get("Alpha")
            if _alpha is not None:
                gloss_socket = _alpha
        # smoothness' = base_smooth * spec
        smooth_mul = node_tree.nodes.new("ShaderNodeMath")
        smooth_mul.operation = "MULTIPLY"
        smooth_mul.location = (-150, -700)
        smooth_mul.inputs[1].default_value = base_smooth
        node_tree.links.new(gloss_socket, smooth_mul.inputs[0])
        rough_sub = node_tree.nodes.new("ShaderNodeMath")
        rough_sub.operation = "SUBTRACT"
        rough_sub.location = (0, -700)
        rough_sub.inputs[0].default_value = 1.0
        node_tree.links.new(smooth_mul.outputs["Value"], rough_sub.inputs[1])
        # Detail gloss (if any) already rewired Roughness above; chain
        # after it instead of replacing: keep the previous driver.
        if shader.inputs["Roughness"].links:
            prev = shader.inputs["Roughness"].links[0].from_node
            prev_factor = node_tree.nodes.new("ShaderNodeMath")
            prev_factor.operation = "MULTIPLY"
            prev_factor.location = (-150, -900)
            node_tree.links.new(prev.outputs[0], prev_factor.inputs[0])
            # detail factor was (1 - gloss_add); combined roughness is
            # 1 - smoothness' * detail_factor ... approximated by
            # multiplying the two roughness drivers is wrong, so instead
            # apply spec first: Roughness = prev * rough_sub / base_rough
            # when base_rough > 0. Simpler and safe: if a detail-gloss
            # driver exists, multiply its output by (rough_sub/base).
            if roughness > 1e-6:
                ratio = node_tree.nodes.new("ShaderNodeMath")
                ratio.operation = "DIVIDE"
                ratio.location = (-300, -900)
                ratio.inputs[1].default_value = roughness
                node_tree.links.new(rough_sub.outputs["Value"], ratio.inputs[0])
                node_tree.links.new(ratio.outputs["Value"], prev_factor.inputs[1])
                for link in list(shader.inputs["Roughness"].links):
                    node_tree.links.remove(link)
                node_tree.links.new(
                    prev_factor.outputs["Value"], shader.inputs["Roughness"]
                )
            # else: keep the existing detail-gloss driver as-is.
        else:
            node_tree.links.new(rough_sub.outputs["Value"], shader.inputs["Roughness"])
        spec_tint = definition.get("specular") or (1.0, 1.0, 1.0)
        tint_gray = max(spec_tint) if spec_tint else 1.0
        scale = node_tree.nodes.new("ShaderNodeMath")
        scale.operation = "MULTIPLY"
        scale.location = (-150, -820)
        scale.inputs[1].default_value = min(max(float(tint_gray), 0.0), 1.0)
        node_tree.links.new(gray.outputs["Val"], scale.inputs[0])
        for socket_name in ("Specular IOR Level", "Specular"):
            socket = shader.inputs.get(socket_name)
            if socket is not None:
                node_tree.links.new(scale.outputs["Value"], socket)
                break

    # Custom maps (e.g. nanosuit_mask, nanosuit_modes_grads) have no
    # Principled equivalent: CryEngine uses them in its Illum shader for
    # suit-mode effects. Keep the nodes for round-trip/export, label them
    # clearly, and leave them unconnected rather than faking a link.
    for map_name, custom_node in custom_texture_nodes:
        custom_node.label = (
            f"{map_name} ({custom_node.image.name if custom_node.image else 'missing'})"
            " [CryEngine only - not connected in Blender]"
        )

    # Transparency must NOT come from the diffuse texture alpha:
    # Illum.cfx has no alpha-test for ordinary materials; the only
    # use of diffuse.a there is %ALPHAMASK_DETAILMAP% (masking the
    # detail sample) plus the output alpha of materials whose MTL
    # Opacity < 1. Linking diffuse alpha into Principled Alpha with
    # a HASHED cutout therefore punched holes in the mesh wherever
    # the diffuse map is transparent (nanosuit alpha is ~0 over most
    # of the body). Keep Alpha = Opacity constant (set earlier) and
    # DITHERED only for true Opacity < 1 / Opacity maps. The diffuse
    # alpha socket stays available above for the detail mask.
    if definition["opacity"] < 1.0 and diffuse_alpha_socket is not None:
        alpha_mul = node_tree.nodes.new("ShaderNodeMath")
        alpha_mul.operation = "MULTIPLY"
        alpha_mul.location = (-450, -50)
        alpha_mul.inputs[1].default_value = min(
            max(float(definition["opacity"]), 0.0), 1.0
        )
        node_tree.links.new(diffuse_alpha_socket, alpha_mul.inputs[0])
        node_tree.links.new(alpha_mul.outputs["Value"], shader.inputs["Alpha"])
    # Compose normals: base normal map first, then the detail bump.
    # Each Bump node takes the previous normal as input, so no layer
    # overwrites another (the old code linked every source straight to
    # the shader and the last one silently won). Heightmap is NOT part
    # of this chain: CryEngine uses it for parallax only.
    normal_input = None
    if normal_map_nodes:
        normal_input = normal_map_nodes[0].outputs["Normal"]
    for bump_node in detail_normal_nodes:
        if normal_input is not None:
            node_tree.links.new(normal_input, bump_node.inputs["Normal"])
        normal_input = bump_node.outputs["Normal"]
    if normal_input is not None:
        node_tree.links.new(normal_input, shader.inputs["Normal"])

    # Optional real relief from the Heightmap: a Displacement node fed
    # by the height texture, left unconnected (Blender needs an output
    # Displacement socket + adaptive subdivision to use it). Labelled so
    # users can wire it themselves; default scale 0 = no-op if wired.
    for height_node in height_bump_nodes:
        displacement = node_tree.nodes.new("ShaderNodeDisplacement")
        displacement.location = (-150, -1350)
        displacement.label = "Heightmap (optional relief, not connected)"
        try:
            displacement.inputs["Scale"].default_value = 0.0
        except (KeyError, IndexError, AttributeError):
            LOGGER.debug("Displacement node has no Scale input in this Blender")
        # The height value lives in the texture alpha (RGB is white in
        # CryEngine displacement maps); Color would give a flat field.
        height_socket = height_node.outputs.get("Alpha")
        if height_socket is None:
            height_socket = height_node.outputs["Color"]
        node_tree.links.new(height_socket, displacement.inputs["Height"])
    return material


def _mtl_public_float(definition, name, default, minimum, maximum):
    """Parse a finite PublicParams float from a material definition."""
    raw = (definition.get("public_params") or {}).get(name)
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        LOGGER.warning(
            "Invalid MTL PublicParams %s value %r in '%s'; using %s",
            name,
            raw,
            definition.get("name"),
            default,
        )
        return default
    if not math.isfinite(value):
        LOGGER.warning(
            "Non-finite MTL PublicParams %s value %r in '%s'; using %s",
            name,
            raw,
            definition.get("name"),
            default,
        )
        return default
    return min(max(value, minimum), maximum)


def _add_texmod_mapping(node_tree, vector_output, tex_mod, location):
    """Insert a Mapping node for a CryEngine TexMod (TileU/TileV style).

    CryEngine tiles Detail/Custom maps many times per UV cell (for
    example TileU=40). Without the mapping the whole detail texture
    stretches across the mesh. Only scale is translated; rotation and
    projection modes have no safe default here and are ignored with the
    raw values kept on the texture node custom properties.
    """
    try:
        tile_u = float(tex_mod.get("TileU", 1) or 1)
        tile_v = float(tex_mod.get("TileV", 1) or 1)
    except (TypeError, ValueError, OverflowError):
        LOGGER.warning("Invalid TexMod tiling %r; using UV as-is", tex_mod)
        return vector_output
    if not (math.isfinite(tile_u) and math.isfinite(tile_v)):
        LOGGER.warning("Non-finite TexMod tiling %r; using UV as-is", tex_mod)
        return vector_output
    if tile_u == 1.0 and tile_v == 1.0:
        return vector_output
    mapping = node_tree.nodes.new("ShaderNodeMapping")
    mapping.location = location
    vector_type = getattr(mapping, "vector_type", "POINT")
    try:
        mapping.vector_type = vector_type
    except (AttributeError, TypeError, ValueError):
        LOGGER.debug("Mapping node has no vector_type in this Blender version")
    scale_socket = mapping.inputs.get("Scale")
    if scale_socket is not None:
        scale_socket.default_value = (tile_u, tile_v, 1.0)
    node_tree.links.new(vector_output, mapping.inputs["Vector"])
    return mapping.outputs["Vector"]


def _definition_enables_detail(definition):
    """True when CryEngine would apply the Detail map for this material.

    The Illum shader guards all detail terms behind %DETAIL_MAPPING%.
    The named GenMask (%DETAIL_MAPPING% in StringGenMask) is the
    authority; when no mask is named, explicit Detail*Scale public
    parameters count as the opt-in (legacy MTL files).
    """
    mask = str(
        (definition.get("attributes") or {}).get("StringGenMask")
        or definition.get("StringGenMask")
        or ""
    )
    if mask:
        return "%detail_mapping" in mask.casefold()
    params = definition.get("public_params") or {}
    return any(str(key).casefold().startswith("detail") for key in params)


def _definition_has_detail_mask(definition):
    """True when the MTL GenMask names %ALPHAMASK_DETAILMAP%.

    CryEngine then multiplies the whole centered detail sample by the
    diffuse alpha, so detail does nothing where the base map is
    transparent. Real Illum files name it in StringGenMask.
    """
    mask = str(
        definition.get("StringGenMask")
        or (definition.get("attributes") or {}).get("StringGenMask")
        or (definition.get("attributes") or {}).get("GenMask")
        or ""
    )
    return "%alphamask_detailmap" in mask.casefold()


def _centered_detail_channel(
    node_tree, detail_color_socket, channel="B", scale=1.0, location=(0, 0)
):
    """One centered detail channel: tex*2-1, times scale, optionally masked.

    Mirrors GetDetailMap in the CryEngine Common.cfi include:
    ``GetTexture2D(...).garb * 2 - 1`` per channel. Masking by diffuse
    alpha (%ALPHAMASK_DETAILMAP%) is applied by the caller.
    """
    separate = node_tree.nodes.new("ShaderNodeSeparateColor")
    separate.location = location
    node_tree.links.new(detail_color_socket, separate.inputs["Color"])
    try:
        source = separate.outputs[channel]
    except (KeyError, IndexError):
        source = separate.outputs[0]
    double = node_tree.nodes.new("ShaderNodeMath")
    double.operation = "MULTIPLY"
    double.inputs[1].default_value = 2.0
    double.location = (location[0] + 150, location[1])
    node_tree.links.new(source, double.inputs[0])
    minus = node_tree.nodes.new("ShaderNodeMath")
    minus.operation = "SUBTRACT"
    minus.inputs[1].default_value = 1.0
    minus.location = (location[0] + 300, location[1])
    node_tree.links.new(double.outputs["Value"], minus.inputs[0])
    if scale == 1.0:
        return minus.outputs["Value"]
    scaled = node_tree.nodes.new("ShaderNodeMath")
    scaled.operation = "MULTIPLY"
    scaled.inputs[1].default_value = scale
    scaled.location = (location[0] + 450, location[1])
    node_tree.links.new(minus.outputs["Value"], scaled.inputs[0])
    return scaled.outputs["Value"]


def _add_detail_diffuse(
    node_tree,
    base_color_socket,
    detail_color_socket,
    detail_node,
    diffuse_scale,
    diffuse_alpha_socket=None,
    *,
    mask_by_diffuse_alpha=False,
    location=(0, 0),
):
    """CryEngine detail diffuse: diffuse += diffuse * centered_B * scale.

    This is additive around the base color (the centered detail channel
    is zero on average), not a plain multiply. A plain multiply by the
    raw detail texture darkens everything and prints the whole detail
    pattern over the mesh, which is exactly the reported bug.
    """
    if diffuse_scale <= 0.0:
        return base_color_socket
    centered = _centered_detail_channel(
        node_tree, detail_color_socket, "B", diffuse_scale, location
    )
    if mask_by_diffuse_alpha and diffuse_alpha_socket is not None:
        # %ALPHAMASK_DETAILMAP%: detail *= diffuse alpha, so the pattern
        # vanishes where the base texture is transparent (most of the
        # nanosuit diffuse maps: alpha is 0 on ~half the texels).
        masked = node_tree.nodes.new("ShaderNodeMath")
        masked.operation = "MULTIPLY"
        masked.location = (location[0] + 500, location[1])
        node_tree.links.new(centered, masked.inputs[0])
        node_tree.links.new(diffuse_alpha_socket, masked.inputs[1])
        centered = masked.outputs["Value"]
    # diffuse * centered  (per channel, via a MixRGB multiply by a
    # grayscale color built from the centered value)
    to_color = node_tree.nodes.new("ShaderNodeCombineColor")
    to_color.location = (location[0] + 600, location[1])
    for mode in ("RGB",):
        try:
            to_color.mode = mode
        except (AttributeError, TypeError, ValueError):
            LOGGER.debug("Combine color node has no RGB mode in this Blender")
    for socket_name in ("R", "G", "B"):
        socket = to_color.inputs.get(socket_name)
        if socket is not None:
            node_tree.links.new(centered, socket)
    multiply = node_tree.nodes.new("ShaderNodeMixRGB")
    multiply.blend_type = "MULTIPLY"
    multiply.location = (location[0] + 750, location[1])
    multiply.inputs["Fac"].default_value = 1.0
    node_tree.links.new(base_color_socket, multiply.inputs["Color1"])
    node_tree.links.new(to_color.outputs["Color"], multiply.inputs["Color2"])
    add = node_tree.nodes.new("ShaderNodeMixRGB")
    add.blend_type = "ADD"
    add.location = (location[0] + 900, location[1])
    add.inputs["Fac"].default_value = 1.0
    node_tree.links.new(base_color_socket, add.inputs["Color1"])
    node_tree.links.new(multiply.outputs["Color"], add.inputs["Color2"])
    return add.outputs["Color"]


def _detail_gloss_add(
    node_tree,
    detail_color_socket,
    detail_node,
    gloss_scale,
    *,
    mask_by_diffuse_alpha=False,
    diffuse_alpha_socket=None,
    location=(0, 0),
):
    """Centered detail alpha * DetailGlossScale (CryEngine fGloss term)."""
    if gloss_scale <= 0.0:
        return None
    centered = _centered_detail_channel(
        node_tree, detail_color_socket, "A", gloss_scale, location
    )
    if mask_by_diffuse_alpha and diffuse_alpha_socket is not None:
        masked = node_tree.nodes.new("ShaderNodeMath")
        masked.operation = "MULTIPLY"
        masked.location = (location[0] + 500, location[1])
        node_tree.links.new(centered, masked.inputs[0])
        node_tree.links.new(diffuse_alpha_socket, masked.inputs[1])
        return masked.outputs["Value"]
    return centered


def _load_normal_map_image(texture_path):
    """Load a CryEngine tangent-space normal map, converting DirectX->OpenGL.

    CryEngine `_ddn`/`_ddna` maps invert the green (Y) component relative to
    Blender's OpenGL convention. A separate inverted copy is cached so shared
    source images are never mutated.
    """
    texture_path = Path(texture_path)
    cache_key = _texture_cache_key(texture_path, "Non-Color", "normal-map")
    cached_image = _MATERIAL_IMAGE_CACHE.get(cache_key)
    if cached_image is not None:
        try:
            if bpy.data.images.get(cached_image.name) is cached_image:
                return cached_image
        except ReferenceError:
            pass
        _MATERIAL_IMAGE_CACHE.pop(cache_key, None)

    source = _load_material_image(texture_path, "Non-Color")
    width, height = source.size
    pixels = [0.0] * len(source.pixels)
    source.pixels.foreach_get(pixels)
    pixels[1::4] = [1.0 - value for value in pixels[1::4]]

    inverted = bpy.data.images.new(
        texture_path.stem + "_blender_normal",
        width=max(1, width),
        height=max(1, height),
        alpha=True,
        float_buffer=True,
    )
    inverted.colorspace_settings.name = "Non-Color"
    inverted.pixels.foreach_set(pixels)
    inverted.update()
    _cache_material_image(cache_key, inverted)
    return inverted


def _load_material_image(texture_path, color_space):
    texture_path = Path(texture_path)
    cache_key = _texture_cache_key(texture_path, color_space)
    cached_image = _MATERIAL_IMAGE_CACHE.get(cache_key)
    if cached_image is not None:
        try:
            if bpy.data.images.get(cached_image.name) is cached_image:
                return cached_image
        except ReferenceError:
            pass
        _MATERIAL_IMAGE_CACHE.pop(cache_key, None)

    source_path = texture_path
    temporary_path = None
    packed_path = None
    base_data = texture_path.read_bytes()
    if base_data[:4] == b"DDS ":
        mip_chunks = []
        for mip_number in range(1, 100):
            mip_path = Path(str(texture_path) + f".{mip_number}")
            if not mip_path.is_file():
                if any(
                    Path(str(texture_path) + f".{later_mip}").is_file()
                    for later_mip in range(mip_number + 1, 100)
                ):
                    raise RuntimeError(
                        f"Missing streamed DDS mip chunk '{texture_path}.{mip_number}'"
                    )
                break
            mip_chunks.append(mip_path.read_bytes())
        if mip_chunks:
            header_size = 128
            if len(base_data) >= 148 and base_data[84:88] == b"DX10":
                header_size = 148
            if len(base_data) < header_size:
                raise RuntimeError(f"Truncated DDS header: {texture_path}")
            with tempfile.NamedTemporaryFile(
                prefix="cryengine_texture_", suffix=".dds", delete=False
            ) as temporary_file:
                temporary_path = Path(temporary_file.name)
                temporary_file.write(base_data[:header_size])
                for mip_data in reversed(mip_chunks):
                    temporary_file.write(mip_data)
                temporary_file.write(base_data[header_size:])
            source_path = temporary_path
            LOGGER.info(
                "Reassembled %d streamed DDS mip chunk(s) for %s",
                len(mip_chunks),
                texture_path.name,
            )

    converted_image = None
    image = None
    try:
        dxgi_format = (
            struct.unpack_from("<I", base_data, 128)[0]
            if base_data[:4] == b"DDS "
            and base_data[84:88] == b"DX10"
            and len(base_data) >= 132
            else None
        )
        if dxgi_format in (83, 84):
            dds_data = source_path.read_bytes()
            image = _load_bc5_dds_image(texture_path, dds_data)
        elif base_data[:4] == b"DDS ":
            image = bpy.data.images.load(str(source_path), check_existing=False)
        else:
            image = bpy.data.images.load(str(source_path), check_existing=False)
            image.colorspace_settings.name = color_space
        if base_data[:4] == b"DDS ":
            pixel_count = len(image.pixels)
            if pixel_count != image.size[0] * image.size[1] * 4:
                raise RuntimeError(
                    f"Blender could not decode DDS pixels for '{texture_path}'"
                )
            with tempfile.NamedTemporaryFile(
                prefix="cryengine_texture_", suffix=".tif", delete=False
            ) as packed_file:
                packed_path = Path(packed_file.name)
            packed_path.unlink()
            image.file_format = "TIFF"
            image.save(filepath=str(packed_path), save_copy=True)

            tiff_data = packed_path.read_bytes()
            if not tiff_data.startswith((b"II*\x00", b"MM\x00*")):
                raise RuntimeError(
                    f"Blender did not convert DDS '{texture_path}' to TIFF"
                )

            converted_image = bpy.data.images.load(
                str(packed_path), check_existing=False
            )
            if tuple(converted_image.size) != tuple(image.size):
                raise RuntimeError(
                    f"Blender could not reload converted TIFF for '{texture_path}'"
                )
            converted_image.colorspace_settings.name = color_space
            converted_image.name = texture_path.name
            converted_image.filepath_raw = str(texture_path)
            converted_image.pack(data=tiff_data, data_len=len(tiff_data))
            bpy.data.images.remove(image)
            image = None
            LOGGER.info("Converted DDS '%s' to a packed TIFF image", texture_path.name)
            _cache_material_image(cache_key, converted_image)
            return converted_image
        _cache_material_image(cache_key, image)
        return image
    except RuntimeError:
        if converted_image is not None:
            bpy.data.images.remove(converted_image)
        if image is not None:
            bpy.data.images.remove(image)
        LOGGER.exception("Blender could not load or pack texture '%s'", texture_path)
        raise
    finally:
        for path in (packed_path, temporary_path):
            if path is not None and path.exists():
                path.unlink()


def _load_bc5_dds_image(texture_path, dds_data):
    header_size = 148
    if len(dds_data) < header_size:
        raise RuntimeError(f"Truncated BC5 DDS header: {texture_path}")

    height, width = struct.unpack_from("<II", dds_data, 12)
    if width < 1 or height < 1:
        raise RuntimeError(f"Invalid BC5 DDS dimensions: {texture_path}")

    dxgi_format = struct.unpack_from("<I", dds_data, 128)[0]
    signed = dxgi_format == 83
    block_columns = (width + 3) // 4
    block_rows = (height + 3) // 4
    required_size = header_size + block_columns * block_rows * 16
    if len(dds_data) < required_size:
        raise RuntimeError(f"Truncated BC5 DDS pixel data: {texture_path}")

    pixels = array("f", [0.0]) * (width * height * 4)
    for block_y in range(block_rows):
        for block_x in range(block_columns):
            block_offset = header_size + (block_y * block_columns + block_x) * 16
            red_values = _decode_bc4_block(dds_data, block_offset, signed)
            green_values = _decode_bc4_block(dds_data, block_offset + 8, signed)
            for local_y in range(4):
                y = block_y * 4 + local_y
                if y >= height:
                    continue
                for local_x in range(4):
                    x = block_x * 4 + local_x
                    if x >= width:
                        continue
                    pixel_index = ((height - 1 - y) * width + x) * 4
                    red = red_values[local_y * 4 + local_x]
                    green = green_values[local_y * 4 + local_x]
                    if signed:
                        normal_x = red / 127.0
                        normal_y = green / 127.0
                    else:
                        normal_x = red / 127.5 - 1.0
                        normal_y = green / 127.5 - 1.0
                    normal_z = math.sqrt(
                        max(0.0, 1.0 - normal_x * normal_x - normal_y * normal_y)
                    )
                    pixels[pixel_index] = normal_x * 0.5 + 0.5
                    pixels[pixel_index + 1] = normal_y * 0.5 + 0.5
                    pixels[pixel_index + 2] = normal_z * 0.5 + 0.5
                    pixels[pixel_index + 3] = 1.0

    image = bpy.data.images.new(
        "CryEngine BC5 Texture", width=width, height=height, alpha=True
    )
    image.pixels.foreach_set(pixels)
    image.update()
    return image


def _decode_bc4_block(data, offset, signed):
    if signed:
        endpoints = [
            max(-127, int.from_bytes(data[offset : offset + 1], "little", signed=True)),
            max(
                -127,
                int.from_bytes(data[offset + 1 : offset + 2], "little", signed=True),
            ),
        ]
    else:
        endpoints = [data[offset], data[offset + 1]]

    palette = [float(endpoints[0]), float(endpoints[1])]
    if endpoints[0] > endpoints[1]:
        palette.extend(
            ((8 - index) * endpoints[0] + (index - 1) * endpoints[1]) / 7.0
            for index in range(2, 8)
        )
    else:
        palette.extend(
            ((6 - index) * endpoints[0] + (index - 1) * endpoints[1]) / 5.0
            for index in range(2, 6)
        )
        palette.extend((-127.0, 127.0) if signed else (0.0, 255.0))

    indices = int.from_bytes(data[offset + 2 : offset + 8], "little")
    return tuple(palette[(indices >> (index * 3)) & 0x7] for index in range(16))


def _cryengine_texture_suffix(map_name, *source_names):
    normalized_map = map_name.casefold().replace("_", "").replace(" ", "")
    if normalized_map in ("diffuse", "albedo", "basecolor"):
        return "_diff"
    if normalized_map in ("bumpmap", "normalmap", "normal"):
        source_suffixes = {
            Path(str(source_name).replace("\\", "/")).stem.casefold()
            for source_name in source_names
            if source_name
        }
        if any(name.endswith("_ddna") for name in source_suffixes):
            return "_ddna"
        return "_ddn"
    if normalized_map in ("specular", "spec", "reflectance"):
        return "_spec"
    if normalized_map in ("heightmap", "height", "displacement"):
        return "_displ"
    return ""


def _resolve_material_texture(reference, mtl_path, search_roots):
    if not isinstance(reference, str) or not reference.strip():
        LOGGER.warning("Texture reference in '%s' is empty", mtl_path)
        return None
    if any(ord(character) < 32 for character in reference):
        LOGGER.warning("Texture reference in '%s' has control characters", mtl_path)
        return None

    seen = set()
    for candidate in _texture_path_candidates(reference, mtl_path, search_roots):
        # Keep case variants distinct: on case-sensitive filesystems
        # `textures/` and `Textures/` can both exist and only one matches.
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        if candidate.is_file():
            resolved = candidate.resolve()
            LOGGER.info("Resolved texture '%s' to '%s'", reference, resolved)
            return resolved
        # Fall back to a case-insensitive directory scan (Linux assets).
        try:
            entries = list(candidate.parent.iterdir())
        except OSError as scan_error:
            LOGGER.debug(
                "Could not list texture directory '%s': %s",
                candidate.parent,
                scan_error,
            )
            continue
        for entry in entries:
            if (
                entry.is_file()
                and entry.name.casefold() == candidate.name.casefold()
                and entry.suffix.casefold() in TEXTURE_EXTENSIONS
            ):
                resolved = entry.resolve()
                LOGGER.info("Resolved texture '%s' to '%s'", reference, resolved)
                return resolved

    LOGGER.warning("Texture '%s' referenced by '%s' was not found", reference, mtl_path)
    return None


def _texture_path_candidates(reference, mtl_path, search_roots):
    relative = Path(reference.replace("\\", "/"))
    filenames = [relative.name]
    if relative.suffix.casefold() not in TEXTURE_EXTENSIONS:
        filenames.extend(relative.stem + extension for extension in TEXTURE_EXTENSIONS)
    elif relative.suffix:
        filenames.extend(
            relative.stem + extension
            for extension in TEXTURE_EXTENSIONS
            if extension != relative.suffix.casefold()
        )
    roots = [mtl_path.parent, mtl_path.parent.parent]
    roots.extend(search_roots)
    candidates = []
    for root in roots:
        if relative.is_absolute():
            candidates.append(relative)
        else:
            candidates.append(root / relative)
        for filename in filenames:
            candidates.append(root / filename)
            candidates.append(root / "textures" / filename)
            candidates.append(root / "Textures" / filename)
            if relative.parent != Path("."):
                candidates.append(root / relative.parent / filename)
    return candidates


def _set_node_input(node, socket_names, value):
    for name in socket_names:
        socket = node.inputs.get(name)
        if socket is not None:
            socket.default_value = value
            return socket
    return None


# Material definition parsing lives in the pure-Python mtl_reader
# (plain XML, CryXmlB, pbxml).


def _read_mtl(mtl_path):
    return _read_mtl_file(mtl_path)


def _create_collection(name):
    collection = bpy.data.collections.new(name)
    bpy.context.scene.collection.children.link(collection)
    return collection


def _register_export_node(name, node_type, objects):
    """Create/link a CryExportNode collection for imported objects.

    Export refuses scenes without export nodes; imported characters
    must arrive exportable. Objects keep their existing collection
    memberships (Blender collections are multi-user links).
    """
    root_collection = bpy.data.collections.get("cry_export_nodes")
    if root_collection is None:
        root_collection = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(root_collection)
    node_name = f"{name}.{node_type}"
    node = bpy.data.collections.get(node_name)
    if node is None:
        node = bpy.data.collections.new(node_name)
        root_collection.children.link(node)
    elif not any(child == node for child in root_collection.children):
        root_collection.children.link(node)
    for obj in objects:
        if obj is not None and obj.name not in node.objects:
            node.objects.link(obj)
    return node


def _resolve_mtl_path(material_reference, preferred_paths, search_roots):
    candidates = []
    if material_reference:
        reference = Path(material_reference.replace("\\", "/")).expanduser()
        if reference.suffix.casefold() != ".mtl":
            reference = reference.with_suffix(".mtl")
        if reference.is_absolute():
            candidates.append(reference)
        else:
            candidates.extend(root / reference for root in search_roots)
            candidates.append(reference)
    candidates.extend(preferred_paths)
    checked = set()
    for candidate in candidates:
        normalized = candidate.resolve()
        if normalized in checked:
            continue
        checked.add(normalized)
        if normalized.is_file():
            LOGGER.info("Resolved material file to '%s'", normalized)
            return normalized
    LOGGER.warning(
        "Could not resolve MTL reference '%s'; checked %d candidate path(s)",
        material_reference or "(no compiled material name)",
        len(checked),
    )
    return None


def _read_cgf_0745_mesh(entry, path, include_normals=False):
    """Read uncompiled MESH_CHUNK_DESC_0745 into Blender mesh streams."""
    data, endian, _chunk_id, _version = entry
    path_display = str(path)
    if len(data) < 20:
        raise RuntimeError(f"Truncated uncompiled mesh header in '{path_display}'")
    _flags1, _flags2, n_verts, n_tverts, n_faces, _vert_anim_id = struct.unpack_from(
        endian + "2B2x4i", data, 0
    )
    if n_verts <= 0 or n_faces <= 0:
        raise RuntimeError(f"Uncompiled mesh has no vertices/faces in '{path_display}'")
    if n_tverts not in (0, n_verts):
        raise RuntimeError(
            f"Uncompiled mesh UV count does not match vertex count in '{path_display}'"
        )

    pos = 20
    scale = 0.01 * BLENDER_UNITS_PER_CRYENGINE_METER
    vertices = []
    source_normals = []
    for _ in range(n_verts):
        if pos + 24 > len(data):
            raise RuntimeError(
                f"Truncated uncompiled mesh vertices in '{path_display}'"
            )
        px, py, pz, nx, ny, nz = struct.unpack_from(endian + "6f", data, pos)
        pos += 24
        vertices.append((px * scale, py * scale, pz * scale))
        source_normals.append((nx, ny, nz))

    faces = []
    face_material_ids = []
    for _ in range(n_faces):
        if pos + 16 > len(data):
            raise RuntimeError(f"Truncated uncompiled mesh faces in '{path_display}'")
        v0, v1, v2, material_id = struct.unpack_from(endian + "4i", data, pos)
        pos += 16
        if any(index < 0 or index >= n_verts for index in (v0, v1, v2)):
            raise RuntimeError(
                f"Uncompiled mesh face index out of bounds in '{path_display}'"
            )
        faces.append((v0, v1, v2))
        face_material_ids.append(material_id)

    # Topology IDs are irrelevant to Blender but occupy space before UVs.
    topology_len = n_verts * 4
    if pos + topology_len > len(data):
        raise RuntimeError(
            f"Truncated uncompiled mesh topology ids in '{path_display}'"
        )
    pos += topology_len
    uvs = None
    if n_tverts:
        uvs = []
        for _ in range(n_tverts):
            if pos + 8 > len(data):
                raise RuntimeError(f"Truncated uncompiled mesh UVs in '{path_display}'")
            uvs.append(struct.unpack_from(endian + "2f", data, pos))
            pos += 8
    if include_normals:
        return vertices, faces, uvs, face_material_ids, source_normals
    return vertices, faces, uvs, face_material_ids


_LOD_NODE_RE = re.compile(r"^\$lod(?P<index>\d+)_(?P<base>.+)$", re.IGNORECASE)


def _blender_node_name(name):
    """Turn an engine `$lodn_X` node name back into a `X_LODn` object name."""
    match = _LOD_NODE_RE.match(name)
    if match is None:
        return name
    return f"{match.group('base')}_LOD{match.group('index')}"


def _read_cgf(path, include_normals=False):
    asset_type = path.suffix[1:].upper()
    if asset_type not in ("CGA", "CGF"):
        asset_type = "CGF"
    LOGGER.info("Reading %s geometry chunks: %s", asset_type, path)
    chunks = _chunk_dict(path)
    chunk_index = _cgf_chunk_index(chunks)
    mesh_entries = chunks.get(CHUNK_MESH, [])
    if not mesh_entries:
        raise RuntimeError(f"{asset_type} has no mesh chunks: {path}")

    meshes = {}
    for entry in mesh_entries:
        payload, endian, chunk_id, version = entry
        if version in (0x744, 0x745):
            meshes[chunk_id] = _read_cgf_0745_mesh(
                entry, path, include_normals=include_normals
            )
            continue
        if version not in (0x0800, 0x0801):
            raise RuntimeError(
                f"Unsupported mesh chunk version 0x{version:x} in '{path}'"
            )
        if len(payload) < MESH_CHUNK_SIZE:
            raise RuntimeError(f"Truncated mesh chunk {chunk_id} in '{path}'")

        values = struct.unpack_from(endian + "7i16i", payload)
        flags, flags2, vertex_count, index_count, subset_count = values[:5]
        subsets_chunk_id = values[5]
        stream_chunk_ids = values[7:23]
        LOGGER.debug(
            "CGF mesh chunk %d: version=0x%04x flags=0x%08x flags2=0x%08x "
            "vertices=%d indices=%d subsets=%d subset_chunk=%d "
            "stream_ids=%s",
            chunk_id,
            version,
            flags,
            flags2,
            vertex_count,
            index_count,
            subset_count,
            subsets_chunk_id,
            stream_chunk_ids,
        )
        if flags & MESH_IS_EMPTY:
            LOGGER.info(
                "Skipping empty CGF mesh chunk %d (flags=0x%08x, "
                "declared vertices=%d, indices=%d, streams=%s)",
                chunk_id,
                flags,
                vertex_count,
                index_count,
                stream_chunk_ids,
            )
            continue
        if vertex_count <= 0 or index_count <= 0 or index_count % 3:
            raise RuntimeError(
                f"Invalid vertex/index counts in mesh chunk {chunk_id} of '{path}': "
                f"flags=0x{flags:08x}, vertices={vertex_count}, indices={index_count}, subsets={subset_count}, "
                f"stream_ids={stream_chunk_ids}"
            )
        if subsets_chunk_id > 0:
            subset_payload, subset_endian, _, subset_version = _cgf_chunk_by_id(
                chunks,
                subsets_chunk_id,
                CHUNK_MESH_SUBSETS,
                path,
                "mesh subset",
                chunk_index,
            )
            if subset_version != 0x0800:
                raise RuntimeError(
                    f"Unsupported mesh-subset version 0x{subset_version:x} in '{path}'"
                )
            if len(subset_payload) < 16:
                raise RuntimeError(
                    f"Truncated mesh-subset chunk {subsets_chunk_id} in '{path}'"
                )
            _subset_flags, actual_subset_count = struct.unpack_from(
                subset_endian + "2i", subset_payload
            )
            subset_record_size = 36
            if (
                actual_subset_count < 0
                or actual_subset_count != subset_count
                or 16 + actual_subset_count * subset_record_size > len(subset_payload)
            ):
                raise RuntimeError(
                    f"Invalid mesh-subset data in chunk {subsets_chunk_id} of '{path}'"
                )
        else:
            subset_payload = None
            subset_endian = endian
            actual_subset_count = 0
        position_stream_id = stream_chunk_ids[CGF_STREAM_POSITIONS]
        index_stream_id = stream_chunk_ids[CGF_STREAM_INDICES]
        interleaved_stream_id = stream_chunk_ids[CGF_STREAM_P3S_C4B_T2S]
        if (
            position_stream_id <= 0 and interleaved_stream_id <= 0
        ) or index_stream_id <= 0:
            raise RuntimeError(
                f"Non-empty mesh chunk {chunk_id} in '{path}' is missing required streams: "
                f"flags=0x{flags:08x}, vertices={vertex_count}, indices={index_count}, position_stream_id={position_stream_id}, "
                f"interleaved_stream_id={interleaved_stream_id}, index_stream_id={index_stream_id}, all_stream_ids={stream_chunk_ids}"
            )

        uvs = None
        if position_stream_id > 0:
            position_data, position_endian, position_count, position_size = (
                _read_cgf_stream(
                    chunks, position_stream_id, path, CGF_STREAM_POSITIONS, chunk_index
                )
            )
            if position_count != vertex_count or position_size not in (8, 12):
                raise RuntimeError(
                    f"Unsupported position stream in mesh chunk {chunk_id} of '{path}'"
                )
            vertices = []
            for vertex_index in range(position_count):
                offset = vertex_index * position_size
                position_format = "3f" if position_size == 12 else "3e"
                position = struct.unpack_from(
                    position_endian + position_format, position_data, offset
                )
                if not all(math.isfinite(value) for value in position):
                    raise RuntimeError(f"Invalid vertex in '{path}'")
                vertices.append(
                    tuple(
                        value * BLENDER_UNITS_PER_CRYENGINE_METER for value in position
                    )
                )
        else:
            (
                interleaved_data,
                interleaved_endian,
                interleaved_count,
                interleaved_size,
            ) = _read_cgf_stream(
                chunks, interleaved_stream_id, path, CGF_STREAM_P3S_C4B_T2S, chunk_index
            )
            if interleaved_count != vertex_count or interleaved_size != 16:
                raise RuntimeError(
                    f"Unsupported interleaved vertex stream in mesh chunk {chunk_id} "
                    f"of '{path}'"
                )
            vertices = []
            uvs = []
            for vertex_index in range(interleaved_count):
                position_uv = struct.unpack_from(
                    interleaved_endian + "4e4x2e",
                    interleaved_data,
                    vertex_index * interleaved_size,
                )
                position = position_uv[:3]
                uv = position_uv[4:6]
                if not all(math.isfinite(value) for value in position + uv):
                    raise RuntimeError(f"Invalid interleaved vertex data in '{path}'")
                vertices.append(
                    tuple(
                        value * BLENDER_UNITS_PER_CRYENGINE_METER for value in position
                    )
                )
                uvs.append(uv)

        index_data, index_endian, actual_index_count, index_size = _read_cgf_stream(
            chunks, index_stream_id, path, CGF_STREAM_INDICES, chunk_index
        )
        if actual_index_count != index_count or index_size not in (2, 4):
            raise RuntimeError(
                f"Unsupported index stream in mesh chunk {chunk_id} of '{path}'"
            )
        index_format = "H" if index_size == 2 else "I"
        indices = struct.unpack(
            index_endian + str(actual_index_count) + index_format, index_data
        )
        if any(index >= vertex_count for index in indices):
            raise RuntimeError(f"Mesh index is out of bounds in '{path}'")
        faces = [
            tuple(indices[index : index + 3])
            for index in range(0, actual_index_count, 3)
        ]
        face_material_ids = [0] * len(faces)
        if subset_payload is not None:
            for subset_index in range(actual_subset_count):
                offset = 16 + subset_index * subset_record_size
                first_index, subset_indices, _, _, material_id = struct.unpack_from(
                    subset_endian + "5i", subset_payload, offset
                )
                if (
                    first_index < 0
                    or subset_indices < 0
                    or first_index + subset_indices > index_count
                    or first_index % 3
                    or subset_indices % 3
                ):
                    raise RuntimeError(
                        f"Invalid index range in mesh subset {subset_index} of '{path}'"
                    )
                first_face = first_index // 3
                end_face = (first_index + subset_indices) // 3
                face_material_ids[first_face:end_face] = [material_id] * (
                    end_face - first_face
                )

        uv_stream_id = stream_chunk_ids[CGF_STREAM_TEXCOORDS]
        if uv_stream_id > 0:
            uv_data, uv_endian, uv_count, uv_size = _read_cgf_stream(
                chunks, uv_stream_id, path, CGF_STREAM_TEXCOORDS, chunk_index
            )
            if uv_count != vertex_count or uv_size not in (4, 8):
                raise RuntimeError(
                    f"Unsupported texcoord stream in mesh chunk {chunk_id} of '{path}'"
                )
            uv_format = "2f" if uv_size == 8 else "2e"
            uvs = [
                struct.unpack_from(uv_endian + uv_format, uv_data, index * uv_size)
                for index in range(uv_count)
            ]
        elif uvs is None and interleaved_stream_id > 0:
            (
                interleaved_data,
                interleaved_endian,
                interleaved_count,
                interleaved_size,
            ) = _read_cgf_stream(
                chunks, interleaved_stream_id, path, CGF_STREAM_P3S_C4B_T2S, chunk_index
            )
            if interleaved_count != vertex_count or interleaved_size != 16:
                raise RuntimeError(
                    f"Unsupported interleaved vertex stream in mesh chunk {chunk_id} "
                    f"of '{path}'"
                )
            uvs = [
                struct.unpack_from(
                    interleaved_endian + "4e4x2e",
                    interleaved_data,
                    index * interleaved_size,
                )[4:6]
                for index in range(interleaved_count)
            ]
        source_normals = None
        normals_stream_id = stream_chunk_ids[CGF_STREAM_NORMALS]
        if normals_stream_id > 0:
            (
                normals_data,
                normals_endian,
                normals_count,
                normals_size,
            ) = _read_cgf_stream(
                chunks, normals_stream_id, path, CGF_STREAM_NORMALS, chunk_index
            )
            if normals_count == vertex_count and normals_size == 12:
                source_normals = [
                    struct.unpack_from(
                        normals_endian + "3f", normals_data, index * normals_size
                    )
                    for index in range(normals_count)
                ]
            else:
                LOGGER.warning(
                    "Mesh chunk %d in '%s': unsupported or incomplete normals "
                    "stream (count=%d, size=%d); recalculating normals",
                    chunk_id,
                    path,
                    normals_count,
                    normals_size,
                )
        mesh_content = (vertices, faces, uvs, face_material_ids)
        if include_normals:
            mesh_content += (source_normals,)
        meshes[chunk_id] = mesh_content

    nodes = []
    for payload, endian, chunk_id, version in chunks.get(CHUNK_NODE, []):
        if version not in (0x0823, 0x0824):
            raise RuntimeError(
                f"Unsupported node chunk version 0x{version:x} in '{path}'"
            )
        if len(payload) < NODE_CHUNK_HEADER_SIZE:
            raise RuntimeError(f"Truncated node chunk {chunk_id} in '{path}'")
        name = (
            payload[:64].split(b"\0", 1)[0].decode("utf-8", errors="replace")
            or f"Node_{chunk_id}"
        )
        name = _blender_node_name(name)
        object_id, parent_id = struct.unpack_from(endian + "2i", payload, 64)
        prop_length = struct.unpack_from(endian + "i", payload, 200)[0]
        if prop_length < 0 or NODE_CHUNK_HEADER_SIZE + prop_length > len(payload):
            raise RuntimeError(f"Invalid node properties in '{path}'")
        matrix_values = struct.unpack_from(endian + "16f", payload, 84)
        unit_scale = 0.01 * BLENDER_UNITS_PER_CRYENGINE_METER
        matrix_rows = (
            (
                matrix_values[0],
                matrix_values[4],
                matrix_values[8],
                matrix_values[12] * unit_scale,
            ),
            (
                matrix_values[1],
                matrix_values[5],
                matrix_values[9],
                matrix_values[13] * unit_scale,
            ),
            (
                matrix_values[2],
                matrix_values[6],
                matrix_values[10],
                matrix_values[14] * unit_scale,
            ),
            (0.0, 0.0, 0.0, 1.0),
        )
        nodes.append(
            {
                "id": chunk_id,
                "name": name,
                "object_id": object_id,
                "parent_id": parent_id,
                "matrix": Matrix(matrix_rows),
            }
        )

    if not nodes:
        nodes = [
            {
                "id": chunk_id,
                "name": path.stem,
                "object_id": chunk_id,
                "parent_id": 0,
                "matrix": Matrix.Identity(4),
            }
            for chunk_id in meshes
        ]

    nodes_by_id = {node["id"]: node for node in nodes}
    world_matrices = {}
    for node in nodes:
        node["world_matrix"] = _cgf_world_matrix(node, nodes_by_id, world_matrices)
    import_nodes = [node for node in nodes if node["object_id"] in meshes]
    for node in nodes:
        if node["object_id"] and node["object_id"] not in meshes:
            LOGGER.debug(
                "Skipping CGF node '%s' (chunk %d): object chunk %d has no "
                "importable mesh data",
                node["name"],
                node["id"],
                node["object_id"],
            )
    if not import_nodes:
        raise RuntimeError(
            f"CGF nodes do not reference any importable non-empty meshes: {path}"
        )
    LOGGER.info(
        "CGF contains %d mesh chunk(s) and %d mesh node(s)",
        len(meshes),
        len(import_nodes),
    )
    imported_meshes = [
        (node["name"], meshes[node["object_id"]], node["world_matrix"])
        for node in import_nodes
    ]
    return imported_meshes, _compiled_material_name(chunks)


def _read_cgf_stream(chunks, chunk_id, path, expected_type, chunk_index=None):
    entry = _cgf_chunk_by_id(
        chunks, chunk_id, CHUNK_DATA_STREAM, path, "mesh data stream", chunk_index
    )
    payload, endian, stream_chunk_id, version = entry
    if version != 0x0800:
        raise RuntimeError(f"Unsupported data-stream version 0x{version:x} in '{path}'")
    if len(payload) < STREAM_CHUNK_HEADER_SIZE:
        raise RuntimeError(f"Truncated data-stream chunk in '{path}'")
    _, actual_type, count, element_size, _, _ = struct.unpack_from(
        endian + "6i", payload
    )
    if actual_type != expected_type:
        raise RuntimeError(
            f"Unexpected mesh stream type {actual_type} in '{path}' (expected {expected_type})"
        )
    stream = payload[STREAM_CHUNK_HEADER_SIZE:]
    if count < 0 or element_size <= 0 or count * element_size != len(stream):
        raise RuntimeError(f"Invalid mesh data-stream size in '{path}'")
    LOGGER.debug(
        "CGF stream chunk %d: type=%d count=%d element_size=%d bytes=%d endian=%s",
        stream_chunk_id,
        actual_type,
        count,
        element_size,
        len(stream),
        endian,
    )
    return stream, endian, count, element_size


def _cgf_chunk_by_id(
    chunks, chunk_id, expected_type, path, description, chunk_index=None
):
    if chunk_index is not None:
        match = chunk_index.get(chunk_id)
        if match is not None:
            chunk_type, entry = match
            if chunk_type != expected_type:
                raise RuntimeError(
                    f"{description} chunk {chunk_id} in '{path}' has type 0x{chunk_type:04x}, expected "
                    f"0x{expected_type:04x}"
                )
            return entry
        raise RuntimeError(f"Missing {description} chunk {chunk_id} in '{path}'")

    for chunk_type, entries in chunks.items():
        for entry in entries:
            if entry[2] == chunk_id:
                if chunk_type != expected_type:
                    raise RuntimeError(
                        f"{description} chunk {chunk_id} in '{path}' has type 0x{chunk_type:04x}, expected "
                        f"0x{expected_type:04x}"
                    )
                return entry
    raise RuntimeError(f"Missing {description} chunk {chunk_id} in '{path}'")


def _compiled_material_name(chunks):
    fallback_name = ""
    for payload, endian, chunk_id, version in chunks.get(CHUNK_MTL_NAME, []):
        if version == 0x0802 and len(payload) >= 132:
            name = (
                payload[:128]
                .split(b"\0", 1)[0]
                .decode("utf-8", errors="replace")
                .strip()
            )
            submaterial_count = struct.unpack_from(endian + "i", payload, 128)[0]
            if name and not fallback_name:
                fallback_name = name
            if name and submaterial_count > 0:
                LOGGER.info(
                    "Skin material chunk %d references root MTL '%s' "
                    "with %d submaterial(s)",
                    chunk_id,
                    name,
                    submaterial_count,
                )
                return name
        elif version == 0x0800 and len(payload) >= 144:
            name = (
                payload[8:136]
                .split(b"\0", 1)[0]
                .decode("utf-8", errors="replace")
                .strip()
            )
            if name and not fallback_name:
                fallback_name = name
    return fallback_name


def _compiled_submaterial_names(chunks):
    """Sub-material names in chunk order from MTL-name chunks.

    Mesh-subset nMatID indexes the sub-material list baked into the
    compiled file (root chunk's nSubMatChunkId order), NOT the .mtl
    file order: nanosuit_v2 declares the root list as
    [hands_fp, arm_fp, arm_tp, helmet, glass, body, leg, ...] while
    nanosuit_v2.mtl orders them
    [hands_fp, arm_fp, helmet, glass, body, leg, collar, glow].
    Using the raw id as an .mtl index therefore put leg/glass/etc.
    materials onto the wrong mesh parts.
    """
    by_id = {}
    for payload, endian, chunk_id, version in chunks.get(CHUNK_MTL_NAME, []):
        if version == 0x0802 and len(payload) >= 132:
            name = (
                payload[:128]
                .split(b"\0", 1)[0]
                .decode("utf-8", errors="replace")
                .strip()
            )
            count = struct.unpack_from(endian + "i", payload, 128)[0]
            sub_ids = (
                struct.unpack_from(endian + f"{count}i", payload, 132)
                if count > 0 and len(payload) >= 132 + 4 * count
                else ()
            )
            by_id[chunk_id] = (name, count, list(sub_ids))
        elif version == 0x0800 and len(payload) >= 144:
            name = (
                payload[8:136]
                .split(b"\0", 1)[0]
                .decode("utf-8", errors="replace")
                .strip()
            )
            count = struct.unpack_from(endian + "i", payload, 140)[0]
            sub_ids = (
                struct.unpack_from(endian + f"{count}i", payload, 144)
                if count > 0 and len(payload) >= 144 + 4 * count
                else ()
            )
            by_id[chunk_id] = (name, count, list(sub_ids))
    # Root = the chunk with sub-materials that is not referenced as a
    # sub-material by another (the skeleton chunks also have subs).
    referenced = set()
    for _name, _count, sub_ids in by_id.values():
        referenced.update(s for s in sub_ids if s and s != -1)
    roots = [
        (cid, name, sub_ids)
        for cid, (name, count, sub_ids) in by_id.items()
        if sub_ids and cid not in referenced
    ]
    if not roots:
        return []
    # Prefer the root whose subs best match .mtl-style names is overkill;
    # compiled skins have exactly one such root (skeleton chunk excluded
    # because it IS referenced / has a single Skel_torso sub).
    _cid, _root_name, sub_ids = max(roots, key=lambda r: len(r[2]))
    names = []
    for sub_id in sub_ids:
        entry = by_id.get(sub_id)
        names.append(entry[0] if entry else "")
    return names


def _cgf_world_matrix(node, nodes_by_id, world_matrices):
    chain = []
    seen = set()
    current = node
    while current is not None and current["id"] not in world_matrices:
        node_id = current["id"]
        if node_id in seen:
            raise RuntimeError(f"Cycle in CGF node hierarchy at node {node_id}")
        seen.add(node_id)
        chain.append(current)
        current = nodes_by_id.get(current["parent_id"])

    matrix = (
        world_matrices[current["id"]] if current is not None else Matrix.Identity(4)
    )
    for current in reversed(chain):
        matrix = matrix @ current["matrix"]
        world_matrices[current["id"]] = matrix
    return world_matrices[node["id"]]


def _parse_cdf_vector(text, count, default):
    if not text:
        return tuple(default), False
    try:
        values = tuple(float(part) for part in text.split(","))
    except ValueError as parse_error:
        LOGGER.warning(
            "Invalid CDF vector %r (%s); using default %r",
            text,
            parse_error,
            tuple(default),
        )
        return tuple(default), False
    if len(values) < count or not all(math.isfinite(value) for value in values[:count]):
        return tuple(default), False
    return values[:count], True


def _parse_cdf_int(text, default=0):
    if not text:
        return default
    try:
        return int(text, 0)
    except ValueError as parse_error:
        LOGGER.warning(
            "Invalid CDF integer %r (%s); using default %r",
            text,
            parse_error,
            default,
        )
        return default


def _cry_quaternion(values):
    quaternion = Quaternion(tuple(values))
    if quaternion.magnitude > 0.0:
        quaternion.normalize()
    return quaternion


def _cry_transform(position, rotation_values):
    matrix = _cry_quaternion(rotation_values).to_matrix().to_4x4()
    matrix.translation = Vector(position) * BLENDER_UNITS_PER_CRYENGINE_METER
    return matrix


def _cry_bone_matrix(bones, bone_name):
    wanted = bone_name.casefold()
    for bone in bones:
        if bone["name"].casefold() != wanted:
            continue
        values = bone["matrix"]
        matrix = Matrix(
            (
                (values[0], values[1], values[2], values[3]),
                (values[4], values[5], values[6], values[7]),
                (values[8], values[9], values[10], values[11]),
                (0.0, 0.0, 0.0, 1.0),
            )
        )
        matrix.translation *= BLENDER_UNITS_PER_CRYENGINE_METER
        return matrix
    return None


def _cdf_attachment_matrix(record, bones):
    """CryEngine QuatT attachment transform in armature space."""
    absolute = _cry_transform(record["position"], record["rotation"])
    if record["type"] != "CA_BONE" or not record["bone_name"]:
        return absolute

    default_transform = _cry_bone_matrix(bones, record["bone_name"])
    if default_transform is None:
        LOGGER.warning(
            "Attachment '%s' references missing bone '%s'",
            record["name"],
            record["bone_name"],
        )
        return absolute

    relative = default_transform.inverted() @ absolute
    translation = relative.translation.copy()
    rotation = relative.to_quaternion()
    if record["has_rel_position"]:
        translation = Vector(record["rel_position"]) * BLENDER_UNITS_PER_CRYENGINE_METER
    if record["has_rel_rotation"]:
        rotation = _cry_quaternion(record["rel_rotation"])
    relative = Matrix.Translation(translation) @ rotation.to_matrix().to_4x4()
    return default_transform @ relative


def _apply_cdf_attachment_metadata(attachment_object, record):
    attachment_object["cryengine_attachment_name"] = record["name"]
    attachment_object["cryengine_attachment_type"] = record["type"]
    attachment_object["cryengine_bone_name"] = record["bone_name"]
    attachment_object["cryengine_flags"] = record["flags"]
    attachment_object["cryengine_position"] = tuple(record["position"])
    attachment_object["cryengine_rotation_wxyz"] = tuple(record["rotation"])
    if record["has_rel_position"]:
        attachment_object["cryengine_rel_position"] = tuple(record["rel_position"])
    if record["has_rel_rotation"]:
        attachment_object["cryengine_rel_rotation_wxyz"] = tuple(record["rel_rotation"])
    for key, value in record["raw"].items():
        if key in (
            "AName",
            "Type",
            "Binding",
            "BoneName",
            "Position",
            "Rotation",
            "RelPosition",
            "RelRotation",
            "Flags",
        ):
            continue
        attachment_object[f"cryengine_cdf_{key}"] = value
    attachment_object["cryengine_attachment_binding"] = record.get("binding", "")
    attachment_object["cryengine_attachment_material"] = record.get("material", "")

    # Stash the whole record so a later CDF export restores every
    # attachment verbatim (CA_BONE sockets included), not just the skins.
    import json as _json

    try:
        record_json = _json.dumps(
            {
                "name": record.get("name", ""),
                "type": record.get("type", ""),
                "binding": record.get("binding", ""),
                "bone_name": record.get("bone_name", ""),
                "position": list(record.get("position") or (0.0, 0.0, 0.0)),
                "rotation": list(record.get("rotation") or (1.0, 0.0, 0.0, 0.0)),
                "rel_position": list(record.get("rel_position") or ()),
                "rel_rotation": list(record.get("rel_rotation") or ()),
                "has_rel_position": bool(record.get("has_rel_position")),
                "has_rel_rotation": bool(record.get("has_rel_rotation")),
                "flags": int(record.get("flags") or 0),
                "material": record.get("material", ""),
                "raw": {k: v for k, v in (record.get("raw") or {}).items()},
            }
        )
    except (TypeError, ValueError) as error:
        LOGGER.warning(
            "Could not stash CDF attachment record %r: %s", record.get("name"), error
        )
        return

    attachment_object["cryengine_attachment_record_json"] = record_json

    flags = record["flags"]
    hide = bool(flags & FLAGS_ATTACH_HIDE_ATTACHMENT)
    attachment_object.hide_viewport = hide
    attachment_object.hide_render = bool(
        hide or flags & (FLAGS_ATTACH_HIDE_MAIN_PASS | FLAGS_ATTACH_HIDE_RECURSION)
    )
    if hasattr(attachment_object, "visible_shadow"):
        attachment_object.visible_shadow = not bool(
            flags & FLAGS_ATTACH_HIDE_SHADOW_PASS
        )


def _parent_cdf_attachment(attachment_object, armature, record):
    """Parent to bone/face when possible, preserving the computed world matrix."""
    target_matrix = attachment_object.matrix_world.copy()
    bone_name = record["bone_name"]

    if record["type"] == "CA_BONE" and bone_name and bone_name in armature.pose.bones:
        bpy.ops.object.select_all(action="DESELECT")
        attachment_object.select_set(True)
        armature.select_set(True)
        bpy.context.view_layer.objects.active = armature
        armature.data.bones.active = armature.data.bones[bone_name]
        bpy.ops.object.parent_set(type="BONE", keep_transform=True, xmirror=False)
        attachment_object.matrix_world = target_matrix
        return
    if record["type"] == "CA_FACE" and bone_name and bone_name in bpy.data.objects:
        face_target = bpy.data.objects[bone_name]
        if face_target.type == "MESH" and face_target.data.polygons:
            bpy.ops.object.select_all(action="DESELECT")
            attachment_object.select_set(True)
            face_target.select_set(True)
            bpy.context.view_layer.objects.active = face_target
            bpy.ops.object.parent_set(type="FACE", keep_transform=True)
            attachment_object.matrix_world = target_matrix
            return

    attachment_object.parent = armature
    attachment_object.matrix_parent_inverse = armature.matrix_world.inverted_safe()
    attachment_object.matrix_world = target_matrix


def _apply_cdf_attachment(
    attachment_object, armature, bones, record, local_matrix=None
):
    """Apply CryEngine attachment transform, binding, flags and metadata."""
    attachment_matrix = _cdf_attachment_matrix(record, bones)
    source_matrix = local_matrix if local_matrix is not None else Matrix.Identity(4)
    attachment_object.matrix_world = (
        armature.matrix_world @ attachment_matrix @ source_matrix
    )
    _apply_cdf_attachment_metadata(attachment_object, record)
    _parent_cdf_attachment(attachment_object, armature, record)


def _create_cdf_attachment_empty(name, armature, bones, collection, record):
    empty = bpy.data.objects.new(name, None)
    empty.empty_display_type = "PLAIN_AXES"
    empty.empty_display_size = 0.05
    collection.objects.link(empty)
    _apply_cdf_attachment(empty, armature, bones, record)
    return empty


def _attachment_materials(record, search_roots, fallback):
    material_reference = record["material"]
    if not material_reference:
        return fallback
    material_path = _resolve_mtl_path(
        material_reference,
        (Path(str(material_reference).replace("\\", "/")).with_suffix(".mtl"),),
        search_roots,
    )
    if material_path is None:
        return fallback
    return _create_blender_materials(material_path, search_roots)


def _remap_skin_face_ids_by_name(skin_data, chunks, materials, skin_path):
    """Translate subset nMatIDs (chunk order) to .mtl indices (by name).

    Compiled skins bake their own sub-material order
    (MTL-name chunk); the .mtl file order can differ. nMatID indexes
    the chunk list, so map id -> chunk sub name -> .mtl material with
    that name. Unmapped ids keep their raw value (logged once).
    """
    sub_names = _compiled_submaterial_names(chunks)
    if not sub_names:
        return skin_data
    by_name = {}
    for index, material in enumerate(materials):
        by_name.setdefault(str(material.name).casefold(), index)
        # Blender may suffix duplicates (body.001); also key the base.
        base = str(material.name).rsplit(".", 1)[0]
        by_name.setdefault(base.casefold(), index)
    remap = {}
    for chunk_id, sub_name in enumerate(sub_names):
        target = by_name.get(str(sub_name).casefold())
        if target is not None and target != chunk_id:
            remap[chunk_id] = target
    if not remap:
        return skin_data
    face_ids = list(skin_data[5])
    unknown = sorted(
        {fid for fid in face_ids if fid not in remap and fid >= len(materials)}
    )
    if unknown:
        LOGGER.warning(
            "Skin '%s': subset material id(s) %s have no matching "
            "sub-material in the MTL; keeping raw ids",
            skin_path,
            unknown,
        )
    skin_data = list(skin_data)
    skin_data[5] = [remap.get(fid, fid) for fid in face_ids]
    LOGGER.info(
        "Skin '%s': remapped subset material ids from chunk order %s to MTL indices %s",
        skin_path,
        sub_names,
        remap,
    )
    return tuple(skin_data)


def _cgf_chunk_index(chunks):
    return {
        entry[2]: (chunk_type, entry)
        for chunk_type, entries in chunks.items()
        for entry in entries
    }


# Chunk table parsing lives in the pure-Python chunk_reader module
# (CrCh 0x746 and legacy CryTek 0x744/0x745); the Blender importer and
# plain-Python tools share it.
_parse_chunks = chunk_reader.parse_chunks
_convert_legacy_chunk_type = chunk_reader.convert_legacy_chunk_type
_strip_legacy_chunk_header = chunk_reader._strip_legacy_chunk_header
_chunk_payload = chunk_reader._chunk_payload
_legacy_chunk_contains_header = chunk_reader._legacy_chunk_contains_header


def _chunk_dict(path):
    """Read a chunk file as the old {type: [(bytes, endian, id, version)]}."""
    return chunk_reader.parse_chunks(path).to_legacy_dict()


def _configure_file_logging(cdf_path):
    original_exception = None
    original_propagate = LOGGER.propagate
    try:
        return _configure_file_logging_impl(cdf_path)
    except BaseException as exception:
        original_exception = exception
        raise
    finally:
        if original_exception is not None:
            restoration_errors = []
            _restore_step(
                "restore original propagate",
                lambda: setattr(LOGGER, "propagate", original_propagate),
                restoration_errors,
            )
            _attach_restoration_errors(original_exception, restoration_errors)


def _configure_file_logging_impl(cdf_path):
    try:
        log_root = Path(
            bpy.utils.user_resource("DATAFILES", path="bcry_logs", create=True)
        )
    except OSError:
        log_root = Path(tempfile.gettempdir()) / "bcry_logs"
    try:
        log_root.mkdir(parents=True, exist_ok=True)
    except OSError:
        LOGGER.exception("Could not create import log directory '%s'", log_root)
        return
    base_log_path = log_root / (cdf_path.name + ".import.log")
    log_path = None
    candidates = [base_log_path] + [
        log_root / f"{cdf_path.name}.{index}.import.log" for index in range(1, 1000)
    ]
    for candidate in candidates:
        try:
            output_fd = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            continue
        except OSError:
            LOGGER.exception("Could not reserve import log path '%s'", candidate)
            return
        try:
            os.close(output_fd)
        except BaseException as original_exception:
            restoration_errors = []
            _restore_step(
                "remove created reserved log output",
                lambda candidate=candidate: (
                    os.remove(candidate) if os.path.lexists(candidate) else None
                ),
                restoration_errors,
            )
            _attach_restoration_errors(original_exception, restoration_errors)
            raise
        log_path = candidate
        break
    if log_path is None:
        LOGGER.exception(
            "Could not find unique import log path for '%s'", base_log_path
        )
        return

    original_handlers = list(LOGGER.handlers)
    existing_file_handlers = [
        handler
        for handler in original_handlers
        if isinstance(handler, logging.FileHandler)
    ]
    file_handler = None

    def restore_original_handlers():
        restoration_errors = []
        if file_handler is not None:
            _restore_step(
                "remove created import log handler",
                lambda: (
                    LOGGER.removeHandler(file_handler)
                    if file_handler in LOGGER.handlers
                    else None
                ),
                restoration_errors,
            )
            _restore_step(
                "close created import log handler",
                lambda: file_handler.close(),
                restoration_errors,
            )

        def restore_handler_list():
            LOGGER.handlers[:] = original_handlers

        _restore_step(
            "restore original logger handlers", restore_handler_list, restoration_errors
        )
        for handler_index, handler in enumerate(existing_file_handlers):

            def reopen_handler(handler=handler):
                if handler.stream is None or handler.stream.closed:
                    handler.stream = handler._open()

            _restore_step(
                f"reopen original log handler {handler_index}",
                reopen_handler,
                restoration_errors,
            )
        _restore_step(
            "remove created log output",
            lambda: os.remove(log_path) if os.path.lexists(log_path) else None,
            restoration_errors,
        )
        return restoration_errors

    try:
        file_handler = logging.FileHandler(str(log_path), mode="a", encoding="utf-8")
    except OSError as original_exception:
        restoration_errors = restore_original_handlers()
        _attach_restoration_errors(original_exception, restoration_errors)
        LOGGER.exception("Could not create import log file '%s'", log_path)
        return
    except BaseException as original_exception:
        restoration_errors = restore_original_handlers()
        _attach_restoration_errors(original_exception, restoration_errors)
        raise

    original_exception = None
    try:
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(
            logging.Formatter(
                "%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S"
            )
        )
        for handler in existing_file_handlers:
            LOGGER.removeHandler(handler)
            handler.close()
        LOGGER.addHandler(file_handler)
        LOGGER.info("Detailed import log: %s", log_path)
    except BaseException as exception:
        original_exception = exception
        raise
    finally:
        if original_exception is not None:
            restoration_errors = restore_original_handlers()
            _attach_restoration_errors(original_exception, restoration_errors)


def import_cdf(
    cdf_file, asset_root=None, chr_path_override=None, missing_bone_policy=None
):
    cdf_path = Path(cdf_file).expanduser().resolve()
    LOGGER.info("=" * 72)
    LOGGER.info("Starting CryEngine CDF import")
    LOGGER.info("CDF path: %s", cdf_path)
    LOGGER.info("Asset root: %s", asset_root or "(automatic path search)")
    if not cdf_path.is_file():
        LOGGER.error("CDF file does not exist: %s", cdf_path)
        raise FileNotFoundError(f"CDF file does not exist: {cdf_path}")
    _configure_file_logging(cdf_path)

    asset_root_path = Path(asset_root).expanduser().resolve() if asset_root else None
    model_reference, attachments = _read_cdf_attachment_records(cdf_path)
    if chr_path_override is None:
        chr_path = _resolve_asset(model_reference, cdf_path.parent, asset_root_path)
    else:
        chr_path = Path(chr_path_override).expanduser().resolve()
        expected_chr_name = Path(model_reference.replace("\\", "/")).name
        if (
            Path(expected_chr_name).suffix.casefold() != ".chr"
            or chr_path.name.casefold() != expected_chr_name.casefold()
        ):
            raise ValueError(
                f"Selected file must be named '{expected_chr_name}' to match the CDF reference"
            )
        if not chr_path.is_file():
            raise FileNotFoundError(f"Selected CHR file does not exist: {chr_path}")
    bones = _read_bones(chr_path)

    collection = _create_collection(cdf_path.stem)
    armature, bone_names = _create_armature(chr_path, bones, collection)

    imported_objects = []
    for record in attachments:
        attachment_name = record["name"]
        binding = record["binding"]
        if not binding:
            LOGGER.info(
                "Creating attachment socket '%s' (%s) without binding",
                attachment_name,
                record["type"],
            )
            imported_objects.append(
                _create_cdf_attachment_empty(
                    attachment_name, armature, bones, collection, record
                )
            )
            continue

        skin_path = _resolve_asset(binding, cdf_path.parent, asset_root_path)
        search_roots = [cdf_path.parent, skin_path.parent]
        if asset_root_path:
            search_roots.append(asset_root_path)
        search_roots.extend(cdf_path.parent.parents)
        search_roots.extend(skin_path.parent.parents)
        extension = skin_path.suffix.casefold()

        if extension in (".cgf", ".cga"):
            material_name = _compiled_material_name(_chunk_dict(skin_path))
            material_path = _resolve_mtl_path(
                material_name,
                (
                    skin_path.with_suffix(".mtl"),
                    chr_path.with_suffix(".mtl"),
                    cdf_path.with_suffix(".mtl"),
                ),
                search_roots,
            )
            fallback_materials = (
                _create_blender_materials(material_path, search_roots)
                if material_path
                else []
            )
            attachment_materials = _attachment_materials(
                record, search_roots, fallback_materials
            )
            outputs = _create_cgf_attachment(
                skin_path,
                attachment_name,
                armature,
                collection,
                attachment_materials,
            )
            for output in outputs:
                local_matrix = output.matrix_world.copy()
                _apply_cdf_attachment(output, armature, bones, record, local_matrix)
            imported_objects.extend(outputs)
            continue

        if extension == ".skin":
            skin_data = _read_skin(skin_path)
            material_name = skin_data[6]
            material_path = _resolve_mtl_path(
                material_name,
                (
                    skin_path.with_suffix(".mtl"),
                    chr_path.with_suffix(".mtl"),
                    cdf_path.with_suffix(".mtl"),
                ),
                search_roots,
            )
            fallback_materials = (
                _create_blender_materials(material_path, search_roots)
                if material_path
                else []
            )
            skin_materials = _attachment_materials(
                record, search_roots, fallback_materials
            )
            if skin_materials:
                skin_data = _remap_skin_face_ids_by_name(
                    skin_data,
                    _chunk_dict(skin_path),
                    skin_materials,
                    skin_path,
                )
            output = _create_skin_mesh(
                skin_path,
                attachment_name,
                armature,
                bone_names,
                collection,
                skin_data,
                skin_materials,
                missing_bone_policy=missing_bone_policy,
            )
            _apply_cdf_attachment(output, armature, bones, record)
            imported_objects.append(output)
            continue

        LOGGER.warning(
            "Attachment '%s' binding type '%s' is not imported; keeping socket metadata",
            attachment_name,
            extension or "(none)",
        )
        imported_objects.append(
            _create_cdf_attachment_empty(
                attachment_name, armature, bones, collection, record
            )
        )

    # Make the imported character exportable out of the box: a .chr
    # node holding only the skeleton (a CryEngine .chr is a skeleton
    # file: bones + physical bones, one node; RC's skinning pass reads
    # vertex links of the FIRST mesh node only, so skinned meshes in
    # the same group corrupt its vertex/link counts on recompile),
    # plus one .skin node per skinned mesh so parts export individually.
    # Attachment empties/sockets stay out of the fileType groups.
    skinned = [o for o in imported_objects if o is not None and o.type == "MESH"]
    model_name = chr_path.stem
    _register_export_node(model_name, "chr", [armature])
    for mesh_object in skinned:
        _register_export_node(
            mesh_object.name.rsplit("_Mesh", 1)[0]
            if mesh_object.name.endswith("_Mesh")
            else mesh_object.name,
            "skin",
            [armature, mesh_object],
        )
    bpy.context.view_layer.objects.active = armature
    armature.select_set(True)
    LOGGER.info(
        "Import completed successfully: %d bones, %d attachments",
        len(bones),
        len(imported_objects),
    )
    return armature, imported_objects


def _create_cgf_attachment(path, attachment_name, armature, collection, materials=()):
    """Create ordinary CGF attachments inside a CDF without requiring compiled bones."""
    mesh_entries, _material_reference = _read_cgf(path, include_normals=True)
    outputs = []
    for node_name, mesh_content, world_matrix in mesh_entries:
        vertices, faces, uvs, face_material_ids, source_normals = mesh_content
        skin_data = (
            vertices,
            faces,
            [[] for _ in vertices],
            [],
            uvs,
            face_material_ids,
            "",
            source_normals,
        )
        output_name = (
            attachment_name
            if len(mesh_entries) == 1
            else f"{attachment_name}_{node_name}"
        )
        mesh_object = _create_skin_mesh(
            path,
            output_name,
            armature,
            [],
            collection,
            skin_data,
            materials,
        )
        mesh_object.matrix_world = world_matrix
        outputs.append(mesh_object)
    return outputs


def _apply_vertex_normals(mesh_data, source_normals):
    """Apply one finite, normalized CryEngine normal per mesh vertex."""
    if source_normals is None or len(source_normals) != len(mesh_data.vertices):
        return
    normals = []
    for value in source_normals:
        try:
            normal = Vector(value)
        except (TypeError, ValueError) as normal_error:
            LOGGER.warning(
                "Skipping source normals: invalid normal %r (%s)",
                value,
                normal_error,
            )
            return
        if not all(math.isfinite(component) for component in normal):
            return
        if normal.length < 1e-8:
            return
        normal.normalize()
        normals.append(normal)
    mesh_data.normals_split_custom_set_from_vertices(normals)
    mesh_data.update()


MISSING_WEIGHT_BONE_POLICY = "renormalize"  # "renormalize", "reject" or "remap"


def skeleton_candidates_for_skin(skin_path, asset_root=None):
    """Public wrapper: skeleton files a skin may bind to, best first."""
    return _skeleton_candidates_for_skin(skin_path, asset_root)


def _skeleton_candidates_for_skin(skin_path, asset_root=None):
    """List skeleton files a skin may bind to, most specific first.

    Includes the generic skeletons shipped with the game
    (``skeleton_<name>_generic.chr`` and ``skeleton_generic.chr``) in the
    skin folder and under the asset root, so a skin without its own
    ``.chr`` can still bind to the shared rig instead of failing.
    """
    candidates = []
    seen = set()

    def _add(candidate):
        normalized = candidate.expanduser().resolve()
        key = str(normalized)
        if key not in seen:
            seen.add(key)
            candidates.append(normalized)

    stem = skin_path.stem
    lod_match = re.match(r"^(.*?)_LOD\d+$", stem, flags=re.IGNORECASE)
    base_stem = lod_match.group(1) if lod_match else stem
    for name in (f"{stem}.chr", f"{base_stem}.chr"):
        _add(skin_path.with_name(name))
    roots = [skin_path.parent]
    if asset_root:
        roots.append(Path(asset_root).expanduser().resolve())
    for root in roots:
        for candidate in sorted(root.glob("skeleton_*_generic.chr")):
            _add(candidate)
        _add(root / "skeleton_generic.chr")
    return candidates


def _normalized_bone_key(name):
    """Match bone names across `_`, `__`, spaces, case and `.001` suffixes."""
    name = re.sub(r"\.\d+$", "", name.casefold())
    name = name.replace("__", "_").replace("_", " ")
    return " ".join(name.split())


def _match_rig_bone(name, rig_group_by_name):
    index = rig_group_by_name.get(name.casefold())
    if index is not None:
        return index
    normalized = _normalized_bone_key(name)
    for candidate, candidate_index in rig_group_by_name.items():
        if _normalized_bone_key(candidate) == normalized:
            return candidate_index
    return None


def _remap_missing_bone(name, rig_bone_names):
    """Pick the closest rig bone for a skin bone the skeleton lacks.

    Scores rig bones by shared normalized name tokens (a token must be
    at least 3 chars); the best score wins, ties keep rig order. Returns
    None when no rig bone shares any token, so the caller renormalizes.
    """
    wanted = {token for token in _normalized_bone_key(name).split() if len(token) >= 3}
    if not wanted:
        return None
    best_index = None
    best_score = 0
    for index, candidate in enumerate(rig_bone_names):
        tokens = {
            token
            for token in _normalized_bone_key(candidate).split()
            if len(token) >= 3
        }
        score = len(wanted & tokens)
        if score > best_score:
            best_score = score
            best_index = index
    return best_index


def _create_skin_mesh(
    path,
    attachment_name,
    armature,
    bone_names,
    collection,
    skin_data,
    materials=(),
    missing_bone_policy=None,
):
    policy = missing_bone_policy or MISSING_WEIGHT_BONE_POLICY
    LOGGER.info("Creating skin attachment '%s' from %s", attachment_name, path)
    (vertices, faces, influences, skin_bone_names, skin_uvs, face_material_ids, _) = (
        skin_data[:7]
    )
    source_normals = skin_data[7] if len(skin_data) > 7 else None
    rig_group_by_name = {
        name.casefold(): index for index, name in enumerate(bone_names)
    }
    used_skin_bones = {
        skin_bone
        for vertex_weights in influences
        for skin_bone, weight in vertex_weights
        if weight > 0
    }
    skin_to_rig = []
    dropped_weighted_bones = set()
    for skin_index, name in enumerate(skin_bone_names):
        index = _match_rig_bone(name, rig_group_by_name)
        if index is None and skin_index in used_skin_bones:
            if policy == "reject":
                LOGGER.error(
                    "Weighted skin bone '%s' is missing from skeleton '%s'",
                    name,
                    armature.name,
                )
                raise RuntimeError(
                    f"Skin '{path}' has weighted bone '{name}' missing from "
                    f"skeleton '{armature.name}'"
                )
            if policy == "remap":
                remapped = _remap_missing_bone(name, bone_names)
                if remapped is not None:
                    LOGGER.warning(
                        "Remapping weighted skin bone '%s' missing from "
                        "skeleton '%s' to rig bone '%s'",
                        name,
                        armature.name,
                        bone_names[remapped],
                    )
                    skin_to_rig.append(remapped)
                    continue
            LOGGER.warning(
                "Dropping weighted skin bone '%s' missing from skeleton '%s'",
                name,
                armature.name,
            )
            dropped_weighted_bones.add(name)
        if index is None:
            LOGGER.info(
                "Ignoring unused skin bone '%s'; it is not present in skeleton '%s'",
                name,
                armature.name,
            )
        skin_to_rig.append(index)

    mesh_data = bpy.data.meshes.new(path.stem + "_Mesh")
    mesh_data.from_pydata(vertices, [], faces)
    mesh_data.update()
    # Keep only material slots this mesh actually faces: compiled skins
    # carry one MTL with many sub-materials, but each .skin file uses
    # just one (or a few). Attaching all of them puts e.g. collar/glow
    # slots on the body mesh, where users then edit the wrong material.
    used_ids = sorted({mid for mid in face_material_ids if 0 <= mid < len(materials)})
    # Faces with an id that has no MTL match (compiled subsets named
    # 'Material #<n>', e.g. nanosuit helmet id 8 under the visor)
    # must not fall to slot 0 (hands_fp white): give them the nearest
    # valid id so no polygon is left material-less (white).
    nearest_valid = {}
    for mid in {m for m in face_material_ids if not (0 <= m < len(materials))}:
        if not used_ids:
            break
        nearest_valid[mid] = min(used_ids, key=lambda u: (abs(u - mid), u))
    if nearest_valid:
        face_material_ids = [nearest_valid.get(m, m) for m in face_material_ids]
        used_ids = sorted({m for m in face_material_ids if 0 <= m < len(materials)})
        LOGGER.warning(
            "Skin '%s': face material id(s) %s have no MTL match; "
            "assigned nearest valid material(s) %s (no white faces)",
            path,
            sorted(nearest_valid),
            sorted(set(nearest_valid.values())),
        )
    if used_ids and len(used_ids) < len(materials):
        remap = {old: new for new, old in enumerate(used_ids)}
        face_material_ids = [remap.get(mid, 0) for mid in face_material_ids]
        for old_index in used_ids:
            mesh_data.materials.append(materials[old_index])
    else:
        for material in materials:
            mesh_data.materials.append(material)
    if skin_uvs is not None:
        uv_layer = mesh_data.uv_layers.new(name="UVMap")
        for polygon, face in zip(mesh_data.polygons, faces):
            for loop_index, vertex_index in zip(polygon.loop_indices, face):
                u, v = skin_uvs[vertex_index]
                # CryEngine stores texture coordinates with a top-left
                # origin; Blender uses a bottom-left origin.
                uv_layer.data[loop_index].uv = (u, 1.0 - v)
    for polygon, material_id in zip(mesh_data.polygons, face_material_ids):
        polygon.use_smooth = True
        if materials and 0 <= material_id < len(materials):
            polygon.material_index = material_id
        elif materials and material_id != 0:
            LOGGER.warning(
                "Skin '%s' references material slot %d, but its MTL has %d "
                "material(s); using slot 0",
                path,
                material_id,
                len(materials),
            )
            polygon.material_index = 0
    _apply_vertex_normals(mesh_data, source_normals)
    mesh_object = bpy.data.objects.new(attachment_name, mesh_data)
    collection.objects.link(mesh_object)

    groups = [mesh_object.vertex_groups.new(name=name) for name in bone_names]

    for vertex_index, vertex_weights_raw in enumerate(influences):
        vertex_weights = []
        dropped_here = False
        for skin_bone, weight in vertex_weights_raw:
            if weight <= 0:
                continue
            if skin_bone >= len(skin_to_rig):
                raise RuntimeError(
                    f"Skin '{path}' references missing bone index {skin_bone}"
                )
            rig_index = skin_to_rig[skin_bone]
            if rig_index is None:
                dropped_here = True
                continue
            vertex_weights.append((rig_index, weight))
        total = sum(weight for _, weight in vertex_weights)
        for rig_index, weight in vertex_weights:
            if dropped_here and total > 0:
                weight /= total
            groups[rig_index].add([vertex_index], weight, "REPLACE")

    if dropped_weighted_bones:
        LOGGER.warning(
            "Skin '%s': renormalized weights after dropping %d missing bone(s): %s",
            path,
            len(dropped_weighted_bones),
            ", ".join(sorted(dropped_weighted_bones)),
        )

    modifier = mesh_object.modifiers.new("CryEngine Armature", "ARMATURE")
    modifier.object = armature
    mesh_object.parent = armature
    mesh_object.matrix_parent_inverse = armature.matrix_world.inverted()
    LOGGER.info(
        "Created mesh '%s' with %d vertex groups", mesh_object.name, len(groups)
    )
    return mesh_object


def _read_cgf_0745_from_chunks(chunks, path):
    """Reads CryEngine render-mesh `MESH_CHUNK_DESC_0745` into skin data."""
    mesh_entries = chunks.get(CHUNK_MESH, [])
    mesh_entry = None
    for entry in mesh_entries:
        _payload, _endian, _chunk_id, version = entry
        if version in (0x744, 0x745):
            mesh_entry = entry
            break
    if mesh_entry is None:
        raise RuntimeError(f"No supported render mesh chunk in '{path}'")

    data, endian, _chunk_id, _version = mesh_entry
    path_display = str(path)
    if len(data) < 20:
        raise RuntimeError(f"Truncated render mesh header in '{path_display}'")

    flags1, _flags2, n_verts, n_tverts, n_faces, _vert_anim_id = struct.unpack_from(
        endian + "2B2x4i", data, 0
    )
    if n_verts <= 0 or n_faces <= 0:
        raise RuntimeError(f"Render mesh has no vertices/faces in '{path_display}'")
    if n_tverts not in (0, n_verts):
        raise RuntimeError(
            f"Render mesh UV count does not match vertex count in '{path_display}'"
        )

    pos = 20
    vertices = []
    source_normals = []
    scale = BLENDER_UNITS_PER_CRYENGINE_METER
    for _ in range(n_verts):
        if pos + 24 > len(data):
            raise RuntimeError(f"Truncated render mesh vertices in '{path_display}'")
        px, py, pz, nx, ny, nz = struct.unpack_from(endian + "6f", data, pos)
        pos += 24
        vertices.append((px * scale, py * scale, pz * scale))
        source_normals.append((nx, ny, nz))

    faces = []
    face_material_ids = []
    for _ in range(n_faces):
        if pos + 16 > len(data):
            raise RuntimeError(f"Truncated render mesh faces in '{path_display}'")
        v0, v1, v2, material_id = struct.unpack_from(endian + "4i", data, pos)
        pos += 16
        if any(index < 0 or index >= n_verts for index in (v0, v1, v2)):
            raise RuntimeError(
                f"Render mesh face index out of bounds in '{path_display}'"
            )
        faces.append((v0, v1, v2))
        face_material_ids.append(material_id)

    topology_len = n_verts * 4
    if pos + topology_len > len(data):
        raise RuntimeError(f"Truncated render mesh topology ids in '{path_display}'")
    pos += topology_len

    skin_uvs = None
    if n_tverts:
        uv_len = n_tverts * 8
        if pos + uv_len > len(data):
            raise RuntimeError(f"Truncated render mesh UVs in '{path_display}'")
        skin_uvs = [
            struct.unpack_from(endian + "2f", data, pos + index * 8)
            for index in range(n_tverts)
        ]
        pos += uv_len

    influences = [[] for _ in range(n_verts)]
    if flags1 & 0x01:
        for vertex_index in range(n_verts):
            if pos + 4 > len(data):
                raise RuntimeError(
                    f"Truncated render mesh bone links in '{path_display}'"
                )
            (num_links,) = struct.unpack_from(endian + "i", data, pos)
            pos += 4
            if num_links < 0:
                raise RuntimeError(f"Invalid bone link count in '{path_display}'")
            for _ in range(num_links):
                if pos + 20 > len(data):
                    raise RuntimeError(f"Truncated bone links in '{path_display}'")
                bone_id, _off_x, _off_y, _off_z, blending = struct.unpack_from(
                    endian + "i3ff", data, pos
                )
                pos += 20
                if bone_id >= 0 and blending > 0.0:
                    influences[vertex_index].append((bone_id, blending))

    material_name = _compiled_material_name(chunks)
    return {
        "vertices": vertices,
        "faces": faces,
        "influences": influences,
        "skin_uvs": skin_uvs,
        "face_material_ids": face_material_ids,
        "material_name": material_name,
        "source_normals": source_normals,
    }


def _find_skeleton_for_skin(skin_path, asset_root=None):
    """Finds a sibling `.chr`; `X_LODn.skin` can reuse `X.chr`."""

    for candidate in _skeleton_candidates_for_skin(skin_path, asset_root):
        # The skin's own .chr wins; generic skeletons are fallbacks.
        if candidate.is_file():
            return candidate
    return None


def _read_skin(path):
    LOGGER.info("Reading compiled skin: %s", path)
    chunks = _chunk_dict(path)
    chunk_index = _cgf_chunk_index(chunks)
    skin_bones = _read_bones(path)
    vertex_payload, vertex_endian = _single_chunk(
        chunks, CHUNK_COMPILED_SKIN_VERTICES, path, "compiled skin vertices"
    )
    face_payload, face_endian = _single_chunk(
        chunks, CHUNK_COMPILED_FACES, path, "compiled faces"
    )

    vertex_data = vertex_payload[COMPILED_SKIN_VERTEX_HEADER_SIZE:]
    if not vertex_data or len(vertex_data) % COMPILED_SKIN_VERTEX_SIZE:
        raise RuntimeError(f"Unexpected compiled skin-vertex size in '{path}'")
    material_name = _compiled_material_name(chunks)
    vertices, influences = [], []
    count = len(vertex_data) // COMPILED_SKIN_VERTEX_SIZE
    for index in range(count):
        record = vertex_data[
            index * COMPILED_SKIN_VERTEX_SIZE : (index + 1) * COMPILED_SKIN_VERTEX_SIZE
        ]
        position = struct.unpack_from(vertex_endian + "3f", record, 12)
        bone_ids = struct.unpack_from(vertex_endian + "4H", record, 36)
        weights = struct.unpack_from(vertex_endian + "4f", record, 44)
        if not all(math.isfinite(value) for value in position + weights):
            raise RuntimeError(f"Invalid vertex data in '{path}'")
        vertices.append(
            tuple(value * BLENDER_UNITS_PER_CRYENGINE_METER for value in position)
        )
        influences.append(tuple(zip(bone_ids, weights)))

    remainder = len(face_payload) % 6
    if remainder:
        padding = face_payload[-remainder:]
        if remainder > 3 or any(padding):
            raise RuntimeError(f"Unexpected compiled face size in '{path}'")
        face_payload = face_payload[:-remainder]
    faces = [
        struct.unpack_from(face_endian + "3H", face_payload, offset)
        for offset in range(0, len(face_payload), 6)
    ]
    if any(index >= count for face in faces for index in face):
        raise RuntimeError(f"Skin face index is out of bounds in '{path}'")

    skin_uvs = None
    face_material_ids = [0] * len(faces)
    source_normals = None
    mesh_entries = chunks.get(CHUNK_MESH, [])
    if mesh_entries:
        mesh_payload, mesh_endian, mesh_chunk_id, mesh_version = mesh_entries[0]
        if mesh_version not in (0x0800, 0x0801):
            raise RuntimeError(
                f"Unsupported skin mesh version 0x{mesh_version:x} in '{path}'"
            )
        if len(mesh_payload) < struct.calcsize(mesh_endian + "7i16i"):
            raise RuntimeError(f"Truncated skin mesh chunk {mesh_chunk_id} in '{path}'")
        mesh_values = struct.unpack_from(mesh_endian + "7i16i", mesh_payload)
        external_vertex_count = mesh_values[2]
        external_index_count = mesh_values[3]
        subset_count = mesh_values[4]
        subset_chunk_id = mesh_values[5]
        stream_chunk_ids = mesh_values[7:23]

        _, _, position_count, position_size = _read_cgf_stream(
            chunks, stream_chunk_ids[0], path, CGF_STREAM_POSITIONS, chunk_index
        )
        if position_count != external_vertex_count or position_size not in (8, 12):
            raise RuntimeError(
                f"Unsupported position stream in skin mesh chunk {mesh_chunk_id} of '{path}'"
            )

        index_data, index_endian, actual_index_count, index_size = _read_cgf_stream(
            chunks,
            stream_chunk_ids[CGF_STREAM_INDICES],
            path,
            CGF_STREAM_INDICES,
            chunk_index,
        )
        if (
            actual_index_count != external_index_count
            or actual_index_count % 3
            or index_size not in (2, 4)
        ):
            raise RuntimeError(
                f"Unsupported index stream in skin mesh chunk {mesh_chunk_id} of '{path}'"
            )
        index_format = "H" if index_size == 2 else "I"
        external_indices = struct.unpack(
            index_endian + str(actual_index_count) + index_format, index_data
        )
        if any(index >= external_vertex_count for index in external_indices):
            raise RuntimeError(f"Skin mesh index is out of bounds in '{path}'")
        external_faces = [
            tuple(external_indices[index : index + 3])
            for index in range(0, actual_index_count, 3)
        ]

        ext_to_int_payload, ext_to_int_endian = _single_chunk(
            chunks,
            CHUNK_COMPILED_EXT2INT_MAP,
            path,
            "compiled external-to-internal vertex map",
        )
        if len(ext_to_int_payload) != external_vertex_count * 2:
            raise RuntimeError(
                "External-to-internal vertex map does not match mesh vertex "
                f"count in '{path}'"
            )
        ext_to_int = struct.unpack(
            ext_to_int_endian + str(external_vertex_count) + "H", ext_to_int_payload
        )
        if any(index >= count for index in ext_to_int):
            raise RuntimeError(
                "Skin external-to-internal map references an invalid vertex "
                f"in '{path}'"
            )
        external_vertices = [vertices[index] for index in ext_to_int]
        external_influences = [influences[index] for index in ext_to_int]

        normals_stream_id = stream_chunk_ids[CGF_STREAM_NORMALS]
        if normals_stream_id > 0:
            (
                normals_data,
                normals_endian,
                normals_count,
                normals_size,
            ) = _read_cgf_stream(
                chunks,
                normals_stream_id,
                path,
                CGF_STREAM_NORMALS,
                chunk_index,
            )
            if normals_size == 12:
                raw_normals = [
                    struct.unpack_from(normals_endian + "3f", normals_data, index * 12)
                    for index in range(normals_count)
                ]
                if normals_count == external_vertex_count:
                    source_normals = raw_normals
                elif normals_count == len(vertices):
                    source_normals = [
                        raw_normals[internal_index] for internal_index in ext_to_int
                    ]
            if source_normals is None:
                LOGGER.warning(
                    "Skin '%s': unsupported or incomplete normals stream "
                    "(count=%d, size=%d); recalculating normals",
                    path.name,
                    normals_count,
                    normals_size,
                )

        if stream_chunk_ids[2] > 0:
            uv_data, uv_endian, uv_count, uv_size = _read_cgf_stream(
                chunks,
                stream_chunk_ids[CGF_STREAM_TEXCOORDS],
                path,
                CGF_STREAM_TEXCOORDS,
                chunk_index,
            )
            if uv_count != external_vertex_count or uv_size not in (4, 8):
                raise RuntimeError(
                    f"Unsupported texcoord stream in skin mesh chunk {mesh_chunk_id} of '{path}'"
                )
            uv_format = "2f" if uv_size == 8 else "2e"
            skin_uvs = [
                struct.unpack_from(uv_endian + uv_format, uv_data, index * uv_size)
                for index in range(uv_count)
            ]

        if subset_chunk_id > 0:
            subset_payload, subset_endian, _, subset_version = _cgf_chunk_by_id(
                chunks,
                subset_chunk_id,
                CHUNK_MESH_SUBSETS,
                path,
                "mesh subset",
                chunk_index,
            )
            if subset_version != 0x0800 or len(subset_payload) < 16:
                raise RuntimeError(
                    f"Unsupported or truncated skin mesh-subset chunk in '{path}'"
                )
            _, actual_subset_count = struct.unpack_from(
                subset_endian + "2i", subset_payload
            )
            if actual_subset_count != subset_count:
                raise RuntimeError(
                    f"Skin mesh subset count does not match its header in '{path}'"
                )
            face_material_ids = [0] * len(external_faces)
            for subset_index in range(actual_subset_count):
                offset = 16 + subset_index * 36
                if offset + 36 > len(subset_payload):
                    raise RuntimeError(f"Truncated skin mesh-subset data in '{path}'")
                first_index, subset_indices, _, _, material_id = struct.unpack_from(
                    subset_endian + "5i", subset_payload, offset
                )
                if (
                    first_index < 0
                    or subset_indices < 0
                    or first_index + subset_indices > external_index_count
                    or first_index % 3
                    or subset_indices % 3
                ):
                    raise RuntimeError(
                        f"Invalid index range in skin mesh subset {subset_index} of '{path}'"
                    )
                first_face = first_index // 3
                end_face = (first_index + subset_indices) // 3
                face_material_ids[first_face:end_face] = [material_id] * (
                    end_face - first_face
                )

        vertices = external_vertices
        faces = external_faces
        influences = external_influences
        LOGGER.info(
            "Skin '%s': mapped %d render vertices to compiled skin positions "
            "and found %d UVs",
            path.name,
            len(vertices),
            len(skin_uvs) if skin_uvs else 0,
        )
    else:
        LOGGER.warning(
            "Skin '%s' has no compiled render mesh; texture UVs and material "
            "subsets are unavailable",
            path.name,
        )

    skin_bone_names = [bone["name"] for bone in skin_bones]
    LOGGER.info(
        "Skin '%s': %d vertices, %d triangles, %d skin bones, %d material subset(s)",
        path.name,
        len(vertices),
        len(faces),
        len(skin_bone_names),
        max(face_material_ids, default=-1) + 1,
    )
    LOGGER.debug("Skin bone table: %s", ", ".join(skin_bone_names))
    return (
        vertices,
        faces,
        influences,
        skin_bone_names,
        skin_uvs,
        face_material_ids,
        material_name,
        source_normals,
    )


def _single_chunk(chunks, chunk_type, path, description):
    matches = chunks.get(chunk_type, [])
    if not matches:
        raise RuntimeError(
            f"'{path}' has no {description} chunk; mesh data may be stripped or the format "
            "may be unsupported"
        )
    return matches[0][:2]


def _read_bones(path):
    LOGGER.info("Reading compiled bones: %s", path)
    chunks = _chunk_dict(path)
    payload, endian = _single_chunk(
        chunks, CHUNK_COMPILED_BONES, path, "compiled bones"
    )
    if len(payload) < COMPILED_BONE_HEADER_SIZE:
        raise RuntimeError(f"Truncated compiled-bone chunk in '{path}'")
    bone_data = payload[COMPILED_BONE_HEADER_SIZE:]
    if not bone_data or len(bone_data) % COMPILED_BONE_SIZE:
        raise RuntimeError(f"Unexpected compiled-bone record size in '{path}'")

    bones = []
    count = len(bone_data) // COMPILED_BONE_SIZE
    for index in range(count):
        record = bone_data[
            index * COMPILED_BONE_SIZE : (index + 1) * COMPILED_BONE_SIZE
        ]
        name = record[312:568].split(b"\0", 1)[0].decode("utf-8", errors="replace")
        parent_offset = struct.unpack_from(endian + "i", record, 572)[0]
        parent_index = index + parent_offset if parent_offset else -1
        if (
            not name
            or parent_index < -1
            or parent_index >= count
            or parent_index == index
        ):
            raise RuntimeError(f"Invalid compiled bone {index} in '{path}'")
        transform = struct.unpack_from(endian + "12f", record, 264)
        bones.append({"name": name, "parent": parent_index, "matrix": transform})
        LOGGER.debug(
            "Bone %d: name='%s' parent=%d bind_translation=(%.6g, %.6g, %.6g)",
            index,
            name,
            parent_index,
            transform[3],
            transform[7],
            transform[11],
        )

    for index, bone in enumerate(bones):
        parent_index = bone["parent"]
        visited = {index}
        while parent_index >= 0:
            if parent_index in visited:
                raise RuntimeError(f"Bone hierarchy cycle in '{path}'")
            visited.add(parent_index)
            parent_index = bones[parent_index]["parent"]
    LOGGER.info("Read %d bones from %s", len(bones), path.name)
    return bones


def _resolve_asset(reference, cdf_dir, asset_root):
    if not isinstance(reference, str) or not reference.strip():
        raise FileNotFoundError(f"CDF reference is empty (in '{cdf_dir}').")
    if any(ord(character) < 32 for character in reference):
        raise FileNotFoundError(
            f"CDF reference contains control characters (in '{cdf_dir}')."
        )
    reference_path = Path(reference.replace("\\", "/")).expanduser()
    current_dir = Path.cwd()
    roots = [cdf_dir]
    if asset_root is not None:
        roots.append(asset_root)
    roots.append(current_dir)
    roots.extend(cdf_dir.parents)
    roots.extend(current_dir.parents)

    candidates = (
        [reference_path]
        if reference_path.is_absolute()
        else [root / reference_path for root in roots]
    )
    if (
        not reference_path.is_absolute()
        and reference_path.parts
        and reference_path.parts[0].casefold() == "objects"
    ):
        candidates.extend(root / "objects" / reference_path for root in roots)
        candidates.extend(
            root / Path(*reference_path.parts[offset:])
            for root in roots
            for offset in range(1, len(reference_path.parts))
        )
    LOGGER.debug("Resolving CDF asset '%s'", reference)
    for candidate in candidates:
        LOGGER.debug("  Checking: %s", candidate)
        if candidate.is_file():
            resolved = candidate.resolve()
            LOGGER.info("Resolved '%s' to '%s'", reference, resolved)
            return resolved
    unique_candidates = list(dict.fromkeys(str(candidate) for candidate in candidates))
    shown = ", ".join(unique_candidates[:10])
    if len(unique_candidates) > 10:
        shown += f", ... (+{len(unique_candidates) - 10} more)"
    raise FileNotFoundError(
        f"CDF reference '{reference}' was not found from root '{cdf_dir}'. "
        f"Checked {len(unique_candidates)} path(s): {shown}"
    )


def build_bone_orientations(bones):
    """Derive Blender bone axes/lengths from CryEngine compiled bones."""
    orientation_data = {}
    matrices = []
    heads = []
    children = [[] for _ in bones]
    for index, bone in enumerate(bones):
        values = bone["matrix"]
        matrix = [values[row * 4 : (row + 1) * 4] for row in range(3)]
        matrices.append(matrix)
        heads.append(
            Vector((matrix[0][3], matrix[1][3], matrix[2][3]))
            * BLENDER_UNITS_PER_CRYENGINE_METER
        )
    for index, bone in enumerate(bones):
        if bone["parent"] >= 0:
            children[bone["parent"]].append(index)

    helper_tokens = (
        "aim",
        "target",
        "ik",
        "blend",
        "camera",
        "look",
        "hud",
        "plane",
        "weight",
        "fix",
    )
    for index, bone in enumerate(bones):
        matrix = matrices[index]
        cry_bone_axis = Vector((matrix[0][0], matrix[1][0], matrix[2][0]))
        if cry_bone_axis.length < 1e-5:
            cry_bone_axis = Vector((0.0, 0.0, 1.0))
        else:
            cry_bone_axis.normalize()

        best_child = None
        best_alignment = 0.25
        for child_index in children[index]:
            child_name = bones[child_index]["name"].casefold()
            if any(token in child_name for token in helper_tokens):
                continue
            direction = heads[child_index] - heads[index]
            if direction.length < 1e-5:
                continue
            alignment = cry_bone_axis.dot(direction.normalized())
            if alignment > best_alignment:
                best_alignment = alignment
                best_child = child_index

        if best_child is not None:
            tail_axis = (heads[best_child] - heads[index]).normalized()
            bone_length = (heads[best_child] - heads[index]).length
        else:
            parent_index = bone["parent"]
            bone_length = 0.05
            if parent_index >= 0:
                bone_length = max((heads[index] - heads[parent_index]).length, 0.01)
            tail_axis = cry_bone_axis

        local_z = Vector((matrix[0][2], matrix[1][2], matrix[2][2]))
        local_z -= tail_axis * local_z.dot(tail_axis)
        if local_z.length > 1e-5:
            local_z.normalize()
        orientation_data[bone["name"]] = {
            "axis": tuple(tail_axis),
            "z": tuple(local_z),
            "length": bone_length,
        }
    return orientation_data


def _read_chrparams_metadata(chrparams_path):
    """Parse IK (LimbIK + ADIK), Lod JointLists and AnimationList directives.

    Returns a dict with `limb_ik`, `adik_targets`, `joint_levels`,
    `includes`, `anim_events` and `tracks_databases`. A missing or
    broken file yields the empty dict: chrparams is metadata, the
    skeleton itself never depends on it.
    """
    result = {
        "limb_ik": [],
        "adik_targets": [],
        "joint_levels": [],
        "includes": [],
        "anim_events": "",
        "tracks_databases": [],
    }
    if not chrparams_path:
        return result
    try:
        root = ET.parse(str(chrparams_path)).getroot()
    except (ET.ParseError, OSError) as error:
        LOGGER.warning(
            "Could not parse chrparams %s: %s; importing without IK/LOD metadata",
            chrparams_path,
            error,
        )
        return result

    for entry in root.iter("IK"):
        end_effector = (entry.get("EndEffector") or "").strip()
        handle = (entry.get("Handle") or "").strip()
        ik_root = (entry.get("Root") or "").strip()
        solver = (entry.get("Solver") or "2BIK").strip() or "2BIK"
        if end_effector and handle and ik_root:
            result["limb_ik"].append(
                {
                    "EndEffector": end_effector,
                    "Handle": handle,
                    "Root": ik_root,
                    "Solver": solver,
                }
            )

    for entry in root.iter("ADIKTarget"):
        handle = (entry.get("Handle") or "").strip()
        target = (entry.get("Target") or "").strip()
        weight = (entry.get("Weight") or "").strip()
        if handle and target and weight:
            result["adik_targets"].append(
                {"Handle": handle, "Target": target, "Weight": weight}
            )

    for joint_list in root.iter("JointList"):
        try:
            level = int(joint_list.get("level") or 0)
        except (TypeError, ValueError):
            continue
        names = []
        for joint in joint_list.findall("Joint"):
            name = (joint.get("name") or "").strip()
            if name:
                names.append(name)
        if names:
            result["joint_levels"].append((level, names))

    for anim in root.iter("Animation"):
        name = (anim.get("name") or "").strip()
        path = (anim.get("path") or "").strip()
        if not path:
            continue
        if name == "$Include":
            result["includes"].append(path)
        elif name == "$AnimEventDatabase":
            result["anim_events"] = path
        elif name == "$TracksDatabase":
            result["tracks_databases"].append(path)

    LOGGER.info(
        "chrparams %s: %d limb IK, %d ADIK targets, %d lod joint lists",
        chrparams_path,
        len(result["limb_ik"]),
        len(result["adik_targets"]),
        len(result["joint_levels"]),
    )
    return result


def _apply_chrparams_metadata(armature, chrparams_path):
    """Stash parsed chrparams sections on the armature for re-export."""
    metadata = _read_chrparams_metadata(chrparams_path)
    if not any(metadata.values()):
        return metadata
    try:
        armature["bcry_chrparams_json"] = json.dumps(metadata)
    except (TypeError, ValueError) as error:
        LOGGER.warning(
            "Could not stash chrparams metadata on %s: %s", armature.name, error
        )
    return metadata


def _create_armature(chr_path, bones, collection):
    LOGGER.info(
        "Creating Blender armature '%s' (%d bones)",
        chr_path.stem + "_Armature",
        len(bones),
    )
    data = bpy.data.armatures.new(chr_path.stem + "_Armature")
    armature = bpy.data.objects.new(chr_path.stem + "_Armature", data)
    collection.objects.link(armature)

    bpy.ops.object.select_all(action="DESELECT")
    bpy.context.view_layer.objects.active = armature
    armature.select_set(True)
    bpy.ops.object.mode_set(mode="EDIT")

    orientation_data = build_bone_orientations(bones)
    edit_bones = []
    for bone in bones:
        values = bone["matrix"]
        matrix = [values[row * 4 : (row + 1) * 4] for row in range(3)]
        edit_bone = data.edit_bones.new(bone["name"])
        position = Vector((matrix[0][3], matrix[1][3], matrix[2][3]))
        edit_bone.head = position * BLENDER_UNITS_PER_CRYENGINE_METER
        edit_bones.append(edit_bone)

    for index, edit_bone in enumerate(edit_bones):
        info = orientation_data[bones[index]["name"]]
        axis = Vector(info["axis"])
        z_axis = Vector(info["z"])
        length = float(info["length"])
        edit_bone.tail = edit_bone.head + axis * length
        if z_axis.length > 1e-5:
            edit_bone.align_roll(z_axis)
        if bones[index]["parent"] >= 0:
            edit_bone.parent = edit_bones[bones[index]["parent"]]

    bpy.ops.object.mode_set(mode="OBJECT")
    armature.select_set(False)
    armature["bcry_bone_orientations"] = json.dumps(orientation_data)
    armature["bcry_source_chr"] = str(chr_path)
    _apply_chrparams_metadata(armature, chr_path.with_suffix(".chrparams"))
    return armature, [bone["name"] for bone in bones]


def _read_cdf_attachment_records(cdf_path):
    """Read CDF model plus full CryEngine attachment metadata."""
    LOGGER.info("Parsing CDF: %s", cdf_path)
    try:
        root = ET.parse(str(cdf_path)).getroot()
    except (ET.ParseError, OSError) as exc:
        LOGGER.exception("Unable to parse CDF XML")
        raise RuntimeError(f"Could not read CDF '{cdf_path}': {exc}") from exc

    model = root.find("./Model")
    model_file = model.get("File") if model is not None else None
    if not model_file or not model_file.strip():
        raise RuntimeError(f"CDF has no Model File reference: {cdf_path}")
    model_reference = model_file.strip()

    records = []
    attachment_list = root.find("./AttachmentList")
    if attachment_list is not None:
        for attachment in attachment_list.findall("./Attachment"):
            raw = dict(attachment.attrib)
            binding = raw.get("Binding", "").strip()
            attachment_type = raw.get("Type", "CA_BONE").strip()
            if attachment_type not in CDF_ATTACHMENT_TYPES:
                attachment_type = "CA_INVALID"
            position, _ = _parse_cdf_vector(raw.get("Position"), 3, (0.0, 0.0, 0.0))
            rotation, _ = _parse_cdf_vector(
                raw.get("Rotation"), 4, (1.0, 0.0, 0.0, 0.0)
            )
            rel_position, has_rel_position = _parse_cdf_vector(
                raw.get("RelPosition"), 3, (0.0, 0.0, 0.0)
            )
            rel_rotation, has_rel_rotation = _parse_cdf_vector(
                raw.get("RelRotation"), 4, (1.0, 0.0, 0.0, 0.0)
            )
            material_lods = {
                f"MaterialLOD{index}": raw.get(f"MaterialLOD{index}", "").strip()
                for index in range(6)
            }
            records.append(
                {
                    "name": raw.get("AName", "Attachment").strip() or "Attachment",
                    "binding": binding,
                    "type": attachment_type,
                    "bone_name": raw.get("BoneName", "").strip(),
                    "position": position,
                    "rotation": rotation,
                    "rel_position": rel_position,
                    "rel_rotation": rel_rotation,
                    "has_rel_position": has_rel_position,
                    "has_rel_rotation": has_rel_rotation,
                    "flags": _parse_cdf_int(raw.get("Flags"), 0),
                    "material": raw.get("Material", "").strip(),
                    "material_lods": material_lods,
                    "sim_binding": raw.get("simBinding", "").strip(),
                    "proxy_params": raw.get("ProxyParams", "").strip(),
                    "proxy_purpose": raw.get("ProxyPurpose", "").strip(),
                    "raw": raw,
                }
            )
    LOGGER.info("CDF model reference: %s", model_reference)
    LOGGER.info("CDF attachments: %d", len(records))
    return model_reference, records


def _read_cdf(cdf_path):
    """Compatibility accessor returning model and (name, binding) pairs."""
    LOGGER.info("Parsing CDF: %s", cdf_path)
    try:
        root = ET.parse(str(cdf_path)).getroot()
    except (ET.ParseError, OSError) as exc:
        LOGGER.exception("Unable to parse CDF XML")
        raise RuntimeError(f"Could not read CDF '{cdf_path}': {exc}")

    model = root.find("./Model")
    if model is None or not model.get("File"):
        raise RuntimeError(f"CDF has no Model File reference: {cdf_path}")

    attachments = []
    attachment_list = root.find("./AttachmentList")
    if attachment_list is not None:
        for attachment in attachment_list.findall("./Attachment"):
            binding = attachment.get("Binding", "").strip()
            if binding:
                attachments.append((attachment.get("AName") or "Attachment", binding))

    model_reference = model.get("File").strip()
    LOGGER.info("CDF model reference: %s", model_reference)
    LOGGER.info("CDF skin attachments: %d", len(attachments))
    for attachment_name, binding in attachments:
        LOGGER.info("  Attachment '%s' binding: %s", attachment_name, binding)
    return model_reference, attachments


def import_skin(
    skin_file, asset_root=None, skeleton_override=None, missing_bone_policy=None
):
    """Import a standalone CryEngine .skin with skeleton, mesh and skinning."""

    skin_path = Path(skin_file).expanduser().resolve()
    if not skin_path.is_file():
        raise FileNotFoundError(f"SKIN file does not exist: {skin_path}")

    chunks = _chunk_dict(skin_path)
    has_compiled_skin = (
        CHUNK_COMPILED_BONES in chunks
        and CHUNK_COMPILED_SKIN_VERTICES in chunks
        and CHUNK_COMPILED_FACES in chunks
    )

    if has_compiled_skin:
        bones = _read_bones(skin_path)
        skin_data = _read_skin(skin_path)
    elif any(
        version in (0x744, 0x745)
        for entry in chunks.get(CHUNK_MESH, [])
        for version in [entry[3]]
    ):
        render_mesh = _read_cgf_0745_from_chunks(chunks, skin_path)

        if skeleton_override:
            skeleton_path = Path(skeleton_override).expanduser().resolve()
            if not skeleton_path.is_file():
                raise FileNotFoundError(
                    f"Selected skeleton does not exist: {skeleton_path}"
                )
        else:
            skeleton_path = _find_skeleton_for_skin(skin_path, asset_root)
        if skeleton_path is not None:
            bones = _read_bones(skeleton_path)
        else:
            max_bone_id = max(
                (
                    bone_id
                    for vertex in render_mesh["influences"]
                    for bone_id, _w in vertex
                ),
                default=-1,
            )
            identity = (
                1.0,
                0.0,
                0.0,
                0.0,
                0.0,
                1.0,
                0.0,
                0.0,
                0.0,
                0.0,
                1.0,
                0.0,
            )
            bones = [
                {"name": f"Bone{index}", "parent": -1, "matrix": identity}
                for index in range(max_bone_id + 1)
            ]

        skin_bone_names = [bone["name"] for bone in bones]
        skin_data = (
            render_mesh["vertices"],
            render_mesh["faces"],
            render_mesh["influences"],
            skin_bone_names,
            render_mesh["skin_uvs"],
            render_mesh["face_material_ids"],
            render_mesh["material_name"],
            render_mesh.get("source_normals"),
        )
    else:
        raise RuntimeError(
            f"'{skin_path}' has no supported skin chunks; mesh data may be stripped or "
            "the format may be unsupported"
        )

    collection = _create_collection(skin_path.stem)
    armature, bone_names = _create_armature(skin_path, bones, collection)

    material_name = skin_data[6]
    search_roots = [skin_path.parent]
    if asset_root:
        search_roots.append(Path(asset_root).expanduser().resolve())
    search_roots.extend(skin_path.parent.parents)

    mtl_path = _resolve_mtl_path(
        material_name,
        (skin_path.with_suffix(".mtl"),),
        search_roots,
    )
    materials = _create_blender_materials(mtl_path, search_roots) if mtl_path else []
    if materials:
        skin_data = _remap_skin_face_ids_by_name(
            skin_data, chunks, materials, skin_path
        )
    mesh = _create_skin_mesh(
        skin_path,
        skin_path.stem + "_Mesh",
        armature,
        bone_names,
        collection,
        skin_data,
        materials,
        missing_bone_policy=missing_bone_policy,
    )
    _register_export_node(skin_path.stem, "chr", [armature])
    _register_export_node(skin_path.stem, "skin", [armature, mesh])
    # The .skin above carries the mesh; no second .chr copy is needed
    # beyond the skeleton-only node registered here.

    bpy.context.view_layer.objects.active = armature
    armature.select_set(True)
    LOGGER.info("Imported SKIN '%s' with %d bones", skin_path.name, len(bones))
    return armature, [mesh]
