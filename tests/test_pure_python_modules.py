# SPDX-License-Identifier: GPL-3.0-or-later
"""Plain-Python tests for the bpy-free modules (no Blender needed).

Covers chunk_reader (RC output inspection), cry_xml (plain XML,
CryXmlB, pbxml), mtl_reader (all three encodings), game_profiles
(skin limits, material IDs) and export_metadata (collection stamps).

Run with: python -m pytest tests/test_pure_python_modules.py -q
"""

from __future__ import annotations

import json
import struct
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

# The package __init__ imports bpy, so load the bpy-free modules
# directly from their files instead of through the package.
import importlib.util
import types


def _load(name, relative):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / relative)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Python 3.12 dataclasses resolve annotations through sys.modules;
    # a module_from_spec module is not registered automatically.
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


chunk_reader = _load(
    "bcry_pure_chunk_reader", "io_bcry_exporter/importer/chunk_reader.py"
)
cry_xml = _load("bcry_pure_cry_xml", "io_bcry_exporter/importer/cry_xml.py")

# mtl_reader does `from . import cry_xml`; register a tiny package so
# the relative import resolves to the module loaded above.
_pkg = types.ModuleType("bcry_pure_pkg")
_pkg.__path__ = []  # mark as package
_pkg.cry_xml = cry_xml
sys.modules.setdefault("bcry_pure_pkg", _pkg)
sys.modules["bcry_pure_pkg.cry_xml"] = cry_xml
mtl_reader = _load(
    "bcry_pure_pkg.mtl_reader", "io_bcry_exporter/importer/mtl_reader.py"
)

game_profiles = _load(
    "bcry_pure_game_profiles", "io_bcry_exporter/exporter/game_profiles.py"
)
export_metadata = _load(
    "bcry_pure_export_metadata", "io_bcry_exporter/exporter/export_metadata.py"
)

# rc_inspect does `from ..importer import chunk_reader`; register
# parent packages so the relative import resolves without bpy.
_imp = types.ModuleType("bcry_pure_pkg.importer")
_imp.__path__ = []
_imp.chunk_reader = chunk_reader
sys.modules["bcry_pure_pkg.importer"] = _imp
sys.modules["bcry_pure_pkg.importer.chunk_reader"] = chunk_reader
_pkg.importer = _imp
_exp = types.ModuleType("bcry_pure_pkg.exporter")
_exp.__path__ = []
sys.modules["bcry_pure_pkg.exporter"] = _exp
_pkg.exporter = _exp
rc_inspect = _load(
    "bcry_pure_pkg.exporter.rc_inspect", "io_bcry_exporter/exporter/rc_inspect.py"
)

# --------------------------------------------------------------------------
# Fixture builders


def make_crch(chunks):
    """Build a CrCh 0x746 file from [(type, version, id, payload)]."""
    header_size = 16
    entry_size = struct.calcsize("<HHIII")
    table_offset = header_size
    data_offset = table_offset + len(chunks) * entry_size
    out = bytearray()
    out += b"CrCh" + struct.pack("<III", 0x746, len(chunks), table_offset)
    cursor = data_offset
    entries = []
    payloads = []
    for chunk_type, version, chunk_id, payload in chunks:
        entries.append(
            struct.pack("<HHIII", chunk_type, version, chunk_id, len(payload), cursor)
        )
        payloads.append(payload)
        cursor += len(payload)
    for entry in entries:
        out += entry
    for payload in payloads:
        out += payload
    return bytes(out)


def mesh_payload(vertex_count=3, index_count=3, flags=0):
    values = [flags, 0, vertex_count, index_count, 1, 0, 0] + [0] * 16
    return struct.pack("<7i16i", *values)


def node_payload(name):
    payload = bytearray(204)
    encoded = name.encode("utf-8")[:63]
    payload[: len(encoded)] = encoded
    struct.pack_into("<2i", payload, 64, 1, 0)
    return bytes(payload)


def mtl_name_payload(name, submaterials=1):
    payload = bytearray(132)
    encoded = name.encode("utf-8")[:127]
    payload[: len(encoded)] = encoded
    struct.pack_into("<i", payload, 128, submaterials)
    return bytes(payload)


