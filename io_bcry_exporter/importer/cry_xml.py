# SPDX-License-Identifier: GPL-3.0-or-later
# ------------------------------------------------------------------------------
# Name:        importer/cry_xml.py
# Purpose:     Pure-Python reader for the three CryEngine material XML
#              encodings: plain XML, CryXmlB (binary, Star Citizen style)
#              and pbxml (binary). Returns an ElementTree root element.
#              No bpy import.
#
# CryXmlB/pbxml layout follows CryBlend's io/cry_xml.py (MIT), itself a
# port of Cryengine-Converter's CryXmlSerializer. Rewritten here against
# this add-on's reader, with bounds checks on every table read.
# ------------------------------------------------------------------------------

from __future__ import annotations

import io
import struct
import xml.etree.ElementTree as ET
from pathlib import Path

PBXML_MAGIC = b"pbxml\x00"
CRYXMLB_MAGIC = b"CryXmlB\x00"


class _Cursor:
    """Bounds-checked little-endian cursor over bytes."""

    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0

    def take(self, count):
        if count < 0 or self.pos + count > len(self.data):
            raise ValueError(
                f"Unexpected end of binary XML at offset {self.pos} "
                f"(wanted {count} bytes, file is {len(self.data)} bytes)"
            )
        chunk = self.data[self.pos : self.pos + count]
        self.pos += count
        return chunk

    def seek(self, offset):
        if offset < 0 or offset > len(self.data):
            raise ValueError(
                f"Binary XML offset {offset} is outside the file "
                f"({len(self.data)} bytes)"
            )
        self.pos = offset

    def i32(self):
        return struct.unpack("<i", self.take(4))[0]

    def i16(self):
        return struct.unpack("<h", self.take(2))[0]

    def cstring(self):
        end = self.data.find(b"\x00", self.pos)
        if end < 0:
            raise ValueError("Unterminated string in binary XML")
        text = self.data[self.pos : end].decode("utf-8", errors="replace")
        self.pos = end + 1
        return text

    def cry_int(self):
        """Variable-length pbxml int (7-bit groups, MSB = continue).

        Each byte contributes 7 bits; the value is built most-
        significant group first, matching the C# ReadCryInt.
        """
        result = 0
        seen = False
        while True:
            byte = self.take(1)[0]
            result = (result << 7) | (byte & 0x7F)
            seen = True
            if not (byte & 0x80):
                return result
        # Unreachable; kept for type checkers.
        return result if seen else 0


def _load_pbxml(cursor: _Cursor, depth=0):
    if depth > 512:
        raise ValueError("pbxml nesting is too deep")
    n_children = cursor.cry_int()
    n_attrs = cursor.cry_int()
    name = cursor.cstring()
    element = ET.Element(name)
    for _ in range(n_attrs):
        key = cursor.cstring()
        value = cursor.cstring()
        element.set(key, value)
    text = cursor.cstring()
    if text:
        element.text = text
    for index in range(n_children):
        expected_length = cursor.cry_int()
        expected_position = cursor.pos + expected_length
        child = _load_pbxml(cursor, depth + 1)
        element.append(child)
        if index + 1 == n_children:
            if expected_length != 0:
                raise ValueError("pbxml: last child must have expected_length 0")
        elif cursor.pos != expected_position:
            raise ValueError(
                f"pbxml: expected position {expected_position}, got {cursor.pos}"
            )
    return element


