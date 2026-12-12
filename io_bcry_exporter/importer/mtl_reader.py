# SPDX-License-Identifier: GPL-3.0-or-later
# ------------------------------------------------------------------------------
# Name:        importer/mtl_reader.py
# Purpose:     Pure-Python .mtl material reader. Handles plain XML,
#              CryXmlB and pbxml via cry_xml.py. Returns the same
#              definition dicts the Blender importer already consumes.
#              No bpy import.
# ------------------------------------------------------------------------------

from __future__ import annotations

import logging
import math
import xml.etree.ElementTree as ET
from pathlib import Path

from . import cry_xml

LOGGER = logging.getLogger("bcry.mtl_reader")


def parse_mtl_float(value, default, name, *, minimum=None, maximum=None):
    """Parse finite numeric MTL fields without breaking the whole asset."""
    if value is None or value == "":
        return default
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        LOGGER.warning("Invalid MTL %s value %r; using %s", name, value, default)
        return default
    if not math.isfinite(number):
        LOGGER.warning("Non-finite MTL %s value %r; using %s", name, value, default)
        return default
    if minimum is not None:
        number = max(minimum, number)
    if maximum is not None:
        number = min(maximum, number)
    return number


def parse_mtl_color(value, default, context=""):
    label = f" for {context}" if context else ""
    if not value:
        return default
    try:
        components = tuple(float(component) for component in value.split(","))
    except ValueError:
        LOGGER.warning("Invalid material color value%s: %s", label, value)
        return default
    if len(components) != 3 or not all(math.isfinite(c) for c in components):
        LOGGER.warning("Invalid material color value%s: %s", label, value)
        return default
    return tuple(max(0.0, min(component, 1.0)) for component in components)


def definitions_from_root(root, stem):
    """Build material definition dicts from a parsed MTL root element."""
    if root.tag.casefold() == "material":
        materials = root.findall("./SubMaterials/Material")
        if not materials:
            materials = [root]
    else:
        materials = root.findall(".//Material")

    definitions = []
    for index, element in enumerate(materials):
        name = element.get("Name") or f"{stem}_Material_{index}"
        textures = []
        texture_mods = {}
        for texture in element.findall("./Textures/Texture"):
            reference = (texture.get("File") or "").strip()
            map_name = (texture.get("Map") or "").strip()
            if reference:
                textures.append((map_name, reference))
                tex_mod = texture.find("TexMod")
                if tex_mod is not None:
                    texture_mods[(map_name, reference)] = dict(tex_mod.attrib)
        public_params = {}
        public_element = element.find("PublicParams")
        if public_element is not None:
            public_params = dict(public_element.attrib)
        definitions.append(
            {
                "name": name,
                "diffuse": parse_mtl_color(
                    element.get("Diffuse"), (0.8, 0.8, 0.8), f"{name}.Diffuse"
                ),
                "specular": parse_mtl_color(
                    element.get("Specular"), (0.5, 0.5, 0.5), f"{name}.Specular"
                ),
                "emissive": parse_mtl_color(
                    element.get("Emissive"), (0.0, 0.0, 0.0), f"{name}.Emissive"
                ),
                "opacity": parse_mtl_float(
                    element.get("Opacity", "1"),
                    1.0,
                    "Opacity",
                    minimum=0.0,
                    maximum=1.0,
                ),
                "shininess": parse_mtl_float(
                    element.get("Shininess", "32"),
                    32.0,
                    "Shininess",
                    minimum=0.0,
                ),
                "shader": element.get("Shader", ""),
                "glow_amount": parse_mtl_float(
                    element.get("GlowAmount", "0"), 0.0, "GlowAmount", minimum=0.0
                ),
                "texture_mods": texture_mods,
                "public_params": public_params,
                # Keep every raw MTL attribute so engine metadata survives
                # the import as material custom properties.
                "attributes": {
                    key: value
                    for key, value in element.attrib.items()
                    if key
                    not in (
                        "Name",
                        "Diffuse",
                        "Specular",
                        "Emissive",
                        "Opacity",
                        "Shininess",
                        "Shader",
                    )
                },
                "textures": textures,
            }
        )
    return definitions


def read_mtl_bytes(data, stem):
    """Parse MTL bytes (plain XML, CryXmlB or pbxml) into definitions.

    Plain XML keeps the old truncated-file recovery: if the text ends
    mid-file, only the complete material entries are recovered.
    """
    fmt = cry_xml.detect_format(data)
    if fmt == "plain":
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("utf-8-sig", errors="replace")
        try:
            root = ET.fromstring(text)
        except ET.ParseError as exc:
            prefix_end = text.rfind("</Material>")
            submaterials_start = text.find("<SubMaterials")
            if (
                text.lstrip().startswith("<Material")
                and submaterials_start >= 0
                and prefix_end > submaterials_start
            ):
                recovered_source = (
                    text[: prefix_end + len("</Material>")]
                    + "\n </SubMaterials>\n</Material>"
                )
                try:
                    root = ET.fromstring(recovered_source)
                except ET.ParseError:
                    LOGGER.exception("Unable to recover complete MTL material entries")
                    raise RuntimeError(f"Could not parse MTL '{stem}': {exc}") from exc
                LOGGER.warning(
                    "MTL '%s' is incomplete (%s); recovered only the complete "
                    "material entries before the truncation",
                    stem,
                    exc,
                )
            else:
                LOGGER.exception("Unable to parse material file")
                raise RuntimeError(f"Could not parse MTL '{stem}': {exc}") from exc
    else:
        try:
            root = cry_xml.parse_xml_bytes(data)
        except (ValueError, ET.ParseError) as exc:
            LOGGER.exception("Unable to parse binary material file")
            raise RuntimeError(f"Could not parse MTL '{stem}': {exc}") from exc
    return definitions_from_root(root, stem)


def read_mtl(mtl_path):
    """Read an .mtl file (any encoding) into material definitions."""
    if not mtl_path or not Path(mtl_path).is_file():
        LOGGER.warning("Material file not found: %s", mtl_path)
        return []
    mtl_path = Path(mtl_path)
    LOGGER.info("Reading CryEngine material file: %s", mtl_path)
    try:
        data = mtl_path.read_bytes()
    except OSError as exc:
        LOGGER.exception("Unable to parse material file")
        raise RuntimeError(f"Could not read MTL '{mtl_path}': {exc}") from exc
    definitions = read_mtl_bytes(data, mtl_path.stem)
    LOGGER.info(
        "Read %d material definition(s) from %s", len(definitions), mtl_path.name
    )
    for material in definitions:
        LOGGER.debug(
            "Material '%s': shader=%s textures=%s",
            material["name"],
            material["shader"],
            material["textures"],
        )
    return definitions