def cry_int_bytes(value):
    """Encode a pbxml CryInt (7-bit groups, MSB = continue)."""
    if value == 0:
        return b"\x00"
    groups = []
    remaining = value
    while remaining:
        groups.append(remaining & 0x7F)
        remaining >>= 7
    groups.reverse()
    out = bytearray()
    for group in groups:
        out.append(group | 0x80)
    out[-1] &= 0x7F
    return bytes(out)


def _pbxml_node(name, attrs, child_bodies, text=""):
    """One pbxml element from prebuilt child bodies.

    Every child is preceded by its length, except the last, whose
    prefix must be 0.
    """
    out = bytearray()
    out += cry_int_bytes(len(child_bodies))
    out += cry_int_bytes(len(attrs))
    out += name.encode() + b"\x00"
    for key, value in attrs:
        out += key.encode() + b"\x00" + value.encode() + b"\x00"
    out += text.encode() + b"\x00"
    for index, body in enumerate(child_bodies):
        is_last = index + 1 == len(child_bodies)
        out += cry_int_bytes(0 if is_last else len(body)) + body
    return bytes(out)


def _pbxml_leaf():
    return _pbxml_node("Material", [("Name", "Hero"), ("Shader", "Illum")], [])


def pbxml_tree():
    """Material > SubMaterials > Material(Name=Hero), pbxml encoding."""
    leaf = _pbxml_node("Material", [("Name", "Hero"), ("Shader", "Illum")], [])
    middle = _pbxml_node("SubMaterials", [], [leaf])
    root = _pbxml_node("Material", [], [middle])
    return b"pbxml\x00" + root


def cryxmlb_bytes():
    """Minimal CryXmlB: Material > SubMaterials > Material(Name=Hero)."""
    strings_blob = b""
    offsets = {}

    def intern(text):
        nonlocal strings_blob
        if text in offsets:
            return offsets[text]
        offsets[text] = len(strings_blob)
        strings_blob += text.encode() + b"\x00"
        return offsets[text]

    nodes = [
        # name, item_type, attrs, children, parent, first_attr, first_child
        (intern("Material"), 0, 0, 1, -1, 0, 0),
        (intern("SubMaterials"), 0, 0, 1, 0, 0, 0),
        (intern("Material"), 0, 1, 0, 1, 0, 0),
    ]
    content_offset = 8 + 9 * 4  # header size, filled below
    # header: magic(8) + 9 i32 with content placeholder; compute layout.
    header_fields = 9
    node_table_offset = 8 + header_fields * 4
    node_table_count = len(nodes)
    ref_table_count = 1
    ref_table_offset = node_table_offset + node_table_count * 28
    order_table_offset = ref_table_offset + ref_table_count * 8
    content_offset = order_table_offset
    content_length = len(strings_blob)
    file_length = content_offset + content_length

    out = bytearray()
    out += b"CryXmlB\x00"
    out += struct.pack(
        "<9i",
        file_length,
        node_table_offset,
        node_table_count,
        ref_table_offset,
        ref_table_count,
        order_table_offset,
        0,
        content_offset,
        content_length,
    )
    for (
        name_off,
        item_type,
        attr_count,
        child_count,
        parent,
        first_attr,
        first_child,
    ) in nodes:
        out += struct.pack(
            "<iihhiiii",
            name_off,
            item_type,
            attr_count,
            child_count,
            parent,
            first_attr,
            first_child,
            0,
        )
    out += struct.pack("<ii", intern("Name"), intern("Hero"))
    # Content must move after the interned strings were known; rebuild
    # blob now that all strings exist and fix its offset.
    out += strings_blob
    return bytes(out)