def _load_cryxmlb(cursor: _Cursor):
    magic = cursor.take(len(CRYXMLB_MAGIC))
    if magic != CRYXMLB_MAGIC:
        raise ValueError("Not a CryXmlB stream")

    cursor.i32()  # file length, unused
    node_table_offset = cursor.i32()
    node_table_count = cursor.i32()
    ref_table_offset = cursor.i32()
    ref_table_count = cursor.i32()
    cursor.i32()  # order table offset, unused
    cursor.i32()  # order table count, unused
    content_offset = cursor.i32()
    content_length = cursor.i32()

    if node_table_count < 0 or ref_table_count < 0 or content_length < 0:
        raise ValueError("CryXmlB: negative table count")
    if node_table_offset + node_table_count * 28 > len(cursor.data):
        raise ValueError("CryXmlB: node table is outside the file")
    if ref_table_offset + ref_table_count * 8 > len(cursor.data):
        raise ValueError("CryXmlB: reference table is outside the file")
    if content_offset + content_length > len(cursor.data):
        raise ValueError("CryXmlB: content area is outside the file")

    # String blobs live in the content area; offsets are relative to it.
    blob = cursor.data[content_offset : content_offset + content_length]
    strings = {}
    start = 0
    while start < len(blob):
        end = blob.find(b"\x00", start)
        if end < 0:
            end = len(blob)
        strings[start] = blob[start:end].decode("utf-8", errors="replace")
        start = end + 1

    def text_at(offset, default=""):
        return strings.get(offset, default)

    # Node table entry (28 bytes): i32 name offset, i32 item type,
    # i16 attr count, i16 child count, i32 parent id,
    # i32 first attribute index, i32 first child index, i32 reserved.
    cursor.seek(node_table_offset)
    nodes = []
    for _ in range(node_table_count):
        nodes.append(
            {
                "name_off": cursor.i32(),
                "item_type": cursor.i32(),
                "attr_count": cursor.i16(),
                "child_count": cursor.i16(),
                "parent_id": cursor.i32(),
                "first_attr": cursor.i32(),
                "first_child": cursor.i32(),
                "reserved": cursor.i32(),
            }
        )

    cursor.seek(ref_table_offset)
    attrs = [(cursor.i32(), cursor.i32()) for _ in range(ref_table_count)]

    elements = {}
    attr_index = 0
    root = None
    for node_id, node in enumerate(nodes):
        element = ET.Element(text_at(node["name_off"]))
        for _ in range(node["attr_count"]):
            if attr_index >= len(attrs):
                raise ValueError("CryXmlB: attribute table is too short")
            key_off, value_off = attrs[attr_index]
            attr_index += 1
            element.set(text_at(key_off), text_at(value_off, "BUGGED"))
        elements[node_id] = element
        parent = elements.get(node["parent_id"])
        if parent is not None:
            parent.append(element)
        elif root is None:
            root = element

    if root is None and elements:
        root = elements[0]
    if root is None:
        raise ValueError("CryXmlB: no nodes")
    return root


def parse_xml_bytes(data: bytes):
    """Parse plain XML, CryXmlB or pbxml bytes into an ElementTree root."""
    if data.startswith(PBXML_MAGIC):
        cursor = _Cursor(data)
        cursor.take(len(PBXML_MAGIC))  # skip magic, as the C# reader does
        return _load_pbxml(cursor)
    if data.startswith(CRYXMLB_MAGIC):
        return _load_cryxmlb(_Cursor(data))
    return ET.fromstring(data)


def parse_xml_stream(stream):
    """Parse a buffered binary stream (plain XML, CryXmlB or pbxml)."""
    if not getattr(stream, "seekable", lambda: False)():
        data = stream.read()
        return parse_xml_bytes(data)
    position = stream.tell()
    peek = stream.read(max(len(PBXML_MAGIC), len(CRYXMLB_MAGIC)))
    stream.seek(position)
    if peek.startswith((PBXML_MAGIC, CRYXMLB_MAGIC)):
        return parse_xml_bytes(stream.read())
    return ET.parse(stream).getroot()


def read_xml_file(path):
    """Read a CryEngine XML file in any of the three encodings."""
    path = Path(path)
    return parse_xml_bytes(io.BytesIO(path.read_bytes()).read())


def detect_format(data: bytes) -> str:
    """Return 'pbxml', 'CryXmlB' or 'plain' for the given bytes."""
    if data.startswith(PBXML_MAGIC):
        return "pbxml"
    if data.startswith(CRYXMLB_MAGIC):
        return "CryXmlB"
    return "plain"
