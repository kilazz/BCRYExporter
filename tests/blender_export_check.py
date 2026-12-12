"""Blender 5.2 tests for the CryTools Export Check port.

Run:
    blender -b --factory-startup --python tests/blender_export_check.py
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import bpy

import io_bcry_exporter
from io_bcry_exporter.exporter.validation import blocking_issues, validate_scene


class ExportCheckTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        io_bcry_exporter.register()

    @classmethod
    def tearDownClass(cls):
        io_bcry_exporter.unregister()

    def setUp(self):
        if bpy.context.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        for obj in list(bpy.data.objects):
            bpy.data.objects.remove(obj, do_unlink=True)
        for coll in list(bpy.data.collections):
            if coll.name == "cry_export_nodes" or coll.name.endswith(".cgf"):
                bpy.data.collections.remove(coll)

    def _make_export_object(self):
        root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(root)
        group = bpy.data.collections.new("X.cgf")
        root.children.link(group)
        bpy.ops.mesh.primitive_cube_add(size=1.0)
        obj = bpy.context.active_object
        obj.name = "X"
        obj.data.materials.append(bpy.data.materials.new("X"))
        group.objects.link(obj)
        for collection in list(obj.users_collection):
            if collection != group:
                collection.objects.unlink(obj)
        return obj

    def test_clean_mesh_has_no_blocking_issue(self):
        self._make_export_object()
        issues = validate_scene()
        self.assertEqual(blocking_issues(issues), [])

    def test_export_to_missing_folder_cancels(self):
        import tempfile

        self._make_export_object()
        missing = Path(tempfile.gettempdir()) / "bcry_missing_dir" / "out.dae"
        with self.assertRaises(RuntimeError) as context:
            bpy.ops.bcry.export_to_game(
                "EXEC_DEFAULT", filepath=str(missing), disable_rc=True
            )
        self.assertIn("Output directory does not exist", str(context.exception))

    def test_export_without_path_cancels_before_writing(self):
        self._make_export_object()
        with self.assertRaises(RuntimeError) as context:
            bpy.ops.bcry.export_to_game("EXEC_DEFAULT")
        self.assertIn("export path", str(context.exception))
        with self.assertRaises(RuntimeError) as context:
            bpy.ops.bcry.export_animations("EXEC_DEFAULT")
        self.assertIn("export path", str(context.exception))

    def test_bad_transform_and_scale_are_blocking(self):
        obj = self._make_export_object()
        obj.rotation_euler = (0.3, 0.0, 0.0)
        obj.scale = (2.0, 1.0, 1.0)
        issues = validate_scene()
        blocking = blocking_issues(issues)
        categories = {issue.category for issue in blocking}
        self.assertIn("Transform", categories)
        self.assertGreaterEqual(
            len([issue for issue in blocking if issue.category == "Transform"]), 2
        )

    def test_missing_material_is_blocking(self):
        obj = self._make_export_object()
        obj.data.materials.clear()
        issues = validate_scene()
        blocking = blocking_issues(issues)
        self.assertTrue(any(issue.category == "Material" for issue in blocking))

    def test_nonzero_shape_key_is_warning(self):
        obj = self._make_export_object()
        basis = obj.shape_key_add(name="Basis")
        target = obj.shape_key_add(name="Smile")
        target.value = 0.5
        del basis
        issues = validate_scene()
        self.assertTrue(any(issue.category == "Morph" for issue in issues))
        self.assertEqual(blocking_issues(issues), [])

    def test_export_check_operator_executes(self):
        self._make_export_object()
        result = bpy.ops.bcry.export_check(
            "EXEC_DEFAULT",
            check_vertices=False,
        )
        self.assertIn("FINISHED", result)

    def test_quick_export_is_cancelled_by_blocking_issue(self):
        obj = self._make_export_object()
        obj.rotation_euler = (0.5, 0.0, 0.0)
        try:
            result = bpy.ops.bcry.export_to_game_quick(
                "EXEC_DEFAULT",
                export_check=True,
            )
        except RuntimeError as error:
            # Blender wraps operator `report({"ERROR"})` as RuntimeError.
            self.assertIn("Export Check found 1 blocking issue(s)", str(error))
        else:
            self.assertIn("CANCELLED", result)


def main():
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(ExportCheckTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        sys.exit(1)


if __name__ == "__main__":
    main()
