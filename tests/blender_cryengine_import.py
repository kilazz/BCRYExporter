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

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import bpy
from mathutils import Vector

import io_bcry_exporter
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

    def test_cdf_bone_attachment_relative_transform(self):
        bones = [
            {
                "name": "Root",
                "parent": -1,
                "matrix": (1.0, 0.0, 0.0, 1.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0),
            }
        ]
        record = {
            "name": "Gun",
            "type": "CA_BONE",
            "bone_name": "Root",
            "position": (2.0, 0.0, 0.0),
            "rotation": (1.0, 0.0, 0.0, 0.0),
            "rel_position": (0.0, 3.0, 0.0),
            "rel_rotation": (1.0, 0.0, 0.0, 0.0),
            "has_rel_position": True,
            "has_rel_rotation": True,
        }
        matrix = ci._cdf_attachment_matrix(record, bones)
        self.assertAlmostEqual(matrix.translation.x, 1.0)
        self.assertAlmostEqual(matrix.translation.y, 3.0)
        self.assertAlmostEqual(matrix.translation.z, 0.0)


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
        _model, records = ci._read_cdf_attachment_records(cdf)
        types = {record["type"] for record in records}
        suffixes = {Path(record["binding"]).suffix.casefold() for record in records}
        self.assertIn("CA_BONE", types)
        self.assertIn("CA_SKIN", types)
        self.assertIn(".cgf", suffixes)
        self.assertIn(".skin", suffixes)
        knife = next(record for record in records if record["name"] == "knife")
        self.assertEqual(knife["bone_name"], "Bip01 Spine2")
        self.assertAlmostEqual(knife["position"][0], 0.066953003)
        self.assertEqual(
            knife["rotation"], (0.97448403, 0.12613501, 0.14298899, -0.118425)
        )

    def test_cell_flanker_cdf_import(self):
        cdf = self.c3_root / "Objects/characters/human/us/cell/flanker/cell_flanker.cdf"
        if not cdf.is_file():
            self.skipTest("cell_flanker.cdf not available")
        for obj in list(bpy.data.objects):
            bpy.data.objects.remove(obj, do_unlink=True)
        _armature, objects = ci.import_cdf(str(cdf), str(self.c3_root))
        self.assertTrue(objects)
        self.assertTrue(any(obj.type == "MESH" for obj in objects))
        knife = bpy.data.objects["knife"]
        self.assertEqual(knife.parent_type, "BONE")
        self.assertEqual(knife.parent_bone, "Bip01 Spine2")
        self.assertEqual(knife["cryengine_attachment_type"], "CA_BONE")
        self.assertEqual(knife["cryengine_bone_name"], "Bip01 Spine2")
        self.assertAlmostEqual(knife.matrix_world.translation.x, 0.066953003, places=3)
        left_weapon = bpy.data.objects["left_weapon"]
        self.assertEqual(left_weapon.type, "EMPTY")
        self.assertEqual(left_weapon["cryengine_attachment_type"], "CA_BONE")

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

    def test_shipped_render_skin(self):
        root = Path(
            r"F:\Applications\CRYENGINE Launcher\Engines\crytek\cryengine-57-lts\5.7.1"
        )
        source = (
            root
            / "Templates/cpp/FirstPersonShooter/Assets/Objects/Characters/SampleCharacter/motusBody.skin"
        )
        if not source.is_file():
            self.skipTest("motusBody.skin not available")
        armature, meshes = ci.import_skin(str(source))
        self.assertEqual(len(armature.data.bones), 80)
        self.assertEqual(len(meshes[0].data.vertices), 15683)
        self.assertEqual(len(meshes[0].data.polygons), 19442)


class FixBoneOrientationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        io_bcry_exporter.register()

    @classmethod
    def tearDownClass(cls):
        io_bcry_exporter.unregister()

    def test_rest_pose_is_preserved(self):
        root = REPO_ROOT / "examples" / "Player SDK"
        cdf = root / "player_sdk.cdf"
        if not cdf.is_file():
            self.skipTest("player_sdk.cdf not available")
        for obj in list(bpy.data.objects):
            bpy.data.objects.remove(obj, do_unlink=True)
        armature, _objects = ci.import_cdf(str(cdf), str(root))
        names = ("Bip01 Pelvis", "Bip01 Head", "Bip01 L Thigh", "Bip01 R Thigh")
        before = {name: tuple(armature.data.bones[name].tail_local) for name in names}
        self.assertIn("bcry_bone_orientations", armature)

        bpy.ops.object.select_all(action="DESELECT")
        armature.select_set(True)
        bpy.context.view_layer.objects.active = armature
        result = bpy.ops.bcry.fix_bone_orientations()
        self.assertEqual(result, {"FINISHED"})
        for name in names:
            after = tuple(armature.data.bones[name].tail_local)
            for expected, actual in zip(before[name], after):
                self.assertAlmostEqual(expected, actual, places=5)

    def test_legacy_armature_without_metadata_is_unchanged(self):
        root = REPO_ROOT / "examples" / "Player SDK"
        cdf = root / "player_sdk.cdf"
        if not cdf.is_file():
            self.skipTest("player_sdk.cdf not available")
        for obj in list(bpy.data.objects):
            bpy.data.objects.remove(obj, do_unlink=True)
        armature, _objects = ci.import_cdf(str(cdf), str(root))
        del armature["bcry_bone_orientations"]
        del armature["bcry_source_chr"]
        names = ("Bip01 Pelvis", "Bip01 Head", "Bip01 L Thigh")
        before = {name: tuple(armature.data.bones[name].tail_local) for name in names}
        bpy.ops.object.select_all(action="DESELECT")
        armature.select_set(True)
        bpy.context.view_layer.objects.active = armature
        bpy.ops.bcry.fix_bone_orientations(chr_file="")
        for name in names:
            after = tuple(armature.data.bones[name].tail_local)
            for expected, actual in zip(before[name], after):
                self.assertAlmostEqual(expected, actual, places=5)

    def test_exact_restore_from_chr_without_metadata(self):
        root = REPO_ROOT / "examples" / "Player SDK"
        cdf = root / "player_sdk.cdf"
        chr_path = root / "player_sdk.chr"
        if not cdf.is_file() or not chr_path.is_file():
            self.skipTest("Player SDK test data not available")
        for obj in list(bpy.data.objects):
            bpy.data.objects.remove(obj, do_unlink=True)
        armature, _objects = ci.import_cdf(str(cdf), str(root))
        del armature["bcry_bone_orientations"]
        del armature["bcry_source_chr"]
        original = armature.data.bones["Bip01 Head"]
        expected_axis = (original.tail_local - original.head_local).normalized()
        expected_tail = tuple(original.tail_local)

        bpy.ops.object.select_all(action="DESELECT")
        armature.select_set(True)
        bpy.context.view_layer.objects.active = armature
        bpy.ops.object.mode_set(mode="EDIT")
        head = armature.data.edit_bones["Bip01 Head"]
        head.tail = head.head + Vector((0.0, 0.0, 0.2))
        bpy.ops.object.mode_set(mode="OBJECT")

        result = bpy.ops.bcry.fix_bone_orientations(
            chr_file=str(chr_path),
            preserve_bone_length=True,
        )
        self.assertIn("FINISHED", result)
        restored = armature.data.bones["Bip01 Head"]
        actual_axis = (restored.tail_local - restored.head_local).normalized()
        self.assertGreater(actual_axis.dot(expected_axis), 0.999)
        self.assertAlmostEqual(restored.length, 0.2, places=5)

        result = bpy.ops.bcry.fix_bone_orientations(
            chr_file=str(chr_path),
            preserve_bone_length=False,
        )
        self.assertIn("FINISHED", result)
        actual = tuple(armature.data.bones["Bip01 Head"].tail_local)
        for expected_value, actual_value in zip(expected_tail, actual):
            self.assertAlmostEqual(expected_value, actual_value, places=5)


def main():
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        sys.exit(1)


if __name__ == "__main__":
    main()
