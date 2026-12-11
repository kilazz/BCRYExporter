# SPDX-License-Identifier: GPL-3.0-or-later
# ------------------------------------------------------------------------------
# Name:        importer/chunk_reader.py
# Purpose:     Pure-Python CryEngine chunk-file reader (CrCh 0x746 and
#              legacy CryTek 0x744/0x745). No bpy import: usable from
#              plain pytest and from CLI inspection of RC output files.
#
# The table parsing is the existing _parse_chunks logic from
# cryengine_import.py, moved here unchanged in behaviour so the Blender
# importer and plain-Python tools share one reader.
# ------------------------------------------------------------------------------

from __future__ import annotations

import logging
import struct
from dataclasses import dataclass, field
from pathlib import Path

LOGGER = logging.getLogger("bcry.chunk_reader")

# Chunk types used by this add-on (values from the CryEngine chunk tables).
CHUNK_MESH = 0x1000
CHUNK_NODE = 0x100B
CHUNK_MTL_NAME = 0x1014
CHUNK_DATA_STREAM = 0x1016
CHUNK_MESH_SUBSETS = 0x1017
CHUNK_COMPILED_BONES = 0x2000
CHUNK_COMPILED_FACES = 0x2004
CHUNK_COMPILED_SKIN_VERTICES = 0x2005
CHUNK_COMPILED_EXT2INT_MAP = 0x2006

# Human-readable names for the types above, for RC-output inspection.
CHUNK_TYPE_NAMES = {
    0x1000: "Mesh",
    0x1001: "Helper",
    0x1002: "VertAnim",
    0x1003: "BoneAnim",
    0x1004: "GeomNameList",
    0x1005: "BoneNameList",
    0x1006: "MtlList",
    0x1007: "MRM",
    0x1008: "SceneProps",
    0x1009: "Light",
    0x100A: "PatchMesh",
    0x100B: "Node",
    0x100C: "Mtl",
    0x100D: "Controller",
    0x100E: "Timing",
    0x100F: "BoneMesh",
    0x1010: "BoneLightBinding",
    0x1011: "MeshMorphTarget",
    0x1012: "BoneInitialPos",
    0x1013: "SourceInfo",
    0x1014: "MtlName",
    0x1015: "ExportFlags",
    0x1016: "DataStream",
    0x1017: "MeshSubsets",
    0x1018: "MeshPhysicsData",
    0x2000: "CompiledBones",
    0x2001: "CompiledPhysicalBones",
    0x2002: "CompiledMorphTargets",
    0x2003: "CompiledPhysicalProxies",
    0x2004: "CompiledIntFaces",
    0x2005: "CompiledIntSkinVertices",
    0x2006: "CompiledExt2IntMap",
    0x2007: "BreakablePhysics",
    0x3000: "FaceMap",
    0x3002: "MotionParams",
}


def chunk_type_name(chunk_type):
    """Return a display name for a chunk type value."""
    return CHUNK_TYPE_NAMES.get(chunk_type, f"Unknown_0x{chunk_type:04X}")


@dataclass(frozen=True)
class ChunkEntry:
    """One chunk payload: (data, endian, id, version) like the old tuples."""

    data: bytes
    endian: str  # "<" little or ">" big
    chunk_id: int
    version: int

    def as_tuple(self):
        return (self.data, self.endian, self.chunk_id, self.version)


@dataclass
class ChunkFile:
    """Parsed chunk file: format version plus chunks grouped by type."""

    path: Path
    file_version: int
    chunks: dict[int, list[ChunkEntry]] = field(default_factory=dict)

    def entries(self, chunk_type):
        return self.chunks.get(chunk_type, [])

    def entry_tuples(self, chunk_type):
        return [entry.as_tuple() for entry in self.entries(chunk_type)]

    def chunk_index(self):
        """Map chunk id -> (chunk_type, entry), as _cgf_chunk_by_id expects."""
        return {
            entry.chunk_id: (chunk_type, entry.as_tuple())
            for chunk_type, entries in self.chunks.items()
            for entry in entries
        }

    def to_legacy_dict(self):
        """Return the old {type: [(data, endian, id, version)]} mapping."""
        return {
            chunk_type: [entry.as_tuple() for entry in entries]
            for chunk_type, entries in self.chunks.items()
        }

    def summary(self):
        """One line per chunk type, for console/CLI output."""
        lines = [
            (
                f"{self.path.name}: format 0x{self.file_version:x}, "
                f"{sum(len(v) for v in self.chunks.values())} chunks"
            )
        ]
        for chunk_type in sorted(self.chunks):
            entries = self.chunks[chunk_type]
            versions = sorted({entry.version for entry in entries})
            size = sum(len(entry.data) for entry in entries)
            version_text = ", ".join(f"0x{v:x}" for v in versions)
            lines.append(
                f"  0x{chunk_type:04X} {chunk_type_name(chunk_type)}: "
                f"{len(entries)} chunk(s), version {version_text}, {size} bytes"
            )
        return "\n".join(lines)


