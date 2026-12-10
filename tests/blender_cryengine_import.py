"""Blender 5.2 regression tests for CryEngine imports.

Run:
    blender -b --factory-startup --python tests/blender_cryengine_import.py
"""

from __future__ import annotations

import os
import struct
import sys
import unittest
from pathlib import Path

import bpy

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from io_bcry_exporter.importer import cryengine_import as ci


class CryEngineImportTests(unittest.TestCase):
    def test_mesh_chunk_desc_0745_layout_and_cm_scale(self):
        vertices = [
            (100.0, 0.0, 0.0, 0.0, 1.0, 0.0),
            (0.0, 100.0, 0.0, 0.0, 1.0, 0.0),
            (0.0, 0.0, 100.0, 0.0, 1.0, 0.0),
        ]
        payload = bytearray(struct.pack("<2B2x4i", 0, 1, 3, 3, 1, -1))
        for vertex in vertices:
            payload.extend(struct.pack("<6f", *vertex))
        payload.extend(struct.pack("<4i", 0, 1, 2, 7))
        payload.extend(struct.pack("<3i", 0, 0, 0))
        payload.extend(struct.pack("<2f", 0.0, 0.0))
        payload.extend(struct.pack("<2f", 1.0, 0.0))
        payload.extend(struct.pack("<2f", 0.0, 1.0))

        parsed_vertices, faces, uvs, material_ids = ci._read_cgf_0745_mesh(
            (bytes(payload), "<", 1, 0x745), "synthetic.cgf"
        )
        self.assertEqual(len(parsed_vertices), 3)
        self.assertAlmostEqual(parsed_vertices[0][0], 1.0)
        self.assertAlmostEqual(parsed_vertices[1][1], 1.0)
        self.assertAlmostEqual(parsed_vertices[2][2], 1.0)
        self.assertEqual(faces, [(0, 1, 2)])
        self.assertEqual(material_ids, [7])
        self.assertEqual(uvs, [(0.0, 0.0), (1.0, 0.0), (0.0, 1.0)])


@unittest.skipUnless(
    Path(
        os.environ.get("BCRY_C3_ROOT", r"E:\_BlackBox\CE_Test\C3_37_Edit\C3")
    ).is_dir(),
    "C3 test data not available",
)
class C3ImportTests(unittest.TestCase):
    def setUp(self):
        self.c3_root = Path(
            os.environ.get("BCRY_C3_ROOT", r"E:\_BlackBox\CE_Test\C3_37_Edit\C3")
        )

    def test_mixed_cdf_attachments(self):
        cdf = self.c3_root / "Objects/characters/human/us/cell/flanker/cell_flanker.cdf"
        if not cdf.is_file():
            self.skipTest("cell_flanker.cdf not available")
        _model, attachments = ci._read_cdf(cdf)
        suffixes = {Path(binding).suffix.casefold() for _name, binding in attachments}
        self.assertIn(".cgf", suffixes)
        self.assertIn(".skin", suffixes)

    def test_cell_flanker_cdf_import(self):
        cdf = self.c3_root / "Objects/characters/human/us/cell/flanker/cell_flanker.cdf"
        if not cdf.is_file():
            self.skipTest("cell_flanker.cdf not available")
        for obj in list(bpy.data.objects):
            bpy.data.objects.remove(obj, do_unlink=True)
        _armature, meshes = ci.import_cdf(str(cdf), str(self.c3_root))
        self.assertTrue(meshes)
        self.assertTrue(any(obj.type == "MESH" for obj in meshes))

    def test_legacy_mesh_chunk_desc_0800(self):
        source = (
            self.c3_root / "Objects/characters/human/us/cell/attachments/back_proxy.cgf"
        )
        if not source.is_file():
            self.skipTest("back_proxy.cgf not available")
        meshes, _material = ci._read_cgf(source)
        self.assertTrue(meshes)
        self.assertTrue(meshes[0][1][0])


@unittest.skipUnless(
    Path(
        r"F:\Applications\CRYENGINE Launcher\Engines\crytek\cryengine-57-lts\5.7.1"
    ).is_dir(),
    "CryEngine test data not available",
)
class CryEngineShippedAssetTests(unittest.TestCase):
    def test_shipped_cgf(self):
        root = Path(
            r"F:\Applications\CRYENGINE Launcher\Engines\crytek\cryengine-57-lts\5.7.1"
        )
        source = root / "Editor/Objects/arrow.cgf"
        if not source.is_file():
            self.skipTest("arrow.cgf not available")
        meshes, _material = ci._read_cgf(source)
        self.assertTrue(meshes)
        self.assertTrue(meshes[0][1][0])


def main():
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        sys.exit(1)


if __name__ == "__main__":
    main()