def _cryxmlb_bytes_correct():
    """CryXmlB with the string blob after the reference table."""
    strings_blob = b"Material\x00SubMaterials\x00Name\x00Hero\x00"
    offs = {}
    pos = 0
    for word in (b"Material", b"SubMaterials", b"Name", b"Hero"):
        offs[word] = pos
        pos += len(word) + 1
    node_table_offset = 44
    ref_table_offset = node_table_offset + 3 * 28
    content_offset = ref_table_offset + 1 * 8
    file_length = content_offset + len(strings_blob)
    out = bytearray()
    out += b"CryXmlB\x00"
    out += struct.pack(
        "<9i",
        file_length,
        node_table_offset,
        3,
        ref_table_offset,
        1,
        content_offset,
        0,
        content_offset,
        len(strings_blob),
    )
    for name_off, attrs, parent in (
        (offs[b"Material"], 0, -1),
        (offs[b"SubMaterials"], 0, 0),
        (offs[b"Material"], 1, 1),
    ):
        out += struct.pack("<iihhiiii", name_off, 0, attrs, 0, parent, 0, 0, 0)
    out += struct.pack("<ii", offs[b"Name"], offs[b"Hero"])
    out += strings_blob
    return bytes(out)


# --------------------------------------------------------------------------
# chunk_reader


def test_chunk_reader_parses_crch_and_summarizes(tmp_path):
    data = make_crch(
        [
            (chunk_reader.CHUNK_MESH, 0x0801, 1, mesh_payload()),
            (chunk_reader.CHUNK_NODE, 0x0824, 2, node_payload("Hero")),
            (chunk_reader.CHUNK_MTL_NAME, 0x0802, 3, mtl_name_payload("HeroMat")),
        ]
    )
    parsed = chunk_reader.parse_chunk_bytes(data, tmp_path / "Hero.cgf")
    assert parsed.file_version == 0x746
    assert parsed.entries(chunk_reader.CHUNK_MESH)[0].chunk_id == 1
    legacy = parsed.to_legacy_dict()
    assert legacy[chunk_reader.CHUNK_NODE][0][2] == 2
    assert "Mesh" in parsed.summary()
    assert parsed.chunk_index()[2][0] == chunk_reader.CHUNK_NODE


def test_chunk_reader_rejects_malformed(tmp_path):
    path = tmp_path / "bad.cgf"
    path.write_bytes(b"CrCh")
    with pytest.raises(RuntimeError, match="Truncated"):
        chunk_reader.parse_chunks(path)
    path.write_bytes(b"junk")
    with pytest.raises(RuntimeError, match="not a supported"):
        chunk_reader.parse_chunks(path)


def test_rc_inspect_legacy_mesh_stats():
    payload = struct.pack("<2B2x4i", 0, 0, 4, 4, 2, 0)
    parsed = chunk_reader.ChunkFile(
        path=Path("Legacy.cgf"),
        file_version=0x745,
        chunks={
            chunk_reader.CHUNK_MESH: [
                chunk_reader.ChunkEntry(payload, "<", 1, 0x745),
            ]
        },
    )
    assert rc_inspect._mesh_stats(parsed) == (1, 4, 6)


def test_rc_inspect_reads_back_export(tmp_path):
    data = make_crch(
        [
            (chunk_reader.CHUNK_MESH, 0x0801, 1, mesh_payload(24, 36)),
            (chunk_reader.CHUNK_NODE, 0x0824, 2, node_payload("CryExportNode_Hero")),
            (chunk_reader.CHUNK_MTL_NAME, 0x0802, 3, mtl_name_payload("HeroMat")),
            (
                chunk_reader.CHUNK_COMPILED_BONES,
                0x0800,
                4,
                # 32-byte header + 12 records of 584 bytes, matching the
                # real compiled-bone layout (see _read_bones).
                b"\x00" * 32 + b"\x00" * (584 * 12),
            ),
        ]
    )
    target = tmp_path / "Hero.cgf"
    target.write_bytes(data)
    summary = rc_inspect.inspect_rc_output(target)
    assert summary["meshes"] == 1
    assert summary["vertices"] == 24
    assert summary["indices"] == 36
    assert summary["bones"] == 12
    assert summary["nodes"] == ["CryExportNode_Hero"]
    assert summary["materials"] == ["HeroMat"]
    assert (
        rc_inspect.compare_with_export_node(
            summary,
            {
                "nodes": ["CryExportNode_Hero"],
                "materials": ["HeroMat"],
                "min_bones": 10,
                "expect_mesh": True,
            },
        )
        == []
    )
    problems = rc_inspect.compare_with_export_node(
        summary, {"nodes": ["Missing"], "min_bones": 99}
    )
    assert len(problems) == 2