def convert_legacy_chunk_type(chunk_type):
    if chunk_type <= 0xFFFF:
        return chunk_type
    prefix = chunk_type & 0xFFFF0000
    if prefix == 0xCCCC0000:
        return 0x1000 + (chunk_type & 0x0FFF)
    if prefix == 0xACDC0000:
        return 0x2000 + (chunk_type & 0x0FFF)
    if prefix == 0xAAFC0000:
        return 0x3000 + (chunk_type & 0x0FFF)
    return 0


def _strip_legacy_chunk_header(payload, path, chunk_type, chunk_version, chunk_id):
    data, endian = payload
    if len(data) < 16:
        raise RuntimeError(f"Truncated legacy chunk header in '{path}'")
    raw_type, raw_version, _, raw_id = struct.unpack_from("<IIII", data, 0)
    if (
        convert_legacy_chunk_type(raw_type),
        raw_version & 0x7FFFFFFF,
        raw_id,
    ) != (chunk_type, chunk_version, chunk_id):
        raise RuntimeError(f"Legacy chunk header does not match the table in '{path}'")
    if bool(raw_version & 0x80000000) != (endian == ">"):
        raise RuntimeError(
            f"Legacy chunk endianness does not match its table entry in '{path}'"
        )
    return data[16:], endian


def _chunk_payload(data, path, offset, size, big_endian):
    if offset > len(data) or size > len(data) - offset:
        raise RuntimeError(f"Chunk data is out of bounds in '{path}'")
    return data[offset : offset + size], ">" if big_endian else "<"


def _legacy_chunk_contains_header(chunk_type, chunk_version):
    if chunk_type == 0x1013:
        return False
    if chunk_type == 0x1005:
        return chunk_version != 0x0745
    if chunk_type == 0x100D:
        return chunk_version != 0x0827
    if chunk_type in (0x1011, 0x1012):
        return chunk_version != 0x0001
    return True


