# SPDX-License-Identifier: GPL-3.0-or-later
# ------------------------------------------------------------------------------
# Name:        exporter/rc_inspect.py
# Purpose:     Read back real RC output (.cgf/.chr/.skin/...) with the
#              pure-Python chunk reader and diff it against the export
#              node: mesh counts, node names, material names, bone
#              counts. Opens the compiled files without Blender import.
# ------------------------------------------------------------------------------

from __future__ import annotations

import struct
from pathlib import Path

from ..importer import chunk_reader
from ..importer.chunk_reader import (
    CHUNK_COMPILED_BONES,
    CHUNK_MESH,
    CHUNK_MTL_NAME,
    CHUNK_NODE,
)

OUTPUT_EXTENSIONS = (".cgf", ".cga", ".chr", ".skin", ".caf")


def _decode_fixed_name(payload, size=128):
    return payload[:size].split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()


def _node_names(parsed):
    names = []
    for entry in parsed.entries(CHUNK_NODE):
        names.append(_decode_fixed_name(entry.data, 64) or f"Node_{entry.chunk_id}")
    return names


def _material_names(parsed):
    names = []
    for entry in parsed.entries(CHUNK_MTL_NAME):
        if entry.version == 0x0802 and len(entry.data) >= 132:
            name = _decode_fixed_name(entry.data, 128)
        elif entry.version == 0x0800 and len(entry.data) >= 144:
            name = _decode_fixed_name(entry.data[8:136], 128)
        else:
            continue
        if name:
            names.append(name)
    return names


def _mesh_stats(parsed):
    """Return (mesh_count, total_vertices, total_indices) from mesh chunks."""
    mesh_count = 0
    vertices = 0
    indices = 0
    for entry in parsed.entries(CHUNK_MESH):
        if entry.version in (0x744, 0x745):
            if len(entry.data) < 20:
                continue
            # MESH_CHUNK_DESC_0745: two byte flags + two padding bytes,
            # vertex count, UV count, triangulated face count, vertex-anim id.
            _flags1, _flags2, vertex_count, _uv_count, face_count, _vert_anim_id = (
                struct.unpack_from(entry.endian + "2B2x4i", entry.data)
            )
            if vertex_count <= 0 or face_count <= 0:
                continue
            mesh_count += 1
            vertices += vertex_count
            indices += face_count * 3
            continue
        if len(entry.data) < 92:
            continue
        values = struct.unpack_from(entry.endian + "7i16i", entry.data)
        flags, _flags2, vertex_count, index_count = values[:4]
        if flags & 0x0001:  # MESH_IS_EMPTY
            continue
        mesh_count += 1
        vertices += max(vertex_count, 0)
        indices += max(index_count, 0)
    return mesh_count, vertices, indices


# Compiled-bone chunk layout (see importer/cryengine_import.py:
# COMPILED_BONE_HEADER_SIZE / COMPILED_BONE_SIZE). The count is derived
# from the record area size, not from a header field.
_COMPILED_BONE_HEADER_SIZE = 32
_COMPILED_BONE_SIZE = 584


def _bone_count(parsed):
    for entry in parsed.entries(CHUNK_COMPILED_BONES):
        record_area = len(entry.data) - _COMPILED_BONE_HEADER_SIZE
        if (
            record_area >= _COMPILED_BONE_SIZE
            and record_area % _COMPILED_BONE_SIZE == 0
        ):
            return record_area // _COMPILED_BONE_SIZE
    return 0


def inspect_rc_output(path):
    """Parse one RC output file; returns a JSON-safe summary dict."""
    parsed = chunk_reader.parse_chunks(Path(path))
    mesh_count, vertices, indices = _mesh_stats(parsed)
    return {
        "file": parsed.path.name,
        "format": f"0x{parsed.file_version:x}",
        "chunks": {
            chunk_reader.chunk_type_name(chunk_type): len(entries)
            for chunk_type, entries in sorted(parsed.chunks.items())
        },
        "nodes": _node_names(parsed),
        "materials": _material_names(parsed),
        "meshes": mesh_count,
        "vertices": vertices,
        "indices": indices,
        "bones": _bone_count(parsed),
        "summary": parsed.summary(),
    }


def find_rc_outputs(directory, stem=None):
    """Find RC output files in a directory, optionally for one stem."""
    directory = Path(directory)
    found = []
    if not directory.is_dir():
        return found
    for path in sorted(directory.iterdir()):
        if not path.is_file() or path.suffix.casefold() not in OUTPUT_EXTENSIONS:
            continue
        if stem and path.stem.casefold() != stem.casefold():
            continue
        found.append(path)
    return found


def compare_with_export_node(summary, expected):
    """Compare an RC summary with expected export-node facts.

    ``expected`` may carry: nodes (names), materials (names), min_bones.
    Returns a list of problem strings; empty means no mismatch found.
    Comparisons are case-insensitive where names are involved.
    """
    problems = []
    expected_nodes = expected.get("nodes") or []
    if expected_nodes:
        actual = {name.casefold() for name in summary.get("nodes", [])}
        for name in expected_nodes:
            if name.casefold() not in actual:
                problems.append(f"RC output has no node named {name!r}")
    expected_materials = expected.get("materials") or []
    if expected_materials:
        actual = {name.casefold() for name in summary.get("materials", [])}
        for name in expected_materials:
            if name.casefold() not in actual:
                problems.append(f"RC output does not reference material {name!r}")
    min_bones = expected.get("min_bones")
    if min_bones is not None and summary.get("bones", 0) < min_bones:
        problems.append(
            f"RC output has {summary.get('bones', 0)} bone(s), expected at least {min_bones}"
        )
    if expected.get("expect_mesh") and not summary.get("meshes"):
        problems.append("RC output has no non-empty mesh chunks")
    return problems