# --------------------------------------------------------------------------
# cry_xml / mtl_reader


PLAIN_MTL = (
    '<Material Shader="Illum">'
    "<SubMaterials>"
    '<Material Name="Hero" Diffuse="0.5,0.25,1.5" Opacity="0.5">'
    "<Textures>"
    '<Texture Map="Diffuse" File="Textures/Hero_diff.dds"/>'
    "</Textures>"
    "</Material>"
    "</SubMaterials>"
    "</Material>"
)


def test_mtl_plain_xml():
    definitions = mtl_reader.read_mtl_bytes(PLAIN_MTL.encode(), "Hero")
    assert len(definitions) == 1
    definition = definitions[0]
    assert definition["name"] == "Hero"
    assert definition["diffuse"] == (0.5, 0.25, 1.0)  # clamped to 1.0
    assert definition["opacity"] == 0.5
    assert definition["textures"] == [("Diffuse", "Textures/Hero_diff.dds")]


def test_mtl_truncated_plain_xml_recovers():
    truncated = PLAIN_MTL[: PLAIN_MTL.index("</Material>") + len("</Material>")]
    definitions = mtl_reader.read_mtl_bytes(truncated.encode(), "Hero")
    assert definitions[0]["name"] == "Hero"


def test_mtl_pbxml():
    definitions = mtl_reader.read_mtl_bytes(pbxml_tree(), "Hero")
    assert definitions[0]["name"] == "Hero"
    assert definitions[0]["shader"] == "Illum"


def test_mtl_cryxmlb():
    definitions = mtl_reader.read_mtl_bytes(_cryxmlb_bytes_correct(), "Hero")
    assert definitions[0]["name"] == "Hero"


def test_cry_xml_detect_and_errors():
    assert cry_xml.detect_format(b"pbxml\x00x") == "pbxml"
    assert cry_xml.detect_format(b"CryXmlB\x00x") == "CryXmlB"
    assert cry_xml.detect_format(b"<Material/>") == "plain"
    with pytest.raises(ValueError):
        cry_xml.parse_xml_bytes(b"CryXmlB\x00short")
    with pytest.raises(ValueError):
        cry_xml.parse_xml_bytes(b"pbxml\x00\xff")


# --------------------------------------------------------------------------
# game_profiles


def test_skin_limits_per_game():
    assert game_profiles.skin_influence_limit("crysis1_ce2") == 5
    assert game_profiles.skin_influence_limit("crysis2_ce3") == 5
    assert game_profiles.skin_influence_limit("crysis3_ce3") == 8
    assert game_profiles.skin_influence_limit("unknown") == 8


def test_material_id_checks():
    assert game_profiles.parse_material_id("_3_Body") == (3, "Body")
    assert game_profiles.format_material_id(3, "Body") == "_3_Body"
    assert game_profiles.check_material_ids(["_0_A", "_1_B"]) == []
    assert any(
        "duplicate" in p for p in game_profiles.check_material_ids(["_0_A", "_0_B"])
    )
    assert any("outside" in p for p in game_profiles.check_material_ids(["_40_A"]))
    assert any("gap" in p for p in game_profiles.check_material_ids(["_0_A", "_2_B"]))
    assert game_profiles.check_material_ids(["PlainName"]) == []


def test_readme_documents_required_workflow_and_safety():
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    required = [
        "Blender **5.3 LTS**",
        "blender_audit_fixes.py",
        "blender_crytools.py",
        "blender_export_check.py",
        "blender_max_plugin_tools.py",
        "blender_cryengine_import.py",
        "blender_cryengine_rc.py",
        "ruff check",
        "ruff format --check",
        "compileall",
        "git diff --check",
        "git diff --cached --check",
        "CryEngine",
        "Wine",
        ".cga",
        ".chr",
        ".skin",
        ".cdf",
        ".cgf",
        ".cryasset",
        ".dae",
        ".morph",
        ".import.log",
        "AUDIT_REPORT.md",
        "License",
    ]
    for text in required:
        assert text in readme, text