def parse_chunk_bytes(data, path):
    """Parse CrCh/CryTek chunk bytes into a ChunkFile.

    ``path`` is used only in error messages and the summary.
    """
    chunks: dict[int, list[ChunkEntry]] = {}
    if data[:4] == b"CrCh":
        if len(data) < 16:
            raise RuntimeError(f"Truncated CryEngine chunk-file header: {path}")
        version, chunk_count, table_offset = struct.unpack_from("<III", data, 4)
        if version != 0x746:
            raise RuntimeError(
                f"Unsupported CryEngine chunk format 0x{version:x} in '{path}'"
            )
        entry_format = "<HHIII"
        entry_size = struct.calcsize(entry_format)
        if chunk_count > 1000000 or table_offset + chunk_count * entry_size > len(data):
            raise RuntimeError(f"Invalid chunk table in '{path}'")
        LOGGER.info(
            "Chunk format 0x746, %d chunks, file size %d bytes", chunk_count, len(data)
        )
        for index in range(chunk_count):
            chunk_type, chunk_version, chunk_id, size, offset = struct.unpack_from(
                entry_format, data, table_offset + index * entry_size
            )
            big_endian = bool(chunk_version & 0x8000)
            LOGGER.debug(
                "Chunk id=%d type=0x%04x version=0x%04x size=%d offset=%d endian=%s",
                chunk_id,
                chunk_type,
                chunk_version & 0x7FFF,
                size,
                offset,
                "big" if big_endian else "little",
            )
            payload, endian = _chunk_payload(data, path, offset, size, big_endian)
            chunks.setdefault(chunk_type, []).append(
                ChunkEntry(payload, endian, chunk_id, chunk_version & 0x7FFF)
            )
        file_version = version
    elif data[:6] == b"CryTek":
        if len(data) < 20:
            raise RuntimeError(f"Truncated CryEngine chunk-file header: {path}")
        _, _, version, table_offset = struct.unpack_from("<8sIII", data, 0)
        if version not in (0x744, 0x745):
            raise RuntimeError(
                f"Unsupported legacy CryEngine chunk format 0x{version:x} in '{path}'"
            )
        if table_offset + 4 > len(data):
            raise RuntimeError(f"Invalid legacy chunk table in '{path}'")
        chunk_count = struct.unpack_from("<I", data, table_offset)[0]
        entry_format = "<IIII" if version == 0x744 else "<IIIII"
        entry_size = struct.calcsize(entry_format)
        entries_offset = table_offset + 4
        if chunk_count > 1000000 or entries_offset + chunk_count * entry_size > len(
            data
        ):
            raise RuntimeError(f"Invalid legacy chunk table in '{path}'")
        LOGGER.info(
            "Legacy chunk format 0x%x, %d chunks, file size %d bytes",
            version,
            chunk_count,
            len(data),
        )

        entries = []
        for index in range(chunk_count):
            entry = struct.unpack_from(
                entry_format, data, entries_offset + index * entry_size
            )
            if version == 0x744:
                raw_type, chunk_version, offset, chunk_id = entry
                size = None
            else:
                raw_type, chunk_version, offset, chunk_id, size = entry
            big_endian = bool(chunk_version & 0x80000000)
            chunk_version &= 0x7FFFFFFF
            entries.append(
                (
                    convert_legacy_chunk_type(raw_type),
                    chunk_version,
                    offset,
                    chunk_id,
                    size,
                    big_endian,
                )
            )

        if version == 0x744:
            entries.sort(key=lambda item: item[2])
            end_of_data = (
                len(data) if entries and table_offset < entries[0][2] else table_offset
            )
            entries = [
                entry[:4]
                + (
                    entries[index + 1][2] - entry[2]
                    if index + 1 < len(entries)
                    else end_of_data - entry[2],
                )
                + entry[5:]
                for index, entry in enumerate(entries)
            ]

        for chunk_type, chunk_version, offset, chunk_id, size, big_endian in entries:
            if not chunk_type:
                LOGGER.debug("Skipping unknown legacy chunk id=%d", chunk_id)
                continue
            payload = _chunk_payload(data, path, offset, size, big_endian)
            if _legacy_chunk_contains_header(chunk_type, chunk_version):
                payload = _strip_legacy_chunk_header(
                    payload, path, chunk_type, chunk_version, chunk_id
                )
            LOGGER.debug(
                "Chunk id=%d type=0x%04x version=0x%04x size=%d offset=%d endian=%s",
                chunk_id,
                chunk_type,
                chunk_version,
                len(payload[0]),
                offset,
                "big" if big_endian else "little",
            )
            chunks.setdefault(chunk_type, []).append(
                ChunkEntry(payload[0], payload[1], chunk_id, chunk_version)
            )
        file_version = version
    else:
        raise RuntimeError(
            f"'{path}' is not a supported CryEngine chunk file (expected CrCh or CryTek)"
        )
    LOGGER.info("Parsed %d distinct chunk types from %s", len(chunks), path.name)
    return ChunkFile(path=Path(path), file_version=file_version, chunks=chunks)


def parse_chunks(path):
    """Read a chunk file from disk and return a ChunkFile."""
    path = Path(path)
    LOGGER.info("Reading CryEngine chunk file: %s", path)
    try:
        data = path.read_bytes()
    except OSError as exc:
        LOGGER.exception("Unable to read asset")
        raise RuntimeError(f"Could not read CryEngine asset '{path}': {exc}") from exc
    return parse_chunk_bytes(data, path)


def inspect_file(path):
    """Parse a file and return its one-line-per-chunk-type summary."""
    return parse_chunks(path).summary()


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(
        description="List the chunks inside a CryEngine .cgf/.chr/.skin file."
    )
    parser.add_argument("files", nargs="+", help="Chunk files to inspect")
    args = parser.parse_args(argv)
    status = 0
    for name in args.files:
        try:
            print(inspect_file(name))
        except (OSError, RuntimeError) as exc:
            print(f"{name}: {exc}")
            status = 1
    return status


if __name__ == "__main__":
    raise SystemExit(main())