def test_skin_influence_count():
    worst, over = game_profiles.check_skin_influences(
        [[0.5, 0.5], [0.2] * 6], "crysis1_ce2"
    )
    assert worst == 6
    assert over == [1]
    assert game_profiles.check_skin_influences([[0.2] * 6], "crysis3_ce3") == (6, [])


def test_skin_influence_count_treats_non_finite_values_as_influences():
    for invalid in (float("nan"), float("inf"), float("-inf"), None, "bad"):
        assert game_profiles.count_vertex_influences([invalid]) == 1
    worst, over = game_profiles.check_skin_influences(
        [[float("nan")], [0.0], [float("inf")]], "crysis1_ce2"
    )
    assert worst == 1
    assert over == []  # limit is 5; invalid values count but do not hide valid ones
    over = game_profiles.check_skin_influences(
        [[float("nan"), 0.2, 0.2, 0.2, 0.2, 0.2]], "crysis1_ce2"
    )[1]
    assert over == [0]


# --------------------------------------------------------------------------
# export_metadata


def test_export_metadata_round_trip():
    operator = SimpleNamespace(
        filepath="C:/out/Hero.dae",
        apply_modifiers=True,
        legacy_rc=True,
        target_profile="crysis2_ce3",
        run_in_profiler=False,
    )
    collection = {}
    stamped = export_metadata.stamp_exports([collection], operator)
    assert stamped == 1
    data = export_metadata.read_metadata(collection)
    assert data["filepath"] == "C:/out/Hero.dae"
    assert data["target_profile"] == "crysis2_ce3"
    assert data["schema"] == export_metadata.SCHEMA

    target = SimpleNamespace(
        filepath="",
        apply_modifiers=False,
        legacy_rc=False,
        target_profile="cryengine",
        run_in_profiler=True,
    )
    applied = export_metadata.apply_to_operator(data, target)
    assert "filepath" in applied
    assert target.filepath == "C:/out/Hero.dae"
    assert target.target_profile == "crysis2_ce3"
    assert target.legacy_rc is True


def test_export_metadata_stamp_failure_is_logged() -> None:
    class BadCollection(dict):
        def __setitem__(self, key, value):
            raise TypeError("read only")

    # Standalone-loaded module has no package logger; the stamp must
    # still be skipped (count 0) without raising from the warning path.
    stamped = export_metadata.stamp_exports(
        [BadCollection()], SimpleNamespace(target_profile="crysis3_ce3")
    )
    assert stamped == 0


def test_export_metadata_json_safe_rejects_non_finite_numbers():
    for invalid in (float("nan"), float("inf"), float("-inf")):
        data = export_metadata.build_metadata(SimpleNamespace(), extra=invalid)
        encoded = json.dumps(data, allow_nan=False)
        assert json.loads(encoded)["extra"] is None


def test_export_metadata_missing_is_none():
    assert export_metadata.read_metadata({}) is None
    assert export_metadata.read_metadata({"bcry_export": "not json"}) is None
    assert export_metadata.apply_to_operator(None, SimpleNamespace()) == []


def test_package_has_no_stray_prints_todos_or_debuggers():
    """The shipped package must not keep debug output or parked work."""
    # Console output is only expected from the logger, the icon warning and
    # the chunk_reader command-line helper.
    print_allowlist = {"logger.py", "icons.py", "chunk_reader.py", "scene_state.py"}
    problems = []
    markers = (
        "TODO",
        "FIXME",
        "XXX",
        "breakpoint(",
        "pdb.set_trace",
        "NotImplementedError",
    )
    for path in sorted((REPO_ROOT / "io_bcry_exporter").rglob("*.py")):
        for line_number, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), 1
        ):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if stripped.startswith(("print(", "print (")) and (
                path.name not in print_allowlist
            ):
                problems.append(f"{path.name}:{line_number}: print()")
            for marker in markers:
                if marker in stripped:
                    problems.append(f"{path.name}:{line_number}: {marker}")
    assert problems == []
