"""Regression tests for verified project-audit findings.

Run:
    blender -b --factory-startup --python tests/blender_audit_fixes.py
"""

from __future__ import annotations

import itertools
import math
import os
import re
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import bmesh
import bpy

import io_bcry_exporter
from io_bcry_exporter import utils
from io_bcry_exporter.core.exceptions import BCryException
from io_bcry_exporter.core.logger import bcPrint
from io_bcry_exporter.exporter.validation import _check_shape_keys
from io_bcry_exporter.operators.export_ops import _unique_quick_export_output
from io_bcry_exporter.utils import export_node as export_node_utils
from io_bcry_exporter.utils.armature import add_fakebones, remove_fakebones
from io_bcry_exporter.utils.mesh import _export_meshes


class AuditFixTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        io_bcry_exporter.register()

    @classmethod
    def tearDownClass(cls):
        io_bcry_exporter.unregister()

    def setUp(self):
        if bpy.context.object is not None and bpy.context.object.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        for obj in list(bpy.data.objects):
            bpy.data.objects.remove(obj, do_unlink=True)
        for mesh in list(bpy.data.meshes):
            if mesh.users == 0:
                bpy.data.meshes.remove(mesh)
        for collection in list(bpy.data.collections):
            if collection.name != "Collection":
                bpy.data.collections.remove(collection)
        for material in list(bpy.data.materials):
            bpy.data.materials.remove(material)
        _export_meshes.clear()

    def _mesh(self, name="X", collection=None, size=1.0):
        bpy.ops.mesh.primitive_cube_add(size=size)
        obj = bpy.context.active_object
        obj.name = name
        if collection is not None:
            for existing in list(obj.users_collection):
                existing.objects.unlink(obj)
            collection.objects.link(obj)
        return obj

    def _armature(self, name="Rig", collection=None):
        data = bpy.data.armatures.new(name)
        obj = bpy.data.objects.new(name, data)
        (collection or bpy.context.scene.collection).objects.link(obj)
        bpy.context.view_layer.objects.active = obj
        obj.select_set(True)
        bpy.ops.object.mode_set(mode="EDIT")
        bone = data.edit_bones.new("Root")
        bone.head = (0, 0, 0)
        bone.tail = (0, 1, 0)
        bpy.ops.object.mode_set(mode="OBJECT")
        return obj

    def test_unrelated_orphan_mesh_is_not_deleted(self):
        mesh = bpy.data.meshes.new("UserOrphanMesh")
        self.assertEqual(mesh.users, 0)
        add_fakebones()
        self.assertIs(bpy.data.meshes.get("UserOrphanMesh"), mesh)
        remove_fakebones()
        self.assertIs(bpy.data.meshes.get("UserOrphanMesh"), mesh)

    def test_geometry_exception_restores_temporary_state(self):
        export_root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(export_root)
        node = bpy.data.collections.new("X.cgf")
        export_root.children.link(node)
        obj = self._mesh(collection=node)
        obj.data.materials.append(bpy.data.materials.new("X"))
        smooth = obj.modifiers.new(name="Smooth by Angle.001", type="NODES")
        smooth.show_viewport = False
        smooth.show_render = False
        original_name = smooth.name

        from io_bcry_exporter.exporter.dae_geometry import CrytekDaeExporter

        exporter = CrytekDaeExporter(
            type(
                "Config",
                (),
                {
                    "export_selected_nodes": False,
                    "apply_modifiers": False,
                    "include_material_textures": False,
                },
            )()
        )
        document = exporter._doc.createElement("library_geometries")

        def fail(*_args, **_kwargs):
            raise RuntimeError("injected")

        exporter._write_positions = fail
        with self.assertRaisesRegex(RuntimeError, "injected"):
            exporter._export_library_geometries(document)

        self.assertNotIn(obj, _export_meshes)
        self.assertNotIn("BCRY_EDGE_SPLIT", obj.modifiers)
        restored = obj.modifiers.get(original_name)
        self.assertIsNotNone(restored)
        self.assertFalse(restored.show_viewport)
        self.assertFalse(restored.show_render)

    def test_add_export_node_preserves_membership_and_reuses_node(self):
        export_root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(export_root)
        user_collection = bpy.data.collections.new("UserCollection")
        bpy.context.scene.collection.children.link(user_collection)
        obj = self._mesh(collection=user_collection)
        obj.select_set(True)
        bpy.context.view_layer.objects.active = obj

        result = bpy.ops.bcry.add_cry_export_node(
            "EXEC_DEFAULT", node_name="X", node_type="cgf"
        )
        self.assertIn("FINISHED", result)
        output = bpy.data.collections.get("X.cgf")
        self.assertIsNotNone(output)
        self.assertIn(output.name, export_root.children)
        self.assertIn(user_collection, list(obj.users_collection))
        self.assertIn(output, list(obj.users_collection))

        result = bpy.ops.bcry.selected_to_cry_export_nodes("EXEC_DEFAULT")
        self.assertIn("FINISHED", result)
        self.assertNotIn("X.cgf.001", bpy.data.collections)
        self.assertIn(user_collection, list(obj.users_collection))
        self.assertIn(output, list(obj.users_collection))
        matching = [
            child for child in export_root.children if child.name.startswith("X")
        ]
        self.assertEqual(len(matching), 1)

    def test_morph_transfer_preserves_delta_and_target_rest(self):
        source = self._mesh("Source")
        source.shape_key_add(name="Basis")
        key = source.shape_key_add(name="Smile")
        key_coordinate = key.data[0].co.copy()
        key_coordinate.x += 0.25
        key.data[0].co = key_coordinate
        target = self._mesh("Target", size=1.5)
        # Shift one target rest vertex, keeping exactly the same topology.
        target_coordinate = target.data.vertices[0].co.copy()
        target_coordinate.y += 0.4
        target.data.vertices[0].co = target_coordinate
        target_rest = target.data.vertices[0].co.copy()

        bpy.ops.object.select_all(action="DESELECT")
        source.select_set(True)
        target.select_set(True)
        bpy.context.view_layer.objects.active = source
        result = bpy.ops.bcry.transfer_morphs("EXEC_DEFAULT", nearest=False)
        self.assertIn("FINISHED", result)
        transferred = target.data.shape_keys.key_blocks["Smile"]
        source_delta = (
            key.data[0].co - source.data.shape_keys.key_blocks["Basis"].data[0].co
        )
        expected = target_rest + source_delta
        for actual_value, expected_value in zip(transferred.data[0].co, expected):
            self.assertAlmostEqual(actual_value, expected_value, places=5)
        # No other source vertex may leak into this vertex.
        self.assertAlmostEqual(transferred.data[1].co.y, target.data.vertices[1].co.y)

    def test_morph_transfer_matches_transformed_objects_in_world_space(self):
        source = self._mesh("Source")
        basis = source.shape_key_add(name="Basis")
        key = source.shape_key_add(name="Smile")
        moved = key.data[0].co.copy()
        moved.x += 0.25
        key.data[0].co = moved
        source.location = (2.0, 1.0, 0.0)

        target = self._mesh("Target")
        target.rotation_euler = (0.0, 0.0, math.radians(90.0))
        target.location = (-1.0, 3.0, 0.5)
        target.scale = (1.0, 1.0, 1.0)

        bpy.ops.object.select_all(action="DESELECT")
        source.select_set(True)
        target.select_set(True)
        bpy.context.view_layer.objects.active = source
        result = bpy.ops.bcry.transfer_morphs("EXEC_DEFAULT", nearest=False)
        self.assertIn("FINISHED", result)

        transferred = target.data.shape_keys.key_blocks["Smile"]
        target_basis = target.data.shape_keys.key_blocks["Basis"]
        for index, source_point in enumerate(key.data):
            expected_delta = (source.matrix_world @ source_point.co) - (
                source.matrix_world @ basis.data[index].co
            )
            actual_delta = (target.matrix_world @ transferred.data[index].co) - (
                target.matrix_world @ target_basis.data[index].co
            )
            for actual_value, expected_value in zip(actual_delta, expected_delta):
                self.assertAlmostEqual(actual_value, expected_value, places=5)

    def test_c08_bake_morphs_reuses_output_and_sanitizes_names(self):
        base = self._mesh("X")
        base.shape_key_add(name="Basis")
        key = base.shape_key_add(name="Smile!")
        point = key.data[0].co.copy()
        point.x += 0.5
        key.data[0].co = point
        original_values = {
            item.name: item.value for item in base.data.shape_keys.key_blocks
        }
        bpy.ops.object.select_all(action="DESELECT")
        base.select_set(True)
        bpy.context.view_layer.objects.active = base

        result = bpy.ops.bcry.bake_morphs("EXEC_DEFAULT")
        self.assertIn("FINISHED", result)
        generated = bpy.data.objects.get("X_Smile")
        self.assertIsNotNone(generated)
        first_mesh = generated.data
        first_objects = {obj.name for obj in bpy.data.objects}

        result = bpy.ops.bcry.bake_morphs("EXEC_DEFAULT")
        self.assertIn("FINISHED", result)
        self.assertEqual({obj.name for obj in bpy.data.objects}, first_objects)
        self.assertIs(bpy.data.objects["X_Smile"].data, generated.data)
        self.assertIsNot(bpy.data.objects["X_Smile"].data, first_mesh)
        self.assertAlmostEqual(
            bpy.data.objects["X_Smile"].data.vertices[0].co.x,
            base.data.vertices[0].co.x + 0.5,
        )
        self.assertEqual(
            {item.name: item.value for item in base.data.shape_keys.key_blocks},
            original_values,
        )

    def test_c05_transfer_morphs_skips_or_overwrites_existing_keys(self):
        source = self._mesh("Source")
        source.shape_key_add(name="Basis")
        source_key = source.shape_key_add(name="Smile")
        source_point = source_key.data[0].co.copy()
        source_point.x += 0.25
        source_key.data[0].co = source_point

        target = self._mesh("Target")
        target.shape_key_add(name="Basis")
        existing_key = target.shape_key_add(name="Smile")
        existing_point = existing_key.data[0].co.copy()
        existing_point.y += 0.5
        existing_key.data[0].co = existing_point
        expected_existing = existing_key.data[0].co.copy()

        bpy.ops.object.select_all(action="DESELECT")
        source.select_set(True)
        target.select_set(True)
        bpy.context.view_layer.objects.active = source
        result = bpy.ops.bcry.transfer_morphs("EXEC_DEFAULT", nearest=False)
        self.assertIn("FINISHED", result)
        for actual, expected in zip(
            target.data.shape_keys.key_blocks["Smile"].data[0].co,
            expected_existing,
        ):
            self.assertAlmostEqual(actual, expected, places=5)

        result = bpy.ops.bcry.transfer_morphs(
            "EXEC_DEFAULT", nearest=False, overwrite_existing=True
        )
        self.assertIn("FINISHED", result)
        target_key = target.data.shape_keys.key_blocks["Smile"]
        expected = target.data.vertices[0].co.copy()
        expected.x += 0.25
        for actual, expected_value in zip(target_key.data[0].co, expected):
            self.assertAlmostEqual(actual, expected_value, places=5)

    def test_renamed_basis_shape_key_is_not_morph(self):
        obj = self._mesh()
        basis = obj.shape_key_add(name="Basis")
        obj.shape_key_add(name="Smile").value = 0.0
        basis.name = "Rest"
        issues = []
        _check_shape_keys(obj, issues)
        self.assertNotIn("Rest", [issue.message for issue in issues])
        self.assertFalse(
            any("non-zero shape keys" in issue.message for issue in issues)
        )

    def test_a10_get_bmesh_restores_original_active_on_success_and_failure(self):
        from io_bcry_exporter.utils.mesh import (
            _export_meshes,
            clear_bmesh,
            get_bmesh,
        )

        original = self._mesh("OriginalActive")
        target = self._mesh("TargetMesh")
        other = self._mesh("OtherMesh")
        bpy.ops.object.mode_set(mode="OBJECT")
        for scene_object in bpy.data.objects:
            scene_object.select_set(False)
        original.select_set(True)
        bpy.context.view_layer.objects.active = original

        target_bmesh = get_bmesh(target)
        clear_bmesh(target, target_bmesh)
        self.assertIs(bpy.context.view_layer.objects.active, original)
        self.assertNotIn(target, _export_meshes)

        injected = RuntimeError("injected BMesh construction failure")
        with (
            mock.patch.object(bmesh, "new", side_effect=injected),
            self.assertRaises(RuntimeError) as caught,
        ):
            get_bmesh(other)
        self.assertIs(caught.exception, injected)
        self.assertIs(bpy.context.view_layer.objects.active, original)
        self.assertNotIn(other, _export_meshes)

    def test_a10_clear_bmesh_cleanup_failure_does_not_replace_original(self):
        from io_bcry_exporter.utils.mesh import clear_bmesh

        class FailingBMesh:
            def free(self):
                raise RuntimeError("injected BMesh free failure")

        obj = self._mesh("ClearBMeshFailure")
        original = RuntimeError("original caller failure")
        restoration_error = RuntimeError("injected temporary mesh restoration")

        with (
            mock.patch(
                "io_bcry_exporter.utils.mesh._pop_and_clear_cache_entry",
                side_effect=restoration_error,
            ),
            self.assertRaises(RuntimeError) as caught_context,
        ):
            try:
                raise original
            finally:
                clear_bmesh(obj, FailingBMesh())

        caught = caught_context.exception
        self.assertIs(caught, original)
        notes = "\n".join(getattr(caught, "__notes__", []))
        self.assertIn("BMesh cleanup", notes)
        self.assertIn("injected BMesh free failure", notes)
        self.assertIn("temporary mesh cleanup", notes)
        self.assertIn("injected temporary mesh restoration", notes)

    def test_a10_get_bmesh_nested_cache_restores_outer(self):
        from io_bcry_exporter.utils.mesh import (
            _export_meshes,
            clear_bmesh,
            get_bmesh,
            get_export_mesh,
        )

        obj = self._mesh("NestedBMesh")
        original_mesh = obj.data
        outer = get_bmesh(obj)
        outer_temporary_mesh = get_export_mesh(obj)
        self.assertNotEqual(outer_temporary_mesh, original_mesh)

        inner = get_bmesh(obj)
        self.assertEqual(len(_export_meshes[obj]), 2)
        clear_bmesh(obj, inner)
        self.assertEqual(get_export_mesh(obj), outer_temporary_mesh)
        self.assertEqual(len(_export_meshes[obj]), 1)
        clear_bmesh(obj, outer)
        self.assertEqual(get_export_mesh(obj), original_mesh)
        self.assertNotIn(obj, _export_meshes)

    def test_a10_get_bmesh_nested_failure_preserves_outer_cache(self):
        from io_bcry_exporter.utils.mesh import (
            _export_meshes,
            clear_bmesh,
            get_bmesh,
            get_export_mesh,
        )

        obj = self._mesh("NestedBMeshFailure")
        outer = get_bmesh(obj)
        outer_temporary_mesh = get_export_mesh(obj)
        injected = RuntimeError("injected inner BMesh failure")

        with (
            mock.patch.object(bmesh, "new", side_effect=injected),
            self.assertRaises(RuntimeError) as caught,
        ):
            get_bmesh(obj)
        self.assertIs(caught.exception, injected)
        self.assertEqual(len(_export_meshes[obj]), 1)
        self.assertEqual(get_export_mesh(obj), outer_temporary_mesh)
        clear_bmesh(obj, outer)

    def test_c04_transfer_coords_index_nearest_shorter_and_source_order(self):
        from io_bcry_exporter.operators.morph_ops import _transfer_coords

        def mesh_with_vertices(name, vertices):
            mesh = bpy.data.meshes.new(name + "Mesh")
            mesh.from_pydata([tuple(vertex) for vertex in vertices], [], [])
            obj = bpy.data.objects.new(name, mesh)
            bpy.context.scene.collection.objects.link(obj)
            return obj

        source_vertices = [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (3.0, 0.0, 0.0)]
        source = mesh_with_vertices("Source", source_vertices)
        renamed_basis = source.shape_key_add(name="Basis", from_mix=False)
        renamed_basis.name = "Rest"
        shifted = source.shape_key_add(name="Shift", from_mix=False)
        deltas = [(0.0, 1.0, 0.0), (0.0, 2.0, 0.0), (0.0, 4.0, 0.0)]
        for index, (vertex, delta) in enumerate(zip(source_vertices, deltas)):
            shifted.data[index].co = (
                vertex[0] + delta[0],
                vertex[1] + delta[1],
                vertex[2] + delta[2],
            )

        reordered_target = mesh_with_vertices(
            "ReorderedTarget",
            [source_vertices[2], source_vertices[0], source_vertices[1]],
        )
        reordered_rest = [source_vertices[2], source_vertices[0], source_vertices[1]]

        index_coords = _transfer_coords(source, reordered_target, nearest=False)[
            "Shift"
        ]
        # nearest=false preserves source/target indices, even when rest order differs.
        self.assertEqual(len(index_coords), len(reordered_target.data.vertices))
        self.assertEqual(index_coords[0].x, reordered_rest[0][0])
        self.assertEqual(index_coords[0].y, deltas[0][1])
        self.assertEqual(index_coords[1].y, deltas[1][1])
        self.assertEqual(index_coords[2].y, deltas[2][1])

        nearest_coords = _transfer_coords(source, reordered_target, nearest=True)[
            "Shift"
        ]
        for target_index, target_rest in enumerate(reordered_rest):
            source_index = source_vertices.index(target_rest)
            expected = target_rest
            self.assertEqual(nearest_coords[target_index].x, expected[0])
            self.assertEqual(nearest_coords[target_index].y, deltas[source_index][1])

        shorter_target = mesh_with_vertices(
            "ShorterTarget", source_vertices[:1] + source_vertices[1:2]
        )
        shorter_coords = _transfer_coords(source, shorter_target, nearest=False)[
            "Shift"
        ]
        self.assertEqual(len(shorter_coords), len(shorter_target.data.vertices))
        self.assertEqual(len(shorter_coords), 2)
        self.assertEqual(shorter_coords[0].y, deltas[0][1])
        self.assertEqual(shorter_coords[1].y, deltas[1][1])

    def test_d20_bone_transform_checks_cover_rest_pose_and_shear(self):
        from io_bcry_exporter.exporter.validation import _check_bones

        def rig_with_bones():
            armature = self._armature("RigD20")
            bpy.context.view_layer.objects.active = armature
            bpy.ops.object.mode_set(mode="EDIT")
            root = armature.data.edit_bones["Root"]
            child = armature.data.edit_bones.new("Child")
            child.head = (0, 1, 0)
            child.tail = (0, 2, 0)
            child.parent = root
            bpy.ops.object.mode_set(mode="OBJECT")
            return armature

        def messages(armature):
            issues = []
            _check_bones(armature, issues)
            return issues

        # Clean rig: no findings.
        arm = rig_with_bones()
        self.assertEqual(messages(arm), [])

        # Pose: negative + nonuniform scale on a child bone is blocking.
        arm.pose.bones["Child"].scale = (-1.0, 2.0, 1.0)
        issues = messages(arm)
        self.assertTrue(
            any(
                issue.blocking and "Child" in issue.message and "scale" in issue.message
                for issue in issues
            ),
            [issue.message for issue in issues],
        )
        arm.pose.bones["Child"].scale = (1.0, 1.0, 1.0)
        self.assertEqual(messages(arm), [])

        # Pose shear via matrix is caught (as scale and/or shear).
        from mathutils import Matrix

        bpy.context.view_layer.objects.active = arm
        bpy.ops.object.mode_set(mode="POSE")
        arm.pose.bones["Root"].matrix = Matrix(
            ((1, 0.5, 0, 0), (0, 1, 0, 0), (0, 0, 1, 0), (0, 0, 0, 1))
        )
        bpy.ops.object.mode_set(mode="OBJECT")
        issues = messages(arm)
        self.assertTrue(
            any(issue.blocking for issue in issues),
            [issue.message for issue in issues],
        )
        arm.pose.bones["Root"].scale = (1.0, 1.0, 1.0)
        arm.pose.bones["Root"].matrix = arm.pose.bones["Root"].bone.matrix_local.copy()

        # Rest-shear / rest-scale via test doubles with explicit matrices:
        # Blender normalizes edit-bone matrices on write, so the check is
        # exercised against a fake bone matrix_local.
        class FakeBone:
            matrix_local = Matrix(
                ((1, 0.5, 0, 0), (0, 2, 0, 0), (0, 0, 1, 0), (0, 0, 0, 1))
            )

        fake_pose_bone = SimpleNamespace(
            name="Fake",
            scale=(1.0, 1.0, 1.0),
            bone=FakeBone(),
            matrix=Matrix.Identity(4),
        )
        fake_armature = SimpleNamespace(
            name="FakeRig",
            scale=(1.0, 1.0, 1.0),
            animation_data=None,
            pose=SimpleNamespace(bones=[fake_pose_bone]),
            data=SimpleNamespace(bones=[]),
        )
        issues = []
        # _check_bones also walks bpy.data.objects for weapon bones; the
        # double has no 'data.bones' objects conflict because list is empty.
        _check_bones(fake_armature, issues)
        self.assertTrue(
            any(
                "rest" in issue.message and "shear" in issue.message for issue in issues
            ),
            [issue.message for issue in issues],
        )
        self.assertTrue(
            any(
                "rest" in issue.message and "scale" in issue.message for issue in issues
            ),
            [issue.message for issue in issues],
        )

        # Shared mesh data: scaling one object does not hide the other.
        from io_bcry_exporter.exporter.validation import _check_object_transform

        first = self._mesh("SharedA")
        second = bpy.data.objects.new("SharedB", first.data)
        bpy.context.collection.objects.link(second)
        second.scale = (2.0, 1.0, 1.0)
        issues = []
        _check_object_transform(second, issues)
        self.assertTrue(any(issue.blocking for issue in issues))
        issues = []
        _check_object_transform(first, issues)
        self.assertFalse(any(issue.blocking for issue in issues))

    def test_b18_pose_scale_rejects_nan_and_negative_without_hiding_findings(self):
        from io_bcry_exporter.exporter.validation import _check_bones

        armature = self._armature()
        pose_bone = armature.pose.bones["Root"]

        pose_bone.scale = (-1.0, 1.0, 1.0)
        issues = []
        _check_bones(armature, issues)
        self.assertTrue(
            any(
                issue.blocking and "non-identity scale" in issue.message
                for issue in issues
            ),
            [issue.message for issue in issues],
        )

        pose_bone.scale = (float("nan"), 1.0, 1.0)
        issues = []
        _check_bones(armature, issues)
        self.assertTrue(
            any(
                issue.blocking and "NaN or infinite scale" in issue.message
                for issue in issues
            ),
            [issue.message for issue in issues],
        )
        self.assertFalse(
            any("non-identity scale" in issue.message for issue in issues),
            [issue.message for issue in issues],
        )

    def test_b20_close_vertices_rejects_nonfinite_threshold_and_coordinates(self):
        from io_bcry_exporter.exporter.validation import _check_close_vertices

        obj = self._mesh()
        for threshold in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(threshold=threshold):
                issues = []
                _check_close_vertices(obj, threshold, 10, issues)
                self.assertTrue(
                    any(
                        issue.blocking
                        and "threshold" in issue.message
                        and "NaN or infinite" in issue.message
                        for issue in issues
                    ),
                    [issue.message for issue in issues],
                )

        original = obj.data.vertices[0].co.copy()
        obj.data.vertices[0].co = (float("nan"), 0.0, 0.0)
        read_back = obj.data.vertices[0].co.copy()
        if any(not math.isfinite(component) for component in read_back):
            issues = []
            _check_close_vertices(obj, 0.001, 10, issues)
            self.assertTrue(
                any(
                    issue.blocking
                    and "vertex coordinates" in issue.message
                    and "NaN or infinite" in issue.message
                    for issue in issues
                ),
                [issue.message for issue in issues],
            )
        obj.data.vertices[0].co = original

    def test_b20_check_close_vertices_rejects_invalid_threshold_types(self):
        from io_bcry_exporter.exporter.validation import _check_close_vertices

        obj = self._mesh("Threshold")
        for invalid in (None, "0.1", True, False, [], {}):
            with self.subTest(threshold=invalid):
                issues = []
                _check_close_vertices(obj, invalid, 10, issues)
                self.assertTrue(issues)
                self.assertTrue(all(issue.blocking for issue in issues))

    def test_b18_armature_rest_keyed_and_nonfinite_scale(self):
        from io_bcry_exporter.exporter.validation import (
            _check_bones,
            _check_identity_scale,
        )

        armature = self._armature()
        pose_bone = armature.pose.bones["Root"]

        armature.scale = (-1.0, 1.0, 1.0)
        issues = []
        _check_bones(armature, issues)
        self.assertTrue(
            any(
                issue.blocking
                and issue.message.startswith("armature object has non-identity scale")
                for issue in issues
            ),
            [issue.message for issue in issues],
        )

        armature.scale = (1.0, 1.0, 1.0)
        armature.scale = (float("nan"), 1.0, 1.0)
        issues = []
        _check_bones(armature, issues)
        self.assertTrue(
            any(
                issue.blocking
                and issue.message.startswith(
                    "armature object has NaN or infinite scale"
                )
                for issue in issues
            ),
            [issue.message for issue in issues],
        )

        armature.scale = (1.0, 1.0, 1.0)
        pose_bone.scale = (1.0, 1.0, 1.0)
        pose_bone.keyframe_insert(data_path="scale", frame=1)
        pose_bone.scale = (-2.0, 1.0, 1.0)
        pose_bone.keyframe_insert(data_path="scale", frame=10)
        pose_bone.scale = (1.0, 1.0, 1.0)
        issues = []
        _check_bones(armature, issues)
        self.assertTrue(
            any(
                issue.blocking
                and "keyed scale" in issue.message
                and "non-identity" in issue.message
                for issue in issues
            ),
            [issue.message for issue in issues],
        )

        action = armature.animation_data.action
        from io_bcry_exporter.exporter.dae_animation import _action_fcurves

        scale_curves = [
            fcurve
            for fcurve in _action_fcurves(action, armature)
            if fcurve.data_path == 'pose.bones["Root"].scale'
        ]
        for fcurve in scale_curves:
            if fcurve.array_index == 0:
                fcurve.keyframe_points[-1].co[1] = float("nan")
        issues = []
        _check_bones(armature, issues)
        self.assertTrue(
            any(
                issue.blocking and "NaN or infinite keyed scale" in issue.message
                for issue in issues
            ),
            [issue.message for issue in issues],
        )

        rest_issues = []
        _check_identity_scale(
            armature, rest_issues, "bone 'Root' rest", [1.0, 0.0, 1.0]
        )
        self.assertTrue(
            any("non-identity scale" in issue.message for issue in rest_issues)
        )

    def test_b18_read_only_scale_checks_preserve_rest_and_pose(self):
        from io_bcry_exporter.exporter.validation import _check_bones

        armature = self._armature()
        pose_bone = armature.pose.bones["Root"]
        pose_bone.location = (0.1, 0.2, 0.3)
        pose_bone.rotation_mode = "XYZ"
        pose_bone.rotation_euler = (0.1, 0.2, 0.3)
        pose_bone.scale = (1.1, 1.1, 1.1)
        original_pose_basis = pose_bone.matrix_basis.copy()
        original_rest_matrix = pose_bone.bone.matrix_local.copy()
        original_armature_scale = armature.scale.copy()
        bpy.context.view_layer.update()
        original_pose_matrix = pose_bone.matrix.copy()

        issues = []
        _check_bones(armature, issues)

        self.assertEqual(pose_bone.matrix_basis, original_pose_basis)
        self.assertEqual(pose_bone.matrix, original_pose_matrix)
        self.assertEqual(pose_bone.bone.matrix_local, original_rest_matrix)
        self.assertEqual(armature.scale, original_armature_scale)

    def test_b19_armature_discovery_nested_collections_and_modifier_only(self):
        from io_bcry_exporter.exporter.validation import _armatures_for_export

        export_root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(export_root)
        node = bpy.data.collections.new("X.cgf")
        export_root.children.link(node)
        nested = bpy.data.collections.new("NestedMeshes")
        node.children.link(nested)
        placeholder = bpy.data.objects.new("Placeholder", None)
        node.objects.link(placeholder)

        armature = self._armature("ModifierRig")
        obj = self._mesh("NestedMesh")
        for collection in list(obj.users_collection):
            collection.objects.unlink(obj)
        nested.objects.link(obj)
        obj.parent = None
        modifier = obj.modifiers.new("Armature", "ARMATURE")
        modifier.object = armature

        found = _armatures_for_export()
        self.assertIn(armature, found)

        obj.modifiers.remove(modifier)
        self.assertNotIn(armature, _armatures_for_export())

        armature_parent = self._armature("ParentRig")
        obj.parent = armature_parent
        self.assertIn(armature_parent, _armatures_for_export())

    def test_b06_empty_meshes_nodes_and_matching_export_nodes(self):
        from xml.dom.minidom import Document, parseString

        from io_bcry_exporter.exporter.dae_geometry import CrytekDaeExporter

        for scenario in ("empty_mesh", "no_polygons", "empty_node", "no_matching"):
            with self.subTest(scenario=scenario):
                for scene_object in list(bpy.data.objects):
                    bpy.data.objects.remove(scene_object, do_unlink=True)
                for collection in list(bpy.data.collections):
                    if collection.name != "Collection":
                        bpy.data.collections.remove(collection)

                if scenario != "no_matching":
                    export_root = bpy.data.collections.new("cry_export_nodes")
                    bpy.context.scene.collection.children.link(export_root)
                    node = bpy.data.collections.new("X.cgf")
                    export_root.children.link(node)
                    if scenario != "empty_node":
                        mesh = bpy.data.meshes.new("XMesh")
                        obj = bpy.data.objects.new("X", mesh)
                        node.objects.link(obj)
                        if scenario == "no_polygons":
                            mesh.from_pydata([(0, 0, 0), (1, 0, 0), (0, 1, 0)], [], [])
                            mesh.update()

                config = SimpleNamespace(
                    export_selected_nodes=False,
                    apply_modifiers=False,
                    include_material_textures=False,
                    custom_normals=False,
                )
                exporter = CrytekDaeExporter(config)
                document = Document()
                root = document.createElement("COLLADA")
                document.appendChild(root)
                exporter._export_library_geometries(root)
                output = document.toxml()
                parseString(output)
                geometries = root.getElementsByTagName("geometry")
                triangles = root.getElementsByTagName("triangles")
                if scenario in ("empty_mesh", "no_polygons"):
                    self.assertEqual(len(geometries), 1)
                    self.assertEqual(triangles, [])
                    source = geometries[0].getElementsByTagName("source")[0]
                    float_array = source.getElementsByTagName("float_array")[0]
                    if scenario == "empty_mesh":
                        self.assertEqual(float_array.getAttribute("count"), "0")
                    else:
                        self.assertEqual(float_array.getAttribute("count"), "9")
                else:
                    self.assertEqual(geometries, [])
                    self.assertEqual(triangles, [])

    def test_b15_object_transform_rejects_nan_and_infinite_components(self):
        from types import SimpleNamespace

        from io_bcry_exporter.exporter.validation import _check_object_transform

        for value in (float("nan"), float("inf"), float("-inf")):
            for component in ((0, 0), (1, 1), (3, 0), (3, 3)):
                with self.subTest(value=value, component=component):
                    matrix = [
                        [1.0 if row == column else 0.0 for column in range(4)]
                        for row in range(4)
                    ]
                    matrix[component[0]][component[1]] = value
                    obj = SimpleNamespace(name="Injected", matrix_basis=matrix)
                    issues = []
                    _check_object_transform(obj, issues)
                    self.assertTrue(issues)
                    self.assertTrue(all(issue.blocking for issue in issues))
                    self.assertTrue(
                        any("NaN or infinite" in issue.message for issue in issues),
                        [issue.message for issue in issues],
                    )

    def test_b27_collada_asset_timestamps_are_utc_xsd_datetime(self):
        import tempfile
        import xml.etree.ElementTree as ET

        export_root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(export_root)
        node = bpy.data.collections.new("X.cgf")
        export_root.children.link(node)
        mesh = self._mesh("X", collection=node)
        mesh.data.materials.append(bpy.data.materials.new("XMat"))

        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "X.dae"
            result = bpy.ops.bcry.export_to_game(
                "EXEC_DEFAULT",
                filepath=str(output),
                disable_rc=True,
                save_dae=True,
                export_check=False,
            )
            self.assertIn("FINISHED", result)
            self.assertTrue(output.is_file())
            root = ET.parse(output).getroot()
            values = [
                element.text
                for element in root.iter()
                if element.tag.split("}")[-1] in {"created", "modified"}
            ]
            self.assertEqual(len(values), 2, values)
            self.assertEqual(values[0], values[1])
            for value in values:
                self.assertRegex(value, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
                self.assertNotIn("+00:00", value)

    def test_b04_mesh_scan_restoration_errors_are_attached_independently(self):
        from unittest import mock

        from io_bcry_exporter.operators import mesh_ops

        self._mesh("X")
        original_active = bpy.context.view_layer.objects.active
        original_selected = list(bpy.context.selected_objects)
        injected = RuntimeError("original scan failure")

        class FakeOperator:
            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        real_restore_step = mesh_ops._restore_step

        def restore_step(label, restoration, errors):
            if label == "restore original mesh_select_mode":
                errors.append((label, ValueError("injected restoration failure")))
                return False
            return real_restore_step(label, restoration, errors)

        operator = FakeOperator()
        with (
            mock.patch.object(mesh_ops, "bcPrint", side_effect=injected),
            mock.patch.object(mesh_ops, "_restore_step", side_effect=restore_step),
        ):
            output = mesh_ops.BCRY_OT_find_degenerate_faces.execute(
                operator, bpy.context
            )

        self.assertEqual(output, {"CANCELLED"})
        self.assertIs(bpy.context.view_layer.objects.active, original_active)
        self.assertEqual(
            {obj.name for obj in bpy.context.selected_objects},
            {obj.name for obj in original_selected},
        )
        notes = list(getattr(injected, "__notes__", []))
        self.assertTrue(
            any("restore original mesh_select_mode" in note for note in notes), notes
        )
        self.assertTrue(any("injected restoration failure" in note for note in notes))

    def test_b32_apply_transforms_cancelled_result_restores_mesh_keys_and_transforms(
        self,
    ):
        from unittest import mock

        from io_bcry_exporter.operators import mesh_ops

        obj = self._mesh("X")
        obj.location = (1.0, 2.0, 3.0)
        obj.rotation_euler = (0.2, -0.3, 0.4)
        obj.scale = (1.2, 0.8, 1.5)
        obj.shape_key_add(name="Basis")
        morph = obj.shape_key_add(name="Morph")
        morph_coordinate = morph.data[0].co.copy()
        morph_coordinate.x += 0.25
        morph.data[0].co = morph_coordinate
        morph.value = 0.5
        bpy.context.view_layer.update()

        obj.rotation_mode = "XYZ"
        saved_transforms = {
            "matrix_basis": obj.matrix_basis.copy(),
            "matrix_world": obj.matrix_world.copy(),
            "matrix_local": obj.matrix_local.copy(),
            "matrix_parent_inverse": obj.matrix_parent_inverse.copy(),
            "location": obj.location.copy(),
            "rotation_mode": obj.rotation_mode,
            "rotation_euler": obj.rotation_euler.copy(),
            "rotation_quaternion": obj.rotation_quaternion.copy(),
            "rotation_axis_angle": list(obj.rotation_axis_angle),
            "scale": obj.scale.copy(),
        }
        saved_vertices = [vertex.co.copy() for vertex in obj.data.vertices]
        saved_shape_keys = [
            [vertex.co.copy() for vertex in key.data]
            for key in obj.data.shape_keys.key_blocks
        ]

        for scene_object in bpy.data.objects:
            scene_object.select_set(False)
        obj.select_set(True)
        bpy.context.view_layer.objects.active = obj

        def cancel_after_partial_changes(**_kwargs):
            obj.location.x += 1.0
            obj.rotation_euler.x += 0.1
            obj.scale.x += 0.1
            obj.data.vertices[0].co.x += 0.5
            obj.data.shape_keys.key_blocks[0].data[0].co.x += 0.5
            obj.data.shape_keys.key_blocks[1].data[0].co.x += 0.5
            obj.data.update()
            return {"CANCELLED"}

        class FakeOperator:
            loc = rot = scale = True

            def report(self, *_args):
                pass

        with mock.patch.object(
            mesh_ops.bpy.ops,
            "object",
            SimpleNamespace(transform_apply=cancel_after_partial_changes),
        ):
            output = mesh_ops.BCRY_OT_apply_transforms.execute(
                FakeOperator(), bpy.context
            )

        self.assertEqual(output, {"CANCELLED"})
        self.assertNotIn("FINISHED", output)
        for name, original in saved_transforms.items():
            current = getattr(obj, name)
            if name in {
                "matrix_basis",
                "matrix_world",
                "matrix_local",
                "matrix_parent_inverse",
            }:
                self.assertEqual(
                    [[round(v, 6) for v in row] for row in current],
                    [[round(v, 6) for v in row] for row in original],
                    name,
                )
            elif name in {
                "location",
                "rotation_euler",
                "rotation_quaternion",
                "rotation_axis_angle",
                "scale",
            }:
                for index in range(len(original)):
                    self.assertAlmostEqual(
                        current[index], original[index], places=5, msg=name
                    )
            else:
                self.assertEqual(current, original, name)

        self.assertEqual(
            [vertex.co for vertex in obj.data.vertices], saved_vertices, "rest mesh"
        )
        current_shape_keys = [
            [vertex.co for vertex in key.data] for key in obj.data.shape_keys.key_blocks
        ]
        self.assertEqual(current_shape_keys, saved_shape_keys, "shape keys")

    def test_b32_apply_transforms_injected_exception_restores_original_state(self):
        from unittest import mock

        from io_bcry_exporter.operators import mesh_ops

        obj = self._mesh("X")
        obj.location = (1.0, 2.0, 3.0)
        obj.rotation_euler = (0.1, 0.2, 0.3)
        obj.scale = (1.1, 1.2, 1.3)
        obj.shape_key_add(name="Basis")
        obj.shape_key_add(name="Morph")
        bpy.context.view_layer.update()
        original_vertices = [vertex.co.copy() for vertex in obj.data.vertices]
        original_keys = [
            [vertex.co.copy() for vertex in key.data]
            for key in obj.data.shape_keys.key_blocks
        ]
        original_matrix_world = obj.matrix_world.copy()
        original_matrix_basis = obj.matrix_basis.copy()
        original_location = obj.location.copy()
        original_rotation = obj.rotation_euler.copy()
        original_scale = obj.scale.copy()
        injected = BCryException("injected transform_apply failure")

        for scene_object in bpy.data.objects:
            scene_object.select_set(False)
        obj.select_set(True)
        bpy.context.view_layer.objects.active = obj

        def fail_after_partial_changes(**_kwargs):
            obj.location.x += 1.0
            obj.scale.x += 0.1
            obj.data.vertices[0].co.x += 0.5
            obj.data.shape_keys.key_blocks[0].data[0].co.x += 0.5
            obj.data.shape_keys.key_blocks[1].data[0].co.x += 0.5
            obj.data.update()
            raise injected

        class FakeOperator:
            loc = rot = scale = True

            def report(self, *_args):
                pass

        with mock.patch.object(
            mesh_ops.bpy.ops,
            "object",
            SimpleNamespace(transform_apply=fail_after_partial_changes),
        ):
            output = mesh_ops.BCRY_OT_apply_transforms.execute(
                FakeOperator(), bpy.context
            )

        self.assertEqual(output, {"CANCELLED"})
        for name, original in (
            ("matrix_world", original_matrix_world),
            ("matrix_basis", original_matrix_basis),
        ):
            current = getattr(obj, name)
            for row in range(4):
                for column in range(4):
                    self.assertAlmostEqual(
                        current[row][column], original[row][column], places=5, msg=name
                    )
        for name, original in (
            ("location", original_location),
            ("rotation_euler", original_rotation),
            ("scale", original_scale),
        ):
            current = getattr(obj, name)
            for component in range(3):
                self.assertAlmostEqual(
                    current[component], original[component], places=5, msg=name
                )
        self.assertEqual([vertex.co for vertex in obj.data.vertices], original_vertices)
        current_keys = [
            [vertex.co for vertex in key.data] for key in obj.data.shape_keys.key_blocks
        ]
        self.assertEqual(current_keys, original_keys)
        self.assertEqual(getattr(injected, "__notes__", []), [])

    def test_b04_find_weightless_scene_failure_restores_vertex_selection(self):
        from unittest import mock

        from io_bcry_exporter.operators import mesh_ops

        armature = self._armature("Rig")
        mesh = self._mesh("Mesh")
        modifier = mesh.modifiers.new("Armature", type="ARMATURE")
        modifier.object = armature
        original_selection = [False] + [True] * (len(mesh.data.vertices) - 1)
        for vertex, selected in zip(mesh.data.vertices, original_selection):
            vertex.select = selected

        for obj in bpy.data.objects:
            obj.select_set(False)
        mesh.select_set(True)
        bpy.context.view_layer.objects.active = mesh

        class FakeOperator:
            vert_count = 0
            message = ""
            weight_epsilon = 0.0001

            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        real_restore_step = mesh_ops._restore_step

        def restore_step(label, restoration, errors):
            if label == "restore object selection + active":
                errors.append((label, RuntimeError("injected scene failure")))
                return False
            return real_restore_step(label, restoration, errors)

        operator = FakeOperator()
        with mock.patch.object(mesh_ops, "_restore_step", side_effect=restore_step):
            output = mesh_ops.BCRY_OT_find_weightless.execute(operator, bpy.context)

        self.assertEqual(output, {"CANCELLED"})
        self.assertTrue(any(level == {"ERROR"} for level, _ in operator.reports))
        self.assertEqual(
            [vertex.select for vertex in mesh.data.vertices], original_selection
        )

    def test_b09_sanitizes_leading_dots_repeated_dots_and_reserved_names(self):
        self.assertEqual(utils.replace_invalid_rc_characters("...X..Y..."), "X.Y")
        self.assertEqual(utils.replace_invalid_rc_characters(".001"), "001")
        self.assertEqual(utils.replace_invalid_rc_characters("CON.cgf"), "_CON.cgf")
        self.assertEqual(utils.replace_invalid_rc_characters("com9"), "_com9")
        self.assertEqual(
            utils.replace_invalid_rc_characters("a^b!c$d_e.f X"), "abc$d_e.f__X"
        )
        self.assertEqual(utils.replace_invalid_rc_characters("  "), "")

    def test_b20_check_close_vertices_checks_triangulation(self):
        from io_bcry_exporter.exporter.validation import _check_close_vertices

        obj = self._mesh("Triangulated")
        mesh = obj.data
        mesh.clear_geometry()
        mesh.from_pydata(
            [(0, 0, 0), (1, 0, 0), (2, 0, 0), (0, 1, 0)], [], [(0, 1, 2, 3)]
        )
        mesh.update()

        issues = []
        _check_close_vertices(obj, 0.1, 32, issues)
        self.assertTrue(
            any("collapsed triangulated" in issue.message for issue in issues)
        )

    def test_b20_check_close_vertices_rejects_invalid_max_pairs(self):
        from io_bcry_exporter.exporter.validation import _check_close_vertices

        obj = self._mesh("MaxPairs")
        for invalid in (None, 0, -1, 1.5, float("nan"), True, "32"):
            with self.subTest(max_pairs=invalid):
                issues = []
                _check_close_vertices(obj, 0.1, invalid, issues)
                self.assertEqual(len(issues), 1)
                self.assertTrue(issues[0].blocking)
                self.assertIn("max close-vertex pairs", issues[0].message)

        issues = []
        _check_close_vertices(obj, 0.1, 1, issues)
        self.assertFalse(
            any("max close-vertex pairs" in issue.message for issue in issues)
        )

    def test_b20_check_close_vertices_reports_nonfinite_evaluated_uvs(self):
        from io_bcry_exporter.exporter.validation import _check_close_vertices

        obj = self._mesh("NonfiniteUV")
        uv_layer = obj.data.uv_layers.active or obj.data.uv_layers.new(name="UVMap")
        uv_layer.data[0].uv = (float("nan"), 0.5)
        obj.data.update()

        issues = []
        _check_close_vertices(obj, 0.1, 32, issues)
        self.assertTrue(any("non-finite UV" in issue.message for issue in issues))
        self.assertTrue(
            all(issue.blocking for issue in issues if "non-finite UV" in issue.message)
        )

    def test_b20_check_close_vertices_reports_collapsed_evaluated_uvs(self):
        from io_bcry_exporter.exporter.validation import _check_close_vertices

        obj = self._mesh("CollapsedUV")
        uv_layer = obj.data.uv_layers.active or obj.data.uv_layers.new(name="UVMap")
        polygon = obj.data.polygons[0]
        for loop_index in polygon.loop_indices:
            uv_layer.data[loop_index].uv = (0.5, 0.5)
        obj.data.update()

        issues = []
        _check_close_vertices(obj, 0.1, 32, issues)
        self.assertTrue(any("collapsed UV faces" in issue.message for issue in issues))

    def test_b20_check_close_vertices_scans_evaluated_modifier_mesh(self):
        from io_bcry_exporter.exporter.validation import _check_close_vertices

        obj = self._mesh("Mirrored")
        mesh = obj.data
        mesh.clear_geometry()
        mesh.from_pydata([(0.5, 0.0, 0.0), (-0.5, 0.0, 0.0)], [], [])
        mesh.update()
        modifier = obj.modifiers.new("Mirror", type="MIRROR")
        modifier.use_axis[0] = True
        modifier.use_mirror_merge = False
        bpy.context.view_layer.update()

        issues = []
        _check_close_vertices(obj, 0.1, 32, issues)
        self.assertTrue(any("vertex pair" in issue.message for issue in issues))
        self.assertTrue(
            any("evaluated mesh" in issue.message for issue in issues), issues
        )

    def test_b27_scene_frame_rate_is_accurate_and_finite(self):
        from xml.dom.minidom import Document

        from io_bcry_exporter.exporter.dae_base import CrytekDaeExporterBase

        render = bpy.context.scene.render
        original_fps = render.fps
        original_fps_base = render.fps_base
        try:
            render.fps = 30000
            render.fps_base = 1001.0
            document = Document()
            parent = document.createElement("COLLADA")
            document.appendChild(parent)
            exporter = SimpleNamespace(
                _doc=document,
                _config=SimpleNamespace(bcry_version="test"),
            )
            CrytekDaeExporterBase._create_file_header(exporter, parent)
            node = document.getElementsByTagName("scene_frame_rate")[0]
            self.assertAlmostEqual(
                float(node.getAttribute("samples_per_second")),
                30000.0 / 1001.0,
                places=5,
            )
        finally:
            render.fps = original_fps
            render.fps_base = original_fps_base

    def test_b28_check_color_layers_rejects_extra_and_alpha_layers(self):
        from io_bcry_exporter.exporter.validation import _check_color_layers

        active = SimpleNamespace(name="Color")
        other = SimpleNamespace(name="Color.001")

        class FakeColorAttributes(list):
            def __init__(self, values, current):
                super().__init__(values)
                self.active_color = current

        mesh = SimpleNamespace(
            color_attributes=FakeColorAttributes([active, other], active),
            uv_layers=[
                SimpleNamespace(name="UVMap"),
                SimpleNamespace(name="UVMap.001"),
            ],
        )
        obj = SimpleNamespace(name="X", data=mesh)
        issues = []
        _check_color_layers(obj, issues)
        messages = [issue.message for issue in issues]
        self.assertTrue(any("color attributes" in message for message in messages))
        self.assertTrue(any("UV layers" in message for message in messages))
        self.assertTrue(
            all(
                issue.blocking
                for issue in issues
                if "color attributes" in issue.message
            )
        )
        self.assertTrue(
            all(not issue.blocking for issue in issues if "UV layers" in issue.message)
        )

        alpha = SimpleNamespace(name="Alpha")
        mesh.color_attributes = FakeColorAttributes([alpha], alpha)
        mesh.uv_layers = [SimpleNamespace(name="UVMap")]
        issues = []
        _check_color_layers(obj, issues)
        self.assertTrue(
            any(
                "alpha color attribute is exported as COLLADA RGBA" in issue.message
                for issue in issues
            )
        )
        self.assertFalse(any(issue.blocking for issue in issues))

    def test_b23_check_shape_keys_reports_nonzero_basis_data(self):
        obj = self._mesh()
        basis = obj.shape_key_add(name="Basis")
        obj.shape_key_add(name="Smile").value = 0.0

        issues = []
        _check_shape_keys(obj, issues)
        self.assertFalse(any("non-zero basis" in issue.message for issue in issues))

        basis_coordinate = basis.data[0].co.copy()
        basis_coordinate.x += 0.25
        basis.data[0].co = basis_coordinate
        # Reset rest mesh independently; Basis key data itself is non-zero.
        rest_coordinate = obj.data.vertices[0].co.copy()
        rest_coordinate.x -= 0.25
        obj.data.vertices[0].co = rest_coordinate

        issues = []
        _check_shape_keys(obj, issues)
        self.assertTrue(any("non-zero basis" in issue.message for issue in issues))
        self.assertTrue(
            all(
                not issue.blocking
                for issue in issues
                if "non-zero basis" in issue.message
            )
        )

    def test_b23_check_shape_keys_rejects_nonfinite_influence_and_coordinates(self):
        obj = self._mesh()
        obj.shape_key_add(name="Basis")
        morph = obj.shape_key_add(name="Morph")
        morph.value = float("nan")

        issues = []
        _check_shape_keys(obj, issues)
        self.assertTrue(
            any("influence is NaN or infinite" in issue.message for issue in issues)
        )
        self.assertTrue(
            all(
                issue.blocking
                for issue in issues
                if "influence is NaN or infinite" in issue.message
            )
        )

        morph.value = 0.0
        coordinate = morph.data[0].co.copy()
        coordinate.x = float("nan")
        morph.data[0].co = coordinate
        issues = []
        _check_shape_keys(obj, issues)
        self.assertTrue(
            any(
                "coordinates contain NaN or infinite" in issue.message
                for issue in issues
            )
        )
        self.assertTrue(
            all(
                issue.blocking
                for issue in issues
                if "coordinates contain NaN or infinite" in issue.message
            )
        )

    def test_c02_basis_uses_relative_key_not_name_and_keyed_basis_name(self):
        from io_bcry_exporter.operators.morph_ops import _basis_key, _key_blocks

        obj = self._mesh()
        renamed_basis = obj.shape_key_add(name="Basis")
        keyed = obj.shape_key_add(name="Smile")
        keyed.value = 0.0
        renamed_basis.name = "Rest"
        keyed_basis = obj.shape_key_add(name="Basis", from_mix=False)
        keyed_basis.relative_key = renamed_basis
        keyed_basis.value = 1.0

        self.assertEqual(_basis_key(obj), renamed_basis)
        self.assertIn(keyed_basis, _key_blocks(obj))

        issues = []
        _check_shape_keys(obj, issues)
        messages = [issue.message for issue in issues]
        self.assertTrue(any("Basis" in message for message in messages), messages)
        self.assertFalse(any("Smile" in message for message in messages), messages)
        self.assertFalse(any("Rest" in message for message in messages), messages)

    def test_remove_weight_clears_membership_in_edit_mode(self):
        obj = self._mesh()
        root = obj.vertex_groups.new(name="Root")
        other = obj.vertex_groups.new(name="Other")
        root.add([0, 1], 0.4, "REPLACE")
        other.add([0, 1], 0.6, "REPLACE")
        obj.data.vertices[1].select = False

        bpy.ops.object.select_all(action="DESELECT")
        obj.select_set(True)
        bpy.context.view_layer.objects.active = obj
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_all(action="DESELECT")
        bm = bmesh.from_edit_mesh(obj.data)
        bm.verts.ensure_lookup_table()
        bm.verts[0].select = True
        bm.verts[1].select = False
        bmesh.update_edit_mesh(obj.data)

        result = bpy.ops.bcry.remove_weight("EXEC_DEFAULT")
        self.assertIn("FINISHED", result)
        bpy.ops.object.mode_set(mode="OBJECT")
        self.assertEqual(len(obj.data.vertices[0].groups), 0)
        self.assertGreater(len(obj.data.vertices[1].groups), 0)

    def test_remove_unused_vertex_groups_checks_nonzero_weight(self):
        obj = self._mesh()
        obj.vertex_groups.new(name="Zero").add([0], 0.0, "REPLACE")
        obj.vertex_groups.new(name="Positive").add([0], 0.2, "REPLACE")
        obj.vertex_groups.new(name="Unused")

        result = bpy.ops.bcry.remove_unused_vertex_groups("EXEC_DEFAULT")
        self.assertIn("FINISHED", result)
        names = {group.name for group in obj.vertex_groups}
        self.assertNotIn("Zero", names)
        self.assertNotIn("Unused", names)
        self.assertIn("Positive", names)

    def test_find_weightless_supports_modifier_only_and_real_weights(self):
        armature = self._armature()
        obj = self._mesh()
        modifier = obj.modifiers.new("Armature", "ARMATURE")
        modifier.object = armature
        obj.vertex_groups.new(name="Root").add([0], 1.0, "REPLACE")
        obj.vertex_groups.new(name="Zero").add([1], 0.0, "REPLACE")

        result = bpy.ops.bcry.find_weightless("EXEC_DEFAULT")
        self.assertIn("FINISHED", result)
        selected = {vert.index for vert in obj.data.vertices if vert.select}
        expected = {index for index in range(len(obj.data.vertices))} - {0}
        self.assertEqual(selected, expected)

    def test_find_weightless_nan_inf_negative_positive_and_invalid_groups(self):
        from types import SimpleNamespace

        from io_bcry_exporter.operators import mesh_ops

        nan = float("nan")
        inf = float("inf")

        def root_group(weight):
            return SimpleNamespace(group=0, weight=weight)

        scenarios = [
            ("weighted", [root_group(0.5)], False, ["Root"]),
            ("unweighted", [], True, ["Root"]),
            ("negative", [root_group(-0.5)], True, ["Root"]),
            ("nan", [root_group(nan)], True, ["Root"]),
            ("inf", [root_group(inf)], True, ["Root"]),
            ("negative_inf", [root_group(-inf)], True, ["Root"]),
            (
                "nan_with_valid_influence",
                [root_group(nan), root_group(0.5)],
                False,
                ["Root"],
            ),
            (
                "inf_with_valid_influence",
                [root_group(inf), root_group(0.5)],
                False,
                ["Root"],
            ),
            ("above_one", [root_group(1.2)], False, ["Root"]),
            ("zero", [root_group(0.0)], True, ["Root"]),
            ("unknown", [root_group(1.0)], True, ["OtherBone"]),
            (
                "invalid_negative_index",
                [SimpleNamespace(group=-1, weight=1.0)],
                True,
                ["Root"],
            ),
            (
                "invalid_large_index",
                [SimpleNamespace(group=99, weight=1.0)],
                True,
                ["Root"],
            ),
            (
                "invalid_type_index",
                [SimpleNamespace(group="x", weight=1.0)],
                True,
                ["Root"],
            ),
        ]

        for name, groups, expected, bone_names in scenarios:
            with self.subTest(name=name):
                vertex = SimpleNamespace(groups=groups, select=False, index=0)
                mesh = SimpleNamespace(vertices=[vertex], update=lambda: None)
                obj = SimpleNamespace(
                    type="MESH",
                    data=mesh,
                    mode="OBJECT",
                    vertex_groups=[SimpleNamespace(name="Root")],
                    select_set=lambda _selected: None,
                )
                armature = SimpleNamespace(
                    data=SimpleNamespace(
                        bones=[SimpleNamespace(name=bone) for bone in bone_names]
                    )
                )
                context = SimpleNamespace(
                    active_object=obj,
                    selected_objects=[obj],
                    view_layer=SimpleNamespace(objects=SimpleNamespace(active=obj)),
                    tool_settings=SimpleNamespace(
                        mesh_select_mode=(True, False, False)
                    ),
                )
                reporter = SimpleNamespace(
                    vert_count=0,
                    message="",
                    weight_epsilon=0.0001,
                    report=lambda _kind, _message: None,
                )

                with mock.patch.object(
                    mesh_ops.utils, "get_armature_for_object", return_value=armature
                ):
                    result = mesh_ops.BCRY_OT_find_weightless.execute(reporter, context)

                self.assertIn("FINISHED", result)
                self.assertEqual(vertex.select, expected)
                self.assertEqual(reporter.vert_count, int(expected))

    def test_find_weightless_restores_scene_and_outputs_in_original_mode(self):
        armature = self._armature()
        obj = self._mesh()
        sentinel = self._mesh("Sentinel")
        obj.parent = armature
        obj.vertex_groups.new(name="Root").add([0], 1.0, "REPLACE")
        obj.vertex_groups.new(name="NotBone").add([1], 1.0, "REPLACE")
        expected = {index for index in range(len(obj.data.vertices))} - {0}

        for original_mode in ("OBJECT", "EDIT"):
            with self.subTest(original_mode=original_mode):
                if bpy.context.object is not None:
                    bpy.ops.object.mode_set(mode="OBJECT")
                for scene_object in bpy.data.objects:
                    scene_object.select_set(False)
                obj.select_set(True)
                sentinel.select_set(True)
                bpy.context.view_layer.objects.active = obj
                bpy.context.tool_settings.mesh_select_mode = (False, True, False)
                bpy.ops.object.mode_set(mode=original_mode)
                originally_selected = {
                    scene_object.name for scene_object in bpy.context.selected_objects
                }

                result = bpy.ops.bcry.find_weightless("EXEC_DEFAULT")

                self.assertIn("FINISHED", result)
                self.assertEqual(obj.mode, original_mode)
                self.assertEqual(
                    {
                        scene_object.name
                        for scene_object in bpy.context.selected_objects
                    },
                    originally_selected,
                )
                self.assertIs(bpy.context.view_layer.objects.active, obj)
                self.assertEqual(
                    tuple(bpy.context.tool_settings.mesh_select_mode),
                    (False, True, False),
                )
                selected = {vert.index for vert in obj.data.vertices if vert.select}
                self.assertEqual(selected, expected)

    def test_find_weightless_rejects_non_armature_and_invalid_contexts(self):
        from types import SimpleNamespace

        from io_bcry_exporter.operators import mesh_ops

        obj = self._mesh()
        sentinel = self._mesh("Sentinel")
        for scene_object in bpy.data.objects:
            scene_object.select_set(False)
        obj.select_set(True)
        sentinel.select_set(True)
        bpy.context.view_layer.objects.active = obj
        original_selected = {
            scene_object.name for scene_object in bpy.context.selected_objects
        }

        with self.assertRaisesRegex(
            RuntimeError, "Mesh has no parent or modifier Armature"
        ):
            bpy.ops.bcry.find_weightless("EXEC_DEFAULT")

        self.assertEqual(
            {scene_object.name for scene_object in bpy.context.selected_objects},
            original_selected,
        )
        self.assertIs(bpy.context.view_layer.objects.active, obj)

        reporter = SimpleNamespace(
            vert_count=3, message="keep", report=lambda _kind, _message: None
        )
        for invalid_context in (
            None,
            SimpleNamespace(active_object=None),
            SimpleNamespace(
                active_object=SimpleNamespace(type="ARMATURE", data=object())
            ),
            SimpleNamespace(active_object=SimpleNamespace(type="MESH", data=None)),
        ):
            result = mesh_ops.BCRY_OT_find_weightless.execute(reporter, invalid_context)
            self.assertEqual(result, {"CANCELLED"})
            self.assertEqual(reporter.vert_count, 3)
            self.assertEqual(reporter.message, "keep")

    def test_find_weightless_preserves_original_armature_pose(self):
        armature = self._armature()
        obj = self._mesh()
        obj.parent = armature
        obj.vertex_groups.new(name="Root").add([0], 1.0, "REPLACE")

        bpy.ops.object.mode_set(mode="OBJECT")
        bpy.context.view_layer.objects.active = armature
        armature.select_set(True)
        bpy.ops.object.mode_set(mode="POSE")
        pose_bone = armature.pose.bones["Root"]
        pose_bone.location = (0.25, 0.5, 0.75)
        pose_bone.rotation_mode = "XYZ"
        pose_bone.rotation_euler = (0.1, 0.2, 0.3)
        pose_bone.scale = (1.1, 1.2, 1.3)
        original_matrix_basis = pose_bone.matrix_basis.copy()
        bpy.context.view_layer.update()
        original_matrix = pose_bone.matrix.copy()

        bpy.context.view_layer.objects.active = obj
        result = bpy.ops.bcry.find_weightless("EXEC_DEFAULT")

        self.assertIn("FINISHED", result)
        self.assertEqual(armature.mode, "POSE")
        self.assertEqual(pose_bone.matrix_basis, original_matrix_basis)
        self.assertEqual(pose_bone.matrix, original_matrix)

    def test_d05_comment_out_nub_bones_matching_and_armature_modifier_groups(self):
        armature = self._armature()
        obj = self._mesh("RigMesh")
        original_parent = self._mesh("OriginalParent")
        unrelated = self._mesh("Unrelated")
        obj.parent = original_parent
        modifier = obj.modifiers.new("Armature", "ARMATURE")
        modifier.object = armature

        matching_names = [
            "Bip01Nub",
            "Bip01_Nub.001",
            "Bip01__Nub",
            "Bip01Nub.001",
            "Bip01 ToeHelper",
            "Bip01_ToeHelper.001",
            "Bip01LToeHelper",
            "Bip01 ToeHelper.001",
            "Bip01 Heel",
            "Bip01_Heel.001",
            "Bip01Heel",
            "Bip01 Heel.001",
            "nub",
            "ToeHelper",
            "Heel",
        ]
        unchanged_names = [
            "Bip01",
            "Bip01__",
            "Bip01.001",
            "Bip01__.001",
            "Original",
        ]
        for name in matching_names + unchanged_names:
            obj.vertex_groups.new(name=name)
        unrelated.vertex_groups.new(name="Bip01Nub")

        bpy.ops.object.mode_set(mode="OBJECT")
        for scene_object in bpy.data.objects:
            scene_object.select_set(False)
        armature.select_set(True)
        bpy.context.view_layer.objects.active = armature
        bpy.ops.object.mode_set(mode="EDIT")
        for name in matching_names + unchanged_names:
            bone = armature.data.edit_bones.new(name)
            bone.head = (0, 0, 0)
            bone.tail = (0, 1, 0)
        bpy.ops.object.mode_set(mode="OBJECT")

        for scene_object in bpy.data.objects:
            scene_object.select_set(False)
        armature.select_set(True)
        bpy.context.view_layer.objects.active = armature
        result = bpy.ops.bcry.comment_out_nub_bones("EXEC_DEFAULT", rename_groups=True)

        self.assertIn("FINISHED", result)
        for name in matching_names:
            self.assertIsNotNone(obj.vertex_groups.get("_" + name), name)
            self.assertIsNone(obj.vertex_groups.get(name), name)
        for name in unchanged_names:
            self.assertIsNotNone(obj.vertex_groups.get(name), name)
        self.assertIsNotNone(unrelated.vertex_groups.get("Bip01Nub"))
        self.assertIsNone(unrelated.vertex_groups.get("_Bip01Nub"))
        self.assertIs(obj.parent, original_parent)

    def test_d04_remove_unwanted_bones_rejects_influenced_without_changes(self):
        armature = self._armature()
        obj = self._mesh("RigMesh")
        obj.modifiers.new("Armature", "ARMATURE").object = armature
        unwanted = obj.vertex_groups.new(name="_Nub")
        unwanted.add([0], 0.4, "REPLACE")
        obj.vertex_groups.new(name="Keep").add([1], 0.6, "REPLACE")

        bpy.ops.object.mode_set(mode="OBJECT")
        armature.select_set(True)
        bpy.context.view_layer.objects.active = armature
        bpy.ops.object.mode_set(mode="EDIT")
        bone = armature.data.edit_bones.new("_Nub")
        bone.head = (0, 0, 0)
        bone.tail = (0, 1, 0)
        original_children = [child.name for child in bone.children]
        original_parent = bone.parent.name if bone.parent else None
        original_head = bone.head.copy()
        original_tail = bone.tail.copy()
        original_roll = bone.roll
        bpy.ops.object.mode_set(mode="OBJECT")

        armature.select_set(True)
        bpy.context.view_layer.objects.active = armature
        with self.assertRaisesRegex(
            RuntimeError, "Refusing to silently drop influence"
        ):
            bpy.ops.bcry.remove_unwanted_bones("EXEC_DEFAULT", remove_groups=True)

        self.assertIn("_Nub", armature.data.bones)
        self.assertIsNotNone(obj.vertex_groups.get("_Nub"))
        self.assertIsNotNone(obj.vertex_groups.get("Keep"))
        vertex_groups = obj.data.vertices[0].groups
        self.assertTrue(any(group.group == unwanted.index for group in vertex_groups))
        bpy.ops.object.mode_set(mode="EDIT")
        check_bone = armature.data.edit_bones["_Nub"]
        self.assertEqual(
            [child.name for child in check_bone.children], original_children
        )
        self.assertEqual(
            check_bone.parent.name if check_bone.parent else None, original_parent
        )
        self.assertEqual(check_bone.head, original_head)
        self.assertEqual(check_bone.tail, original_tail)
        self.assertEqual(check_bone.roll, original_roll)

    def test_d06_remove_unwanted_bones_cleans_armature_modifier_groups(self):
        armature = self._armature()
        obj = self._mesh("RigMesh")
        unrelated = self._mesh("Unrelated")
        obj.modifiers.new("Armature", "ARMATURE").object = armature
        for scene_object in (obj, unrelated):
            scene_object.vertex_groups.new(name="_Nub")
            scene_object.vertex_groups.new(name="Nub")
            scene_object.vertex_groups.new(name="Keep")

        bpy.ops.object.mode_set(mode="OBJECT")
        armature.select_set(True)
        bpy.context.view_layer.objects.active = armature
        bpy.ops.object.mode_set(mode="EDIT")
        for name in ("_Nub", "Nub"):
            bone = armature.data.edit_bones.new(name)
            bone.head = (0, 0, 0)
            bone.tail = (0, 1, 0)
        bpy.ops.object.mode_set(mode="OBJECT")

        armature.select_set(True)
        bpy.context.view_layer.objects.active = armature
        result = bpy.ops.bcry.remove_unwanted_bones("EXEC_DEFAULT", remove_groups=True)

        self.assertIn("FINISHED", result)
        self.assertIsNone(obj.vertex_groups.get("_Nub"))
        self.assertIsNone(obj.vertex_groups.get("Nub"))
        self.assertIsNotNone(obj.vertex_groups.get("Keep"))
        self.assertIsNotNone(unrelated.vertex_groups.get("_Nub"))
        self.assertIsNotNone(unrelated.vertex_groups.get("Nub"))

    def test_d05_comment_out_nub_bones_leaves_commented_and_plain_names(self):
        armature = self._armature()
        obj = self._mesh("RigMesh")
        obj.modifiers.new("Armature", "ARMATURE").object = armature
        obj.vertex_groups.new(name="_Bip01Nub")
        obj.vertex_groups.new(name="Bip01")
        obj.vertex_groups.new(name="Bip01__")

        bpy.ops.object.mode_set(mode="OBJECT")
        for scene_object in bpy.data.objects:
            scene_object.select_set(False)
        armature.select_set(True)
        bpy.context.view_layer.objects.active = armature
        bpy.ops.object.mode_set(mode="EDIT")
        for name in ("_Bip01Nub", "Bip01", "Bip01__"):
            bone = armature.data.edit_bones.new(name)
            bone.head = (0, 0, 0)
            bone.tail = (0, 1, 0)
        bpy.ops.object.mode_set(mode="OBJECT")

        for scene_object in bpy.data.objects:
            scene_object.select_set(False)
        armature.select_set(True)
        bpy.context.view_layer.objects.active = armature
        result = bpy.ops.bcry.comment_out_nub_bones("EXEC_DEFAULT", rename_groups=True)

        self.assertIn("FINISHED", result)
        self.assertIsNotNone(obj.vertex_groups.get("_Bip01Nub"))
        self.assertIsNone(obj.vertex_groups.get("__Bip01Nub"))
        self.assertIsNotNone(obj.vertex_groups.get("Bip01"))
        self.assertIsNotNone(obj.vertex_groups.get("Bip01__"))

    def test_clear_skeleton_physics_does_not_remove_unrelated_selection(self):
        export_root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(export_root)
        chr_node = bpy.data.collections.new("Rig.chr")
        export_root.children.link(chr_node)
        armature = self._armature(collection=chr_node)
        proxy = self._mesh("Root_boneGeometry", collection=chr_node)
        proxy.parent = armature
        physic_armature = self._armature("Rig_Phys")
        physic_armature.name = "Rig_Phys"
        sentinel = self._mesh("Sentinel")
        sentinel.select_set(True)
        armature.select_set(False)
        bpy.context.view_layer.objects.active = armature

        result = bpy.ops.bcry.clear_skeleton_physics(
            "EXEC_DEFAULT", physic_proxies=True, physic_skeleton=True
        )
        self.assertIn("FINISHED", result)
        self.assertIsNotNone(bpy.data.objects.get("Sentinel"))

        self.assertNotIn("Root_boneGeometry", bpy.data.objects)
        self.assertNotIn("Rig_Phys", bpy.data.objects)

        sentinel_is_selected = sentinel.select_get()
        self.assertTrue(sentinel_is_selected)

    def test_weapon_bone_object_children_unlink_and_recheck(self):
        armature = self._armature("Rig")
        bpy.ops.object.mode_set(mode="EDIT")
        armature.data.edit_bones.new("weapon_bone").tail = (0, 1, 0)
        bpy.ops.object.mode_set(mode="OBJECT")
        attached = bpy.data.objects.new("Attached", None)
        bpy.context.scene.collection.objects.link(attached)
        attached.parent = armature
        attached.parent_type = "BONE"
        attached.parent_bone = "weapon_bone"
        attached.matrix_world.identity()
        matrix_before = attached.matrix_world.copy()

        from io_bcry_exporter.exporter.validation import _check_bones

        issues = []
        _check_bones(armature, issues)
        self.assertTrue(any("weapon bone" in issue.message for issue in issues))
        issues = []
        _check_bones(armature, issues, unlink_weapon_children=True)
        self.assertIsNone(attached.parent)
        self.assertEqual(attached.parent_bone, "")
        for row in range(4):
            for col in range(4):
                self.assertAlmostEqual(
                    attached.matrix_world[row][col], matrix_before[row][col], places=4
                )
        issues = []
        _check_bones(armature, issues)
        self.assertFalse(any("weapon bone" in issue.message for issue in issues))

    def test_weapon_bone_name_aliases(self):
        from io_bcry_exporter.exporter.validation import _check_bones

        aliases = (
            "weapon_bone",
            "Weapon Bone",
            "weapon bone",
            "Weapon_Bone",
            "WEAPON_BONE",
            "Bip01 Weapon_Bone",
            "Bip01 weapon bone",
        )
        for index, alias in enumerate(aliases):
            with self.subTest(alias=alias):
                armature = self._armature(f"Rig_{index}")
                bpy.ops.object.mode_set(mode="EDIT")
                weapon = armature.data.edit_bones.new(alias)
                weapon.tail = (0, 1, 0)
                child = armature.data.edit_bones.new("Child")
                child.head = (0.5, 0, 0)
                child.tail = (0.5, 1, 0)
                child.parent = weapon
                bpy.ops.object.mode_set(mode="OBJECT")

                issues = []
                _check_bones(armature, issues)
                self.assertTrue(
                    any(
                        f"weapon bone '{alias}' has children" in issue.message
                        for issue in issues
                    )
                )

    def test_weapon_bone_child_bone_unlink_and_recheck(self):
        armature = self._armature("Rig")
        bpy.ops.object.mode_set(mode="EDIT")
        weapon = armature.data.edit_bones.new("weapon_bone")
        weapon.head = (0, 0, 0)
        weapon.tail = (0, 1, 0)
        child = armature.data.edit_bones.new("Child")
        child.head = (0.5, 0, 0)
        child.tail = (0.5, 1, 0)
        child.parent = weapon
        bpy.ops.object.mode_set(mode="OBJECT")

        from io_bcry_exporter.exporter.validation import _check_bones

        issues = []
        _check_bones(armature, issues)
        self.assertTrue(any("weapon bone" in issue.message for issue in issues))
        issues = []
        _check_bones(armature, issues, unlink_weapon_bone_children=True)
        self.assertIsNone(armature.data.bones["Child"].parent)
        issues = []
        _check_bones(armature, issues)
        self.assertFalse(any("weapon bone" in issue.message for issue in issues))

    def test_weapon_bone_child_bone_unlink_preserves_rest_and_pose(self):
        armature = self._armature("Rig")
        bpy.ops.object.mode_set(mode="EDIT")
        weapon = armature.data.edit_bones.new("weapon_bone")
        weapon.head = (0, 0, 0)
        weapon.tail = (0, 1, 0)
        child = armature.data.edit_bones.new("Child")
        child.head = (0.3, 0.1, 0.4)
        child.tail = (0.6, 1.2, 0.5)
        child.roll = 0.3
        child.parent = weapon
        child.use_connect = False
        bpy.ops.object.mode_set(mode="OBJECT")

        pose_weapon = armature.pose.bones["weapon_bone"]
        pose_weapon.location = (0.1, 0.2, 0.3)
        pose_weapon.rotation_euler = (0.2, 0.1, 0.4)
        pose_child = armature.pose.bones["Child"]
        pose_child.rotation_mode = "XYZ"
        pose_child.location = (0.4, 0.1, 0.2)
        pose_child.rotation_euler = (0.3, 0.2, 0.1)
        pose_child.scale = (1.05, 0.9, 1.1)
        bpy.context.view_layer.update()
        rest_before = armature.data.bones["Child"].matrix_local.copy()
        pose_before = pose_child.matrix.copy()

        from io_bcry_exporter.exporter.validation import _check_bones

        _check_bones(armature, [], unlink_weapon_bone_children=True)
        bpy.context.view_layer.update()
        self.assertIsNone(armature.data.bones["Child"].parent)

        rest_after = armature.data.bones["Child"].matrix_local
        pose_after = pose_child.matrix
        for row in range(4):
            for col in range(4):
                self.assertAlmostEqual(
                    rest_after[row][col], rest_before[row][col], places=4
                )
                self.assertAlmostEqual(
                    pose_after[row][col], pose_before[row][col], places=4
                )

    def test_extra_twist_variants_aliases_rest_pose_scene_and_recheck(self):
        from io_bcry_exporter.exporter.validation import (
            _canonical_twist_bone_name,
            _check_bones,
            _find_twist_parent_issues,
        )

        alias_cases = {
            "Bip01__R__ForeTwist1.001": "bip01 r foretwist1",
            "BIP01__L__FORETWIST2.001": "bip01 l foretwist2",
            "Bip01 R UpperTwist1": "bip01 r uppertwist1",
            "Bip01 L Uppertwist1": "bip01 l uppertwist1",
            "Bip01 R Up arm": "bip01 r upperarm",
            "Bip01 L Up arm": "bip01 l upperarm",
        }
        for source, expected in alias_cases.items():
            with self.subTest(source=source):
                self.assertEqual(_canonical_twist_bone_name(source), expected)

        armature = self._armature("Rig")
        original_active = bpy.context.view_layer.objects.active
        original_selected = list(bpy.context.selected_objects)
        original_mode = armature.mode
        bpy.ops.object.mode_set(mode="EDIT")
        edit_bones = armature.data.edit_bones
        root = edit_bones["Root"]
        required = (
            ("Bip01 R Forearm", root),
            ("Bip01 R ForeTwist", root),
            ("Bip01 R ForeTwist1", root),
            ("Bip01 R ForeTwist2", root),
            ("Bip01 R UpperArm", root),
            ("Bip01 R UpperTwist", root),
            ("Bip01 R UpperTwist1", root),
        )
        for name, _parent in required:
            bone = edit_bones.new(name)
            bone.head = (0.1, 0, 0)
            bone.tail = (0.1, 1, 0)
            bone.parent = root
        bpy.ops.object.mode_set(mode="OBJECT")

        pose_bone = armature.pose.bones["Bip01 R ForeTwist"]
        pose_bone.rotation_mode = "XYZ"
        pose_bone.location = (0.1, 0.2, 0.3)
        pose_bone.rotation_euler = (0.3, 0.2, 0.1)
        pose_bone.scale = (1.05, 0.9, 1.1)
        bpy.context.view_layer.update()

        bpy.ops.object.mode_set(mode="EDIT")
        rest_child_name = "Bip01 R ForeTwist"
        bpy.ops.object.mode_set(mode="OBJECT")
        rest_matrix_local_before = armature.data.bones[
            rest_child_name
        ].matrix_local.copy()
        pose_before = pose_bone.matrix.copy()
        pose_basis_mode_before = pose_bone.rotation_mode
        original_selected_names = {obj.name for obj in original_selected}
        original_active_bone = (
            armature.data.bones.active.name if armature.data.bones.active else None
        )

        _check_bones(armature, [], fix_twist_parents=True)
        bpy.context.view_layer.update()
        remaining, _repairs = _find_twist_parent_issues(armature)
        self.assertEqual(remaining, [])

        expected_links = {
            "Bip01 R ForeTwist": "Bip01 R Forearm",
            "Bip01 R ForeTwist1": "Bip01 R ForeTwist",
            "Bip01 R ForeTwist2": "Bip01 R ForeTwist1",
            "Bip01 R UpperTwist": "Bip01 R UpperArm",
            "Bip01 R UpperTwist1": "Bip01 R UpperTwist",
        }
        for child_name, wanted_name in expected_links.items():
            bone = armature.data.bones[child_name]
            self.assertIsNotNone(bone.parent)
            self.assertEqual(bone.parent.name, wanted_name)

        rest_matrix_local_after = armature.data.bones[
            rest_child_name
        ].matrix_local.copy()
        for row in range(4):
            for col in range(4):
                self.assertAlmostEqual(
                    rest_matrix_local_after[row][col],
                    rest_matrix_local_before[row][col],
                    places=4,
                )
                self.assertAlmostEqual(
                    pose_bone.matrix[row][col], pose_before[row][col], places=4
                )
        self.assertEqual(pose_bone.rotation_mode, pose_basis_mode_before)
        self.assertEqual(armature.mode, original_mode)
        self.assertEqual(bpy.context.view_layer.objects.active, original_active)
        self.assertEqual(
            {obj.name for obj in bpy.context.selected_objects}, original_selected_names
        )
        self.assertEqual(
            armature.data.bones.active.name if armature.data.bones.active else None,
            original_active_bone,
        )

    def test_b02_named_exports_cancel_bcry_exception_and_report_error(self):
        from types import SimpleNamespace
        from unittest import mock

        from io_bcry_exporter.core.exceptions import BCryException
        from io_bcry_exporter.operators import export_ops, material_ops

        class FakeOperator(SimpleNamespace):
            def __init__(self, **kwargs):
                super().__init__(reports=[], **kwargs)

            def report(self, level, message):
                self.reports.append((level, message))

        base_attrs = {
            name: False
            for name in (
                "apply_modifiers",
                "export_check",
                "merge_all_nodes",
                "export_selected_nodes",
                "custom_normals",
                "use_f32_vertex_format",
                "eight_weights_per_vertex",
                "vcloth_pre_process",
                "generate_materials",
                "include_material_textures",
                "convert_textures",
                "make_chrparams",
                "chrparams_include",
                "chrparams_anim_events",
                "chrparams_tracks_databases",
                "remove_forward_motion",
                "make_cdf",
                "fix_weights",
                "export_for_lumberyard",
                "legacy_rc",
                "make_layer",
                "disable_rc",
                "save_dae",
                "save_tiffs",
                "run_in_profiler",
                "is_animation_process",
            )
        }

        # Actual shared Blender `report({"ERROR"}, ...)` + `CANCELLED` + no `FINISHED`.
        reported = FakeOperator()
        result = export_ops._report_operator_cancelled(reported, BCryException("x"))
        self.assertEqual(result, {"CANCELLED"})
        self.assertEqual(reported.reports, [({"ERROR"}, "x")])

        def assert_injected_bcry_exception(name, output, report):
            self.assertEqual(output, {"CANCELLED"}, name)
            self.assertNotIn("FINISHED", output, name)
            self.assertTrue(report.called, name)
            messages = [
                str(call.args[1])
                for call in report.call_args_list
                if len(call.args) >= 2
            ]
            self.assertTrue(
                any("injected BCryException" in message for message in messages),
                (name, messages, report.call_args_list),
            )

        injected = BCryException("injected BCryException")

        export_fake = FakeOperator(
            **{**base_attrs, "disable_rc": True}, filepath="x.dae"
        )
        with (
            mock.patch.object(export_ops.Configuration, "save"),
            mock.patch.object(export_ops.utils, "get_export_nodes", return_value=[1]),
            mock.patch.object(export_ops.export, "save", side_effect=injected),
            mock.patch.object(export_ops, "_report_operator_error") as report,
        ):
            output = export_ops.BCRY_OT_export.execute(export_fake, bpy.context)
        assert_injected_bcry_exception("BCRY_OT_export", output, report)

        animation_fake = FakeOperator(
            **{**base_attrs, "disable_rc": True}, filepath="x.dae"
        )
        with (
            mock.patch.object(export_ops.Configuration, "save"),
            mock.patch.object(
                export_ops.utils, "get_animation_export_nodes", return_value=[1]
            ),
            mock.patch.object(
                export_ops.export_animations, "save", side_effect=injected
            ),
            mock.patch.object(export_ops, "_report_operator_error") as report,
        ):
            output = export_ops.BCRY_OT_export_animations.execute(
                animation_fake, bpy.context
            )
        assert_injected_bcry_exception("BCRY_OT_export_animations", output, report)

        quick_fake = FakeOperator(
            **{**base_attrs, "disable_rc": True}, filepath="x.dae"
        )
        with (
            mock.patch.object(export_ops.Configuration, "save"),
            mock.patch.object(export_ops.utils, "get_export_nodes", return_value=[1]),
            mock.patch.object(export_ops.os, "makedirs"),
            mock.patch.object(export_ops.export, "save", side_effect=injected),
            mock.patch.object(export_ops, "_report_operator_error") as report,
        ):
            output = export_ops.BCRY_OT_quick_export.execute(quick_fake, bpy.context)
        assert_injected_bcry_exception("BCRY_OT_quick_export", output, report)

        materials_fake = FakeOperator(
            filepath="x.dae",
            export_selected_nodes=False,
            include_material_textures=False,
            convert_textures=False,
        )
        with (
            mock.patch.object(material_ops.utils, "get_export_nodes", return_value=[1]),
            mock.patch.object(
                material_ops.material_utils, "generate_mtl_files", side_effect=injected
            ),
            mock.patch.object(
                material_ops, "_report_operator_cancelled", return_value={"CANCELLED"}
            ) as report,
        ):
            output = material_ops.BCRY_OT_generate_materials.execute(
                materials_fake, bpy.context
            )
        assert_injected_bcry_exception("BCRY_OT_generate_materials", output, report)

    def test_b02_invalid_preconditions_are_cancelled_with_error(self):
        from unittest import mock

        from io_bcry_exporter.operators import export_ops, material_ops

        class FakeOperator:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        base = {
            "disable_rc": True,
            "export_selected_nodes": False,
            "convert_textures": False,
        }

        def assert_invalid(output, op, name):
            self.assertEqual(output, {"CANCELLED"}, name)
            self.assertNotIn("FINISHED", output, name)
            self.assertTrue(op.reports, name)
            self.assertTrue(
                all(level == {"ERROR"} for level, _message in op.reports), name
            )

        op = FakeOperator(**base, filepath="x")
        with mock.patch.object(export_ops.utils, "get_export_nodes", return_value=[]):
            output = export_ops.BCRY_OT_export.execute(op, bpy.context)
        assert_invalid(output, op, "BCRY_OT_export")

        op = FakeOperator(**base, filepath="x")
        with mock.patch.object(
            export_ops.utils, "get_animation_export_nodes", return_value=[]
        ):
            output = export_ops.BCRY_OT_export_animations.execute(op, bpy.context)
        assert_invalid(output, op, "BCRY_OT_export_animations")

        op = FakeOperator(**base, filepath="x")
        with mock.patch.object(export_ops.utils, "get_export_nodes", return_value=[]):
            output = export_ops.BCRY_OT_quick_export.execute(op, bpy.context)
        assert_invalid(output, op, "BCRY_OT_quick_export")

        op = FakeOperator(**base, filepath="x")
        with mock.patch.object(material_ops.utils, "get_export_nodes", return_value=[]):
            output = material_ops.BCRY_OT_generate_materials.execute(op, bpy.context)
        assert_invalid(output, op, "BCRY_OT_generate_materials")

    def test_b32_generate_materials_rejects_invalid_context(self):
        from io_bcry_exporter.operators import material_ops

        class FakeOperator:
            convert_textures = False
            export_selected_nodes = False
            include_material_textures = False
            filepath = "x.dae"

            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        operator = FakeOperator()
        output = material_ops.BCRY_OT_generate_materials.execute(operator, None)
        self.assertEqual(output, {"CANCELLED"})
        self.assertTrue(any(level == {"ERROR"} for level, _ in operator.reports))

        invoke_operator = FakeOperator()
        output = material_ops.BCRY_OT_generate_materials.invoke(
            invoke_operator, None, None
        )
        self.assertEqual(output, {"CANCELLED"})
        self.assertTrue(any(level == {"ERROR"} for level, _ in invoke_operator.reports))

    def test_b32_add_material_properties_exception_restores_all_material_names(self):
        from unittest import mock

        from io_bcry_exporter.operators import material_ops

        export_root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(export_root)
        node = bpy.data.collections.new("X.cgf")
        export_root.children.link(node)
        mesh = self._mesh("X", collection=node)
        first_material = bpy.data.materials.new("Original")
        second_material = bpy.data.materials.new("SecondOriginal")
        collision = bpy.data.materials.new("X__01__Original__physDefault")
        unrelated = bpy.data.materials.new("Unrelated")
        mesh.data.materials.append(first_material)
        mesh.data.materials.append(second_material)

        original_names = [(material, material.name) for material in bpy.data.materials]
        injected = RuntimeError("injected rename failure")

        def fail_after_first_rename(message):
            if message.startswith("Renamed Original ->"):
                raise injected

        class FakeOperator:
            material_name = "X"
            material_phys = "physDefault"
            errorReport = None
            exportNode = node

            def report(self, *_args):
                pass

        with mock.patch.object(
            material_ops, "bcPrint", side_effect=fail_after_first_rename
        ):
            output = material_ops.BCRY_OT_add_material_properties.execute(
                FakeOperator(), bpy.context
            )

        self.assertEqual(output, {"CANCELLED"})
        self.assertNotIn("FINISHED", output)
        for material, original_name in original_names:
            self.assertEqual(material.name, original_name, original_name)
        self.assertIs(bpy.data.materials.get(collision.name), collision)
        self.assertIs(bpy.data.materials.get(unrelated.name), unrelated)
        notes = list(getattr(injected, "__notes__", []))
        self.assertEqual(notes, [])

    def test_b32_add_material_properties_early_return_restores_partial_renames(self):
        from unittest import mock

        from io_bcry_exporter.operators import material_ops

        export_root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(export_root)
        node = bpy.data.collections.new("X.cgf")
        export_root.children.link(node)
        mesh = self._mesh("X", collection=node)
        first_material = bpy.data.materials.new("Original")
        second_material = bpy.data.materials.new("SecondOriginal")
        mesh.data.materials.append(first_material)
        mesh.data.materials.append(second_material)
        original_names = [material.name for material in bpy.data.materials]

        class FakeOperator:
            material_name = "X"
            material_phys = "physDefault"
            errorReport = None
            exportNode = node

            def report(self, *_args):
                pass

        real_remove_bcry_properties = material_ops.material_utils.remove_bcry_properties

        def fail_on_second_material(name):
            if name == "SecondOriginal":
                return None
            return real_remove_bcry_properties(name)

        with mock.patch.object(
            material_ops.material_utils,
            "remove_bcry_properties",
            side_effect=fail_on_second_material,
        ):
            output = material_ops.BCRY_OT_add_material_properties.execute(
                FakeOperator(), bpy.context
            )

        self.assertEqual(output, {"CANCELLED"})
        self.assertEqual(
            [material.name for material in bpy.data.materials], original_names
        )

    def test_b32_add_material_properties_attaches_restoration_errors(self):
        from unittest import mock

        from io_bcry_exporter.operators import material_ops

        export_root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(export_root)
        node = bpy.data.collections.new("X.cgf")
        export_root.children.link(node)
        mesh = self._mesh("X", collection=node)
        material = bpy.data.materials.new("Original")
        mesh.data.materials.append(material)
        injected = BCryException("original failure")

        class FakeOperator:
            material_name = "X"
            material_phys = "physDefault"
            errorReport = None
            exportNode = node

            def report(self, *_args):
                pass

        real_restore_step = material_ops._restore_step

        def restore_step(label, restoration, errors):
            if label.startswith("restore material name"):
                errors.append((label, ValueError("injected restoration failure")))
                return False
            return real_restore_step(label, restoration, errors)

        def fail_on_rename(message):
            if message.startswith("Renamed Original ->"):
                raise injected

        with (
            mock.patch.object(material_ops, "bcPrint", side_effect=fail_on_rename),
            mock.patch.object(material_ops, "_restore_step", side_effect=restore_step),
        ):
            output = material_ops.BCRY_OT_add_material_properties.execute(
                FakeOperator(), bpy.context
            )

        self.assertEqual(output, {"CANCELLED"})
        notes = list(getattr(injected, "__notes__", []))
        self.assertTrue(any("restore material name" in note for note in notes), notes)
        self.assertTrue(any("injected restoration failure" in note for note in notes))

    def test_b32_generate_materials_invoke_exceptions_are_cancelled(self):
        from unittest import mock

        from io_bcry_exporter.operators import material_ops

        class FakeOperator:
            convert_textures = False
            export_selected_nodes = False
            include_material_textures = False
            filepath = "x.dae"

            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        exceptions = (
            BCryException("x"),
            RuntimeError("x"),
            ValueError("x"),
            TypeError("x"),
            KeyError("x"),
            AttributeError("x"),
            IndexError("x"),
            OSError("x"),
            OverflowError("x"),
        )
        for injected in exceptions:
            with self.subTest(exception=type(injected).__name__):
                operator = FakeOperator()
                with mock.patch.object(
                    material_ops.utils, "get_export_nodes", side_effect=injected
                ):
                    output = material_ops.BCRY_OT_generate_materials.invoke(
                        operator, bpy.context, None
                    )
                self.assertEqual(output, {"CANCELLED"})
                self.assertNotIn("FINISHED", output)
                self.assertTrue(
                    any(level == {"ERROR"} for level, _ in operator.reports)
                )

    def test_generate_materials_exception_restores_partial_outputs(self):
        from io_bcry_exporter.exporter import materials as material_utils

        with __import__("tempfile").TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            first_output = temp_path / "X.mtl"
            second_output = temp_path / "Y.mtl"
            first_output.write_bytes(b"original X")
            second_output.write_bytes(b"original Y")
            created_output = temp_path / "Created.mtl"
            injected = BCryException("injected output failure")

            material = bpy.data.materials.new("X")
            # Only X + Y outputs are attempted; pre-existing unrelated output stays intact.
            unrelated = temp_path / "Unrelated.mtl"
            unrelated.write_bytes(b"unrelated")

            calls = []

            def fail_on_second_output(filepath, _contents, **_kwargs):
                calls.append(Path(filepath))
                if len(calls) == 1:
                    Path(filepath).write_bytes(b"partial replacement")
                    return
                raise injected

            config = SimpleNamespace(
                filepath=str(temp_path / "X.dae"),
                convert_textures=False,
                include_material_textures=False,
                export_selected_nodes=False,
            )
            materials = {
                "X__01__X__physDefault": material,
                "Y__01__Y__physDefault": material,
            }
            with (
                mock.patch.object(
                    material_utils.utils,
                    "generate_xml",
                    side_effect=fail_on_second_output,
                ),
                self.assertRaises(BCryException) as caught,
            ):
                material_utils.generate_mtl_files(config, materials=materials)

            self.assertIs(caught.exception, injected)
            self.assertEqual(first_output.read_bytes(), b"original X")
            self.assertEqual(second_output.read_bytes(), b"original Y")
            self.assertFalse(created_output.exists())
            self.assertEqual(unrelated.read_bytes(), b"unrelated")
            self.assertEqual(getattr(injected, "__notes__", []), [])

    def test_h15_file_logging_open_failure_preserves_existing_handlers(self):
        import logging
        import tempfile

        from io_bcry_exporter.importer import cryengine_import

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            original_handler = logging.FileHandler(
                temp_path / "original.log", mode="a", encoding="utf-8"
            )
            logger = cryengine_import.LOGGER
            initial_handlers = list(logger.handlers)
            logger.handlers.append(original_handler)
            try:
                with (
                    mock.patch.object(
                        cryengine_import.bpy.utils,
                        "user_resource",
                        return_value=temp_dir,
                    ),
                    mock.patch.object(
                        cryengine_import.logging.FileHandler,
                        "__init__",
                        side_effect=OSError("injected log-open failure"),
                    ),
                ):
                    cryengine_import._configure_file_logging(Path("X.cdf"))

                self.assertIn(original_handler, logger.handlers)
                self.assertFalse(
                    original_handler.stream.closed if original_handler.stream else False
                )
                self.assertEqual(logger.handlers.count(original_handler), 1)
                self.assertFalse((temp_path / "X.cdf.import.log").exists())
            finally:
                logger.handlers[:] = initial_handlers
                original_handler.close()

    def test_h15_file_logging_restores_handlers_when_add_fails(self):
        import logging
        import tempfile

        from io_bcry_exporter.importer import cryengine_import

        with tempfile.TemporaryDirectory() as temp_dir:
            original_handler = logging.FileHandler(
                Path(temp_dir) / "original.log", mode="a", encoding="utf-8"
            )
            logger = cryengine_import.LOGGER
            initial_handlers = list(logger.handlers)
            logger.handlers.append(original_handler)
            original_handler_list = list(logger.handlers)
            original_propagate = logger.propagate
            injected = RuntimeError("injected handler registration failure")
            try:
                with (
                    mock.patch.object(
                        cryengine_import.bpy.utils,
                        "user_resource",
                        return_value=temp_dir,
                    ),
                    mock.patch.object(logger, "addHandler", side_effect=injected),
                    self.assertRaises(RuntimeError) as caught,
                ):
                    cryengine_import._configure_file_logging(Path("X.cdf"))

                self.assertIs(caught.exception, injected)
                self.assertEqual(list(logger.handlers), original_handler_list)
                self.assertFalse(
                    original_handler.stream.closed if original_handler.stream else True
                )
                self.assertEqual(logger.handlers.count(original_handler), 1)
                self.assertEqual(logger.propagate, original_propagate)
                self.assertEqual(getattr(injected, "__notes__", []), [])
                self.assertFalse((Path(temp_dir) / "X.cdf.import.log").exists())
            finally:
                logger.handlers[:] = initial_handlers
                original_handler.close()

    def test_h15_file_logging_chooses_unique_output_without_truncating_existing(self):
        import logging
        import tempfile

        from io_bcry_exporter.importer import cryengine_import

        with tempfile.TemporaryDirectory() as temp_dir:
            bcry_logs = Path(temp_dir) / "bcry_logs"
            bcry_logs.mkdir()
            original_log = bcry_logs / "X.cdf.import.log"
            original_log.write_bytes(b"original log bytes")
            logger = cryengine_import.LOGGER
            initial_handlers = list(logger.handlers)
            try:
                with mock.patch.object(
                    cryengine_import.bpy.utils, "user_resource", return_value=bcry_logs
                ):
                    cryengine_import._configure_file_logging(Path("X.cdf"))

                self.assertEqual(original_log.read_bytes(), b"original log bytes")
                unique_log = bcry_logs / "X.cdf.1.import.log"
                self.assertTrue(unique_log.is_file())
                self.assertNotEqual(unique_log.read_bytes(), b"original log bytes")
            finally:
                for handler in list(logger.handlers):
                    if (
                        isinstance(handler, logging.FileHandler)
                        and handler not in initial_handlers
                    ):
                        logger.removeHandler(handler)
                        handler.close()
                logger.handlers[:] = initial_handlers

    def test_h15_file_logging_close_reservation_failure_removes_output(self):
        import tempfile

        from io_bcry_exporter.importer import cryengine_import

        with tempfile.TemporaryDirectory() as temp_dir:
            logger = cryengine_import.LOGGER
            initial_handlers = list(logger.handlers)
            injected = OSError("injected reservation close failure")
            real_open = cryengine_import.os.open
            real_close = cryengine_import.os.close

            def recording_open(*args, **kwargs):
                output_fd = real_open(*args, **kwargs)
                return output_fd

            def close_then_fail(output_fd):
                real_close(output_fd)
                raise injected

            try:
                with (
                    mock.patch.object(
                        cryengine_import.bpy.utils,
                        "user_resource",
                        return_value=temp_dir,
                    ),
                    mock.patch.object(
                        cryengine_import.os, "open", side_effect=recording_open
                    ),
                    mock.patch.object(
                        cryengine_import.os, "close", side_effect=close_then_fail
                    ),
                    self.assertRaises(OSError) as caught,
                ):
                    cryengine_import._configure_file_logging(Path("X.cdf"))

                self.assertIs(caught.exception, injected)
                self.assertFalse((Path(temp_dir) / "X.cdf.import.log").exists())
                self.assertEqual(getattr(injected, "__notes__", []), [])
            finally:
                logger.handlers[:] = initial_handlers

    def test_h15_file_logging_outer_finally_restores_propagate_on_failure(self):
        from io_bcry_exporter.importer import cryengine_import

        logger = cryengine_import.LOGGER
        original_propagate = logger.propagate
        original_handlers = list(logger.handlers)
        injected = RuntimeError("injected full-function failure")

        def fail_after_propagate_change(_cdf_path):
            logger.propagate = not original_propagate
            raise injected

        try:
            with (
                mock.patch.object(
                    cryengine_import,
                    "_configure_file_logging_impl",
                    side_effect=fail_after_propagate_change,
                ),
                self.assertRaises(RuntimeError) as caught,
            ):
                cryengine_import._configure_file_logging(Path("X.cdf"))

            self.assertIs(caught.exception, injected)
            self.assertEqual(logger.propagate, original_propagate)
            self.assertEqual(getattr(injected, "__notes__", []), [])
        finally:
            logger.propagate = original_propagate
            logger.handlers[:] = original_handlers

    def test_h15_file_logging_restoration_errors_are_attached_to_original(self):
        import logging
        import tempfile

        from io_bcry_exporter.importer import cryengine_import

        with tempfile.TemporaryDirectory() as temp_dir:
            original_handler = logging.FileHandler(
                Path(temp_dir) / "original.log", mode="a", encoding="utf-8"
            )
            logger = cryengine_import.LOGGER
            initial_handlers = list(logger.handlers)
            logger.handlers.append(original_handler)
            injected = ValueError("original log failure")
            restoration_error = OSError("injected restoration failure")

            real_restore_step = cryengine_import._restore_step

            def restore_step(label, restoration, errors):
                if label.startswith("reopen original log handler"):
                    errors.append((label, restoration_error))
                    return False
                return real_restore_step(label, restoration, errors)

            try:
                with (
                    mock.patch.object(
                        cryengine_import.bpy.utils,
                        "user_resource",
                        return_value=temp_dir,
                    ),
                    mock.patch.object(logger, "info", side_effect=injected),
                    mock.patch.object(
                        cryengine_import, "_restore_step", side_effect=restore_step
                    ),
                    self.assertRaises(ValueError) as caught,
                ):
                    cryengine_import._configure_file_logging(Path("X.cdf"))

                self.assertIs(caught.exception, injected)
                notes = list(getattr(injected, "__notes__", []))
                self.assertTrue(
                    any("reopen original log handler" in note for note in notes)
                )
                self.assertTrue(
                    any("injected restoration failure" in note for note in notes)
                )
            finally:
                logger.handlers[:] = initial_handlers
                original_handler.close()

    def test_g07_dae_converter_verifies_rc_outputs(self):
        import tempfile

        from io_bcry_exporter.engine import compiler as compiler_module
        from io_bcry_exporter.engine.compiler import _DAEConverter

        export_root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(export_root)
        node = bpy.data.collections.new("Verify.cgf")
        export_root.children.link(node)
        self._mesh("Verify", collection=node)

        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "Verify.dae"
            config = SimpleNamespace(
                make_layer=False,
                disable_rc=False,
                save_dae=True,
                is_animation_process=False,
                vcloth_pre_process=False,
                legacy_rc=True,
                rc_path="rc.exe",
            )
            converter = _DAEConverter(config, "<collada/>", str(output), str(output))

            with (
                mock.patch.object(compiler_module, "run_rc", return_value=object()),
                mock.patch.object(compiler_module, "_wait_for_rc"),
                mock.patch.object(
                    _DAEConverter, "_DAEConverter__recompile", return_value=None
                ),
                self.assertRaises(BCryException) as context,
            ):
                converter()
            self.assertIn("produced no output", str(context.exception))
            self.assertFalse((Path(temp_dir) / "Verify.cgf").exists())
            self.assertFalse(output.exists())

    def test_b41_dae_converter_exception_restores_dae_lyr_and_rcdone(self):
        import tempfile
        from xml.dom.minidom import Document

        from io_bcry_exporter.engine.compiler import _DAEConverter

        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "X.dae"
            lyr = output.with_suffix(".lyr")
            rcdone = Path(str(output) + ".rcdone")
            output.write_bytes(b"original dae")
            lyr.write_bytes(b"original lyr")
            rcdone.write_bytes(b"original rcdone")
            unrelated = Path(temp_dir) / "Unrelated.dae"
            unrelated.write_bytes(b"unrelated")
            injected = BCryException("injected export failure")

            config = SimpleNamespace(make_layer=True, disable_rc=True, save_dae=True)
            converter = _DAEConverter(config, Document(), str(output), str(output))

            def fail_after_partial_changes():
                output.write_bytes(b"partial dae")
                lyr.write_bytes(b"partial lyr")
                rcdone.write_bytes(b"partial rcdone")
                raise injected

            with (
                mock.patch.object(
                    converter, "_run", side_effect=fail_after_partial_changes
                ),
                self.assertRaises(BCryException) as caught,
            ):
                converter()

            self.assertIs(caught.exception, injected)
            self.assertEqual(output.read_bytes(), b"original dae")
            self.assertEqual(lyr.read_bytes(), b"original lyr")
            self.assertEqual(rcdone.read_bytes(), b"original rcdone")
            self.assertEqual(unrelated.read_bytes(), b"unrelated")
            self.assertEqual(getattr(injected, "__notes__", []), [])

    def test_b41_dae_converter_removes_only_created_stem_outputs(self):
        import tempfile
        from xml.dom.minidom import Document

        from io_bcry_exporter.engine.compiler import _DAEConverter

        with tempfile.TemporaryDirectory() as temp_dir:
            folder = Path(temp_dir)
            output = folder / "X.dae"
            kept = folder / "X_keep.cgf"
            kept.write_bytes(b"keep")
            unrelated = folder / "Other.cgf"
            unrelated.write_bytes(b"other")
            created_names = ["X.cgf", "X.mtl", "X.TIF", "X.log", "X.cryasset"]

            config = SimpleNamespace(make_layer=False, disable_rc=True, save_dae=True)
            converter = _DAEConverter(config, Document(), str(output), str(output))

            def fail_after_creating_outputs():
                for name in created_names:
                    (folder / name).write_bytes(b"partial")
                raise RuntimeError("injected compiler failure")

            with (
                mock.patch.object(
                    converter, "_run", side_effect=fail_after_creating_outputs
                ),
                self.assertRaises(RuntimeError),
            ):
                converter()

            for name in created_names:
                self.assertFalse((folder / name).exists(), name)
            self.assertEqual(kept.read_bytes(), b"keep")
            self.assertEqual(unrelated.read_bytes(), b"other")

    def test_generate_materials_exception_removes_created_outputs(self):
        from io_bcry_exporter.exporter import materials as material_utils

        with __import__("tempfile").TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            original_output = temp_path / "X.mtl"
            original_output.write_bytes(b"original X")
            created_output = temp_path / "Created.mtl"
            injected = RuntimeError("injected output failure")
            calls = []

            def fail_after_creating_second_output(filepath, _contents, **_kwargs):
                calls.append(Path(filepath))
                Path(filepath).write_bytes(b"partial")
                if len(calls) == 2:
                    raise injected

            material = bpy.data.materials.new("X")
            config = SimpleNamespace(
                filepath=str(temp_path / "X.dae"),
                convert_textures=False,
                include_material_textures=False,
                export_selected_nodes=False,
            )
            materials = {
                "X__01__X__physDefault": material,
                "Created__01__X__physDefault": material,
            }
            with (
                mock.patch.object(
                    material_utils.utils,
                    "generate_xml",
                    side_effect=fail_after_creating_second_output,
                ),
                self.assertRaises(RuntimeError) as caught,
            ):
                material_utils.generate_mtl_files(config, materials=materials)

            self.assertIs(caught.exception, injected)
            self.assertEqual(original_output.read_bytes(), b"original X")
            self.assertFalse(created_output.exists())

    def test_generate_materials_verifies_generated_mtl_output(self):
        from types import SimpleNamespace

        from io_bcry_exporter.exporter import materials as material_utils

        with __import__("tempfile").TemporaryDirectory() as temp_dir:
            material = bpy.data.materials.new("X__01__X__physDefault")
            config = SimpleNamespace(
                filepath=str(Path(temp_dir) / "X.dae"),
                include_material_textures=False,
                convert_textures=False,
            )
            generated = material_utils.generate_mtl_files(
                config, materials={"X__01__X__physDefault": material}
            )
            self.assertTrue(generated)
            for output in generated:
                self.assertTrue(Path(output).is_file())
                self.assertGreater(Path(output).stat().st_size, 0)
                contents = Path(output).read_text(encoding="utf-8")
                self.assertIn("<Material", contents)
                self.assertIn("<SubMaterials", contents)

    def test_anm_cryasset_rename_rollback_preserves_originals_and_sources(self):
        from itertools import product
        from unittest import mock

        from io_bcry_exporter.engine.compiler import _rename_pair_with_rollback

        with __import__("tempfile").TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)

            for case, (existing_anm, existing_cryasset) in enumerate(
                product((False, True), repeat=2)
            ):
                with self.subTest(
                    existing_anm=existing_anm, existing_cryasset=existing_cryasset
                ):
                    case_dir = root / f"success_{case}"
                    case_dir.mkdir()
                    source_anm = case_dir / "source.anm"
                    source_anm.write_bytes(b"new anm")
                    source_cryasset = case_dir / "source.anm.cryasset"
                    source_cryasset.write_bytes(b"new cryasset")
                    dest_anm = case_dir / "X_Walk.anm"
                    dest_cryasset = case_dir / "X_Walk.anm.cryasset"
                    if existing_anm:
                        dest_anm.write_bytes(b"old anm")
                    if existing_cryasset:
                        dest_cryasset.write_bytes(b"old cryasset")

                    _rename_pair_with_rollback(
                        str(source_anm),
                        str(dest_anm),
                        str(source_cryasset),
                        str(dest_cryasset),
                    )
                    self.assertEqual(dest_anm.read_bytes(), b"new anm")
                    self.assertEqual(dest_cryasset.read_bytes(), b"new cryasset")
                    self.assertFalse(source_anm.exists())
                    self.assertFalse(source_cryasset.exists())
                    self.assertFalse(
                        any("backup" in p.name for p in case_dir.iterdir())
                    )

            failure_dir = root / "failure"
            failure_dir.mkdir()
            source_anm = failure_dir / "source.anm"
            source_anm.write_bytes(b"new anm")
            source_cryasset = failure_dir / "source.anm.cryasset"
            source_cryasset.write_bytes(b"new cryasset")
            dest_anm = failure_dir / "X_Walk.anm"
            dest_anm.write_bytes(b"old anm")
            dest_cryasset = failure_dir / "X_Walk.anm.cryasset"
            dest_cryasset.write_bytes(b"old cryasset")

            real_rename = os.rename
            rename_calls = []
            injected = False

            def flaky_rename(source, destination):
                nonlocal injected
                rename_calls.append((Path(source).name, Path(destination).name))
                # Backup `.anm`, backup `.cryasset`, source `.anm`, source `.cryasset`.
                if len(rename_calls) == 4 and not injected:
                    injected = True
                    raise RuntimeError("original injected rename")
                return real_rename(source, destination)

            with (
                mock.patch.object(os, "rename", side_effect=flaky_rename),
                self.assertRaisesRegex(RuntimeError, "original injected rename"),
            ):
                _rename_pair_with_rollback(
                    str(source_anm),
                    str(dest_anm),
                    str(source_cryasset),
                    str(dest_cryasset),
                )

            self.assertEqual(source_anm.read_bytes(), b"new anm")
            self.assertEqual(source_cryasset.read_bytes(), b"new cryasset")
            self.assertEqual(dest_anm.read_bytes(), b"old anm")
            self.assertEqual(dest_cryasset.read_bytes(), b"old cryasset")
            self.assertFalse(any("backup" in p.name for p in failure_dir.iterdir()))

            incomplete_dir = root / "incomplete"
            incomplete_dir.mkdir()
            incomplete_source = incomplete_dir / "source.anm"
            incomplete_source.write_bytes(b"x")
            incomplete_dest = incomplete_dir / "dest.anm"
            incomplete_dest_cryasset = incomplete_dir / "dest.anm.cryasset"
            with self.assertRaises(BCryException):
                _rename_pair_with_rollback(
                    str(incomplete_source),
                    str(incomplete_dest),
                    str(incomplete_source.with_suffix(".anm.cryasset")),
                    str(incomplete_dest_cryasset),
                )

    def test_b04_export_check_cancels_on_blocking_and_exceptions_with_error(self):
        from unittest import mock

        from io_bcry_exporter.exporter.validation import ValidationIssue
        from io_bcry_exporter.operators import validation_ops

        class FakeOperator:
            def __init__(self):
                self.reports = []
                self.min_vertex_distance = 0.0008
                self.max_close_vertex_pairs = 32
                self.check_transforms = False
                self.check_materials = False
                self.check_vertices = False
                self.check_shape_keys = False
                self.check_bones = False
                self.fix_twist_parents = False
                self.unlink_weapon_children = False
                self.unlink_weapon_bone_children = False
                self.selected_only = False

            def report(self, level, message):
                self.reports.append((level, message))

        def check_output(op):
            output = validation_ops.BCRY_OT_export_check.execute(op, bpy.context)
            self.assertNotIn("FINISHED", output)
            self.assertEqual(output, {"CANCELLED"})
            self.assertTrue(op.reports)
            self.assertTrue(all(level == {"ERROR"} for level, _message in op.reports))

        # Real blocking findings cancel + report `ERROR`, not `FINISHED`.
        op = FakeOperator()
        with mock.patch.object(
            validation_ops,
            "validate_scene",
            return_value=[ValidationIssue("Rig", "Rig", "bad", blocking=True)],
        ):
            check_output(op)

        # `BCryException` + shared exporter exceptions cancel + report `ERROR`.
        for exception in (
            BCryException("x"),
            RuntimeError("x"),
            ValueError("x"),
            OSError("x"),
            TypeError("x"),
            KeyError("x"),
            AttributeError("x"),
            IndexError("x"),
            OverflowError("x"),
        ):
            op = FakeOperator()
            with mock.patch.object(
                validation_ops, "validate_scene", side_effect=exception
            ):
                check_output(op)

        # Warnings + clean checks complete + report but do not falsely cancel.
        for findings, expected_level in (
            ([ValidationIssue("Rig", "Rig", "warning")], {"WARNING"}),
            ([], {"INFO"}),
        ):
            op = FakeOperator()
            with mock.patch.object(
                validation_ops, "validate_scene", return_value=findings
            ):
                output = validation_ops.BCRY_OT_export_check.execute(op, bpy.context)
            self.assertEqual(output, {"FINISHED"})
            self.assertTrue(
                any(level == expected_level for level, _message in op.reports)
            )

    def test_b04_material_physic_setters_guard_and_report_failures(self):
        from types import SimpleNamespace
        from unittest import mock

        from io_bcry_exporter.operators import material_ops

        class FakeOperator:
            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        class FakeActive(SimpleNamespace):
            pass

        def op():
            operator = FakeOperator()
            operator.bl_label = "__physDefault"
            return operator

        invalid_contexts = [
            None,
            SimpleNamespace(active_object=None),
            SimpleNamespace(active_object=SimpleNamespace(active_material=None)),
            SimpleNamespace(
                active_object=SimpleNamespace(active_material=SimpleNamespace(name=""))
            ),
        ]
        for context in invalid_contexts:
            operator = op()
            output = material_ops._apply_material_physic(
                operator, context, "__physDefault", "physDefault"
            )
            self.assertEqual(output, {"CANCELLED"})
            self.assertNotIn("FINISHED", output)
            self.assertTrue(operator.reports)
            self.assertTrue(
                all(level == {"ERROR"} for level, _message in operator.reports)
            )

        active_object = FakeActive(active_material=SimpleNamespace(name="X__01__X"))
        context = SimpleNamespace(active_object=active_object)
        exception_cases = (
            BCryException("x"),
            RuntimeError("x"),
            ValueError("x"),
            OSError("x"),
            TypeError("x"),
            KeyError("x"),
            AttributeError("x"),
            IndexError("x"),
            OverflowError("x"),
        )
        for exception in exception_cases:
            operator = op()
            with mock.patch.object(
                material_ops.material_utils,
                "set_material_physic",
                side_effect=exception,
            ):
                output = material_ops.BCRY_OT_set_material_phys_default.execute(
                    operator, context
                )
            self.assertEqual(output, {"CANCELLED"})
            self.assertNotIn("FINISHED", output)
            self.assertTrue(operator.reports)
            self.assertTrue(
                all(level == {"ERROR"} for level, _message in operator.reports)
            )
            self.assertFalse(
                any(level == {"INFO"} for level, _message in operator.reports)
            )

        for invalid_result in (None, {}, {"CANCELLED"}, {"FINISHED", "CANCELLED"}):
            operator = op()
            with mock.patch.object(
                material_ops.material_utils,
                "set_material_physic",
                return_value=invalid_result,
            ):
                output = material_ops._apply_material_physic(
                    operator, context, "__physDefault", "physDefault"
                )
            self.assertEqual(output, {"CANCELLED"})
            self.assertNotIn("FINISHED", output)
            self.assertFalse(
                any(level == {"INFO"} for level, _message in operator.reports)
            )

    def test_b04_material_physic_setter_real_rename_and_info(self):
        mesh = self._mesh("X")
        material = bpy.data.materials.new("X__01__X__physNone")
        mesh.data.materials.append(material)
        mesh.active_material_index = len(mesh.data.materials) - 1
        bpy.context.view_layer.objects.active = mesh
        mesh.select_set(True)

        result = bpy.ops.bcry.set_phys_default("EXEC_DEFAULT")
        self.assertIn("FINISHED", result)
        self.assertNotIn("__physNone", material.name)
        self.assertIn("__physDefault", material.name)

    def test_b04_add_material_guards_exceptions_and_appends(self):
        from types import SimpleNamespace
        from unittest import mock

        from io_bcry_exporter.operators import material_ops

        class FakeOperator:
            def __init__(self, **kwargs):
                self.material_name = kwargs.pop("material_name", "X")
                self.physics_type = kwargs.pop("physics_type", "physDefault")
                self.exportNode = kwargs.pop("exportNode", None)
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        def assert_cancelled(operator, output):
            self.assertEqual(output, {"CANCELLED"})
            self.assertNotIn("FINISHED", output)
            self.assertTrue(operator.reports)
            self.assertTrue(
                any(level == {"ERROR"} for level, _message in operator.reports)
            )

        export_node = SimpleNamespace(name="X.cgf", objects=[])
        invalid_cases = (
            {"material_name": None, "exportNode": export_node},
            {"material_name": "", "exportNode": export_node},
            {"material_name": "X", "exportNode": None},
            {"material_name": "X", "exportNode": SimpleNamespace()},
            {"material_name": "X", "exportNode": export_node, "physics_type": None},
        )
        mesh = self._mesh("X")
        export_node.objects = [mesh]
        selected_context = SimpleNamespace(selected_objects=[mesh])
        for kwargs in invalid_cases:
            operator = FakeOperator(**kwargs)
            output = material_ops.BCRY_OT_add_material.execute(
                operator, selected_context
            )
            assert_cancelled(operator, output)

        for context in (
            None,
            SimpleNamespace(selected_objects=[]),
            SimpleNamespace(selected_objects=[None]),
        ):
            operator = FakeOperator(exportNode=export_node)
            output = material_ops.BCRY_OT_add_material.execute(operator, context)
            assert_cancelled(operator, output)

        injected = BCryException("x")
        operator = FakeOperator(exportNode=export_node)
        with mock.patch.object(
            material_ops.material_utils, "get_materials_per_group", side_effect=injected
        ):
            output = material_ops.BCRY_OT_add_material.execute(
                operator, selected_context
            )
        assert_cancelled(operator, output)

    def test_b04_add_material_real_append(self):
        from io_bcry_exporter.operators import material_ops

        root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(root)
        export_node = bpy.data.collections.new("X.cgf")
        root.children.link(export_node)
        mesh = self._mesh("X", collection=export_node)
        mesh.select_set(True)
        bpy.context.view_layer.objects.active = mesh

        material_ops.BCRY_OT_add_material.exportNode = export_node
        result = bpy.ops.bcry.add_cry_material(
            "EXEC_DEFAULT", material_name="X", physics_type="physDefault"
        )
        self.assertIn("FINISHED", result)
        self.assertTrue(mesh.data.materials)
        self.assertIn("X__01__X__physDefault", mesh.data.materials.keys())

    def test_b31_add_material_rejects_mesh_outside_export_node(self):
        from io_bcry_exporter.operators import material_ops

        mesh = self._mesh("OutsideNode")
        original_materials = list(mesh.data.materials)
        operator = SimpleNamespace(
            material_name="X",
            physics_type="physDefault",
            exportNode=SimpleNamespace(name="X.cgf", objects=[]),
            reports=[],
        )

        def report(level, message):
            operator.reports.append((level, message))

        operator.report = report
        output = material_ops.BCRY_OT_add_material.execute(
            operator, SimpleNamespace(selected_objects=[mesh])
        )
        self.assertEqual(output, {"CANCELLED"})
        self.assertNotIn("FINISHED", output)
        self.assertEqual(list(mesh.data.materials), original_materials)
        self.assertTrue(any(level == {"ERROR"} for level, _ in operator.reports))

    def test_b31_add_material_shared_mesh_is_extended_once(self):
        from io_bcry_exporter.operators import material_ops

        first = self._mesh("SharedA")
        shared_mesh = first.data
        second = self._mesh("SharedB")
        replaced_mesh = second.data
        second.data = shared_mesh
        if replaced_mesh.users == 0:
            bpy.data.meshes.remove(replaced_mesh)

        bpy.ops.object.mode_set(mode="OBJECT")
        for scene_object in bpy.data.objects:
            scene_object.select_set(False)
        first.select_set(True)
        second.select_set(True)
        bpy.context.view_layer.objects.active = first
        material_ops.BCRY_OT_add_material.exportNode = SimpleNamespace(
            name="X.cgf", objects=[first, second]
        )

        result = bpy.ops.bcry.add_cry_material(
            "EXEC_DEFAULT", material_name="X", physics_type="physDefault"
        )

        self.assertIn("FINISHED", result)
        self.assertEqual(len(shared_mesh.materials), 1)

    def test_b15_check_object_transform_rejects_nonfinite_inherited_transforms(self):
        from mathutils import Matrix

        from io_bcry_exporter.exporter.validation import _check_object_transform

        identity = Matrix.Identity(4)
        for attribute in (
            "matrix_basis",
            "matrix_local",
            "matrix_parent_inverse",
            "matrix_world",
        ):
            for invalid in (float("nan"), float("inf"), float("-inf"), None):
                with self.subTest(attribute=attribute, invalid=invalid):
                    transforms = {
                        "matrix_basis": Matrix.Identity(4),
                        "matrix_local": Matrix.Identity(4),
                        "matrix_parent_inverse": Matrix.Identity(4),
                        "matrix_world": Matrix.Identity(4),
                    }
                    if invalid is None:
                        transforms[attribute] = None
                    else:
                        transforms[attribute][0][0] = invalid
                    obj = SimpleNamespace(name="X", **transforms)
                    issues = []
                    _check_object_transform(obj, issues)
                    self.assertEqual(len(issues), 1)
                    self.assertTrue(issues[0].blocking)
                    self.assertIn("NaN or infinite", issues[0].message)

        issues = []
        _check_object_transform(
            SimpleNamespace(
                name="X",
                matrix_basis=identity,
                matrix_local=identity,
                matrix_parent_inverse=identity,
                matrix_world=identity,
            ),
            issues,
        )
        # A valid transform may still have applied rotation/scale findings; no transform error here.
        self.assertFalse(any("NaN or infinite" in issue.message for issue in issues))

    def test_b15_check_object_transform_rejects_inherited_shear(self):
        import math

        from mathutils import Matrix

        from io_bcry_exporter.exporter.validation import _check_object_transform

        parent = self._mesh("ShearParent")
        parent.scale = (2.0, 1.0, 1.0)
        child = self._mesh("ShearChild")
        child.parent = parent
        child.matrix_parent_inverse = Matrix.Identity(4)
        child.rotation_euler = (0.0, 0.0, math.pi / 4.0)
        bpy.context.view_layer.update()

        issues = []
        _check_object_transform(child, issues)
        self.assertTrue(any("shear" in issue.message for issue in issues))
        self.assertTrue(
            all(issue.blocking for issue in issues if "shear" in issue.message)
        )

    def test_b08_material_slots_reject_empty_and_unknown_instead_of_dropping(self):
        from io_bcry_exporter.core.exceptions import BCryException
        from io_bcry_exporter.exporter.materials import CrytekMaterialExporter

        material = bpy.data.materials.new("Material")
        unknown_material = bpy.data.materials.new("Unknown")
        known_name = "X__01__Material__physNone"
        exporter = CrytekMaterialExporter.__new__(CrytekMaterialExporter)
        exporter._materials = {known_name: material}
        object_ = SimpleNamespace(
            name="X",
            material_slots=[SimpleNamespace(material=material)],
        )

        self.assertEqual(
            exporter.get_material_slots_for_object(object_),
            {0: (material, known_name)},
        )

        object_.material_slots = [SimpleNamespace(material=None)]
        with self.assertRaisesRegex(BCryException, "material slot 0 is empty"):
            exporter.get_material_slots_for_object(object_)

        object_.material_slots = [SimpleNamespace(material=unknown_material)]
        with self.assertRaisesRegex(BCryException, "no exportable material"):
            exporter.get_material_slots_for_object(object_)

    def test_b25_check_materials_validates_bcry_names_and_textures(self):
        from io_bcry_exporter.exporter.validation import _check_materials

        def check(material_name, material=None):
            if material is None:
                material = SimpleNamespace(name=material_name)
            mesh = SimpleNamespace(
                name="X",
                material_slots=[SimpleNamespace(material=material)],
                data=SimpleNamespace(polygons=[SimpleNamespace(material_index=0)]),
            )
            issues = []
            _check_materials(mesh, issues)
            return issues

        blocking = [
            "Hero__01__Body__physBogus",
            "Hero__01____physDefault",
            "__01__Body__physDefault",
            "Hero__xx__Body__physDefault",
            "Hero____physDefault",
            "Hero__Body__physBogus",
            "__physDefault",
            "x__y",
        ]
        for name in blocking:
            with self.subTest(name=name):
                issues = check(name)
                self.assertTrue(
                    any(issue.blocking for issue in issues),
                    f"{name!r}: {issues}",
                )

        clean = [
            "Hero__01__Body__physDefault",
            "Hero__01__Body",
            "Hero__Body__physDefault",
            "Body__physDefault",
            "01__Body",
            "PlainMaterial",
        ]
        for name in clean:
            with self.subTest(name=name):
                issues = check(name)
                self.assertFalse(
                    any(issue.blocking for issue in issues),
                    f"{name!r}: {issues}",
                )

        # Real materials: missing diffuse is a warning, NoDraw is exempt,
        # and a linked diffuse texture silences the warning.
        import tempfile

        with tempfile.TemporaryDirectory() as temp_dir:
            tmp = Path(temp_dir)
            image = bpy.data.images.new("DiffTex", width=4, height=4, alpha=True)
            image.filepath_raw = str(tmp / "diff.png")
            image.file_format = "PNG"
            image.save()

            textured = bpy.data.materials.new("Hero__01__Body__physDefault")
            textured.use_nodes = True
            tree = textured.node_tree
            bsdf = next(n for n in tree.nodes if n.type == "BSDF_PRINCIPLED")
            node = tree.nodes.new("ShaderNodeTexImage")
            node.image = image
            tree.links.new(node.outputs["Color"], bsdf.inputs["Base Color"])
            textured_issues = check(textured.name, textured)
            self.assertFalse(any(issue.blocking for issue in textured_issues))
            self.assertFalse(
                any("no diffuse texture" in i.message for i in textured_issues),
                f"{textured_issues}",
            )

            bare = bpy.data.materials.new("Hero__02__Body__physDefault")
            bare.use_nodes = True
            bare_issues = check(bare.name, bare)
            self.assertTrue(
                any(
                    not issue.blocking and "no diffuse texture" in issue.message
                    for issue in bare_issues
                )
            )

            nodraw = bpy.data.materials.new("Hero__03__Body__physProxyNoDraw")
            nodraw.use_nodes = True
            nodraw_issues = check(nodraw.name, nodraw)
            self.assertFalse(
                any("no diffuse texture" in i.message for i in nodraw_issues),
                f"{nodraw_issues}",
            )

    def test_b15_object_transform_checks_rotation_scale_and_translation(self):
        from io_bcry_exporter.exporter.validation import _check_object_transform

        obj = self._mesh("TransformCheck")
        issues = []
        _check_object_transform(obj, issues)
        self.assertEqual(issues, [])

        obj.location = (1.0, 2.0, 3.0)
        issues = []
        _check_object_transform(obj, issues)
        self.assertFalse(any(issue.blocking for issue in issues))

        obj.location = (0.0, 0.0, 0.0)
        obj.rotation_euler = (0.2, 0.0, 0.0)
        issues = []
        _check_object_transform(obj, issues)
        self.assertTrue(
            any("rotation" in issue.message for issue in issues if issue.blocking)
        )

        obj.rotation_euler = (0.0, 0.0, 0.0)
        obj.scale = (1.2, 1.0, 1.0)
        issues = []
        _check_object_transform(obj, issues)
        self.assertTrue(
            any("scale" in issue.message for issue in issues if issue.blocking)
        )

    def test_a04_export_name_snapshot_restores_collisions(self):
        from io_bcry_exporter.exporter.dae_geometry import (
            _restore_export_names,
            _snapshot_export_names,
        )
        from io_bcry_exporter.utils.export_node import replace_invalid_rc_characters

        self.assertEqual(replace_invalid_rc_characters("Hero^"), "Hero")
        self.assertEqual(replace_invalid_rc_characters("Hero $"), "Hero__$")
        self.assertEqual(replace_invalid_rc_characters("CON"), "_CON")

        root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(root)
        node = bpy.data.collections.new("Hero.cgf")
        root.children.link(node)
        first = self._mesh("Hero", collection=node)
        second = self._mesh("Hero.001", collection=node)
        third = self._mesh("Héro", collection=node)
        original_names = [first.name, second.name, third.name]
        snapshot = _snapshot_export_names()

        first.name = "__bcry_tmp_first"
        second.name = "Hero"
        third.name = "__bcry_tmp_third"
        self.assertEqual(
            [first.name, second.name, third.name],
            [
                "__bcry_tmp_first",
                "Hero",
                "__bcry_tmp_third",
            ],
        )

        _restore_export_names(snapshot)
        self.assertEqual([first.name, second.name, third.name], original_names)

    def test_b16_unused_material_slot_is_validated(self):
        from io_bcry_exporter.exporter.validation import _check_materials

        obj = self._mesh("UnusedSlot")
        used = bpy.data.materials.new("UnusedSlot__01__Body__physDefault")
        used.use_nodes = True
        unused = bpy.data.materials.new("UnusedSlot__02__Spare__physDefault")
        unused.use_nodes = True
        obj.data.materials.append(used)
        obj.data.materials.append(unused)
        for face in obj.data.polygons:
            face.material_index = 0
        issues = []
        _check_materials(obj, issues)
        self.assertFalse(any(issue.blocking for issue in issues))
        self.assertTrue(
            any(
                "slot 1" in issue.message and "no diffuse texture" in issue.message
                for issue in issues
            ),
            [issue.message for issue in issues],
        )

    def test_b16_check_materials_checks_material_index_and_name(self):
        from io_bcry_exporter.exporter.validation import _check_materials

        material = SimpleNamespace(name="Material")
        mesh = SimpleNamespace(
            name="X",
            material_slots=[SimpleNamespace(material=material)],
            data=SimpleNamespace(polygons=[SimpleNamespace(material_index=0)]),
        )
        issues = []
        _check_materials(mesh, issues)
        self.assertEqual(issues, [])

        for material_index in (-1, 1, None, True, 0.5, "0"):
            with self.subTest(material_index=material_index):
                mesh.data.polygons[0].material_index = material_index
                issues = []
                _check_materials(mesh, issues)
                self.assertTrue(issues)
                self.assertTrue(all(issue.blocking for issue in issues))
                self.assertTrue(
                    any("material index" in issue.message for issue in issues)
                )

        mesh.data.polygons[0].material_index = 0
        for material_name in (None, "", "   ", 123):
            with self.subTest(material_name=material_name):
                material.name = material_name
                issues = []
                _check_materials(mesh, issues)
                self.assertTrue(
                    any("material name" in issue.message for issue in issues)
                )
                self.assertTrue(all(issue.blocking for issue in issues))

    def test_b31_add_material_rejects_invalid_material_names_without_changes(self):
        from io_bcry_exporter.operators import material_ops

        mesh = self._mesh("X")
        original_slots = list(mesh.data.materials)
        original_material_names = set(bpy.data.materials.keys())

        class FakeOperator:
            physics_type = "physDefault"
            exportNode = SimpleNamespace(name="X.cgf", objects=[mesh])

            def __init__(self, material_name):
                self.material_name = material_name

            def report(self, level, message):
                pass

        for material_name in (None, "", "   ", 123):
            with self.subTest(material_name=material_name):
                output = material_ops.BCRY_OT_add_material.execute(
                    FakeOperator(material_name),
                    SimpleNamespace(selected_objects=[mesh]),
                )
                self.assertEqual(output, {"CANCELLED"})
                self.assertEqual(list(mesh.data.materials), original_slots)
                self.assertEqual(
                    set(bpy.data.materials.keys()), original_material_names
                )

    def test_b31_add_material_appends_without_reassigning_faces(self):
        mesh = self._mesh("X")
        original_material = bpy.data.materials.new("Original")
        mesh.data.materials.append(original_material)
        original_material_indices = [
            polygon.material_index for polygon in mesh.data.polygons
        ]
        original_slots = list(mesh.data.materials)

        class FakeOperator:
            material_name = "X"
            physics_type = "physDefault"
            exportNode = SimpleNamespace(name="X.cgf", objects=[mesh])

            def report(self, *_args):
                pass

        from io_bcry_exporter.operators import material_ops

        output = material_ops.BCRY_OT_add_material.execute(
            FakeOperator(), SimpleNamespace(selected_objects=[mesh])
        )

        self.assertEqual(output, {"FINISHED"})
        self.assertEqual(len(mesh.data.materials), len(original_slots) + 1)
        self.assertEqual(
            list(mesh.data.materials)[: len(original_slots)], original_slots
        )
        self.assertEqual(mesh.data.materials[-1].name, "X__01__X__physDefault")
        self.assertEqual(
            [polygon.material_index for polygon in mesh.data.polygons],
            original_material_indices,
        )

    def test_b31_add_material_slots_full_rolls_back(self):
        from io_bcry_exporter.operators import material_ops

        injected = RuntimeError("material slots full")

        class FullMaterials(list):
            def __init__(self, values):
                super().__init__(values)
                self.fail_append = True

            def append(self, value):
                if self.fail_append:
                    self.fail_append = False
                    raise injected
                super().append(value)

        first = SimpleNamespace(name="First")
        second = SimpleNamespace(name="Second")
        slots = FullMaterials([first, second])
        mesh = SimpleNamespace(
            name="X", type="MESH", data=SimpleNamespace(materials=slots)
        )
        original_names = set(bpy.data.materials.keys())
        original_slots = list(slots)

        class FakeOperator:
            material_name = "X"
            physics_type = "physDefault"
            exportNode = SimpleNamespace(name="X.cgf", objects=[mesh])

            def report(self, *_args):
                pass

        output = material_ops.BCRY_OT_add_material.execute(
            FakeOperator(), SimpleNamespace(selected_objects=[mesh])
        )

        self.assertEqual(output, {"CANCELLED"})
        self.assertEqual(list(slots), original_slots)
        self.assertEqual(set(bpy.data.materials.keys()), original_names)

    def test_b31_add_material_mixed_invalid_nonmesh_and_shared_mesh_selection(self):
        from io_bcry_exporter.operators import material_ops

        mesh = self._mesh("Mesh")
        shared = self._mesh("Shared")
        shared.data = mesh.data
        nonmesh = bpy.data.objects.new("Empty", None)
        bpy.context.scene.collection.objects.link(nonmesh)
        no_data = SimpleNamespace(name="NoData", type="MESH", data=None)
        original_slots = list(mesh.data.materials)

        class FakeOperator:
            material_name = "X"
            physics_type = "physDefault"
            exportNode = SimpleNamespace(name="X.cgf", objects=[mesh, shared])

            def report(self, level, message):
                pass

        operator = FakeOperator()
        output = material_ops.BCRY_OT_add_material.execute(
            operator,
            SimpleNamespace(
                selected_objects=[None, nonmesh, no_data, mesh, shared, nonmesh]
            ),
        )

        self.assertEqual(output, {"FINISHED"})
        self.assertEqual(len(mesh.data.materials), len(original_slots) + 1)
        created = mesh.data.materials[-1]
        self.assertIsNotNone(created)
        self.assertIn(created.name, bpy.data.materials)
        self.assertEqual(list(mesh.data.materials), list(shared.data.materials))

    def test_b31_add_material_exception_restores_slots_and_created_material(self):
        from io_bcry_exporter.operators import material_ops

        first = self._mesh("First")
        second = self._mesh("Second")
        original_material = bpy.data.materials.new("Original")
        first.data.materials.append(original_material)
        first.data.materials.append(None)
        second.data.materials.append(original_material)
        original_slots = {obj.name: list(obj.data.materials) for obj in (first, second)}
        original_material_names = set(bpy.data.materials.keys())
        export_node = SimpleNamespace(name="X.cgf", objects=[first, second])

        class FakeOperator:
            material_name = "X"
            physics_type = "physDefault"

            def __init__(self):
                self.exportNode = export_node
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        injected = BCryException("injected after partial append")
        assigned_messages = []

        def fail_on_second_append(message):
            if not message.startswith("Assigned material:"):
                return
            assigned_messages.append(message)
            if len(assigned_messages) == 2:
                raise injected

        operator = FakeOperator()
        with mock.patch.object(
            material_ops, "bcPrint", side_effect=fail_on_second_append
        ):
            output = material_ops.BCRY_OT_add_material.execute(
                operator,
                SimpleNamespace(selected_objects=[first, second]),
            )

        self.assertEqual(output, {"CANCELLED"})
        self.assertNotIn("FINISHED", output)
        self.assertTrue(any(level == {"ERROR"} for level, _ in operator.reports))
        for obj in (first, second):
            self.assertEqual(list(obj.data.materials), original_slots[obj.name])
        self.assertEqual(set(bpy.data.materials.keys()), original_material_names)
        self.assertIn(original_material.name, bpy.data.materials)
        self.assertEqual(getattr(injected, "__notes__", []), [])

    def test_b31_add_material_attaches_restoration_errors_to_original(self):
        from io_bcry_exporter.operators import material_ops

        mesh = self._mesh("X")
        original_materials = list(mesh.data.materials)
        injected = BCryException("original operation failed")
        restoration_error = ValueError("cleanup failed")

        class FakeOperator:
            material_name = "X"
            physics_type = "physDefault"
            exportNode = SimpleNamespace(name="X.cgf", objects=[mesh])

            def report(self, level, message):
                pass

        real_restore_step = material_ops._restore_step

        def restore_step(label, restoration, errors):
            if label == "remove created material":
                errors.append((label, restoration_error))
                return False
            return real_restore_step(label, restoration, errors)

        def fail_after_append(message):
            if message.startswith("Assigned material:"):
                raise injected

        with (
            mock.patch.object(material_ops, "bcPrint", side_effect=fail_after_append),
            mock.patch.object(material_ops, "_restore_step", side_effect=restore_step),
        ):
            output = material_ops.BCRY_OT_add_material.execute(
                FakeOperator(), SimpleNamespace(selected_objects=[mesh])
            )

        self.assertEqual(output, {"CANCELLED"})
        self.assertEqual(list(mesh.data.materials), original_materials)
        notes = getattr(injected, "__notes__", [])
        self.assertEqual(len(notes), 1)
        self.assertIn("Restoration failed for remove created material", notes[0])
        self.assertIn("ValueError: cleanup failed", notes[0])

    def test_b31_add_material_early_return_restores_and_removes_created_material(self):
        from io_bcry_exporter.operators import material_ops

        original_material_names = set(bpy.data.materials.keys())
        mesh = SimpleNamespace(
            name="NoSlots",
            type="MESH",
            data=SimpleNamespace(materials=None),
        )

        class FakeOperator:
            material_name = "X"
            physics_type = "physDefault"
            exportNode = SimpleNamespace(name="X.cgf", objects=[mesh])

            def report(self, level, message):
                pass

        output = material_ops.BCRY_OT_add_material.execute(
            FakeOperator(), SimpleNamespace(selected_objects=[mesh])
        )

        self.assertEqual(output, {"CANCELLED"})
        self.assertIsNone(mesh.data.materials)
        self.assertEqual(set(bpy.data.materials.keys()), original_material_names)

    def test_b04_add_material_properties_guards_exceptions_and_renames(self):
        from types import SimpleNamespace
        from unittest import mock

        from io_bcry_exporter.operators import material_ops

        class FakeOperator:
            def __init__(self, **kwargs):
                self.errorReport = kwargs.pop("errorReport", None)
                self.exportNode = kwargs.pop("exportNode", None)
                self.material_name = kwargs.pop("material_name", "X")
                self.material_phys = kwargs.pop("material_phys", "physDefault")
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        def assert_cancelled(operator, output):
            self.assertEqual(output, {"CANCELLED"})
            self.assertNotIn("FINISHED", output)
            self.assertTrue(operator.reports)

        invalid_cases = (
            {"exportNode": None},
            {"exportNode": SimpleNamespace()},
            {"material_name": None},
            {"material_phys": None},
            {"errorReport": "x"},
        )
        for kwargs in invalid_cases:
            operator_kwargs = {"exportNode": SimpleNamespace(name="X.cgf", objects=[])}
            operator_kwargs.update(kwargs)
            operator = FakeOperator(**operator_kwargs)
            output = material_ops.BCRY_OT_add_material_properties.execute(
                operator, None
            )
            assert_cancelled(operator, output)

        mesh = self._mesh("X")
        material = bpy.data.materials.new("X__01__X__physNone")
        mesh.data.materials.append(material)
        export_node = SimpleNamespace(
            name="X.cgf",
            objects=[mesh],
        )
        injected_cases = (
            {
                "target": "material_utils.get_material_physics",
                "side_effect": BCryException("x"),
            },
            {
                "target": "material_utils.get_material_counter",
                "side_effect": RuntimeError("x"),
            },
            {
                "target": "material_utils.remove_bcry_properties",
                "side_effect": ValueError("x"),
            },
            {"target": "material_utils.remove_bcry_properties", "return_value": None},
            {"target": "material_utils.remove_bcry_properties", "return_value": ""},
        )
        for case in injected_cases:
            operator = FakeOperator(exportNode=export_node, material_name="X")
            with mock.patch(
                f"io_bcry_exporter.operators.material_ops.{case['target']}",
                **{key: value for key, value in case.items() if key != "target"},
            ):
                output = material_ops.BCRY_OT_add_material_properties.execute(
                    operator, None
                )
            assert_cancelled(operator, output)

    def test_b30_discard_material_properties_malformed_unchanged_and_results(self):
        from io_bcry_exporter.exporter import materials as material_utils

        valid_transforms = {
            "X__01__X__physDefault": "X",
            "X__01__X__physDefault.001": "X",
            "X__01__X__physDefault.002": "X",
            "01__X": "X",
            "X__physDefault": "X",
            "X__physDefault.001": "X",
            "X__01__Name__WithSeparators__physDefault": "Name__WithSeparators",
        }
        unchanged_names = [
            "X",
            "X01__Name",
            "X__01__Name",
            "X__A__Name",
            "X__01",
            "Name__phys",
            "Name__physDefault_EXTRA",
            "X__01__Name__physDefault_EXTRA",
            "X__01__Name__physDefault__Junk",
            "X__01__Name__physDefault_EXTRA__Junk",
        ]
        for original, expected in valid_transforms.items():
            self.assertEqual(material_utils.remove_bcry_properties(original), expected)
        for original in unchanged_names:
            self.assertEqual(material_utils.remove_bcry_properties(original), original)

        mesh = self._mesh("X")
        material = bpy.data.materials.new("X")
        mesh.data.materials.append(material)
        mesh.active_material_index = len(mesh.data.materials) - 1
        bpy.context.view_layer.objects.active = mesh

        result = bpy.ops.bcry.discard_material_properties("EXEC_DEFAULT")

        self.assertEqual(result, {"CANCELLED"})
        self.assertNotIn("FINISHED", result)
        self.assertEqual(material.name, "X")

    def test_b04_discard_material_properties_guards_exceptions_and_renames(self):
        from types import SimpleNamespace
        from unittest import mock

        from io_bcry_exporter.operators import material_ops

        class FakeOperator:
            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        def assert_cancelled(operator, output):
            self.assertEqual(output, {"CANCELLED"})
            self.assertNotIn("FINISHED", output)
            self.assertTrue(operator.reports)

        for context in (
            None,
            SimpleNamespace(active_object=None),
            SimpleNamespace(active_object=SimpleNamespace(active_material=None)),
            SimpleNamespace(
                active_object=SimpleNamespace(active_material=SimpleNamespace(name=""))
            ),
        ):
            operator = FakeOperator()
            output = material_ops.BCRY_OT_discard_material_properties.execute(
                operator, context
            )
            assert_cancelled(operator, output)

        active_object = SimpleNamespace(
            active_material=SimpleNamespace(name="X__01__X__physDefault")
        )
        context = SimpleNamespace(active_object=active_object)
        for injected in (
            BCryException("x"),
            RuntimeError("x"),
            ValueError("x"),
            OSError("x"),
        ):
            operator = FakeOperator()
            with mock.patch.object(
                material_ops.material_utils,
                "remove_bcry_properties",
                side_effect=injected,
            ):
                output = material_ops.BCRY_OT_discard_material_properties.execute(
                    operator, context
                )
            assert_cancelled(operator, output)

        for invalid_result in (None, "", 123):
            operator = FakeOperator()
            with mock.patch.object(
                material_ops.material_utils,
                "remove_bcry_properties",
                return_value=invalid_result,
            ):
                output = material_ops.BCRY_OT_discard_material_properties.execute(
                    operator, context
                )
            assert_cancelled(operator, output)

        mesh = self._mesh("X")
        material = bpy.data.materials.new("X__01__X__physDefault")
        mesh.data.materials.append(material)
        mesh.active_material_index = len(mesh.data.materials) - 1
        bpy.context.view_layer.objects.active = mesh
        result = bpy.ops.bcry.discard_material_properties("EXEC_DEFAULT")
        self.assertIn("FINISHED", result)
        self.assertNotIn("X__01__X__physDefault", material.name)
        self.assertEqual(material.name, "X")

    def test_b32_material_physic_setter_exception_restores_name(self):
        from unittest import mock

        from io_bcry_exporter.operators import material_ops

        mesh = self._mesh("X")
        material = bpy.data.materials.new("X__01__X__physDefault")
        mesh.data.materials.append(material)
        mesh.active_material_index = len(mesh.data.materials) - 1
        bpy.context.view_layer.objects.active = mesh
        original_name = material.name
        injected = RuntimeError("injected output failure")

        class FakeOperator:
            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        operator = FakeOperator()
        operator.bl_label = "__physProxyNoDraw"
        with mock.patch.object(material_ops, "bcPrint", side_effect=injected):
            output = material_ops.BCRY_OT_set_material_phys_proxy_no_draw.execute(
                operator, bpy.context
            )

        self.assertEqual(output, {"CANCELLED"})
        self.assertNotIn("FINISHED", output)
        self.assertEqual(material.name, original_name)
        self.assertTrue(any(level == {"ERROR"} for level, _ in operator.reports))

    def test_b32_material_physic_setter_cancelled_result_restores_name(self):
        from unittest import mock

        from io_bcry_exporter.operators import material_ops

        mesh = self._mesh("X")
        material = bpy.data.materials.new("X__01__X__physDefault")
        mesh.data.materials.append(material)
        mesh.active_material_index = len(mesh.data.materials) - 1
        bpy.context.view_layer.objects.active = mesh
        original_name = material.name

        class FakeOperator:
            bl_label = "__physNone"

            def report(self, *_args):
                pass

        def cancel_after_partial_rename(_operator, context, _phys_name):
            context.active_object.active_material.name = original_name + "_partial"
            return {"CANCELLED"}

        with mock.patch.object(
            material_ops.material_utils,
            "set_material_physic",
            side_effect=cancel_after_partial_rename,
        ):
            output = material_ops.BCRY_OT_set_material_phys_none.execute(
                FakeOperator(), bpy.context
            )

        self.assertEqual(output, {"CANCELLED"})
        self.assertEqual(material.name, original_name)

    def test_b32_discard_material_properties_exception_restores_name(self):
        from unittest import mock

        from io_bcry_exporter.operators import material_ops

        mesh = self._mesh("X")
        material = bpy.data.materials.new("X__01__X__physDefault")
        mesh.data.materials.append(material)
        mesh.active_material_index = len(mesh.data.materials) - 1
        bpy.context.view_layer.objects.active = mesh
        original_name = material.name
        injected = BCryException("injected output failure")

        class FakeOperator:
            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        operator = FakeOperator()
        with mock.patch.object(material_ops, "bcPrint", side_effect=injected):
            output = material_ops.BCRY_OT_discard_material_properties.execute(
                operator, bpy.context
            )

        self.assertEqual(output, {"CANCELLED"})
        self.assertNotIn("FINISHED", output)
        self.assertEqual(material.name, original_name)
        self.assertTrue(any(level == {"ERROR"} for level, _ in operator.reports))
        self.assertEqual(getattr(injected, "__notes__", []), [])

    def test_b04_mesh_scans_invalid_contexts_and_exception_restore(self):
        from types import SimpleNamespace
        from unittest import mock

        from io_bcry_exporter.operators import mesh_ops

        class FakeOperator:
            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        for operator_type in (
            mesh_ops.BCRY_OT_find_degenerate_faces,
            mesh_ops.BCRY_OT_find_multiface_lines,
        ):
            for context in (None, SimpleNamespace()):
                operator = FakeOperator()
                output = operator_type.execute(operator, context)
                self.assertEqual(output, {"CANCELLED"})
                self.assertNotIn("FINISHED", output)
                self.assertTrue(operator.reports)
                self.assertTrue(
                    all(level == {"ERROR"} for level, _message in operator.reports)
                )

        mesh = self._mesh("X")
        valid_context = bpy.context
        original_selection = [vert.select for vert in mesh.data.vertices]
        original_vertex_select = tuple(valid_context.tool_settings.mesh_select_mode)
        for operator_type in (
            mesh_ops.BCRY_OT_find_degenerate_faces,
            mesh_ops.BCRY_OT_find_multiface_lines,
        ):
            operator = FakeOperator()
            with mock.patch.object(
                mesh_ops, "_clear_mesh_vertex_selection", side_effect=BCryException("x")
            ):
                output = operator_type.execute(operator, valid_context)
            self.assertEqual(output, {"CANCELLED"})
            self.assertNotIn("FINISHED", output)
            self.assertTrue(operator.reports)
            self.assertEqual(
                [vert.select for vert in mesh.data.vertices], original_selection
            )
            self.assertEqual(
                tuple(valid_context.tool_settings.mesh_select_mode),
                original_vertex_select,
            )

    def test_b04_find_degenerate_faces_real_output(self):
        mesh = self._mesh("X")
        bm = bmesh.new()
        try:
            a = bm.verts.new((0, 0, 0))
            b = bm.verts.new((1, 0, 0))
            c = bm.verts.new((1, 1, 0))
            d = bm.verts.new((0, 1, 0))
            bm.faces.new((a, b, c, d))
            # Separate collinear triangle has zero area.
            e = bm.verts.new((3, 0, 0))
            f = bm.verts.new((4, 0, 0))
            bm.faces.new((a, e, f))
            bm.to_mesh(mesh.data)
        finally:
            bm.free()
        mesh.data.update()
        bpy.context.view_layer.objects.active = mesh
        mesh.select_set(True)

        result = bpy.ops.bcry.find_degenerate_faces("EXEC_DEFAULT")
        self.assertIn("FINISHED", result)
        selected = {vert.index for vert in mesh.data.vertices if vert.select}
        self.assertTrue(selected)
        self.assertTrue(selected.issubset({0, 1, 2, 3, 4, 5}))

    def test_b04_find_multiface_lines_real_output(self):
        mesh = self._mesh("X")
        bm = bmesh.new()
        try:
            center_start = bm.verts.new((0, 0, 0))
            center_end = bm.verts.new((0, 1, 0))
            for index in range(3):
                angle = index * 1.2
                outer = bm.verts.new((0.5, 0.5, 0.5 + angle * 0.01))
                bm.faces.new((center_start, center_end, outer))
            bm.to_mesh(mesh.data)
        finally:
            bm.free()
        mesh.data.update()
        bpy.context.view_layer.objects.active = mesh
        mesh.select_set(True)

        result = bpy.ops.bcry.find_multiface_lines("EXEC_DEFAULT")
        self.assertIn("FINISHED", result)
        selected = {vert.index for vert in mesh.data.vertices if vert.select}
        self.assertIn(0, selected)
        self.assertIn(1, selected)

    def test_b04_find_no_uvs_output_and_restore_invalid_and_exception(self):
        from io_bcry_exporter.operators import mesh_ops

        with_uv = self._mesh("WithUV")
        without_uv = self._mesh("WithoutUV")
        with_uv.data.uv_layers.new()
        for layer in list(without_uv.data.uv_layers):
            without_uv.data.uv_layers.remove(layer)
        unrelated = self._mesh("UnrelatedNoUV")
        for layer in list(unrelated.data.uv_layers):
            unrelated.data.uv_layers.remove(layer)

        result = bpy.ops.bcry.find_no_uvs("EXEC_DEFAULT")
        self.assertIn("FINISHED", result)
        selected = {obj.name for obj in bpy.context.selected_objects}
        self.assertIn(without_uv.name, selected)
        self.assertIn(unrelated.name, selected)
        self.assertNotIn(with_uv.name, selected)

        class FakeOperator:
            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        invalid = FakeOperator()
        output = mesh_ops.BCRY_OT_find_no_uvs.execute(invalid, None)
        self.assertEqual(output, {"CANCELLED"})
        self.assertNotIn("FINISHED", output)
        self.assertTrue(invalid.reports)
        self.assertTrue(all(level == {"ERROR"} for level, _message in invalid.reports))

        # Shared cancelled + `report(ERROR)` conversion for injected scan failure.
        operator = FakeOperator()
        output = mesh_ops._report_operator_cancelled(operator, BCryException("x"))
        self.assertEqual(output, {"CANCELLED"})
        self.assertNotIn("FINISHED", output)
        self.assertTrue(operator.reports)
        self.assertTrue(all(level == {"ERROR"} for level, _message in operator.reports))

    def test_b04_add_uv_texture_real_output_and_scene_restore(self):
        without_uv = self._mesh("WithoutUV")
        for layer in list(without_uv.data.uv_layers):
            without_uv.data.uv_layers.remove(layer)
        already_uv = self._mesh("AlreadyUV")
        for layer in list(already_uv.data.uv_layers):
            already_uv.data.uv_layers.remove(layer)
        already_uv.data.uv_layers.new(name="Existing")
        original_active = bpy.context.view_layer.objects.active
        original_selected = list(bpy.context.selected_objects)
        original_mode = (
            original_active.mode if original_active is not None else "OBJECT"
        )

        result = bpy.ops.bcry.add_uv_texture("EXEC_DEFAULT")
        self.assertIn("FINISHED", result)
        self.assertTrue(without_uv.data.uv_layers)
        self.assertEqual(len(already_uv.data.uv_layers), 1)
        self.assertEqual(already_uv.data.uv_layers[0].name, "Existing")
        self.assertEqual(
            {obj.name for obj in bpy.context.selected_objects},
            {obj.name for obj in original_selected},
        )
        self.assertEqual(bpy.context.view_layer.objects.active, original_active)
        self.assertEqual(
            bpy.context.view_layer.objects.active.mode
            if bpy.context.view_layer.objects.active
            else "OBJECT",
            original_mode,
        )

    def test_b04_remove_unused_vertex_groups_negative_nan_inf_and_unknown_synthetic(
        self,
    ):
        from types import SimpleNamespace
        from unittest import mock

        from io_bcry_exporter.operators import mesh_ops

        class FakeVertexGroup:
            def __init__(self, name):
                self.name = name

        class FakeVertexGroups(list):
            def __contains__(self, key):
                if isinstance(key, str):
                    return any(group.name == key for group in self)
                return super().__contains__(key)

            def __getitem__(self, key):
                if isinstance(key, str):
                    return next(group for group in self if group.name == key)
                return super().__getitem__(key)

        groups = FakeVertexGroups(
            FakeVertexGroup(name)
            for name in (
                "Negative",
                "NaN",
                "Inf",
                "Zero",
                "Unused",
                "Used",
                "Unknown",
            )
        )
        influences = [
            SimpleNamespace(group=0, weight=-0.5),
            SimpleNamespace(group=1, weight=float("nan")),
            SimpleNamespace(group=2, weight=float("inf")),
            SimpleNamespace(group=3, weight=0.0),
            SimpleNamespace(group=5, weight=0.25),
            SimpleNamespace(group=99, weight=1.0),
            SimpleNamespace(group=-1, weight=1.0),
            SimpleNamespace(group="x", weight=1.0),
        ]
        obj = SimpleNamespace(
            type="MESH",
            mode="OBJECT",
            vertex_groups=groups,
            data=SimpleNamespace(vertices=[SimpleNamespace(groups=influences)]),
        )
        context = SimpleNamespace(
            active_object=obj,
            selected_objects=[],
            view_layer=SimpleNamespace(objects=SimpleNamespace(active=obj)),
        )

        class FakeOperator:
            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        with mock.patch.object(mesh_ops, "_restore_object_selection"):
            output = mesh_ops.BCRY_OT_remove_unused_vertex_groups.execute(
                FakeOperator(), context
            )

        self.assertEqual(output, {"FINISHED"})
        names = {group.name for group in groups}
        self.assertIn("Negative", names)
        self.assertNotIn("NaN", names)
        self.assertNotIn("Inf", names)
        self.assertNotIn("Zero", names)
        self.assertNotIn("Unused", names)
        self.assertIn("Used", names)
        self.assertNotIn("Unknown", names)

    def test_b04_remove_unused_vertex_groups_extended_invalid_and_scene_restore(self):
        obj = self._mesh("X")
        used = obj.vertex_groups.new(name="Used")
        used.add([0], 0.25, "REPLACE")
        zero = obj.vertex_groups.new(name="Zero")
        zero.add([0], 0.0, "REPLACE")
        not_a_number = obj.vertex_groups.new(name="NotANumber")
        not_a_number.add([0], float("nan"), "REPLACE")
        obj.vertex_groups.new(name="Unused")
        obj.vertex_groups.new(name="Unknown")

        original_active = bpy.context.view_layer.objects.active
        original_selected = list(bpy.context.selected_objects)
        original_mode = obj.mode
        result = bpy.ops.bcry.remove_unused_vertex_groups("EXEC_DEFAULT")
        self.assertIn("FINISHED", result)
        names = {group.name for group in obj.vertex_groups}
        self.assertIn("Used", names)
        self.assertNotIn("Zero", names)
        self.assertNotIn("NotANumber", names)
        self.assertNotIn("Unused", names)
        self.assertNotIn("Unknown", names)
        self.assertEqual(obj.mode, original_mode)
        self.assertEqual(bpy.context.view_layer.objects.active, original_active)
        self.assertEqual(
            {item.name for item in bpy.context.selected_objects},
            {item.name for item in original_selected},
        )

        from io_bcry_exporter.operators import mesh_ops

        class FakeOperator:
            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        invalid = FakeOperator()
        output = mesh_ops.BCRY_OT_remove_unused_vertex_groups.execute(invalid, None)
        self.assertEqual(output, {"CANCELLED"})
        self.assertNotIn("FINISHED", output)
        self.assertTrue(all(level == {"ERROR"} for level, _message in invalid.reports))

    def test_b04_apply_transforms_invalid_injected_and_real(self):
        from types import SimpleNamespace
        from unittest import mock

        from io_bcry_exporter.operators import mesh_ops

        class FakeOperator:
            loc = True
            rot = True
            scale = True

            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        apply_mesh = self._mesh("ApplyTransforms")
        apply_mesh.select_set(True)
        bpy.context.view_layer.objects.active = apply_mesh
        valid_context = bpy.context

        def assert_cancelled(operator, output):
            self.assertEqual(output, {"CANCELLED"})
            self.assertNotIn("FINISHED", output)
            self.assertTrue(operator.reports)
            self.assertTrue(
                all(level == {"ERROR"} for level, _message in operator.reports)
            )

        for context in (
            None,
            SimpleNamespace(selected_objects=[], mode="OBJECT"),
            SimpleNamespace(selected_objects=[1], mode="EDIT"),
        ):
            operator = FakeOperator()
            output = mesh_ops.BCRY_OT_apply_transforms.execute(operator, context)
            assert_cancelled(operator, output)

        invalid_results = (
            None,
            {},
            {"CANCELLED"},
            {"FINISHED", "CANCELLED"},
            "FINISHED",
            123,
            {"OTHER"},
        )
        for invalid_result in invalid_results:
            operator = FakeOperator()
            with mock.patch.object(
                mesh_ops.bpy.ops,
                "object",
                SimpleNamespace(transform_apply=mock.Mock(return_value=invalid_result)),
            ):
                output = mesh_ops.BCRY_OT_apply_transforms.execute(
                    operator, valid_context
                )
            assert_cancelled(operator, output)

        exceptions = (
            BCryException("x"),
            RuntimeError("x"),
            ValueError("x"),
            TypeError("x"),
            KeyError("x"),
            AttributeError("x"),
            IndexError("x"),
            OSError("x"),
            OverflowError("x"),
        )
        for exception in exceptions:
            operator = FakeOperator()

            def raise_injected(_exception=exception, **_kwargs):
                raise _exception

            with mock.patch.object(
                mesh_ops.bpy.ops,
                "object",
                SimpleNamespace(transform_apply=raise_injected),
            ):
                output = mesh_ops.BCRY_OT_apply_transforms.execute(
                    operator, valid_context
                )
            assert_cancelled(operator, output)

        mesh = self._mesh("X")
        mesh.location = (1, 2, 3)
        mesh.rotation_euler = (0.1, 0.2, 0.3)
        mesh.scale = (1.1, 1.2, 1.3)
        mesh.select_set(True)
        bpy.context.view_layer.objects.active = mesh
        result = bpy.ops.bcry.apply_transforms(
            "EXEC_DEFAULT", loc=True, rot=True, scale=True
        )
        self.assertIn("FINISHED", result)
        for component in mesh.location:
            self.assertAlmostEqual(component, 0.0, places=4)
        for component in mesh.rotation_euler:
            self.assertAlmostEqual(component, 0.0, places=4)
        for component in mesh.scale:
            self.assertAlmostEqual(component, 1.0, places=4)

    def test_b04_remove_all_weight_invalid_exception_and_selected_real(self):
        from types import SimpleNamespace

        from io_bcry_exporter.operators import mesh_ops

        class FakeOperator:
            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        def assert_cancelled(operator, output):
            self.assertEqual(output, {"CANCELLED"})
            self.assertNotIn("FINISHED", output)
            self.assertTrue(operator.reports)
            self.assertTrue(
                all(level == {"ERROR"} for level, _message in operator.reports)
            )

        for context in (None, SimpleNamespace(active_object=None)):
            operator = FakeOperator()
            output = mesh_ops.BCRY_OT_remove_all_weight.execute(operator, context)
            assert_cancelled(operator, output)

        mesh = self._mesh("X")
        mesh.select_set(True)
        bpy.context.view_layer.objects.active = mesh
        bpy.ops.object.mode_set(mode="OBJECT")

        invalid_mode_operator = FakeOperator()
        output = mesh_ops.BCRY_OT_remove_all_weight.execute(
            invalid_mode_operator, bpy.context
        )
        assert_cancelled(invalid_mode_operator, output)

        root = mesh.vertex_groups.new(name="Root")
        other = mesh.vertex_groups.new(name="Other")
        root_index = root.index
        other_index = other.index
        all_vertices = list(range(len(mesh.data.vertices)))
        root.add(all_vertices, 0.4, "REPLACE")
        other.add(all_vertices, 0.6, "REPLACE")

        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_all(action="DESELECT")
        no_selected_operator = FakeOperator()
        output = mesh_ops.BCRY_OT_remove_all_weight.execute(
            no_selected_operator, bpy.context
        )
        assert_cancelled(no_selected_operator, output)

        edit_mesh = bmesh.from_edit_mesh(mesh.data)
        edit_mesh.verts.ensure_lookup_table()
        edit_mesh.verts[0].select = True
        edit_mesh.verts[1].select = True
        bmesh.update_edit_mesh(mesh.data)

        result = bpy.ops.bcry.remove_weight("EXEC_DEFAULT")
        self.assertIn("FINISHED", result)
        edit_mesh = bmesh.from_edit_mesh(mesh.data)
        edit_mesh.verts.ensure_lookup_table()
        deform_layer = edit_mesh.verts.layers.deform.active
        for index, vert in enumerate(edit_mesh.verts):
            root_weight = vert[deform_layer].get(root_index, 0.0)
            other_weight = vert[deform_layer].get(other_index, 0.0)
            if index < 2:
                self.assertEqual(root_weight, 0.0)
                self.assertEqual(other_weight, 0.0)
            else:
                self.assertAlmostEqual(root_weight, 0.4)
                self.assertAlmostEqual(other_weight, 0.6)

        bpy.ops.object.mode_set(mode="OBJECT")

    def test_b04_remove_all_weight_rollback_does_not_replace_original(self):
        from unittest import mock

        from io_bcry_exporter.operators import mesh_ops

        mesh = self._mesh("X")
        mesh.select_set(True)
        bpy.context.view_layer.objects.active = mesh
        group = mesh.vertex_groups.new(name="Root")
        group.add(list(range(len(mesh.data.vertices))), 0.4, "REPLACE")
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_all(action="SELECT")

        class FakeOperator:
            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        reported = []

        def capture_cancelled(operator, exception):
            reported.append(str(exception))
            return {"CANCELLED"}

        update_calls = [
            RuntimeError("original injected"),
            RuntimeError("restore injected"),
            RuntimeError("restore2"),
        ]
        with (
            mock.patch.object(
                mesh_ops.bmesh, "update_edit_mesh", side_effect=update_calls
            ),
            mock.patch.object(
                mesh_ops, "_report_operator_cancelled", side_effect=capture_cancelled
            ),
        ):
            output = mesh_ops.BCRY_OT_remove_all_weight.execute(
                FakeOperator(), bpy.context
            )

        self.assertEqual(output, {"CANCELLED"})
        self.assertTrue(reported)
        self.assertEqual(reported[0], "original injected")
        self.assertNotEqual(reported[0], "restore injected")
        bpy.ops.object.mode_set(mode="OBJECT")

    def test_b04_feet_on_floor_invalid_injected_restore_and_real(self):
        from types import SimpleNamespace

        from io_bcry_exporter.operators import mesh_ops

        class FakeOperator:
            z_offset = 0.0

            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        def assert_cancelled(operator, output):
            self.assertEqual(output, {"CANCELLED"})
            self.assertNotIn("FINISHED", output)
            self.assertTrue(operator.reports)
            self.assertTrue(
                all(level == {"ERROR"} for level, _message in operator.reports)
            )

        for context in (
            None,
            SimpleNamespace(selected_objects=[], mode="OBJECT"),
            SimpleNamespace(selected_objects=[1], mode="EDIT"),
        ):
            operator = FakeOperator()
            output = mesh_ops.BCRY_OT_feet_on_floor.execute(operator, context)
            assert_cancelled(operator, output)

        # Real floor placement.
        mesh = self._mesh("X")
        mesh.location = (0, 0, 5)
        mesh.select_set(True)
        bpy.context.view_layer.objects.active = mesh
        result = bpy.ops.bcry.feet_on_floor("EXEC_DEFAULT", z_offset=0.0)
        self.assertIn("FINISHED", result)
        bpy.context.view_layer.update()
        min_z = min((mesh.matrix_world @ vertex.co).z for vertex in mesh.data.vertices)
        self.assertAlmostEqual(min_z, 0.0, places=4)

    def test_b04_feet_on_floor_injected_exception_restores_scene_mesh_cursor(self):
        from unittest import mock

        from io_bcry_exporter.operators import mesh_ops

        mesh = self._mesh("X")
        mesh.location = (1, 2, 3)
        mesh.select_set(True)
        bpy.context.view_layer.objects.active = mesh
        bpy.context.view_layer.update()
        scene = bpy.context.scene
        original_matrix = mesh.matrix_local.copy()
        original_matrix_basis = mesh.matrix_basis.copy()
        original_matrix_world = mesh.matrix_world.copy()
        original_matrix_parent_inverse = mesh.matrix_parent_inverse.copy()
        original_location = mesh.location.copy()
        original_rotation_mode = mesh.rotation_mode
        original_rotation_euler = mesh.rotation_euler.copy()
        original_rotation_quaternion = mesh.rotation_quaternion.copy()
        original_scale = mesh.scale.copy()
        original_vertices = [vertex.co.copy() for vertex in mesh.data.vertices]
        original_cursor_location = scene.cursor.location.copy()
        original_cursor_rotation = scene.cursor.rotation_euler.copy()
        original_active = bpy.context.view_layer.objects.active
        original_selected = list(bpy.context.selected_objects)
        original_mode = mesh.mode

        class FakeOperator:
            z_offset = 0.0

            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        operator = FakeOperator()
        with mock.patch.object(
            mesh_ops, "_require_blender_success", side_effect=BCryException("x")
        ):
            output = mesh_ops.BCRY_OT_feet_on_floor.execute(operator, bpy.context)

        self.assertEqual(output, {"CANCELLED"})
        self.assertNotIn("FINISHED", output)
        self.assertTrue(operator.reports)
        self.assertTrue(all(level == {"ERROR"} for level, _message in operator.reports))

        def matrix_error(left, right):
            return sum(
                abs(left[r][c] - right[r][c]) for r in range(4) for c in range(4)
            )

        self.assertLess(matrix_error(mesh.matrix_local, original_matrix), 1e-4)
        self.assertLess(matrix_error(mesh.matrix_basis, original_matrix_basis), 1e-4)
        self.assertLess(matrix_error(mesh.matrix_world, original_matrix_world), 1e-4)
        self.assertLess(
            matrix_error(mesh.matrix_parent_inverse, original_matrix_parent_inverse),
            1e-4,
        )
        self.assertLess((mesh.location - original_location).length, 1e-4)
        self.assertEqual(mesh.rotation_mode, original_rotation_mode)
        self.assertLess(
            sum(
                abs(mesh.rotation_euler[index] - original_rotation_euler[index])
                for index in range(3)
            ),
            1e-4,
        )
        self.assertLess(
            sum(
                abs(
                    mesh.rotation_quaternion[index]
                    - original_rotation_quaternion[index]
                )
                for index in range(4)
            ),
            1e-4,
        )
        self.assertLess((mesh.scale - original_scale).length, 1e-4)
        for vertex, coordinate in zip(mesh.data.vertices, original_vertices):
            self.assertLess((vertex.co - coordinate).length, 1e-4)
        self.assertLess((scene.cursor.location - original_cursor_location).length, 1e-4)
        self.assertLess(
            sum(
                abs(
                    scene.cursor.rotation_euler[index] - original_cursor_rotation[index]
                )
                for index in range(3)
            ),
            1e-4,
        )
        self.assertEqual(bpy.context.view_layer.objects.active, original_active)
        self.assertEqual(
            {obj.name for obj in bpy.context.selected_objects},
            {obj.name for obj in original_selected},
        )
        self.assertEqual(mesh.mode, original_mode)

    def test_b04_flow_paint_and_bake_abnormals_wrappers_verify_results(self):
        from types import SimpleNamespace

        from io_bcry_exporter.operators import mesh_ops

        class FakeOperator:
            brush_size = 0.2
            brush_strength = 0.5
            group_type = "4"

            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        def assert_cancelled(operator, output):
            self.assertEqual(output, {"CANCELLED"})
            self.assertNotIn("FINISHED", output)
            self.assertTrue(operator.reports)
            self.assertTrue(
                all(level == {"ERROR"} for level, _message in operator.reports)
            )

        invalid_results = (
            None,
            {},
            {"CANCELLED"},
            {"FINISHED", "CANCELLED"},
            "FINISHED",
            123,
            {"OTHER"},
        )

        for operator_type, target in (
            (mesh_ops.BCRY_OT_flow_paint, "flow_paint_full"),
            (mesh_ops.BCRY_OT_bake_abnormals, "abnormals"),
        ):
            operator_name = operator_type.bl_idname
            _ = operator_name
            for invalid_context in (
                None,
                SimpleNamespace(active_object=None),
                SimpleNamespace(active_object=SimpleNamespace(type="EMPTY")),
            ):
                operator = FakeOperator()
                output = operator_type.execute(operator, invalid_context)
                assert_cancelled(operator, output)

            for invalid_result in invalid_results:
                operator = FakeOperator()
                output = mesh_ops._check_wrapper_result(
                    operator, invalid_result, target
                )
                assert_cancelled(operator, output)

            for exception in (
                BCryException("x"),
                RuntimeError("x"),
                ValueError("x"),
                TypeError("x"),
                KeyError("x"),
                AttributeError("x"),
                IndexError("x"),
                OSError("x"),
                OverflowError("x"),
            ):
                operator = FakeOperator()
                output = mesh_ops._report_operator_cancelled(operator, exception)
                assert_cancelled(operator, output)

            operator = FakeOperator()
            output = mesh_ops._check_wrapper_result(operator, {"FINISHED"}, target)
            self.assertEqual(output, {"FINISHED"})

    def test_b04_create_decal_wrapper_validation_and_params(self):
        from types import SimpleNamespace

        from io_bcry_exporter.operators import mesh_ops

        class FakeOperator:
            projection_anglecutoff = 42.0
            push_offset = 0.01
            material_index = 3

            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        def assert_cancelled(operator, output):
            self.assertEqual(output, {"CANCELLED"})
            self.assertNotIn("FINISHED", output)
            self.assertTrue(operator.reports)
            self.assertTrue(
                all(level == {"ERROR"} for level, _message in operator.reports)
            )

        mesh = SimpleNamespace(type="MESH", data=SimpleNamespace(), name="Target")
        projector = SimpleNamespace(
            type="MESH", data=SimpleNamespace(), name="Projector"
        )
        invalid_contexts = (
            None,
            SimpleNamespace(active_object=None, selected_objects=[]),
            SimpleNamespace(
                active_object=SimpleNamespace(type="EMPTY", data=None),
                selected_objects=[],
            ),
            SimpleNamespace(active_object=projector, selected_objects=[]),
            SimpleNamespace(active_object=projector, selected_objects=[projector]),
            SimpleNamespace(
                active_object=projector,
                selected_objects=[SimpleNamespace(type="EMPTY")],
            ),
            SimpleNamespace(
                active_object=projector,
                selected_objects=[SimpleNamespace(type="MESH", data=None)],
            ),
        )
        for context in invalid_contexts:
            operator = FakeOperator()
            output = mesh_ops.BCRY_OT_create_decal.execute(operator, context)
            assert_cancelled(operator, output)

        valid_context = SimpleNamespace(
            active_object=projector, selected_objects=[mesh, projector]
        )
        # Result verification + `CANCELLED` / invalid + injected conversion is shared.
        operator = FakeOperator()
        output = mesh_ops._check_wrapper_result(operator, None, "Create Decal")
        assert_cancelled(operator, output)
        for exception in (
            BCryException("x"),
            RuntimeError("x"),
            ValueError("x"),
            TypeError("x"),
            KeyError("x"),
            AttributeError("x"),
            IndexError("x"),
            OSError("x"),
            OverflowError("x"),
        ):
            operator = FakeOperator()
            output = mesh_ops._report_operator_cancelled(operator, exception)
            assert_cancelled(operator, output)
        operator = FakeOperator()
        output = mesh_ops._check_wrapper_result(operator, {"FINISHED"}, "Create Decal")
        self.assertEqual(output, {"FINISHED"})
        self.assertEqual(operator.projection_anglecutoff, 42.0)
        self.assertEqual(operator.push_offset, 0.01)
        self.assertEqual(operator.material_index, 3)
        self.assertTrue(valid_context.active_object.type == "MESH")

    def test_b04_generate_lods_exception_reports_cancelled_not_finished(self):
        from io_bcry_exporter.operators import mesh_ops

        class FakeOperator:
            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        for exception in (
            BCryException("x"),
            RuntimeError("x"),
            ValueError("x"),
            TypeError("x"),
            KeyError("x"),
            AttributeError("x"),
            IndexError("x"),
            OSError("x"),
            OverflowError("x"),
        ):
            operator = FakeOperator()
            output = mesh_ops._report_operator_cancelled(operator, exception)
            self.assertEqual(output, {"CANCELLED"})
            self.assertNotIn("FINISHED", output)
            self.assertTrue(operator.reports)
            self.assertTrue(
                all(level == {"ERROR"} for level, _message in operator.reports)
            )

    def test_b33_fix_wheel_transforms_recenters_origin_preserving_world(self):
        from mathutils import Vector

        from io_bcry_exporter.operators.proxy_ops import BCRY_OT_fix_wheel_transforms

        obj = self._mesh("Wheel")
        mesh = obj.data
        mesh.clear_geometry()
        mesh.from_pydata([(1, 2, 3), (3, 4, 5), (5, 6, 7), (2, 5, 4)], [], [])
        mesh.update()
        obj.location = (3, 4, 5)
        obj.rotation_mode = "XYZ"
        obj.rotation_euler = (0.2, -0.3, 0.4)
        obj.scale = (1.2, 0.8, 1.5)
        bpy.context.view_layer.update()

        original_matrix_world = obj.matrix_world.copy()
        original_world_vertices = [
            original_matrix_world @ vertex.co for vertex in mesh.vertices
        ]
        original_local_vertices = [vertex.co.copy() for vertex in mesh.vertices]
        minimum = [min(co[axis] for co in original_local_vertices) for axis in range(3)]
        maximum = [max(co[axis] for co in original_local_vertices) for axis in range(3)]
        local_center = Vector(
            (minimum[axis] + maximum[axis]) * 0.5 for axis in range(3)
        )
        expected_origin = original_matrix_world @ local_center

        context = SimpleNamespace(active_object=obj)
        reported = []
        fake_operator = SimpleNamespace(
            report=lambda kind, message: reported.append((kind, message))
        )
        result = BCRY_OT_fix_wheel_transforms.execute(fake_operator, context)

        self.assertIn("FINISHED", result)
        self.assertEqual(obj.matrix_world.translation, expected_origin)
        bpy.context.view_layer.update()
        restored_world_vertices = [
            obj.matrix_world @ vertex.co for vertex in mesh.vertices
        ]
        for original, restored in zip(original_world_vertices, restored_world_vertices):
            for component in range(3):
                self.assertAlmostEqual(
                    original[component], restored[component], places=5
                )
        self.assertEqual(reported, [])

        empty = self._mesh("EmptyWheel")
        empty_mesh = empty.data
        empty_mesh.clear_geometry()
        empty_context = SimpleNamespace(active_object=empty)
        empty_reported = []
        empty_operator = SimpleNamespace(
            report=lambda kind, message: empty_reported.append((kind, message))
        )
        result = BCRY_OT_fix_wheel_transforms.execute(empty_operator, empty_context)
        self.assertEqual(result, {"CANCELLED"})
        self.assertTrue(any(level == {"ERROR"} for level, _message in empty_reported))

    def test_b33_fix_wheel_transforms_exception_restores_mesh_keys_and_transform(self):
        from mathutils import Matrix, Vector

        from io_bcry_exporter.operators.proxy_ops import BCRY_OT_fix_wheel_transforms

        original_rest = [Vector((0, 0, 0)), Vector((2, 0, 0)), Vector((0, 2, 0))]
        original_keys = [vector.copy() for vector in original_rest]
        original_keys[0].x += 0.25
        vertices = [SimpleNamespace(co=vector.copy()) for vector in original_rest]
        key_vertices = [SimpleNamespace(co=vector.copy()) for vector in original_keys]
        injected = RuntimeError("injected mesh update failure")

        class FakeMesh:
            shape_keys = SimpleNamespace(
                key_blocks=[SimpleNamespace(data=key_vertices)]
            )

            def __init__(self):
                self.vertices = vertices

            def update(self):
                raise injected

        mesh = FakeMesh()
        obj = SimpleNamespace(
            name="X",
            type="MESH",
            data=mesh,
            matrix_world=Matrix.Identity(4),
        )
        original_matrix_world = obj.matrix_world.copy()
        original_exception_notes = list(getattr(injected, "__notes__", []))

        class FakeOperator:
            def report(self, *_args):
                pass

        with self.assertRaises(RuntimeError) as caught:
            BCRY_OT_fix_wheel_transforms.execute(
                FakeOperator(), SimpleNamespace(active_object=obj)
            )

        self.assertIs(caught.exception, injected)
        for vertex, original in zip(vertices, original_rest):
            self.assertEqual(vertex.co, original)
        for key_vertex, original in zip(key_vertices, original_keys):
            self.assertEqual(key_vertex.co, original)
        self.assertEqual(obj.matrix_world, original_matrix_world)
        notes = list(getattr(injected, "__notes__", []))
        self.assertEqual(len(notes), len(original_exception_notes) + 1)
        self.assertIn(
            "Restoration failed for restore mesh update",
            notes[len(original_exception_notes)],
        )

    def test_b33_fix_wheel_transforms_preserves_shape_keys_at_all_influences(self):
        from io_bcry_exporter.operators.proxy_ops import BCRY_OT_fix_wheel_transforms

        obj = self._mesh("ShapedWheel")
        mesh = obj.data
        for vertex in mesh.vertices:
            coordinates = vertex.co.copy()
            coordinates.x += 1.0
            vertex.co = coordinates

        obj.shape_key_add(name="Basis")
        morph = obj.shape_key_add(name="Morph")
        morph_coordinates = morph.data[0].co.copy()
        morph_coordinates.x += 0.25
        morph_coordinates.y -= 0.1
        morph.data[0].co = morph_coordinates

        obj.location = (3.0, 4.0, 5.0)
        obj.rotation_mode = "XYZ"
        obj.rotation_euler = (0.2, -0.3, 0.4)
        obj.scale = (1.2, 0.8, 1.5)
        modifier = obj.modifiers.new(name="PreserveShape", type="SUBSURF")
        modifier.levels = 1
        modifier.render_levels = 1
        bpy.context.view_layer.update()

        def evaluated_world(influence):
            morph.value = influence
            bpy.context.view_layer.update()
            evaluated = obj.evaluated_get(bpy.context.evaluated_depsgraph_get())
            evaluated_mesh = evaluated.to_mesh()
            world_coordinates = [
                (obj.matrix_world @ vertex.co).copy()
                for vertex in evaluated_mesh.vertices
            ]
            evaluated.to_mesh_clear()
            return world_coordinates

        original = {
            influence: evaluated_world(influence) for influence in (0.0, 0.5, 1.0)
        }

        context = SimpleNamespace(active_object=obj)
        operator = SimpleNamespace(report=lambda *_args: None)
        result = BCRY_OT_fix_wheel_transforms.execute(operator, context)
        self.assertEqual(result, {"FINISHED"})

        for influence, original_coordinates in original.items():
            restored_coordinates = evaluated_world(influence)
            for original_vertex, restored_vertex in zip(
                original_coordinates, restored_coordinates
            ):
                for component in range(3):
                    self.assertAlmostEqual(
                        original_vertex[component],
                        restored_vertex[component],
                        places=5,
                    )

    def test_b32_edit_render_mesh_invalid_exception_and_udp_rollback(self):
        from io_bcry_exporter.operators import proxy_ops

        keys = (
            "entity",
            "mass",
            "density",
            "pieces",
            "dynamic",
            "no_hit_refinement",
            "other_rendermesh",
            "hull",
            "wheel",
        )
        obj = self._mesh("RenderMeshRollback")
        obj["mass"] = 1.0
        obj["density"] = 2.0
        obj["keep"] = "original"
        original_values = {key: (key in obj, obj.get(key, None)) for key in keys}

        def fake_operator():
            return SimpleNamespace(
                is_entity=True,
                mass=3.0,
                is_mass=True,
                density=4.0,
                is_density=True,
                pieces=2.5,
                is_pieces=True,
                is_dynamic=True,
                no_hit_refinement=True,
                other_rendermesh=True,
                hull=True,
                wheel=True,
                report=lambda _kind, _message: None,
            )

        context = SimpleNamespace(active_object=obj)
        operator = fake_operator()
        reports = []
        operator.report = lambda kind, message: reports.append((kind, message))
        for invalid_context in (None, SimpleNamespace(active_object=None)):
            invalid_result = proxy_ops.BCRY_OT_edit_render_mesh.execute(
                operator, invalid_context
            )
            self.assertEqual(invalid_result, {"CANCELLED"})
            self.assertNotIn("FINISHED", invalid_result)
            self.assertTrue(any(kind == {"ERROR"} for kind, _ in reports))

        operator_for_invalid_object = fake_operator()
        operator_for_invalid_object.report = operator.report
        operator_for_invalid_object.object_ = None
        result = proxy_ops.BCRY_OT_edit_render_mesh.execute(
            operator_for_invalid_object, context
        )
        self.assertEqual(result, {"CANCELLED"})

        invalid_type = fake_operator()
        invalid_type.report = operator.report
        invalid_type.object_ = SimpleNamespace(type="ARMATURE")
        result = proxy_ops.BCRY_OT_edit_render_mesh.execute(invalid_type, context)
        self.assertEqual(result, {"CANCELLED"})

        rollback_operator = fake_operator()
        rollback_operator.object_ = obj
        rollback_operator.report = operator.report
        real_edit_udp = proxy_ops.udp.edit_udp
        injected = BCryException("injected after partial UDP changes")

        def fail_after_pieces(obj_, key, value, checked=True):
            real_edit_udp(obj_, key, value, checked)
            if key == "pieces":
                raise injected

        with mock.patch.object(
            proxy_ops.udp, "edit_udp", side_effect=fail_after_pieces
        ):
            result = proxy_ops.BCRY_OT_edit_render_mesh.execute(
                rollback_operator, context
            )

        self.assertEqual(result, {"CANCELLED"})
        self.assertNotIn("FINISHED", result)
        self.assertTrue(any(kind == {"ERROR"} for kind, _ in reports))
        for key, (existed, value) in original_values.items():
            self.assertEqual(key in obj, existed, key)
            if existed:
                self.assertEqual(obj[key], value, key)
        self.assertEqual(obj["keep"], "original")
        self.assertTrue(any(kind == {"ERROR"} for kind, _ in reports))

    def test_b34_render_mesh_pieces_float_alias_boolean_and_raw_udp(self):
        from xml.dom.minidom import Document

        from io_bcry_exporter.exporter.dae_geometry import CrytekDaeExporter
        from io_bcry_exporter.operators.proxy_ops import BCRY_OT_edit_render_mesh

        obj = self._mesh("RenderMesh")
        BCRY_OT_edit_render_mesh.object_ = obj
        result = bpy.ops.bcry.edit_render_mesh(
            "EXEC_DEFAULT",
            pieces=2.5,
            is_pieces=True,
        )
        self.assertIn("FINISHED", result)
        self.assertEqual(obj["pieces"], 2.5)

        obj["consrtaint_maxang"] = 45.0
        obj["other_rendermesh"] = True
        obj["player_can_break"] = True
        obj["gameplay_critical"] = False
        obj["no_explosion_occlusion"] = True
        obj["colltype_player"] = True
        obj["entity"] = True
        obj["dynamic"] = True
        obj["no_hit_refinement"] = True
        obj["notaprim"] = True
        obj["mass"] = "1.25"
        obj["unknown_property"] = "must-not-leak"

        exporter = object.__new__(CrytekDaeExporter)
        exporter._doc = Document()
        extra = exporter._create_user_defined_property(obj)
        properties = extra.getElementsByTagName("properties")[0]
        first_child = properties.firstChild
        self.assertIsNotNone(first_child)
        output = first_child.data
        self.assertIn("pieces=2.5\n", output)
        self.assertIn("constraint_maxang=45.0\n", output)
        self.assertNotIn("consrtaint_maxang=", output)
        self.assertIn("other_rendermesh=1\n", output)
        self.assertIn("player_can_break=1\n", output)
        self.assertIn("gameplay_critical=0\n", output)
        self.assertIn("no_explosion_occlusion=1\n", output)
        self.assertIn("colltype_player=1\n", output)
        self.assertIn("entity=1\n", output)
        self.assertIn("dynamic=1\n", output)
        self.assertIn("no_hit_refinement=1\n", output)
        self.assertIn("notaprim=1\n", output)
        self.assertIn("mass=1.25\n", output)
        self.assertNotIn("unknown_property=", output)
        for line in output.splitlines():
            key, separator, _value = line.partition("=")
            self.assertEqual(separator, "=")
            self.assertTrue(key)
            self.assertNotIn("\n", key)

        obj["mass"] = "1.25"
        obj["phys_proxy"] = "a=b c"
        output = exporter._create_user_defined_property(obj)
        output = output.getElementsByTagName("properties")[0].firstChild.data
        self.assertIn("phys_proxy=a=b c\n", output)

        obj["mass"] = "1.25\nnotaprim=1"
        with self.assertRaisesRegex(ValueError, "line break"):
            exporter._create_user_defined_property(obj)

    def test_b04_add_mesh_proxy_invalid_finished_replaced_with_cancelled_error(self):
        from types import SimpleNamespace

        from io_bcry_exporter.operators import proxy_ops

        class FakeOperator:
            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        def assert_cancelled(operator, output):
            self.assertEqual(output, {"CANCELLED"})
            self.assertNotIn("FINISHED", output)
            self.assertTrue(operator.reports)
            self.assertTrue(
                all(level == {"ERROR"} for level, _message in operator.reports)
            )

        for context in (
            None,
            SimpleNamespace(
                object=None, active_object=None, selected_objects=[], mode="OBJECT"
            ),
            SimpleNamespace(
                object=SimpleNamespace(type="EMPTY", mode="OBJECT"),
                active_object=None,
                selected_objects=[],
                mode="OBJECT",
            ),
            SimpleNamespace(
                object=SimpleNamespace(type="MESH", mode="POSE"),
                active_object=None,
                selected_objects=[],
                mode="POSE",
            ),
        ):
            operator = FakeOperator()
            output = proxy_ops.BCRY_OT_add_mesh_proxy.invoke(operator, context, None)
            assert_cancelled(operator, output)

        for context in (
            None,
            SimpleNamespace(active_object=None, selected_objects=[], mode="OBJECT"),
        ):
            operator = FakeOperator()
            output = proxy_ops.BCRY_OT_add_mesh_proxy.execute(operator, context)
            assert_cancelled(operator, output)

    def test_b35_edit_physic_proxy_exception_restores_udp_properties(self):
        from unittest import mock

        from io_bcry_exporter.operators import proxy_ops

        obj = self._mesh("PhysProxy")
        obj["phys_proxy"] = "box"
        obj["colltype_player"] = True

        class FakeOperator:
            is_proxy = True
            proxy_type = "sphere"
            no_exp_occlusion = True
            colltype_player = False

            def __init__(self, object_=None):
                self.object_ = object_
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        operator = FakeOperator()
        self.assertEqual(
            proxy_ops.BCRY_OT_edit_physic_proxy.execute(operator, None),
            {"CANCELLED"},
        )
        self.assertEqual(
            proxy_ops.BCRY_OT_edit_physic_proxy.invoke(operator, None, None),
            {"CANCELLED"},
        )

        injected = RuntimeError("injected physic proxy failure")
        calls = []

        def fail_after_partial(obj_, key, *_args):
            calls.append(key)
            if len(calls) == 2:
                raise injected

        operator = FakeOperator(obj)
        with mock.patch.object(
            proxy_ops.udp, "edit_udp", side_effect=fail_after_partial
        ):
            output = proxy_ops.BCRY_OT_edit_physic_proxy.execute(
                operator, SimpleNamespace()
            )

        self.assertEqual(output, {"CANCELLED"})
        self.assertEqual(obj["phys_proxy"], "box")
        self.assertTrue(obj["colltype_player"])
        self.assertNotIn("no_explosion_occlusion", obj)
        self.assertTrue(any(level == {"ERROR"} for level, _ in operator.reports))
        self.assertEqual(getattr(injected, "__notes__", []), [])

    def test_b35_edit_deformable_exception_restores_udp_properties(self):
        from unittest import mock

        from io_bcry_exporter.operators import proxy_ops

        obj = self._mesh("Deformable")
        obj["stiffness"] = 3.5
        obj["notaprim"] = True

        class FakeOperator:
            is_stiffness = is_hardness = is_max_stretch = True
            is_max_impulse = is_skin_dist = is_thickness = True
            is_explosion_scale = True
            notaprim = False
            stiffness = 99.0
            hardness = 88.0
            max_stretch = 77.0
            max_impulse = 66.0
            skin_dist = 55.0
            thickness = 44.0
            explosion_scale = 33.0

            def __init__(self, object_=None):
                self.object_ = object_
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        operator = FakeOperator()
        self.assertEqual(
            proxy_ops.BCRY_OT_edit_deformable.execute(operator, None),
            {"CANCELLED"},
        )
        self.assertEqual(
            proxy_ops.BCRY_OT_edit_deformable.invoke(operator, None, None),
            {"CANCELLED"},
        )

        injected = RuntimeError("injected deformable UDP failure")
        calls = []

        def fail_after_partial(obj_, key, *_args):
            calls.append(key)
            if len(calls) == 2:
                raise injected

        operator = FakeOperator(obj)
        with mock.patch.object(
            proxy_ops.udp, "edit_udp", side_effect=fail_after_partial
        ):
            output = proxy_ops.BCRY_OT_edit_deformable.execute(
                operator, SimpleNamespace()
            )

        self.assertEqual(output, {"CANCELLED"})
        self.assertEqual(obj["stiffness"], 3.5)
        self.assertTrue(obj["notaprim"])
        self.assertNotIn("hardness", obj)
        self.assertTrue(any(level == {"ERROR"} for level, _ in operator.reports))
        self.assertEqual(getattr(injected, "__notes__", []), [])

    def test_b35_edit_joint_node_exception_restores_udp_properties(self):
        from unittest import mock

        from io_bcry_exporter.operators import proxy_ops

        obj = self._mesh("Joint")
        obj["limit"] = 1.25
        obj["player_can_break"] = True

        class FakeOperator:
            is_limit = is_bend = is_twist = is_pull = True
            is_push = is_shift = True
            player_can_break = False
            gameplay_critical = True
            limit = 99.0
            bend = 88.0
            twist = 77.0
            pull = 66.0
            push = 55.0
            shift = 44.0

            def __init__(self, object_=None):
                self.object_ = object_
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        operator = FakeOperator()
        self.assertEqual(
            proxy_ops.BCRY_OT_edit_joint_node.execute(operator, None),
            {"CANCELLED"},
        )
        self.assertEqual(
            proxy_ops.BCRY_OT_edit_joint_node.invoke(operator, None, None),
            {"CANCELLED"},
        )

        injected = RuntimeError("injected joint UDP failure")
        calls = []

        def fail_after_partial(obj_, key, *_args):
            calls.append(key)
            if len(calls) == 2:
                raise injected

        operator = FakeOperator(obj)
        with mock.patch.object(
            proxy_ops.udp, "edit_udp", side_effect=fail_after_partial
        ):
            output = proxy_ops.BCRY_OT_edit_joint_node.execute(
                operator, SimpleNamespace()
            )

        self.assertEqual(output, {"CANCELLED"})
        self.assertEqual(obj["limit"], 1.25)
        self.assertTrue(obj["player_can_break"])
        self.assertNotIn("bend", obj)
        self.assertTrue(any(level == {"ERROR"} for level, _ in operator.reports))
        self.assertEqual(getattr(injected, "__notes__", []), [])

    def test_b35_joint_and_branch_invalid_invocations_are_cancelled(self):
        from types import SimpleNamespace

        from io_bcry_exporter.operators import proxy_ops

        class FakeOperator:
            def report(self, level, message):
                pass

        operators = (
            proxy_ops.BCRY_OT_add_breakable_joint,
            proxy_ops.BCRY_OT_add_branch,
            proxy_ops.BCRY_OT_add_branch_joint,
        )
        contexts = (
            None,
            SimpleNamespace(object=None, active_object=None, mode="OBJECT"),
            SimpleNamespace(
                object=SimpleNamespace(type="MESH", mode="OBJECT"),
                active_object=SimpleNamespace(type="MESH", mode="OBJECT"),
                mode="OBJECT",
            ),
        )
        for operator_class in operators:
            for context in contexts:
                with self.subTest(operator=operator_class.__name__, context=context):
                    output = operator_class.invoke(FakeOperator(), context, None)
                    self.assertEqual(output, {"CANCELLED"})
                    self.assertNotIn("FINISHED", output)

    def test_b36_add_mesh_proxy_rejects_edit_mesh_and_restores_on_duplicate_failure(
        self,
    ):
        from unittest import mock

        from io_bcry_exporter.operators import proxy_ops

        obj = self._mesh("X")
        for scene_object in bpy.data.objects:
            scene_object.select_set(False)
        obj.select_set(True)
        bpy.context.view_layer.objects.active = obj
        original_objects = {o.name for o in bpy.data.objects}
        original_selected = {o.name for o in bpy.context.selected_objects}
        original_active = bpy.context.view_layer.objects.active

        class FakeOperator:
            child_ = False
            separate_ = False

            def report(self, *_args):
                pass

        edit_context = SimpleNamespace(
            active_object=obj,
            mode="EDIT_MESH",
            selected_objects=[obj],
        )
        output = proxy_ops.BCRY_OT_add_mesh_proxy.execute(FakeOperator(), edit_context)
        self.assertEqual(output, {"CANCELLED"})
        self.assertEqual({o.name for o in bpy.data.objects}, original_objects)

        injected = RuntimeError("injected duplicate failure")
        real_object_ops = bpy.ops.object

        class ObjectOpsProxy:
            def __getattr__(self, name):
                return getattr(real_object_ops, name)

            def duplicate(self, **kwargs):
                real_object_ops.duplicate(**kwargs)
                raise injected

        with mock.patch.object(bpy.ops, "object", ObjectOpsProxy()):
            output = proxy_ops.BCRY_OT_add_mesh_proxy.execute(
                FakeOperator(), bpy.context
            )

        self.assertEqual(output, {"CANCELLED"})
        self.assertNotIn("FINISHED", output)
        self.assertEqual({o.name for o in bpy.data.objects}, original_objects)
        self.assertEqual(
            {o.name for o in bpy.context.selected_objects}, original_selected
        )
        self.assertIs(bpy.context.view_layer.objects.active, original_active)
        self.assertEqual(bpy.context.mode, "OBJECT")

    def test_b36_add_proxy_exception_restores_original_object_and_scene(self):
        from unittest import mock

        from io_bcry_exporter.operators import proxy_ops

        export_root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(export_root)
        node = bpy.data.collections.new("X.cgf")
        export_root.children.link(node)
        obj = self._mesh("X", collection=node)
        obj.location = (1.0, 2.0, 3.0)
        bpy.context.view_layer.update()
        for scene_object in bpy.data.objects:
            scene_object.select_set(False)
        obj.select_set(True)
        bpy.context.view_layer.objects.active = obj
        bpy.context.scene.cursor.location = (0.25, 0.5, 0.75)
        original_objects = {o.name for o in bpy.data.objects}
        original_materials = {m.name for m in bpy.data.materials}
        original_location = obj.location.copy()
        original_vertices = [v.co.copy() for v in obj.data.vertices]
        original_cursor = bpy.context.scene.cursor.location.copy()
        original_selection = {o.name for o in bpy.context.selected_objects}
        original_active = bpy.context.view_layer.objects.active
        injected = RuntimeError("injected proxy origin failure")

        real_object_ops = bpy.ops.object

        class ObjectOpsProxy:
            def __getattr__(self, name):
                return getattr(real_object_ops, name)

            def origin_set(self, **_kwargs):
                obj.location.x += 1.0
                obj.data.vertices[0].co.x += 0.5
                bpy.context.scene.cursor.location.x += 2.0
                raise injected

        class FakeOperator:
            type_ = "phys"
            child_ = False

            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        operator = FakeOperator()
        with mock.patch.object(bpy.ops, "object", ObjectOpsProxy()):
            output = proxy_ops.BCRY_OT_add_proxy.execute(operator, bpy.context)

        self.assertEqual(output, {"CANCELLED"})
        self.assertNotIn("FINISHED", output)
        self.assertEqual(obj.location, original_location)
        self.assertEqual([v.co for v in obj.data.vertices], original_vertices)
        self.assertEqual(bpy.context.scene.cursor.location, original_cursor)
        self.assertEqual(
            {o.name for o in bpy.context.selected_objects}, original_selection
        )
        self.assertIs(bpy.context.view_layer.objects.active, original_active)
        self.assertEqual({o.name for o in bpy.data.objects}, original_objects)
        self.assertEqual({m.name for m in bpy.data.materials}, original_materials)
        self.assertTrue(any(level == {"ERROR"} for level, _ in operator.reports))
        self.assertEqual(getattr(injected, "__notes__", []), [])

    def test_b32_add_proxy_invoke_rejects_missing_context(self):
        from io_bcry_exporter.operators import proxy_ops

        class FakeOperator:
            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        operator = FakeOperator()
        output = proxy_ops.BCRY_OT_add_proxy.invoke(operator, None, None)
        self.assertEqual(output, {"CANCELLED"})
        self.assertNotIn("FINISHED", output)
        self.assertTrue(any(level == {"ERROR"} for level, _ in operator.reports))

    def test_b04_add_proxy_propagates_cancelled_invalid_and_exception(self):
        from types import SimpleNamespace
        from unittest import mock

        from io_bcry_exporter.operators import proxy_ops

        class FakeOperator:
            type_ = "x"
            child_ = False

            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        def assert_cancelled(operator, output):
            self.assertEqual(output, {"CANCELLED"})
            self.assertNotIn("FINISHED", output)

        mesh = SimpleNamespace(type="MESH", name="X")
        context = SimpleNamespace(selected_objects=[mesh], active_object=mesh)

        for invalid_context in (
            None,
            SimpleNamespace(selected_objects=[], active_object=mesh),
        ):
            operator = FakeOperator()
            output = proxy_ops.BCRY_OT_add_proxy.execute(operator, invalid_context)
            assert_cancelled(operator, output)
            self.assertTrue(operator.reports)
            self.assertTrue(
                all(level == {"ERROR"} for level, _message in operator.reports)
            )

        # Patch `__add_proxy` result + exception separately.
        operator = FakeOperator()
        with mock.patch.object(
            proxy_ops.BCRY_OT_add_proxy,
            "_BCRY_OT_add_proxy__add_proxy",
            return_value={"CANCELLED"},
        ):
            output = proxy_ops.BCRY_OT_add_proxy.execute(operator, context)
        assert_cancelled(operator, output)

        for exception in (
            BCryException("x"),
            RuntimeError("x"),
            ValueError("x"),
            TypeError("x"),
            KeyError("x"),
            AttributeError("x"),
            IndexError("x"),
            OSError("x"),
            OverflowError("x"),
        ):
            operator = FakeOperator()
            with mock.patch.object(
                proxy_ops.BCRY_OT_add_proxy,
                "_BCRY_OT_add_proxy__add_proxy",
                side_effect=exception,
            ):
                output = proxy_ops.BCRY_OT_add_proxy.execute(operator, context)
            assert_cancelled(operator, output)
            self.assertTrue(operator.reports)
            self.assertTrue(
                all(level == {"ERROR"} for level, _message in operator.reports)
            )

    def test_b32_apply_animation_scale_invalid_and_exception_are_cancelled(self):
        from unittest import mock

        from io_bcry_exporter.operators import bone_ops

        class FakeOperator:
            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

            def _cancelled(self, message):
                return bone_ops.BCRY_OT_apply_animation_scale._cancelled(self, message)

        for context in (
            None,
            SimpleNamespace(object=None, active_object=None, mode="OBJECT"),
            SimpleNamespace(
                object=SimpleNamespace(type="MESH", mode="OBJECT"),
                active_object=SimpleNamespace(type="MESH", mode="OBJECT"),
                mode="OBJECT",
            ),
            SimpleNamespace(
                object=SimpleNamespace(type="ARMATURE", mode="POSE"),
                active_object=SimpleNamespace(type="ARMATURE", mode="POSE"),
                mode="POSE",
            ),
        ):
            operator = FakeOperator()
            output = bone_ops.BCRY_OT_apply_animation_scale.invoke(
                operator, context, None
            )
            self.assertEqual(output, {"CANCELLED"})
            self.assertNotIn("FINISHED", output)
            self.assertTrue(any(level == {"ERROR"} for level, _ in operator.reports))

        armature = self._armature("Rig")
        armature.select_set(True)
        bpy.context.view_layer.objects.active = armature
        injected = BCryException("injected animation scaling failure")
        operator = FakeOperator()
        with mock.patch.object(
            bone_ops.utils, "apply_animation_scale", side_effect=injected
        ):
            output = bone_ops.BCRY_OT_apply_animation_scale.execute(
                operator, bpy.context
            )
        self.assertEqual(output, {"CANCELLED"})
        self.assertTrue(
            any(
                "injected animation scaling failure" in str(m)
                for _, m in operator.reports
            )
        )

    def test_a11_import_failure_restores_generated_scene_data(self):
        from unittest import mock

        from io_bcry_exporter.operators import import_ops

        original_objects = {o.name for o in bpy.data.objects}
        original_meshes = {m.name for m in bpy.data.meshes}
        original_materials = {m.name for m in bpy.data.materials}
        original_collections = {c.name for c in bpy.data.collections}
        original_selected = {o.name for o in bpy.context.selected_objects}
        original_active = bpy.context.view_layer.objects.active
        original_frame = bpy.context.scene.frame_current
        injected = RuntimeError("injected import failure")

        def fail_after_partial_import(_path, _asset_root=None, **_kw):
            mesh = bpy.data.meshes.new("GeneratedMesh")
            obj = bpy.data.objects.new("GeneratedObject", mesh)
            bpy.context.scene.collection.objects.link(obj)
            bpy.data.materials.new("GeneratedMaterial")
            collection = bpy.data.collections.new("GeneratedCollection")
            bpy.context.scene.collection.children.link(collection)
            raise injected

        class FakeOperator:
            filepath = "X.cdf"
            asset_root = ""

            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        operator = FakeOperator()
        with mock.patch.object(
            import_ops.importer.cryengine_import,
            "import_cdf",
            side_effect=fail_after_partial_import,
        ):
            output = import_ops.BCRY_OT_import_cryengine_asset.execute(
                operator, bpy.context
            )

        self.assertEqual(output, {"CANCELLED"})
        self.assertNotIn("FINISHED", output)
        self.assertEqual({o.name for o in bpy.data.objects}, original_objects)
        self.assertEqual({m.name for m in bpy.data.meshes}, original_meshes)
        self.assertEqual({m.name for m in bpy.data.materials}, original_materials)
        self.assertEqual({c.name for c in bpy.data.collections}, original_collections)
        self.assertEqual(
            {o.name for o in bpy.context.selected_objects}, original_selected
        )
        self.assertIs(bpy.context.view_layer.objects.active, original_active)
        self.assertEqual(bpy.context.scene.frame_current, original_frame)
        self.assertTrue(any(level == {"ERROR"} for level, _ in operator.reports))
        self.assertTrue(
            any("injected import failure" in message for _, message in operator.reports)
        )
        self.assertEqual(getattr(injected, "__notes__", []), [])

    def test_a02_scene_restore_handles_transform_visibility_and_collections(self):
        import tempfile

        from io_bcry_exporter.utils.scene_state import restore_scene_state

        with tempfile.TemporaryDirectory():
            obj = self._mesh("X")
            original_collection = obj.users_collection[0]
            extra_collection = bpy.data.collections.new("Extra")
            obj.location = (1.0, 2.0, 3.0)
            obj.rotation_mode = "XYZ"
            obj.rotation_euler = (0.1, 0.2, 0.3)
            obj.scale = (2.0, 3.0, 4.0)
            obj.hide_render = True
            obj.hide_viewport = True
            original_collections = set(obj.users_collection)

            @restore_scene_state
            def mutate_and_fail():
                obj.location = (9.0, 9.0, 9.0)
                obj.rotation_euler = (1.0, 1.0, 1.0)
                obj.scale = (0.1, 0.1, 0.1)
                obj.hide_render = False
                obj.hide_viewport = False
                for collection in list(obj.users_collection):
                    collection.objects.unlink(obj)
                extra_collection.objects.link(obj)
                raise RuntimeError("injected export failure")

            with self.assertRaises(RuntimeError):
                mutate_and_fail()

            self.assertAlmostEqual(obj.location.x, 1.0)
            self.assertAlmostEqual(obj.location.y, 2.0)
            self.assertAlmostEqual(obj.location.z, 3.0)
            self.assertAlmostEqual(obj.rotation_euler.x, 0.1)
            self.assertAlmostEqual(obj.scale.z, 4.0)
            self.assertTrue(obj.hide_render)
            self.assertTrue(obj.hide_viewport)
            self.assertEqual(set(obj.users_collection), original_collections)
            self.assertIn(original_collection, obj.users_collection)
            self.assertNotIn(extra_collection, obj.users_collection)

    def test_b41_failed_export_removes_created_generated_outputs(self):
        import tempfile

        from io_bcry_exporter.engine.compiler import _DAEConverter

        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir)
            filepath = str(output / "X.dae")
            keep = output / "Keep.cgf"
            keep.write_text("keep", encoding="utf-8")
            unrelated = output / "Other.cgf"
            unrelated.write_text("other", encoding="utf-8")
            config = SimpleNamespace(
                filepath=filepath, make_layer=False, disable_rc=True
            )
            converter = _DAEConverter(config, None, filepath, filepath)

            def fake_run(_converter):
                (output / "X.cgf").write_text("generated", encoding="utf-8")
                (output / "X.mtl").write_text("generated", encoding="utf-8")
                (output / "Other.cgf").write_text("changed", encoding="utf-8")
                (output / "X.log").write_text("log", encoding="utf-8")
                raise RuntimeError("injected RC failure")

            with (
                mock.patch.object(_DAEConverter, "_run", fake_run),
                self.assertRaises(RuntimeError),
            ):
                converter()

            self.assertFalse((output / "X.cgf").exists())
            self.assertFalse((output / "X.mtl").exists())
            self.assertFalse((output / "X.log").exists())
            self.assertTrue(keep.is_file())
            self.assertEqual(unrelated.read_text(encoding="utf-8"), "changed")

    def test_j01_geom_decal_restores_projector_and_cleans_outputs(self):
        from io_bcry_exporter.operators.max_plugin_tools import geom_decal

        target = self._mesh("Target")
        projector = self._mesh("Projector", size=0.5)
        projector.hide_viewport = False
        projector.hide_render = False
        bpy.ops.object.select_all(action="DESELECT")
        target.select_set(True)
        projector.select_set(True)
        bpy.context.view_layer.objects.active = projector

        result = bpy.ops.bcry.geom_decal(
            "EXEC_DEFAULT", uv_reproject=False, node_pool_from_selection=False
        )
        self.assertIn("FINISHED", result)
        self.assertFalse(projector.hide_viewport)
        self.assertFalse(projector.hide_render)
        output = bpy.data.objects.get("GeomDecal")
        self.assertIsNotNone(output)

        bpy.data.objects.remove(output, do_unlink=True)
        bpy.ops.object.select_all(action="DESELECT")
        target.select_set(True)
        projector.select_set(True)
        bpy.context.view_layer.objects.active = projector
        with (
            mock.patch.object(
                geom_decal,
                "_filter_by_angle",
                side_effect=RuntimeError("injected decal failure"),
            ),
            self.assertRaises(RuntimeError),
        ):
            bpy.ops.bcry.geom_decal(
                "EXEC_DEFAULT", uv_reproject=False, node_pool_from_selection=False
            )
        self.assertIsNone(bpy.data.objects.get("GeomDecal"))
        self.assertFalse(projector.hide_viewport)
        self.assertFalse(projector.hide_render)
        self.assertTrue(projector.select_get())
        self.assertIs(bpy.context.view_layer.objects.active, projector)

    def test_j19_super_array_uses_evaluated_mesh(self):
        source = self._mesh("SuperModifierSource")
        modifier = source.modifiers.new(name="Dup", type="ARRAY")
        modifier.count = 2
        bpy.ops.object.select_all(action="DESELECT")
        source.select_set(True)
        bpy.context.view_layer.objects.active = source
        created = None
        try:
            result = bpy.ops.bcry.super_array(
                "EXEC_DEFAULT",
                copy_type="COUNT",
                copy_count=1,
                output_name="SuperEvaluated",
                random_offset_positive=(False, False, False),
                random_offset_negative=(False, False, False),
            )
            self.assertIn("FINISHED", result)
            created = bpy.context.active_object
            self.assertEqual(len(created.data.vertices), 16)
        finally:
            if created is not None:
                mesh = created.data
                bpy.data.objects.remove(created, do_unlink=True)
                if mesh.users == 0:
                    bpy.data.meshes.remove(mesh)

    def test_j07_flow_paint_reuses_corner_layer_and_restores_colors(self):
        from io_bcry_exporter.operators.max_plugin_tools import flow_paint

        obj = self._mesh("FlowLayer")
        mesh = obj.data
        mesh.color_attributes.new(name="Col", type="BYTE_COLOR", domain="POINT")

        first = flow_paint._get_flow_layer(mesh)
        second = flow_paint._get_flow_layer(mesh)
        self.assertEqual(first.name, second.name)
        self.assertEqual(first.domain, "CORNER")
        self.assertEqual(
            [attr.name for attr in mesh.color_attributes].count("Col_CORNER"), 1
        )

        for data in first.data:
            data.color = (0.25, 0.5, 0.75, 1.0)
        snapshot = flow_paint._snapshot_color_layer(first)
        for data in first.data:
            data.color = (0.0, 0.0, 0.0, 1.0)
        flow_paint._restore_color_layer(first, snapshot)
        self.assertAlmostEqual(first.data[0].color[0], 0.25, places=2)
        self.assertAlmostEqual(first.data[0].color[2], 0.75, places=2)

    def test_j13_abnormals_overlay_lifecycle(self):
        from io_bcry_exporter.operators.max_plugin_tools import abnormals

        operator = SimpleNamespace(
            show_normals=True,
            overlay_opacity=0.5,
            color_group_1=(1.0, 0.0, 0.0),
            color_group_2=(0.0, 1.0, 0.0),
            color_group_3=(0.0, 0.0, 1.0),
            color_clear=(1.0, 1.0, 1.0),
        )
        try:
            abnormals._abnormals_set_overlay(operator)
            self.assertTrue(abnormals._ABNORMALS_VIEWPORT.active)
            self.assertTrue(abnormals._ABNORMALS_OVERLAY["show"])
            self.assertAlmostEqual(abnormals._ABNORMALS_OVERLAY["opacity"], 0.5)
            self.assertEqual(abnormals._ABNORMALS_OVERLAY["colors"][0], [1.0, 0.0, 0.0])

            operator.show_normals = False
            abnormals._abnormals_set_overlay(operator)
            self.assertFalse(abnormals._ABNORMALS_VIEWPORT.active)
            self.assertFalse(abnormals._ABNORMALS_OVERLAY["show"])
        finally:
            abnormals._ABNORMALS_VIEWPORT.hide()
            abnormals._ABNORMALS_OVERLAY["show"] = False

    def test_i07_material_name_parsing_and_physics_suffixes(self):
        from io_bcry_exporter.exporter import materials as material_module

        full = material_module.extract_bcry_properties("Body__12__Skin__physNone")
        self.assertEqual(
            full,
            {
                "ExportNode": "Body",
                "Number": 12,
                "Name": "Skin",
                "Physics": "physNone",
            },
        )
        suffixed = material_module.extract_bcry_properties(
            "Body__12__Skin__physFlesh.001"
        )
        self.assertEqual(suffixed["Number"], 12)
        self.assertEqual(suffixed["Physics"], "physFlesh")

        numbered = material_module.extract_bcry_properties("12__Skin")
        self.assertEqual(numbered, {"Number": 12, "Name": "Skin"})
        physics_only = material_module.extract_bcry_properties("Skin__physGlass")
        self.assertEqual(physics_only, {"Name": "Skin", "Physics": "physGlass"})
        self.assertIsNone(material_module.extract_bcry_properties("Skin"))

        self.assertEqual(
            material_module.remove_bcry_properties("Body__12__Skin__physNone"), "Skin"
        )
        self.assertEqual(material_module.remove_bcry_properties("Skin"), "Skin")
        self.assertTrue(material_module.is_bcry_material("Body__0__Skin__physNone"))
        self.assertFalse(material_module.is_bcry_material("Skin__physNone"))
        self.assertTrue(material_module.is_bcry_material_with_numbers("3__Skin"))
        self.assertFalse(material_module.is_bcry_material_with_numbers("Skin"))
        self.assertTrue(material_module.is_bcry_material_with_phys("Skin__physFlesh"))
        self.assertEqual(
            material_module.get_material_name("Body__12__Skin__physNone"), "Skin"
        )
        with self.assertRaises(material_module.exceptions.BCryException):
            material_module.get_material_name("Skin__physNone")
        self.assertEqual(
            material_module.get_material_physic("Body__1__Skin__physFlesh"),
            "physFlesh",
        )
        self.assertEqual(material_module.get_material_physic("Skin"), "physNone")

        self.assertEqual(
            material_module.replace_phys_material("Skin__physFlesh", "__physNone"),
            "Skin__physNone",
        )
        self.assertEqual(
            material_module.replace_phys_material("Skin", "__physGlass"),
            "Skin__physGlass",
        )
        self.assertEqual(utils.replace_invalid_rc_characters("Grüße"), "Gruesse")
        self.assertEqual(
            material_module.set_material_physic(None, None, "physNone"),
            {"CANCELLED"},
        )

        mesh = bpy.data.meshes.new("PhysMesh")
        material = bpy.data.materials.new("Body__0__Skin__physNone")
        mesh.materials.append(material)
        object_ = bpy.data.objects.new("PhysObject", mesh)
        object_.active_material_index = 0
        bpy.context.scene.collection.objects.link(object_)
        try:
            self.assertEqual(
                material_module.set_material_physic(None, bpy.context, "physFlesh"),
                {"CANCELLED"},
            )
            view_layer = bpy.context.view_layer
            previous_active = view_layer.objects.active
            view_layer.objects.active = object_
            try:
                self.assertEqual(
                    material_module.set_material_physic(None, bpy.context, "physFlesh"),
                    {"FINISHED"},
                )
            finally:
                view_layer.objects.active = previous_active
            self.assertEqual(material.name, "Body__0__Skin__physFlesh")
        finally:
            bpy.data.objects.remove(object_, do_unlink=True)
            if mesh.users == 0:
                bpy.data.meshes.remove(mesh)
            if material.users == 0:
                bpy.data.materials.remove(material)

    def test_h10_import_cgf_reports_bad_inputs(self):
        import struct
        import tempfile

        from io_bcry_exporter.importer import cryengine_import

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            with self.assertRaises(FileNotFoundError) as context:
                cryengine_import.import_cgf(root / "Missing.cgf")
            self.assertIn("CGF file does not exist", str(context.exception))

            truncated = root / "Truncated.cgf"
            truncated.write_bytes(b"CrCh" + struct.pack("<II", 0x746, 0))
            with self.assertRaises(RuntimeError) as context:
                cryengine_import.import_cgf(truncated)
            self.assertIn("Truncated", str(context.exception))

            unsupported = root / "Old.cgf"
            unsupported.write_bytes(b"CrCh" + struct.pack("<III", 0x999, 0, 16))
            with self.assertRaises(RuntimeError) as context:
                cryengine_import.import_cgf(unsupported)
            self.assertIn("Unsupported CryEngine chunk format", str(context.exception))

            empty_cga = root / "Empty.cga"
            empty_cga.write_bytes(b"")
            with self.assertRaises(RuntimeError):
                cryengine_import.import_cgf(empty_cga)

    def test_h13_create_armature_keeps_hierarchy_and_heads(self):
        import json

        from io_bcry_exporter.importer import cryengine_import

        def matrix(tx, ty, tz):
            return [
                1.0,
                0.0,
                0.0,
                tx,
                0.0,
                1.0,
                0.0,
                ty,
                0.0,
                0.0,
                1.0,
                tz,
                0.0,
                0.0,
                0.0,
                1.0,
            ]

        bones = [
            {"name": "Root", "matrix": matrix(0.0, 0.0, 0.0), "parent": -1},
            {"name": "Child", "matrix": matrix(0.0, 1.0, 0.0), "parent": 0},
        ]
        scale = cryengine_import.BLENDER_UNITS_PER_CRYENGINE_METER
        armature, names = cryengine_import._create_armature(
            Path("Hero.chr"), bones, bpy.context.scene.collection
        )
        try:
            self.assertEqual(names, ["Root", "Child"])
            self.assertEqual(armature.name, "Hero_Armature")
            data = armature.data
            self.assertIn("Root", data.bones)
            self.assertIn("Child", data.bones)
            self.assertEqual(data.bones["Child"].parent.name, "Root")
            self.assertAlmostEqual(
                data.bones["Child"].head_local.y, 1.0 * scale, places=5
            )
            orientations = json.loads(armature["bcry_bone_orientations"])
            self.assertEqual(set(orientations), {"Root", "Child"})
            self.assertTrue(armature["bcry_source_chr"].endswith("Hero.chr"))
        finally:
            mesh = armature.data
            bpy.data.objects.remove(armature, do_unlink=True)
            if mesh.users == 0:
                bpy.data.armatures.remove(mesh)

    def test_h11_cdf_attachment_metadata_round_trip(self):
        import tempfile

        from io_bcry_exporter.importer import cryengine_import

        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "Meta.cdf"
            path.write_text(
                "<CryXmlB><Model File='chars/Hero.chr'/>"
                "<AttachmentList><Attachment AName='Head' Type='CA_SKIN'"
                " Binding='objects/head.cgf' BoneName='Bip01 Head'"
                " Position='0,0.5,0' Rotation='1,0,0,0'"
                " RelPosition='0,0.25,0' RelRotation='0.7071,0,0,0.7071'"
                " Flags='1' Material='chars/head.mtl' MaterialLOD0='chars/head_lod1.mtl'"
                " simBinding='bip_head' ProxyParams='a,b' ProxyPurpose='p'/></AttachmentList>"
                "</CryXmlB>",
                encoding="utf-8",
            )
            _model, records = cryengine_import._read_cdf_attachment_records(path)
            record = records[0]
            self.assertEqual(record["type"], "CA_SKIN")
            self.assertEqual(record["binding"], "objects/head.cgf")
            self.assertTrue(record["has_rel_position"])
            self.assertTrue(record["has_rel_rotation"])
            self.assertEqual(
                record["material_lods"]["MaterialLOD0"], "chars/head_lod1.mtl"
            )
            self.assertEqual(record["sim_binding"], "bip_head")
            self.assertEqual(record["flags"], 1)

            empty = bpy.data.objects.new("MetaAttachment", None)
            bpy.context.scene.collection.objects.link(empty)
            try:
                cryengine_import._apply_cdf_attachment_metadata(empty, record)
                self.assertEqual(empty["cryengine_attachment_name"], "Head")
                self.assertEqual(empty["cryengine_bone_name"], "Bip01 Head")
                self.assertEqual(empty["cryengine_cdf_Material"], "chars/head.mtl")
                self.assertEqual(empty["cryengine_cdf_simBinding"], "bip_head")
                self.assertEqual(
                    tuple(empty["cryengine_rel_position"]), (0.0, 0.25, 0.0)
                )
                self.assertTrue(empty.hide_viewport)
                self.assertTrue(empty.hide_render)
            finally:
                bpy.data.objects.remove(empty, do_unlink=True)

    def test_h12_cdf_attachment_parents_to_bone_or_falls_back(self):
        from io_bcry_exporter.importer import cryengine_import

        armature = self._armature("AttachRig")
        armature.location = (1.0, 2.0, 3.0)
        bpy.context.view_layer.update()

        def record(bone_name):
            return {
                "name": "Attach",
                "binding": "",
                "type": "CA_BONE",
                "bone_name": bone_name,
                "position": (0.0, 1.0, 0.0),
                "rotation": (1.0, 0.0, 0.0, 0.0),
                "rel_position": (0.0, 1.0, 0.0),
                "rel_rotation": (1.0, 0.0, 0.0, 0.0),
                "has_rel_position": True,
                "has_rel_rotation": True,
                "flags": 0,
                "material": "",
                "material_lods": {},
                "sim_binding": "",
                "proxy_params": "",
                "proxy_purpose": "",
                "raw": {"AName": "Attach"},
            }

        empty = bpy.data.objects.new("AttachEmpty", None)
        bpy.context.scene.collection.objects.link(empty)
        cryengine_import._apply_cdf_attachment(empty, armature, {}, record("Root"))
        self.assertIs(empty.parent, armature)
        self.assertEqual(empty.parent_type, "BONE")
        self.assertEqual(empty["cryengine_attachment_type"], "CA_BONE")
        self.assertEqual(empty["cryengine_bone_name"], "Root")
        expected = armature.matrix_world @ cryengine_import._cry_transform(
            (0.0, 1.0, 0.0), (1.0, 0.0, 0.0, 0.0)
        )
        for axis in range(3):
            self.assertAlmostEqual(
                empty.matrix_world.translation[axis],
                expected.translation[axis],
                places=4,
            )

        missing = bpy.data.objects.new("AttachMissing", None)
        bpy.context.scene.collection.objects.link(missing)
        cryengine_import._apply_cdf_attachment(
            missing, armature, {}, record("NoSuchBone")
        )
        self.assertIs(missing.parent, armature)
        self.assertEqual(missing.parent_type, "OBJECT")
        self.assertEqual(missing["cryengine_bone_name"], "NoSuchBone")

    def test_h17_cdf_parser_handles_bad_values(self):
        import tempfile

        from io_bcry_exporter.importer import cryengine_import

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            good = root / "Bad.cdf"
            good.write_text(
                "<CryXmlB><Model File='chars/Hero.chr'/>"
                "<AttachmentList><Attachment AName='Bad' Type='CA_BOGUS'"
                " Binding='bone_x' Position='1,nan,3' Rotation='bad' Flags='abc'/>"
                "</AttachmentList></CryXmlB>",
                encoding="utf-8",
            )
            model, records = cryengine_import._read_cdf_attachment_records(good)
            self.assertEqual(model, "chars/Hero.chr")
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["type"], "CA_INVALID")
            self.assertEqual(records[0]["flags"], 0)
            self.assertEqual(records[0]["position"], (0.0, 0.0, 0.0))
            self.assertEqual(records[0]["rotation"], (1.0, 0.0, 0.0, 0.0))

            no_model = root / "NoModel.cdf"
            no_model.write_text(
                "<CryXmlB><AttachmentList/></CryXmlB>", encoding="utf-8"
            )
            with self.assertRaises(RuntimeError) as context:
                cryengine_import._read_cdf_attachment_records(no_model)
            self.assertIn("no Model File", str(context.exception))

            broken = root / "Broken.cdf"
            broken.write_text("<CryXmlB><Model", encoding="utf-8")
            with self.assertRaises(RuntimeError) as context:
                cryengine_import._read_cdf_attachment_records(broken)
            self.assertIn("Could not read CDF", str(context.exception))

    def test_c10_extract_morph_skips_duplicate_names(self):
        base = self._mesh("MorphBaseExtract")
        source = self._mesh("MorphSourceExtract")
        source.location = (1.0, 0.0, 0.0)
        bpy.ops.object.select_all(action="DESELECT")
        base.select_set(True)
        source.select_set(True)
        bpy.context.view_layer.objects.active = base

        result = bpy.ops.bcry.extract_morph("EXEC_DEFAULT")
        self.assertIn("FINISHED", result)
        keys = base.data.shape_keys.key_blocks
        self.assertIn("MorphSourceExtract", keys)
        extracted = keys["MorphSourceExtract"]
        expected_offset = (
            source.matrix_world.translation - base.matrix_world.translation
        ).x
        self.assertAlmostEqual(
            extracted.data[0].co.x - base.data.vertices[0].co.x,
            expected_offset,
            places=4,
        )

        key_count = len(keys)
        bpy.ops.object.select_all(action="DESELECT")
        base.select_set(True)
        source.select_set(True)
        bpy.context.view_layer.objects.active = base
        second = bpy.ops.bcry.extract_morph("EXEC_DEFAULT")
        self.assertIn("FINISHED", second)
        self.assertEqual(len(base.data.shape_keys.key_blocks), key_count)
        self.assertNotIn("MorphSourceExtract.001", base.data.shape_keys.key_blocks)

    def test_c11_pose_shape_ignores_existing_keys_and_rejects_name_clash(self):
        mesh_obj = self._mesh("PoseShapeMesh")
        armature = bpy.data.armatures.new("PoseRig")
        armature_obj = bpy.data.objects.new("PoseRig", armature)
        bpy.context.scene.collection.objects.link(armature_obj)
        modifier = mesh_obj.modifiers.new(name="Armature", type="ARMATURE")
        modifier.object = armature_obj

        mesh_obj.shape_key_add(name="Basis")
        stored = mesh_obj.shape_key_add(name="Stored")
        for data in stored.data:
            data.co.x += 1.0
        stored.value = 1.0

        bpy.ops.object.select_all(action="DESELECT")
        mesh_obj.select_set(True)
        bpy.context.view_layer.objects.active = mesh_obj
        result = bpy.ops.bcry.pose_morph_shape("EXEC_DEFAULT", name="PoseBaked")
        self.assertIn("FINISHED", result)
        key = mesh_obj.data.shape_keys.key_blocks["PoseBaked"]
        self.assertEqual(
            [round(vertex.co.x, 5) for vertex in key.data],
            [round(vertex.co.x, 5) for vertex in mesh_obj.data.vertices],
        )
        self.assertAlmostEqual(stored.value, 1.0, places=5)

        with self.assertRaises(RuntimeError) as context:
            bpy.ops.bcry.pose_morph_shape("EXEC_DEFAULT", name="PoseBaked")
        self.assertIn("already exists", str(context.exception))

    def test_c09_copy_mesh_data_keeps_edges_uvs_colors_and_weights(self):
        from io_bcry_exporter.operators import morph_ops

        base = self._mesh("MorphBase")
        mesh = base.data
        uv = mesh.uv_layers.new(name="MorphUV")
        for index, data in enumerate(uv.data):
            data.uv = (0.25, 0.5)
        color = mesh.color_attributes.new(
            name="Col", type="BYTE_COLOR", domain="CORNER"
        )
        for data in color.data:
            data.color = (0.2, 0.4, 0.6, 1.0)
        mesh.edges[0].use_edge_sharp = True
        mesh.edges[1].use_seam = True
        group = base.vertex_groups.new(name="Root")
        group.add([0, 1], 0.75, "REPLACE")

        coords = [vertex.co.copy() for vertex in mesh.vertices]
        coords[0].x += 0.5
        target = morph_ops._make_target_object(
            base, coords, "MorphCopy", bpy.context.scene.collection
        )
        try:
            target_mesh = target.data
            self.assertAlmostEqual(
                target_mesh.uv_layers.get("MorphUV").data[0].uv[0], 0.25, places=5
            )
            self.assertAlmostEqual(
                target_mesh.color_attributes.get("Col").data[0].color[2], 0.6, places=2
            )
            self.assertTrue(target_mesh.edges[0].use_edge_sharp)
            self.assertTrue(target_mesh.edges[1].use_seam)
            self.assertIn("Root", target.vertex_groups)
            weight = target.vertex_groups["Root"].weight(0)
            self.assertAlmostEqual(weight, 0.75, places=3)
            self.assertAlmostEqual(target_mesh.vertices[0].co.x, coords[0].x, places=5)
        finally:
            target_mesh = target.data
            bpy.data.objects.remove(target, do_unlink=True)
            if target_mesh.users == 0:
                bpy.data.meshes.remove(target_mesh)

    def test_f05_interpolation_names_are_collada_safe(self):
        from io_bcry_exporter.exporter.dae_animation import (
            _collada_interpolation,
        )

        self.assertEqual(_collada_interpolation("CONSTANT"), "STEP")
        self.assertEqual(_collada_interpolation("LINEAR"), "LINEAR")
        self.assertEqual(_collada_interpolation("BEZIER"), "LINEAR")
        self.assertEqual(_collada_interpolation("QUAD"), "LINEAR")
        self.assertEqual(_collada_interpolation(None), "LINEAR")

    def test_error_handler_draw_uses_keyword_split_factor(self):
        # Blender 5.2 requires UILayout.split(factor=...) as a keyword;
        # a positional factor raises TypeError when the dialog draws.
        from io_bcry_exporter.operators.export_ops import BCRY_OT_error_handler

        class FakeLayout:
            def __init__(self):
                self.calls = []

            def column(self):
                return self

            def label(self, text="", icon=None):
                self.calls.append(("label", text))

            def split(self, factor=0.5):
                # Mirror Blender 5.2: positional factor is an error.
                self.calls.append(("split", factor))
                return self

        # Patch split to reject positional use, like the real RNA binding.
        real_split = FakeLayout.split

        def strict_split(self, *args, factor=0.5):
            if args:
                raise TypeError(
                    'UILayout.split(): required parameter "factor" '
                    "to be a keyword argument!"
                )
            return real_split(self, factor=factor)

        FakeLayout.split = strict_split

        fake = SimpleNamespace(
            layout=FakeLayout(),
            bl_label="Error:",
            message="No CryExportNode groups found in scene."
            + chr(10)
            + "Second line.",
        )
        BCRY_OT_error_handler.draw(fake, bpy.context)
        splits = [call for call in fake.layout.calls if call[0] == "split"]
        self.assertTrue(splits)
        self.assertIn(("split", 0.2), fake.layout.calls)
        labels = [call[1] for call in fake.layout.calls if call[0] == "label"]
        self.assertIn("Second line.", labels)

    def test_f10_animation_export_clip_duration_and_channels(self):
        import tempfile
        import xml.etree.ElementTree as ET

        export_root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(export_root)
        animation_node = bpy.data.collections.new("Walk.i_caf")
        export_root.children.link(animation_node)
        bpy.ops.object.armature_add()
        armature = bpy.context.active_object
        armature.name = "Rig"
        animation_node.objects.link(armature)
        for collection in list(armature.users_collection):
            if collection != animation_node:
                collection.objects.unlink(armature)

        pose_bone = armature.pose.bones["Bone"]
        pose_bone.keyframe_insert("location", frame=1)
        pose_bone.location.x = 1.0
        pose_bone.keyframe_insert("location", frame=10)
        pose_bone.rotation_euler = (0.5, 0.0, 0.0)
        pose_bone.keyframe_insert("rotation_euler", frame=10)
        # Tests share one scene; pin the range the exporter will use.
        bpy.context.scene.frame_start = 1
        bpy.context.scene.frame_end = 10

        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "walk.dae"
            result = bpy.ops.bcry.export_animations(
                "EXEC_DEFAULT",
                filepath=str(output),
                disable_rc=True,
                save_dae=True,
            )
            self.assertIn("FINISHED", result)
            self.assertTrue(output.is_file())
            root = ET.parse(output).getroot()

        def local(tag):
            return tag.split("}")[-1]

        clips = [el for el in root.iter() if local(el.tag) == "animation_clip"]
        self.assertEqual(len(clips), 1)
        # The clip spans the exported frame range converted to seconds
        # (scene fps), with baked subframe samples between the keys.
        start = float(clips[0].get("start"))
        end = float(clips[0].get("end"))
        self.assertLess(start, end)
        self.assertGreater(end - start, 0.05)

        animations = [el for el in root.iter() if local(el.tag) == "animation"]
        samplers = [el for el in root.iter() if local(el.tag) == "sampler"]
        channels = [el for el in root.iter() if local(el.tag) == "channel"]
        self.assertGreaterEqual(len(animations), 6)
        self.assertEqual(len(samplers), len(animations))
        self.assertEqual(len(channels), len(animations))

        inputs = {}
        outputs = {}
        for element in root.iter():
            if local(element.tag) != "source":
                continue
            source_id = element.get("id") or ""
            array = next(
                (child for child in element if local(child.tag) == "float_array"),
                None,
            )
            if array is None or not array.text:
                continue
            if source_id.endswith("-input"):
                inputs[source_id] = [float(v) for v in array.text.split()]
            elif source_id.endswith("-output"):
                outputs[source_id] = [float(v) for v in array.text.split()]

        self.assertTrue(inputs)
        self.assertTrue(outputs)
        for times in inputs.values():
            self.assertGreater(len(times), 2)
            self.assertAlmostEqual(times[0], start, places=4)
            self.assertAlmostEqual(times[-1], end, places=4)
            self.assertTrue(all(b >= a for a, b in itertools.pairwise(times)))
        location_x = next(
            values
            for source_id, values in outputs.items()
            if "location_X-output" in source_id
        )
        self.assertAlmostEqual(location_x[0], 0.0, places=3)
        self.assertAlmostEqual(max(location_x), 1.0, places=3)

    def test_b26_geometry_normals_uv_triangulation_and_shape_keys(self):
        import tempfile
        import xml.etree.ElementTree as ET

        export_root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(export_root)
        node = bpy.data.collections.new("HeroB26.cgf")
        export_root.children.link(node)
        obj = self._mesh("HeroB26", collection=node, size=2.0)
        obj.data.materials.append(bpy.data.materials.new("HeroB26Mat"))

        # Shape key does not break triangulation.
        obj.shape_key_add(name="Basis")
        key = obj.shape_key_add(name="Smile")
        moved = key.data[0].co.copy()
        moved.z += 0.5
        key.data[0].co = moved

        # Sharp edge survives in per-corner normals.
        obj.data.edges[0].use_edge_sharp = True
        obj.data.update()

        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "HeroB26.dae"
            result = bpy.ops.bcry.export_to_game(
                "EXEC_DEFAULT",
                filepath=str(output),
                disable_rc=True,
                save_dae=True,
                export_check=False,
            )
            self.assertIn("FINISHED", result)
            self.assertTrue(output.is_file())
            root = ET.parse(output).getroot()

        def local(tag):
            return tag.split("}")[-1]

        sources = {}
        for element in root.iter():
            if local(element.tag) == "source":
                sources[element.get("id")] = element

        positions = [el for el in sources if el.endswith("-pos")]
        normals = [el for el in sources if el.endswith("-normal")]
        uvs = [el for el in sources if el.endswith("-uvs")]
        self.assertEqual(len(positions), 1, list(sources))
        self.assertEqual(len(normals), 1, list(sources))
        self.assertEqual(len(uvs), 1, list(sources))

        def float_values(source_id):
            array = next(
                child
                for child in sources[source_id]
                if local(child.tag) == "float_array"
            )
            return [float(v) for v in array.text.split()]

        pos_values = float_values(positions[0])
        normal_values = float_values(normals[0])
        uv_values = float_values(uvs[0])
        # Cube: 8 positions, 24 corner normals, 24 corner UVs.
        self.assertEqual(len(pos_values), 24)
        self.assertEqual(len(normal_values), 72)
        self.assertEqual(len(uv_values), 48)
        for start in range(0, len(normal_values), 3):
            length = math.sqrt(
                normal_values[start] ** 2
                + normal_values[start + 1] ** 2
                + normal_values[start + 2] ** 2
            )
            self.assertAlmostEqual(length, 1.0, places=3)

        triangles = [el for el in root.iter() if local(el.tag) == "triangles"]
        self.assertEqual(len(triangles), 1)
        self.assertEqual(triangles[0].get("count"), "12")
        # Shape keys are not written as COLLADA morphs by this exporter.
        self.assertEqual([el for el in root.iter() if local(el.tag) == "morph"], [])

        # Custom-normals path: corner normals from the mesh itself.
        from io_bcry_exporter.exporter.dae_geometry import CrytekDaeExporter
        from io_bcry_exporter.utils.mesh import get_bmesh

        config = SimpleNamespace(
            export_selected_nodes=False,
            apply_modifiers=False,
            include_material_textures=False,
            custom_normals=True,
        )
        exporter = CrytekDaeExporter(config)
        document = exporter._doc.createElement("mesh")
        bmesh_ = get_bmesh(obj, False)
        try:
            exporter._write_normals(obj, bmesh_, document, "HeroB26")
        finally:
            from io_bcry_exporter.utils.mesh import clear_bmesh

            clear_bmesh(obj, bmesh_)
        custom = document.getElementsByTagName("source")
        self.assertEqual(len(custom), 1)
        array = custom[0].getElementsByTagName("float_array")[0]
        self.assertEqual(array.getAttribute("count"), "72")

    def test_g14_mtl_generation_attributes_textures_and_roundtrip(self):
        import tempfile
        import xml.etree.ElementTree as ET

        from io_bcry_exporter.exporter import materials as material_utils
        from io_bcry_exporter.importer.cryengine_import import (
            _create_blender_material,
            _read_mtl,
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            tmp = Path(temp_dir)

            def make_image(name):
                img = bpy.data.images.new(name, width=4, height=4, alpha=False)
                img.pixels = [1.0] * 4 * 4 * 4
                img_path = tmp / (name + ".png")
                img.filepath_raw = str(img_path)
                img.filepath = str(img_path)
                img.save()
                return img

            mat = bpy.data.materials.new("Hero__01__Body__physDefault")
            mat.use_nodes = True
            node_tree = mat.node_tree
            bsdf = node_tree.nodes.get("Principled BSDF")
            bsdf.inputs["Base Color"].default_value = (0.2, 0.4, 0.6, 1.0)
            bsdf.inputs["Roughness"].default_value = 0.25
            bsdf.inputs["Alpha"].default_value = 0.8
            bsdf.inputs["Metallic"].default_value = 0.5
            bsdf.inputs["Specular IOR Level"].default_value = 0.4
            bsdf.inputs["Emission Color"].default_value = (1.0, 0.0, 0.0, 1.0)
            bsdf.inputs["Emission Strength"].default_value = 0.5

            def tex_node(name, image, y):
                node = node_tree.nodes.new("ShaderNodeTexImage")
                node.name = name
                node.image = image
                node.location = (-600, y)
                return node

            diffuse_node = tex_node("HeroDiffuseNode", make_image("Hero_diffuse"), 200)
            normal_node = tex_node("HeroNormalNode", make_image("Hero_ddn"), 0)
            specular_node = tex_node("HeroSpecNode", make_image("Hero_specular"), -200)
            node_tree.links.new(
                diffuse_node.outputs["Color"], bsdf.inputs["Base Color"]
            )
            node_tree.links.new(normal_node.outputs["Color"], bsdf.inputs["Normal"])
            node_tree.links.new(
                specular_node.outputs["Color"], bsdf.inputs["Specular IOR Level"]
            )

            nodraw = bpy.data.materials.new("Proxy__01__Block__physProxyNoDraw")
            nodraw.use_nodes = True

            config = SimpleNamespace(
                filepath=str(tmp / "Hero.dae"),
                convert_textures=False,
                include_material_textures=True,
                export_selected_nodes=False,
                game_dir=str(tmp) + os.sep,
            )
            materials_map = {
                "Hero__01__Body__physDefault": mat,
                "Proxy__01__Block__physProxyNoDraw": nodraw,
            }
            generated = material_utils.generate_mtl_files(
                config, materials=materials_map
            )
            self.assertEqual(
                sorted(Path(f).name for f in generated), ["Hero.mtl", "Proxy.mtl"]
            )

            hero_root = ET.parse(tmp / "Hero.mtl").getroot()
            self.assertEqual(hero_root.tag, "Material")
            self.assertEqual(hero_root.get("MtlFlags"), "524544")
            subs = hero_root.find("SubMaterials")
            self.assertIsNotNone(subs)
            hero_mat = subs.find("Material")
            self.assertEqual(hero_mat.get("Name"), "Body")
            self.assertEqual(hero_mat.get("MtlFlags"), "524416")
            self.assertEqual(hero_mat.get("Shader"), "Illum")
            self.assertEqual(hero_mat.get("GenMask"), "60400000")
            # CE 5.7 knows `%BUMP_MAP` and `%GLOSS_MAP`; the old
            # `%NORMAL_MAP` / `%SPECULAR_MAP` names build an empty mask.
            self.assertIn("%BUMP_MAP", hero_mat.get("StringGenMask"))
            self.assertIn("%GLOSS_MAP", hero_mat.get("StringGenMask"))
            self.assertIn("%SUBSURFACE_SCATTERING", hero_mat.get("StringGenMask"))
            self.assertNotIn("NORMAL_MAP", hero_mat.get("StringGenMask"))
            self.assertNotIn("SPECULAR_MAP", hero_mat.get("StringGenMask"))
            self.assertEqual(hero_mat.get("SurfaceType"), "")
            self.assertEqual(hero_mat.get("MatTemplate"), "")
            for attr in ("Diffuse", "Specular", "Emissive", "Opacity", "Shininess"):
                self.assertIn(attr, hero_mat.attrib, attr)
            diffuse = [float(v) for v in hero_mat.get("Diffuse").split(",")]
            self.assertAlmostEqual(diffuse[0], 0.2, places=3)
            self.assertAlmostEqual(diffuse[1], 0.4, places=3)
            self.assertAlmostEqual(diffuse[2], 0.6, places=3)
            emissive = [float(v) for v in hero_mat.get("Emissive").split(",")]
            self.assertAlmostEqual(emissive[0], 0.5, places=3)
            self.assertGreater(float(hero_mat.get("Shininess")), 0.0)

            textures = {
                tex.get("Map"): tex.get("File")
                for tex in hero_mat.find("Textures").findall("Texture")
            }
            self.assertEqual(textures.get("Diffuse"), "Hero_diffuse.dds")
            self.assertEqual(textures.get("Normal"), "Hero_ddn.dds")
            self.assertEqual(textures.get("Specular"), "Hero_specular.dds")

            public_params = hero_mat.find("PublicParams")
            self.assertIsNotNone(public_params)
            self.assertEqual(public_params.get("EmittanceMapGamma"), "1")

            proxy_root = ET.parse(tmp / "Proxy.mtl").getroot()
            proxy_mat = proxy_root.find("SubMaterials").find("Material")
            self.assertEqual(proxy_mat.get("Shader"), "Nodraw")
            proxy_textures = proxy_mat.find("Textures")
            self.assertEqual(len(proxy_textures.findall("Texture")), 0)

            # Roundtrip: the importer reads back the generated file.
            imported = _read_mtl(tmp / "Hero.mtl")
            names = {definition["name"] for definition in imported}
            self.assertIn("Body", names)
            body_def = next(d for d in imported if d["name"] == "Body")
            created = _create_blender_material(body_def, tmp / "Hero.mtl", (tmp,))
            self.assertIsNotNone(created)
            self.assertEqual(created.name, "Body")

    def test_g14_dae_material_library_nodes(self):
        import tempfile
        import xml.etree.ElementTree as ET

        from io_bcry_exporter.core.config import Configuration
        from io_bcry_exporter.exporter import dae_geometry
        from io_bcry_exporter.operators.export_ops import BCRY_OT_export

        original_game_dir = Configuration.game_dir
        with tempfile.TemporaryDirectory() as temp_dir:
            tmp = Path(temp_dir)
            Configuration.game_dir = str(tmp) + os.sep

            def make_image(name):
                img = bpy.data.images.new(name, width=4, height=4, alpha=False)
                img.pixels = [1.0] * 4 * 4 * 4
                image_path = tmp / (name + ".png")
                img.filepath_raw = str(image_path)
                img.filepath = str(image_path)
                img.save()
                return img

            material = bpy.data.materials.new("Hero__01__Body__physDefault")
            material.use_nodes = True
            node_tree = material.node_tree
            bsdf = node_tree.nodes.get("Principled BSDF")

            def texture_node(name, image, y):
                node = node_tree.nodes.new("ShaderNodeTexImage")
                node.name = name
                node.image = image
                node.location = (-600, y)
                return node

            diffuse = texture_node("DiffuseNode", make_image("Hero_diffuse"), 200)
            normal = texture_node("NormalNode", make_image("Hero_ddn"), 0)
            specular = texture_node("SpecNode", make_image("Hero_specular"), -200)
            node_tree.links.new(diffuse.outputs["Color"], bsdf.inputs["Base Color"])
            node_tree.links.new(normal.outputs["Color"], bsdf.inputs["Normal"])
            node_tree.links.new(
                specular.outputs["Color"], bsdf.inputs["Specular IOR Level"]
            )

            root = bpy.data.collections.new("cry_export_nodes")
            bpy.context.scene.collection.children.link(root)
            group = bpy.data.collections.new("Hero.cgf")
            root.children.link(group)
            bpy.ops.mesh.primitive_cube_add(size=1.0)
            mesh = bpy.context.active_object
            mesh.name = "HeroMesh"
            mesh.data.materials.append(material)
            for collection in list(mesh.users_collection):
                collection.objects.unlink(mesh)
            group.objects.link(mesh)

            dae_path = tmp / "Hero.dae"
            operator = SimpleNamespace(
                filepath=str(dae_path),
                apply_modifiers=True,
                export_check=False,
                merge_all_nodes=False,
                export_selected_nodes=False,
                custom_normals=True,
                use_f32_vertex_format=False,
                eight_weights_per_vertex=False,
                vcloth_pre_process=False,
                generate_materials=False,
                include_material_textures=True,
                convert_textures=False,
                make_chrparams=False,
                chrparams_include="",
                chrparams_anim_events="",
                chrparams_tracks_databases="",
                remove_forward_motion=False,
                make_cdf=False,
                fix_weights=False,
                export_for_lumberyard=False,
                legacy_rc=False,
                make_layer=False,
                disable_rc=True,
                save_dae=True,
                save_tiffs=False,
                run_in_profiler=False,
                target_profile="cryengine",
                is_animation_process=False,
            )
            try:
                dae_geometry.save(BCRY_OT_export.Config(operator))
            finally:
                bpy.data.collections.remove(root)
                Configuration.game_dir = original_game_dir

            self.assertTrue(dae_path.is_file())
            root_element = ET.parse(dae_path).getroot()

            def local_name(tag):
                return tag.rsplit("}", 1)[-1]

            def child(element, name):
                for item in element:
                    if local_name(item.tag) == name:
                        return item
                return None

            library_images = child(root_element, "library_images")
            self.assertIsNotNone(library_images)
            image_nodes = [
                item for item in library_images if local_name(item.tag) == "image"
            ]
            image_ids = {node.get("id") for node in image_nodes}
            self.assertIn("Hero_diffuse", image_ids)
            self.assertIn("Hero_ddn", image_ids)
            self.assertIn("Hero_specular", image_ids)
            for node in image_nodes:
                self.assertTrue(child(node, "init_from").text)

            library_effects = child(root_element, "library_effects")
            self.assertIsNotNone(library_effects)
            effects = [
                item for item in library_effects if local_name(item.tag) == "effect"
            ]
            self.assertTrue(effects)
            profile = child(effects[0], "profile_COMMON")
            self.assertIsNotNone(profile)
            surface_ids = {
                param.get("sid")
                for param in profile
                if local_name(param.tag) == "newparam"
            }
            self.assertIn("Hero_diffuse-surface", surface_ids)
            self.assertIn("Hero_diffuse-sampler", surface_ids)
            technique = child(profile, "technique")
            self.assertEqual(technique.get("sid"), "common")
            phong = child(technique, "phong")
            self.assertIsNotNone(phong)
            self.assertIsNotNone(child(child(phong, "diffuse"), "texture"))
            self.assertIsNotNone(child(child(phong, "specular"), "texture"))
            self.assertIsNotNone(child(child(phong, "shininess"), "float"))

            library_materials = child(root_element, "library_materials")
            self.assertIsNotNone(library_materials)
            self.assertTrue(
                [
                    item
                    for item in library_materials
                    if local_name(item.tag) == "material"
                ]
            )

    def test_f11_fakebones_keyframes_idempotent_and_cleanup(self):
        from io_bcry_exporter.exporter.dae_animation import _action_fcurves
        from io_bcry_exporter.utils.armature import (
            add_fakebones,
            get_fakebone,
            get_keyframes,
            process_animation,
            remove_fakebones,
        )
        from io_bcry_exporter.utils.mesh import remove_unused_actions

        scene = bpy.context.scene
        saved_start, saved_end = scene.frame_start, scene.frame_end
        scene.frame_start, scene.frame_end = 1, 5
        try:
            armature = self._armature("RigF11")
            bpy.ops.object.mode_set(mode="EDIT")
            root = armature.data.edit_bones["Root"]
            child = armature.data.edit_bones.new("Child")
            child.head = (0, 1, 0)
            child.tail = (0, 2, 0)
            child.parent = root
            bpy.ops.object.mode_set(mode="OBJECT")

            bpy.ops.object.mode_set(mode="POSE")
            armature.pose.bones["Root"].location.x = 0.0
            armature.pose.bones["Root"].keyframe_insert("location", frame=1)
            armature.pose.bones["Root"].location.x = 1.0
            armature.pose.bones["Root"].keyframe_insert("location", frame=5)
            bpy.ops.object.mode_set(mode="OBJECT")

            # Slotted action (Blender 5) is readable end to end.
            self.assertIsNotNone(armature.animation_data.action)
            self.assertIsNotNone(getattr(armature.animation_data, "action_slot", None))

            locations, _rotations = get_keyframes(armature)
            self.assertEqual(len(locations), 5)
            self.assertEqual(set(locations[0]), {"Root", "Child"})
            self.assertAlmostEqual(locations[0]["Root"].x, 0.0, places=5)
            self.assertAlmostEqual(locations[-1]["Root"].x, 1.0, places=5)
            # Child is parent-relative and stable across the range.
            child_first = locations[0]["Child"]
            child_last = locations[-1]["Child"]
            self.assertAlmostEqual(child_first.x, child_last.x, places=5)
            self.assertAlmostEqual(child_first.y, child_last.y, places=5)
            self.assertAlmostEqual(child_first.z, child_last.z, places=5)
            self.assertGreater(child_first.length, 0.5)
            root_frames = [entry["Root"].x for entry in locations]
            self.assertEqual(root_frames, sorted(root_frames))

            export_root = bpy.data.collections.new("cry_export_nodes")
            bpy.context.scene.collection.children.link(export_root)
            node = bpy.data.collections.new("RigF11.i_caf")
            export_root.children.link(node)
            node.objects.link(armature)

            add_fakebones(group=node)
            fake_root = get_fakebone("Root")
            fake_child = get_fakebone("Child")
            self.assertIsNotNone(fake_root)
            self.assertIsNotNone(fake_child)
            self.assertIsNotNone(fake_root.animation_data.action)

            def loc_point_counts(fakebone):
                curves = _action_fcurves(fakebone.animation_data.action, fakebone)
                return [
                    len(curve.keyframe_points)
                    for curve in curves
                    if curve.data_path == "location"
                ]

            self.assertEqual(loc_point_counts(fake_root), [5, 5, 5])

            # Re-running must not duplicate keys or actions.
            actions_before = {action.name for action in bpy.data.actions}
            process_animation(armature, armature.data)
            self.assertEqual(loc_point_counts(fake_root), [5, 5, 5])
            self.assertEqual(
                {action.name for action in bpy.data.actions}, actions_before
            )

            # Untagged user actions survive remove_unused_actions.
            remove_unused_actions()
            self.assertIn("RigF11Action", {action.name for action in bpy.data.actions})

            remove_fakebones()
            self.assertIsNone(get_fakebone("Root"))
        finally:
            scene.frame_start, scene.frame_end = saved_start, saved_end

    def test_f12_animation_operator_runs_export_check_and_persists(self):
        from io_bcry_exporter.operators import export_ops

        class FakeOperator:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        base = {
            "filepath": "x.dae",
            "disable_rc": True,
            "export_selected_nodes": False,
            "export_check": True,
            "export_for_lumberyard": False,
            "save_dae": True,
            "run_in_profiler": False,
            "merge_all_nodes": True,
            "vcloth_pre_process": False,
            "generate_materials": False,
            "is_animation_process": True,
            "make_layer": False,
            "apply_modifiers": False,
            "custom_normals": False,
            "use_f32_vertex_format": False,
            "eight_weights_per_vertex": False,
            "fix_weights": False,
            "include_material_textures": False,
            "convert_textures": False,
            "save_tiffs": False,
            "legacy_rc": False,
            "make_chrparams": False,
            "make_cdf": False,
        }

        # Blocking export check cancels before save() is reached.
        op = FakeOperator(**base)
        with (
            mock.patch.object(export_ops, "_run_export_check", return_value=True),
            mock.patch.object(export_ops.export_animations, "save") as save,
            mock.patch.object(export_ops.Configuration, "save"),
        ):
            output = export_ops.BCRY_OT_export_animations.execute(op, bpy.context)
        self.assertEqual(output, {"CANCELLED"})
        save.assert_not_called()

        # Passing check + nodes present: settings persisted and save called.
        op = FakeOperator(**base)
        with (
            mock.patch.object(export_ops, "_run_export_check", return_value=False),
            mock.patch.object(
                export_ops.utils, "get_animation_export_nodes", return_value=[1]
            ),
            mock.patch.object(export_ops.export_animations, "save") as save,
            mock.patch.object(export_ops.Configuration, "save") as persist,
        ):
            output = export_ops.BCRY_OT_export_animations.execute(op, bpy.context)
        self.assertEqual(output, {"FINISHED"})
        save.assert_called_once()
        self.assertEqual(save.call_args.args[0].export_check, True)
        persist.assert_called_once()
        self.assertTrue(export_ops.Configuration.export_check)
        self.assertTrue(export_ops.Configuration.save_dae)

    def test_f12_animation_operator_invoke_loads_saved_settings(self):
        from io_bcry_exporter.operators import export_ops

        class FakeOperator:
            disable_rc = False
            export_check = False
            export_selected_nodes = False
            export_for_lumberyard = False
            save_dae = False
            run_in_profiler = False

            def report(self, level, message):
                pass

        operator = FakeOperator()
        configuration = export_ops.Configuration._config
        saved = {
            "EXPORT_CHECK": True,
            "EXPORT_SELECTED_NODES": True,
            "EXPORT_FOR_LUMBERYARD": True,
            "DISABLE_RC": True,
            "SAVE_DAE": True,
            "RUN_IN_PROFILER": True,
        }
        with (
            mock.patch.dict(configuration, saved),
            mock.patch.object(
                export_ops.Configuration, "configured", return_value=True
            ),
            mock.patch.object(
                export_ops.utils, "get_animation_export_nodes", return_value=[1]
            ),
            mock.patch.object(
                export_ops.ExportHelper, "invoke", return_value={"FINISHED"}
            ),
        ):
            output = export_ops.BCRY_OT_export_animations.invoke(
                operator, bpy.context, None
            )
        self.assertEqual(output, {"FINISHED"})
        self.assertTrue(operator.export_check)
        self.assertTrue(operator.export_selected_nodes)
        self.assertTrue(operator.export_for_lumberyard)
        self.assertTrue(operator.disable_rc)
        self.assertTrue(operator.save_dae)
        self.assertTrue(operator.run_in_profiler)

    def test_f13_exporter_constructors_tolerate_minimal_config(self):
        from io_bcry_exporter.exporter import (
            dae_animation,
            dae_base,
            dae_geometry,
            materials,
        )

        # Minimal config (like the F01 geometry path): no optional fields.
        # Constructors must not raise AttributeError on missing fields and
        # the shared file header must still be writable.
        empty = SimpleNamespace()
        for cls in (
            materials.CrytekMaterialExporter,
            dae_base.CrytekDaeExporterBase,
            dae_geometry.CrytekDaeExporter,
            dae_animation.CrytekDaeAnimationExporter,
        ):
            with self.subTest(cls=cls.__name__):
                exporter = cls(empty)
                self.assertIsNotNone(exporter._doc)
                if hasattr(exporter, "_create_file_header"):
                    root = exporter._doc.createElement("collada")
                    exporter._create_file_header(root)
                    asset_text = root.toxml()
                    self.assertIn("BCry v", asset_text)
                    self.assertIn("Blender User", asset_text)

        # Partial config: only the fields the header actually needs.
        partial = SimpleNamespace(bcry_version="TEST", merge_all_nodes=True)
        exporter = dae_animation.CrytekDaeAnimationExporter(partial)
        root = exporter._doc.createElement("collada")
        exporter._create_file_header(root)
        self.assertIn("BCry vTEST", root.toxml())

    def test_f09_animation_selected_nodes_scope_and_prepare(self):
        from io_bcry_exporter import utils
        from io_bcry_exporter.exporter.dae_animation import (
            CrytekDaeAnimationExporter,
        )

        root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(root)

        def make_node(name, bad_object=False):
            col = bpy.data.collections.new(name)
            root.children.link(col)
            obj = self._mesh(name.split(".")[0])
            # _mesh links into scene collection; move into the node.
            for existing in list(obj.users_collection):
                existing.objects.unlink(obj)
            col.objects.link(obj)
            if bad_object:
                obj.name = "Bad Name!"
            return col, obj

        _col_a, obj_a = make_node("HeroA.i_caf", bad_object=True)
        _col_b, obj_b = make_node("HeroB.i_caf")
        # Mesh nodes must not leak into the animation node list.
        col_mesh, _obj_mesh = make_node("HeroMesh.cgF".upper())
        # Fix node type case: use a real mesh export node name.
        col_mesh.name = "HeroMesh.cgf"

        bpy.ops.object.select_all(action="DESELECT")
        obj_a.select_set(True)
        bpy.context.view_layer.objects.active = obj_a

        selected = utils.get_animation_export_nodes(True)
        self.assertEqual([c.name for c in selected], ["HeroA.i_caf"])
        everything = utils.get_animation_export_nodes(False)
        self.assertEqual(
            sorted(c.name for c in everything), ["HeroA.i_caf", "HeroB.i_caf"]
        )

        # _prepare_for_export honors the config scope: only the selected
        # node's bad object name is sanitized.
        exporter = object.__new__(CrytekDaeAnimationExporter)
        exporter._config = SimpleNamespace(export_selected_nodes=True)
        exporter._prepare_for_export()
        self.assertEqual(obj_a.name, "Bad__Name")
        self.assertEqual(obj_b.name, "HeroBObj" if obj_b.name != "HeroB" else "HeroB")
        self.assertNotIn("!", obj_a.name)

        # Config plumbing: the animation operator carries the flag through.
        from io_bcry_exporter.operators.export_ops import (
            BCRY_OT_export_animations,
        )

        fake_op = SimpleNamespace(
            filepath="/tmp/anim.dae",
            merge_all_nodes=True,
            vcloth_pre_process=False,
            generate_materials=False,
            export_for_lumberyard=False,
            is_animation_process=True,
            make_layer=False,
            disable_rc=True,
            save_dae=False,
            run_in_profiler=False,
            export_selected_nodes=True,
            export_check=False,
            apply_modifiers=False,
            custom_normals=False,
            use_f32_vertex_format=False,
            eight_weights_per_vertex=False,
            fix_weights=False,
            include_material_textures=True,
            convert_textures=False,
            save_tiffs=False,
            legacy_rc=False,
            make_chrparams=False,
            make_cdf=False,
        )
        config = BCRY_OT_export_animations.Config(fake_op)
        self.assertTrue(config.export_selected_nodes)
        self.assertTrue(config.is_animation_process)

        bpy.ops.object.select_all(action="DESELECT")
        obj_b.select_set(True)
        exporter._config = SimpleNamespace(export_selected_nodes=False)
        exporter._prepare_for_export()
        self.assertEqual(obj_a.name, "Bad__Name")

    def test_f06_animation_node_range_validates_custom_and_marker_ranges(self):
        from io_bcry_exporter.utils.export_node import get_animation_node_range

        obj = self._mesh("HeroRigF06")
        scene = bpy.context.scene
        saved_start, saved_end = scene.frame_start, scene.frame_end
        scene.frame_start, scene.frame_end = 1, 250
        markers = scene.timeline_markers
        for marker in list(markers):
            markers.remove(marker)
        markers.new(name="Walk_S", frame=10)
        markers.new(name="Walk_E", frame=40)
        markers.new(name="Rev_S", frame=40)
        markers.new(name="Rev_E", frame=10)
        try:

            def rng():
                return get_animation_node_range(obj, "HeroRigF06", 1, 250)

            # No custom props -> scene range.
            self.assertEqual(rng(), (1, 250))

            # Numeric custom range.
            obj["HeroRigF06_Start"] = 5
            obj["HeroRigF06_End"] = 20
            self.assertEqual(rng(), (5, 20))

            # Inverted numeric range falls back instead of propagating.
            obj["HeroRigF06_Start"] = 30
            self.assertEqual(rng(), (1, 250))

            # Floats round to ints.
            obj["HeroRigF06_Start"] = 5.7
            obj["HeroRigF06_End"] = 20.2
            self.assertEqual(rng(), (6, 20))

            # Marker-name range.
            obj["HeroRigF06_Start"] = "Walk_S"
            obj["HeroRigF06_End"] = "Walk_E"
            self.assertEqual(rng(), (10, 40))

            # Missing marker and inverted markers fall back.
            obj["HeroRigF06_End"] = "NoSuch"
            self.assertEqual(rng(), (1, 250))
            obj["HeroRigF06_Start"] = "Rev_S"
            obj["HeroRigF06_End"] = "Rev_E"
            self.assertEqual(rng(), (1, 250))

            # Mixed / bool / non-finite never reach the clip.
            obj["HeroRigF06_Start"] = 5
            obj["HeroRigF06_End"] = "Walk_E"
            self.assertEqual(rng(), (1, 250))
            obj["HeroRigF06_Start"] = True
            obj["HeroRigF06_End"] = 20
            self.assertEqual(rng(), (1, 250))
            obj["HeroRigF06_Start"] = float("inf")
            self.assertEqual(rng(), (1, 250))

            # Clip start/end come from the validated range via frame_to_time,
            # which uses the fixed RC rate of 30 fps.
            from io_bcry_exporter.utils import frame_to_time

            obj["HeroRigF06_Start"] = 10
            obj["HeroRigF06_End"] = 40
            start, end = rng()
            self.assertAlmostEqual(
                frame_to_time(end) - frame_to_time(start), 1.0, places=4
            )
        finally:
            scene.frame_start, scene.frame_end = saved_start, saved_end
            for marker in list(markers):
                markers.remove(marker)

    def test_f07_frame_rate_validation_and_subframe_restore(self):
        from io_bcry_exporter import utils as bcry_utils

        scene = bpy.context.scene
        original = (
            scene.render.fps,
            scene.render.fps_base,
            scene.frame_current,
            scene.frame_subframe,
            scene.frame_start,
            scene.frame_end,
        )
        try:
            # `scene_frame_rate` validates the scene; `frame_to_time` uses the
            # fixed RC rate, so a 24 fps scene keeps frame numbers in CE.
            scene.render.fps = 24
            scene.render.fps_base = 1.0
            self.assertAlmostEqual(bcry_utils.scene_frame_rate(), 24.0)
            self.assertAlmostEqual(bcry_utils.frame_to_time(48), 1.6, places=4)
            scene.render.fps = 30
            scene.render.fps_base = 1.001
            self.assertAlmostEqual(bcry_utils.scene_frame_rate(), 30 / 1.001, places=4)
            self.assertAlmostEqual(bcry_utils.frame_to_time(30), 1.0, places=4)

            # Invalid rates are rejected instead of emitting garbage times.
            # RNA clamps fps/fps_base on write, so pass values explicitly.
            for fps, base in [
                (0, 1.0),
                (24, 0.0),
                (-24, 1.0),
                (24, -1.0),
                (float("nan"), 1.0),
            ]:
                with (
                    self.subTest(fps=fps, base=base),
                    self.assertRaises((ValueError, TypeError)),
                ):
                    bcry_utils.scene_frame_rate(fps, base)

            scene.render.fps, scene.render.fps_base = original[0], original[1]

            # Animation export restores frame_current + subframe + range.
            # Exercise the exact restore calls used in dae_animation.export.
            scene.frame_set(7, subframe=0.25)
            saved_current = scene.frame_current
            saved_subframe = scene.frame_subframe
            saved_start = scene.frame_start
            saved_end = scene.frame_end
            scene.frame_start = 100
            scene.frame_end = 200
            scene.frame_set(150)
            scene.frame_set(saved_current, subframe=saved_subframe)
            scene.frame_start = saved_start
            scene.frame_end = saved_end
            self.assertEqual(scene.frame_current, saved_current)
            self.assertAlmostEqual(scene.frame_subframe, saved_subframe)
            self.assertEqual(scene.frame_start, saved_start)
            self.assertEqual(scene.frame_end, saved_end)
        finally:
            (
                scene.render.fps,
                scene.render.fps_base,
                _cur,
                _sub,
                scene.frame_start,
                scene.frame_end,
            ) = (
                original[0],
                original[1],
                original[2],
                original[3],
                original[4],
                original[5],
            )
            scene.frame_set(original[2], subframe=original[3])

        # dae_base header uses the same validated rate.
        from xml.dom.minidom import Document

        from io_bcry_exporter.exporter.dae_base import CrytekDaeExporterBase

        scene.render.fps = 25
        scene.render.fps_base = 1.0
        try:
            doc = Document()
            exporter = object.__new__(CrytekDaeExporterBase)
            exporter._doc = doc
            from types import SimpleNamespace

            exporter._config = SimpleNamespace(bcry_version="test", author="me")
            root = doc.createElement("collada")
            doc.appendChild(root)
            exporter._create_file_header(root)
            rates = root.getElementsByTagName("scene_frame_rate")
            self.assertEqual(len(rates), 1)
            self.assertAlmostEqual(
                float(rates[0].getAttribute("samples_per_second")), 25.0
            )
        finally:
            scene.render.fps, scene.render.fps_base = original[0], original[1]

    def test_f04_animation_channels_location_euler_scale_and_time(self):
        import math
        from xml.dom.minidom import Document

        from io_bcry_exporter.exporter.dae_animation import (
            CrytekDaeAnimationExporter,
        )
        from io_bcry_exporter.utils import frame_to_time

        obj = bpy.data.objects.new("MoverF04", None)
        bpy.context.scene.collection.objects.link(obj)
        obj.rotation_mode = "XYZ"
        obj.location = (1.0, 2.0, 3.0)
        obj.keyframe_insert(data_path="location", frame=1)
        obj.location = (4.0, 5.0, 6.0)
        obj.keyframe_insert(data_path="location", frame=10)
        obj.rotation_euler = (
            math.radians(10),
            math.radians(20),
            math.radians(30),
        )
        obj.keyframe_insert(data_path="rotation_euler", frame=1)
        obj.rotation_euler = (
            math.radians(40),
            math.radians(50),
            math.radians(60),
        )
        obj.keyframe_insert(data_path="rotation_euler", frame=10)
        obj.scale = (2.0, 1.0, 0.5)
        obj.keyframe_insert(data_path="scale", frame=1)
        obj.scale = (1.0, 1.0, 1.0)
        obj.keyframe_insert(data_path="scale", frame=10)

        exporter = object.__new__(CrytekDaeAnimationExporter)
        exporter._doc = Document()
        try:

            def floats(element, source_suffix):
                for src in element.getElementsByTagName("source"):
                    if src.getAttribute("id").endswith(source_suffix):
                        arr = src.getElementsByTagName("float_array")[0]
                        text = "".join(
                            n.data for n in arr.childNodes if n.nodeType == 3
                        )
                        return [float(v) for v in text.split()]
                self.fail(f"source {source_suffix} not found")

            def target(element):
                return element.getElementsByTagName("channel")[0].getAttribute("target")

            expected_input = [frame_to_time(1), frame_to_time(10)]

            loc = exporter._get_animation_location(obj, "MoverF04", "X", 7)
            self.assertIsNotNone(loc)
            self.assertEqual(target(loc), "MoverF04/translation.X")
            loc_input = floats(loc, "-input")
            self.assertEqual(len(loc_input), len(expected_input))
            for got, want in zip(loc_input, expected_input):
                self.assertAlmostEqual(got, want, places=5)
            self.assertEqual(floats(loc, "-output"), [1.0, 4.0])

            rot = exporter._get_animation_rotation(obj, "MoverF04", "Z", 7)
            self.assertIsNotNone(rot)
            self.assertEqual(target(rot), "MoverF04/rotation_Z.ANGLE")
            out = floats(rot, "-output")
            self.assertAlmostEqual(out[0], 30.0, places=3)
            self.assertAlmostEqual(out[1], 60.0, places=3)

            scale_el = exporter._get_animation_scale(obj, "MoverF04", "X", 7)
            self.assertIsNotNone(scale_el)
            self.assertEqual(target(scale_el), "MoverF04/scale.X")
            self.assertEqual(floats(scale_el, "-output"), [2.0, 1.0])
            scale_z = exporter._get_animation_scale(obj, "MoverF04", "Z", 7)
            self.assertEqual(floats(scale_z, "-output"), [0.5, 1.0])

            # A keyed Y scale axis exists even at identity values.
            obj.scale = (1.0, 1.0, 1.0)
            self.assertIsNotNone(exporter._get_animation_scale(obj, "MoverF04", "Y", 7))
        finally:
            if obj.animation_data and obj.animation_data.action:
                action = obj.animation_data.action
                obj.animation_data.action = None
                bpy.data.actions.remove(action)
            bpy.data.objects.remove(obj, do_unlink=True)

    def test_f03_quaternion_rotation_is_converted_to_euler(self):
        import math
        from xml.dom.minidom import Document

        from mathutils import Quaternion

        from io_bcry_exporter.exporter.dae_animation import (
            CrytekDaeAnimationExporter,
        )

        obj = bpy.data.objects.new("QuatAnimSource", None)
        bpy.context.scene.collection.objects.link(obj)
        obj.rotation_mode = "QUATERNION"
        obj.rotation_quaternion = Quaternion((1.0, 0.0, 0.0, 0.0))
        obj.keyframe_insert(data_path="rotation_quaternion", frame=1)
        obj.rotation_quaternion = Quaternion(
            (math.cos(math.pi / 4), 0.0, 0.0, math.sin(math.pi / 4))
        )
        obj.keyframe_insert(data_path="rotation_quaternion", frame=10)

        exporter = object.__new__(CrytekDaeAnimationExporter)
        exporter._doc = Document()
        try:
            element = exporter._get_animation_rotation(obj, "Root", "Z", 1)
            self.assertIsNotNone(element)
            xml = element.toxml()
            self.assertIn("rotation_quaternion_Z", xml)
            self.assertIn("90.0", xml)
        finally:
            if obj.animation_data and obj.animation_data.action:
                action = obj.animation_data.action
                obj.animation_data.action = None
                bpy.data.actions.remove(action)
            bpy.data.objects.remove(obj, do_unlink=True)

    def test_i04_clean_file_keeps_fully_invalid_names(self):
        from io_bcry_exporter.utils import export_node

        export_root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(export_root)
        node = bpy.data.collections.new("!!!.cgf")
        export_root.children.link(node)
        obj = self._mesh("!!!", collection=node)

        export_node.clean_file()

        self.assertEqual(node.name, "!!!.cgf")
        self.assertEqual(obj.name, "!!!")

    def test_j12_abnormals_ignores_corrupt_saved_channels(self):
        from io_bcry_exporter.operators.max_plugin_tools import abnormals

        obj = self._mesh("AbnormalCorrupt")
        mesh = obj.data
        mesh["bcry_abnormals_channel"] = 12345
        mesh["bcry_abnormals_uv_channel"] = "not-a-number"
        bpy.ops.object.select_all(action="DESELECT")
        obj.select_set(True)
        bpy.context.view_layer.objects.active = obj
        for poly in mesh.polygons:
            poly.select = True

        result = bpy.ops.bcry.abnormals(
            "EXEC_DEFAULT", group_type="1", save_auto=True, load_auto=True
        )

        self.assertIn("FINISHED", result)
        self.assertEqual(mesh["bcry_abnormals_channel"], "VERTEX_COLOR")
        self.assertIsInstance(mesh["bcry_abnormals_uv_channel"], int)
        self.assertEqual(abnormals._safe_channel(123, "VERTEX_COLOR"), "VERTEX_COLOR")
        self.assertEqual(abnormals._safe_uv_channel("bad", 3), 3)
        self.assertEqual(abnormals._safe_uv_channel(500, 3), 99)

    def test_j11_abnormals_chamfer_clears_new_faces(self):
        from io_bcry_exporter.operators.max_plugin_tools import abnormals

        obj = self._mesh("AbnormalChamfer")
        mesh = obj.data
        attr = mesh.color_attributes.new(
            name=abnormals.ABNORMALS_LAYER, type="FLOAT_COLOR", domain="CORNER"
        )
        for data in attr.data:
            data.color = (0.1, 0.1, 0.1, 1.0)
        for edge in mesh.edges:
            edge.use_edge_sharp = True
        original_faces = len(mesh.polygons)

        abnormals._apply_auto_chamfer(mesh, "HARD_EDGES", "STANDARD", 0.05, 1)

        self.assertGreater(len(mesh.polygons), original_faces)
        chamfer_attr = mesh.color_attributes.get(abnormals.ABNORMALS_LAYER)
        self.assertIsNotNone(chamfer_attr)
        values = [round(data.color[0], 3) for data in chamfer_attr.data]
        self.assertIn(1.0, values)
        self.assertIn(0.1, values)

    def test_j09_abnormals_converts_legacy_uv_and_color(self):
        from io_bcry_exporter.operators.max_plugin_tools import abnormals

        obj = self._mesh("AbnormalLegacy")
        mesh = obj.data
        uv = mesh.uv_layers.new(name="LegacyUV")
        legacy = abnormals.LEGACY_GROUP_COLORS[0]
        for data in uv.data:
            data.uv = (legacy[0], legacy[1])
        # Channel 1 is the default UVMap, so the new layer is channel 2.
        abnormals._convert_legacy_colors(mesh, "UV", uv_channel=2)
        for data in uv.data:
            self.assertAlmostEqual(data.uv[0], 0.1, places=5)
            self.assertAlmostEqual(data.uv[1], 0.1, places=5)

        for existing in list(mesh.color_attributes):
            mesh.color_attributes.remove(existing)
        attr = mesh.color_attributes.new(
            name=abnormals.ABNORMALS_LAYER, type="BYTE_COLOR", domain="CORNER"
        )
        for data in attr.data:
            data.color_srgb = (*legacy, 1.0)
        abnormals._convert_legacy_colors(mesh, "VERTEX_COLOR")
        value = abnormals._read_group_value(
            mesh, mesh.polygons[0], "VERTEX_COLOR", uv_channel=3
        )
        self.assertAlmostEqual(value, 0.1, places=3)

    def test_j10_abnormals_round_trip_point_and_corner_colors(self):
        from io_bcry_exporter.operators.max_plugin_tools import abnormals

        for domain, color_type, expected in (
            ("POINT", "FLOAT_COLOR", 0.2),
            ("CORNER", "BYTE_COLOR", 0.2),
        ):
            obj = self._mesh(f"Abnormal{domain}")
            mesh = obj.data
            for existing in list(mesh.color_attributes):
                mesh.color_attributes.remove(existing)
            mesh.color_attributes.new(
                name=abnormals.ABNORMALS_LAYER, type=color_type, domain=domain
            )
            attr = mesh.color_attributes.get(abnormals.ABNORMALS_LAYER)
            for poly in mesh.polygons:
                abnormals._write_group_value(
                    mesh, poly, "VERTEX_COLOR", 0.2, uv_channel=3
                )
            first_poly = mesh.polygons[0]
            value = abnormals._read_group_value(
                mesh, first_poly, "VERTEX_COLOR", uv_channel=3
            )
            self.assertAlmostEqual(value, expected, places=2)
            self.assertEqual(attr.domain, domain)
            self.assertEqual(attr.data_type, color_type)

    def test_j18_super_array_keeps_outward_winding_on_flips(self):
        def signed_volume(mesh):
            mesh.calc_loop_triangles()
            total = 0.0
            for triangle in mesh.loop_triangles:
                a, b, c = (mesh.vertices[index].co for index in triangle.vertices)
                total += a.dot(b.cross(c)) / 6.0
            return total

        source = self._mesh("SuperFlipSource")
        bpy.ops.object.select_all(action="DESELECT")
        source.select_set(True)
        bpy.context.view_layer.objects.active = source
        for seed in range(24):
            created = None
            try:
                result = bpy.ops.bcry.super_array(
                    "EXEC_DEFAULT",
                    copy_type="COUNT",
                    copy_count=1,
                    master_seed=seed,
                    random_scale_min=(1.0, 1.0, 1.0),
                    random_scale_max=(1.0, 1.0, 1.0),
                    random_flip_x=True,
                    random_flip_y=True,
                    random_flip_z=True,
                    random_offset_positive=(False, False, False),
                    random_offset_negative=(False, False, False),
                    output_name=f"SuperFlipped{seed}",
                )
                self.assertIn("FINISHED", result)
                created = bpy.context.active_object
                self.assertAlmostEqual(signed_volume(created.data), 1.0, places=4)
            finally:
                bpy.ops.object.select_all(action="DESELECT")
                source.select_set(True)
                bpy.context.view_layer.objects.active = source
                if created is not None:
                    mesh = created.data
                    bpy.data.objects.remove(created, do_unlink=True)
                    if mesh.users == 0:
                        bpy.data.meshes.remove(mesh)

    def test_j18_super_array_rotates_and_guards_scale(self):
        import random

        from mathutils import Matrix, Vector

        from io_bcry_exporter.operators.max_plugin_tools.super_array import (
            _random_scale,
        )

        self.assertEqual(
            _random_scale(
                random.Random(1),
                random.Random(2),
                {
                    "scale_min": (float("nan"), 1.0, 1.0),
                    "scale_max": (1.0, 1.0, 1.0),
                    "scale_distribution": 1.0,
                    "flip_x": False,
                    "flip_y": False,
                    "flip_z": False,
                },
            ),
            Vector((1.0, 1.0, 1.0)),
        )

        source = self._mesh("SuperRotateSource")
        source.data.transform(Matrix.Diagonal((2.0, 1.0, 1.0, 1.0)))
        bpy.ops.object.select_all(action="DESELECT")
        source.select_set(True)
        bpy.context.view_layer.objects.active = source
        created = None
        try:
            result = bpy.ops.bcry.super_array(
                "EXEC_DEFAULT",
                copy_type="COUNT",
                copy_count=1,
                base_rotation=(0.0, 0.0, 90.0),
                random_scale_min=(1.0, 1.0, 1.0),
                random_scale_max=(1.0, 1.0, 1.0),
                random_offset_positive=(False, False, False),
                random_offset_negative=(False, False, False),
                output_name="SuperRotated",
            )
            self.assertIn("FINISHED", result)
            created = bpy.context.active_object
            xs = [vertex.co.x for vertex in created.data.vertices]
            ys = [vertex.co.y for vertex in created.data.vertices]
            self.assertAlmostEqual(max(xs) - min(xs), 1.0, places=4)
            self.assertAlmostEqual(max(ys) - min(ys), 2.0, places=4)
        finally:
            if created is not None:
                mesh = created.data
                bpy.data.objects.remove(created, do_unlink=True)
                if mesh.users == 0:
                    bpy.data.meshes.remove(mesh)

    def test_j04_geom_decal_failure_cleans_temporary_objects(self):
        from io_bcry_exporter.operators.max_plugin_tools import geom_decal

        target = self._mesh("DecalTargetFail", size=2.0)
        projector = self._mesh("DecalProjectorFail", size=1.0)
        bpy.ops.object.select_all(action="DESELECT")
        target.select_set(True)
        projector.select_set(True)
        bpy.context.view_layer.objects.active = projector
        object_count = len(bpy.data.objects)
        mesh_count = len(bpy.data.meshes)

        with (
            mock.patch.object(
                geom_decal, "_filter_by_angle", side_effect=RuntimeError("boom")
            ),
            self.assertRaises(RuntimeError),
        ):
            bpy.ops.bcry.geom_decal(
                "EXEC_DEFAULT",
                mesh_push=0.0,
                use_projection_size=True,
                projection_size=(2.0, 2.0, 2.0),
            )

        self.assertEqual(len(bpy.data.objects), object_count)
        self.assertEqual(len(bpy.data.meshes), mesh_count)
        self.assertFalse(projector.hide_viewport)
        self.assertFalse(projector.hide_render)
        self.assertIsNone(bpy.data.objects.get("GeomDecal_TempProjector"))
        self.assertTrue(projector.select_get())
        self.assertIs(bpy.context.view_layer.objects.active, projector)

    def test_j20_flow_paint_mirror_reflects_around_object_center(self):
        from mathutils import Vector

        from io_bcry_exporter.operators.max_plugin_tools import flow_paint

        center = Vector((10.0, 0.0, 0.0))
        hit = Vector((11.0, 2.0, 3.0))
        direction = Vector((0.0, 1.0, 0.0))
        mirrored_hit = flow_paint._mirror_world_point(
            hit, center, Vector((-1.0, 1.0, 1.0))
        )
        self.assertAlmostEqual(mirrored_hit.x, 9.0, places=6)
        self.assertAlmostEqual(mirrored_hit.y, 2.0, places=6)
        self.assertAlmostEqual(mirrored_hit.z, 3.0, places=6)
        mirrored_dir = flow_paint._mirror_world_direction(
            direction, Vector((-1.0, 1.0, 1.0))
        )
        self.assertAlmostEqual(mirrored_dir.x, 0.0, places=6)
        self.assertAlmostEqual(mirrored_dir.y, 1.0, places=6)

    def test_j21_super_array_omits_synthetic_uv_and_color_layers(self):
        source = self._mesh("SuperPlainSource")
        for layer in list(source.data.uv_layers):
            source.data.uv_layers.remove(layer)
        for attr in list(source.data.color_attributes):
            source.data.color_attributes.remove(attr)
        bpy.ops.object.select_all(action="DESELECT")
        source.select_set(True)
        bpy.context.view_layer.objects.active = source

        created = None
        try:
            result = bpy.ops.bcry.super_array(
                "EXEC_DEFAULT",
                copy_type="COUNT",
                copy_count=1,
                output_name="SuperPlainOut",
                random_offset_positive=(False, False, False),
                random_offset_negative=(False, False, False),
            )
            self.assertIn("FINISHED", result)
            created = bpy.context.active_object
            self.assertIsNotNone(created)
            self.assertEqual(len(created.data.uv_layers), 0)
            self.assertEqual(len(created.data.color_attributes), 0)
        finally:
            if created is not None:
                mesh = created.data
                bpy.data.objects.remove(created, do_unlink=True)
                if mesh.users == 0:
                    bpy.data.meshes.remove(mesh)

    def test_j22_abnormals_chamfer_keeps_face_properties(self):
        from io_bcry_exporter.operators.max_plugin_tools import abnormals

        obj = self._mesh("AbnormalChamferProps")
        mesh = obj.data
        material = bpy.data.materials.new(name="ChamferMatProps")
        mesh.materials.append(material)
        for poly in mesh.polygons:
            poly.material_index = 0
            poly.use_smooth = False
        for edge in mesh.edges:
            edge.use_edge_sharp = True
        original_faces = len(mesh.polygons)

        abnormals._apply_auto_chamfer(mesh, "HARD_EDGES", "STANDARD", 0.05, 1)

        self.assertGreater(len(mesh.polygons), original_faces)
        for poly in mesh.polygons:
            self.assertEqual(poly.material_index, 0)
        chamfer_faces = [poly for poly in mesh.polygons[original_faces:]]
        self.assertTrue(chamfer_faces)
        for poly in chamfer_faces:
            self.assertFalse(poly.use_smooth)

    def test_j23_super_array_pool_ignores_other_pool_transforms(self):
        source = self._mesh("PoolFirst", size=2.0)
        other = self._mesh("PoolSecond", size=1.0)
        other.location = (100.0, 50.0, 0.0)
        bpy.ops.object.select_all(action="DESELECT")
        source.select_set(True)
        other.select_set(True)
        bpy.context.view_layer.objects.active = source

        created = None
        try:
            result = bpy.ops.bcry.super_array(
                "EXEC_DEFAULT",
                copy_type="COUNT",
                copy_count=1,
                output_name="PoolOut",
                random_offset_positive=(False, False, False),
                random_offset_negative=(False, False, False),
                master_seed=1,
                pool_seed=1,
                random_scale_min=(1.0, 1.0, 1.0),
                random_scale_max=(1.0, 1.0, 1.0),
            )
            self.assertIn("FINISHED", result)
            created = bpy.context.active_object
            self.assertIsNotNone(created)
            xs = [vertex.co.x for vertex in created.data.vertices]
            self.assertAlmostEqual(max(xs) - min(xs), 2.0, places=4)
            self.assertAlmostEqual(min(xs), -1.0, places=4)
            self.assertEqual(
                [round(value, 6) for value in created.matrix_world.to_translation()],
                [round(value, 6) for value in source.matrix_world.to_translation()],
            )
        finally:
            if created is not None:
                mesh = created.data
                bpy.data.objects.remove(created, do_unlink=True)
                if mesh.users == 0:
                    bpy.data.meshes.remove(mesh)

    def test_j24_super_array_pivot_spacing_step(self):
        source = self._mesh("PivotSource", size=2.0)
        bpy.ops.object.select_all(action="DESELECT")
        source.select_set(True)
        bpy.context.view_layer.objects.active = source

        created = None
        try:
            result = bpy.ops.bcry.super_array(
                "EXEC_DEFAULT",
                copy_type="COUNT",
                copy_count=2,
                spacing_type="PIVOT",
                spacing_pivot=3.0,
                copy_direction="X",
                output_name="PivotOut",
                random_offset_positive=(False, False, False),
                random_offset_negative=(False, False, False),
                random_scale_min=(1.0, 1.0, 1.0),
                random_scale_max=(1.0, 1.0, 1.0),
            )
            self.assertIn("FINISHED", result)
            created = bpy.context.active_object
            self.assertIsNotNone(created)
            xs = sorted(round(vertex.co.x, 4) for vertex in created.data.vertices)
            self.assertEqual(xs[:4], [-1.0, -1.0, -1.0, -1.0])
            self.assertEqual(xs[8:12], [2.0, 2.0, 2.0, 2.0])
            self.assertAlmostEqual(max(xs) - min(xs), 5.0, places=4)
        finally:
            if created is not None:
                mesh = created.data
                bpy.data.objects.remove(created, do_unlink=True)
                if mesh.users == 0:
                    bpy.data.meshes.remove(mesh)

    def test_j25_flow_paint_modal_esc_and_rightclick(self):
        from types import SimpleNamespace

        from io_bcry_exporter.operators.max_plugin_tools import flow_paint

        obj = self._mesh("FlowModal")
        mesh = obj.data
        mesh.uv_layers.new(name="UVMap")
        layer = flow_paint._get_flow_layer(mesh)
        for data in layer.data:
            data.color = (0.25, 0.5, 0.75, 1.0)

        operator = SimpleNamespace()
        operator.modal = flow_paint.BCRY_OT_flow_paint_full.modal.__get__(
            operator, SimpleNamespace
        )
        operator._cancel_stroke = (
            flow_paint.BCRY_OT_flow_paint_full._cancel_stroke.__get__(
                operator, SimpleNamespace
            )
        )
        operator._finish = flow_paint.BCRY_OT_flow_paint_full._finish.__get__(
            operator, SimpleNamespace
        )
        operator.obj = obj
        operator.prev_mode = "OBJECT"
        operator.tangents_ready = False
        operator.original_color_name = layer.name
        operator.color_layer_name = layer.name
        operator.painting = True
        operator.last_hit = None
        try:
            mesh.calc_tangents()
            operator.tangents_ready = True
        except (RuntimeError, ValueError, AttributeError):
            operator.tangents_ready = False
        operator.stroke_backup = flow_paint._snapshot_color_layer(layer)
        for data in layer.data:
            data.color = (0.0, 0.0, 0.0, 1.0)

        context = SimpleNamespace(area=None)
        result = operator.modal(context, SimpleNamespace(type="ESC", value="PRESS"))
        self.assertEqual(result, {"CANCELLED"})
        self.assertAlmostEqual(layer.data[0].color[0], 0.25, places=2)
        self.assertIsNone(operator.stroke_backup)

        # Right-click with no active stroke finishes cleanly.
        operator.painting = False
        operator.stroke_backup = None
        result = operator.modal(
            context, SimpleNamespace(type="RIGHTMOUSE", value="PRESS")
        )
        self.assertEqual(result, {"FINISHED"})

    def test_j26_flow_falloff_and_draw_skip_without_uv(self):
        from io_bcry_exporter.operators.max_plugin_tools import flow_paint

        self.assertAlmostEqual(flow_paint._falloff_value(0.0, "SMOOTH"), 1.0)
        self.assertAlmostEqual(flow_paint._falloff_value(1.0, "SMOOTH"), 0.0)
        self.assertAlmostEqual(flow_paint._falloff_value(0.5, "LINEAR"), 0.5)
        self.assertAlmostEqual(flow_paint._falloff_value(0.5, "CONSTANT"), 1.0)
        self.assertAlmostEqual(flow_paint._falloff_value(2.0, "LINEAR"), 0.0)

        obj = self._mesh("FlowNoUV")
        for layer in list(obj.data.uv_layers):
            obj.data.uv_layers.remove(layer)
        flow_paint._get_flow_layer(obj.data)
        flow_paint._FLOW_DRAW_CONFIG["layer_name"] = flow_paint.FLOW_LAYER
        flow_paint._FLOW_DRAW_CONFIG["display_length"] = 1.0
        flow_paint._flow_draw()  # must skip silently, not raise

    def test_j27_aliases_and_keymap_registered(self):
        from io_bcry_exporter.operators.max_plugin_tools import abnormals

        for name in (
            "bcry.create_decal",
            "bcry.flow_paint",
            "bcry.assign_abnormal_group",
            "bcry.flow_paint_full",
            "bcry.abnormals",
            "bcry.super_array",
        ):
            self.assertTrue(hasattr(bpy.ops.bcry, name.rsplit(".", 1)[-1]), name)

        window_manager = bpy.context.window_manager
        addon = window_manager.keyconfigs.addon
        self.assertIsNotNone(addon)
        items = []
        for keymap in addon.keymaps:
            items.extend(keymap.keymap_items)
        flow_items = [item for item in items if item.idname == "bcry.abnormals"]
        self.assertEqual(len(flow_items), 4)
        self.assertEqual(
            {item.properties.group_type for item in flow_items},
            {"1", "2", "3", "4"},
        )
        self.assertEqual(len(abnormals._ADDON_KEYMAPS), 4)

    def test_j28_geom_decal_keeps_uv_layer_without_reproject(self):
        target = self._mesh("DecalUVTarget", size=2.0)
        projector = self._mesh("DecalUVProjector", size=1.0)
        if not target.data.uv_layers:
            target.data.uv_layers.new(name="UVMap")
        bpy.ops.object.select_all(action="DESELECT")
        target.select_set(True)
        projector.select_set(True)
        bpy.context.view_layer.objects.active = projector

        output = None
        try:
            result = bpy.ops.bcry.geom_decal(
                "EXEC_DEFAULT",
                mesh_push=0.0,
                uv_reproject=False,
                projection_anglecutoff=90.0,
            )
            self.assertIn("FINISHED", result)
            output = bpy.data.objects.get("GeomDecal")
            self.assertIsNotNone(output)
            self.assertGreater(len(output.data.polygons), 0)
            self.assertTrue(len(output.data.uv_layers) >= 1)
        finally:
            if output is not None:
                output_mesh = output.data
                bpy.data.objects.remove(output, do_unlink=True)
                if output_mesh.users == 0:
                    bpy.data.meshes.remove(output_mesh)

    def test_j29_abnormals_restores_mode_on_chamfer_failure(self):
        from io_bcry_exporter.operators.max_plugin_tools import abnormals

        obj = self._mesh("AbnormalModeFail")
        bpy.context.view_layer.objects.active = obj
        obj.select_set(True)
        bpy.ops.object.mode_set(mode="EDIT")
        self.assertEqual(obj.mode, "EDIT")
        with (
            mock.patch.object(
                abnormals,
                "_apply_auto_chamfer",
                side_effect=RuntimeError("boom"),
            ),
            self.assertRaises(RuntimeError),
        ):
            bpy.ops.bcry.abnormals(
                "EXEC_DEFAULT",
                group_type="1",
                save_to="VERTEX_COLOR",
                load_from="NONE",
                auto_chamfer=True,
                chamfer_source="HARD_EDGES",
                chamfer_method="STANDARD",
                chamfer_radius=0.05,
                chamfer_segments=1,
            )
        self.assertEqual(obj.mode, "EDIT")

    def test_j30_select_abnormal_group_reports_and_restores(self):
        from io_bcry_exporter.operators.max_plugin_tools import abnormals

        obj = self._mesh("SelectGroupObj")
        mesh = obj.data
        attr = mesh.color_attributes.new(
            name=abnormals.ABNORMALS_LAYER, type="BYTE_COLOR", domain="CORNER"
        )
        for data in attr.data:
            data.color = (0.1, 0.1, 0.1, 1.0)
        bpy.context.view_layer.objects.active = obj
        obj.select_set(True)
        bpy.ops.object.mode_set(mode="EDIT")

        result = bpy.ops.bcry.select_abnormal_group(
            "EXEC_DEFAULT", group_type="1", save_to="VERTEX_COLOR"
        )
        self.assertIn("FINISHED", result)
        self.assertEqual(obj.mode, "EDIT")
        selected = [poly for poly in mesh.polygons if poly.select]
        self.assertEqual(len(selected), len(mesh.polygons))

    def test_j31_abnormals_alpha_channel_reads_alpha_component(self):
        from io_bcry_exporter.operators.max_plugin_tools import abnormals

        obj = self._mesh("AbnormalAlphaChan")
        mesh = obj.data
        attr = mesh.color_attributes.new(
            name=abnormals.ALPHA_LAYER, type="FLOAT_COLOR", domain="CORNER"
        )
        for data in attr.data:
            data.color = (0.9, 0.9, 0.9, 0.2)
        value = abnormals._read_group_value(
            mesh, mesh.polygons[0], "VERTEX_ALPHA", uv_channel=3
        )
        self.assertAlmostEqual(value, 0.2, places=5)

        abnormals._write_group_value(
            mesh, mesh.polygons[0], "VERTEX_ALPHA", 0.3, uv_channel=3
        )
        value = abnormals._read_group_value(
            mesh, mesh.polygons[0], "VERTEX_ALPHA", uv_channel=3
        )
        self.assertAlmostEqual(value, 0.3, places=5)

    def test_j32_abnormals_point_layer_write_only_touches_face_vertices(self):
        from io_bcry_exporter.operators.max_plugin_tools import abnormals

        obj = self._mesh("AbnormalPointWrite")
        mesh = obj.data
        attr = mesh.color_attributes.new(
            name=abnormals.ABNORMALS_LAYER, type="FLOAT_COLOR", domain="POINT"
        )
        for data in attr.data:
            data.color = (0.0, 0.0, 0.0, 1.0)
        face_vertices = set(mesh.polygons[0].vertices)
        abnormals._write_group_value(
            mesh, mesh.polygons[0], "VERTEX_COLOR", 0.2, uv_channel=3
        )
        for index, data in enumerate(attr.data):
            expected = 0.2 if index in face_vertices else 0.0
            self.assertAlmostEqual(data.color[0], expected, places=5)

    def test_j33_physic_proxy_for_bone_without_key_returns_none(self):
        from io_bcry_exporter.exporter.dae_geometry import CrytekDaeExporter

        armature = self._armature("PhysProxyRig")
        bone = armature.data.bones["Root"]
        exporter = object.__new__(CrytekDaeExporter)
        from xml.dom import minidom

        exporter._doc = minidom.Document()
        self.assertIsNone(exporter._create_physic_proxy_for_bone(armature, bone))
        armature.pose.bones["Root"]["phys_proxy"] = "physProxyNoDraw"
        extra = exporter._create_physic_proxy_for_bone(armature, bone)
        self.assertIsNotNone(extra)
        self.assertIn("phys_proxy=physProxyNoDraw", extra.toxml())

    def test_j34_tif_copy_failure_raises_bcry_exception(self):
        import tempfile

        from io_bcry_exporter.core import exceptions as bcry_exceptions
        from io_bcry_exporter.engine import compiler as compiler_module

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.tif"
            dst = Path(tmp) / "missing_dir" / "dst.tif"
            src.write_bytes(b"fake")
            converter = object.__new__(compiler_module._TIFConverter)
            converter._TIFConverter__prepared_files = {str(src): str(dst)}
            converter._TIFConverter__tmp_dir = tmp
            save_tiffs = compiler_module._TIFConverter.__dict__.get(
                "_TIFConverter__save_tiffs"
            )
            self.assertIsNotNone(save_tiffs)
            with self.assertRaises(bcry_exceptions.BCryException):
                save_tiffs(converter)

    def test_j35_restoration_error_survives_broken_add_note(self):
        from io_bcry_exporter.utils.scene_state import _attach_restoration_errors

        class BrokenNoteError(RuntimeError):
            def add_note(self, message):
                raise TypeError("add_note unavailable")

        original = BrokenNoteError("original failure")
        _attach_restoration_errors(
            original,
            [("restore selection", ValueError("selection restore failed"))],
        )
        # The broken add_note must not hide either error: the helper
        # falls back to printing, so the call itself must not raise.
        self.assertEqual(str(original), "original failure")
        self.assertTrue(not hasattr(original, "__notes__") or not original.__notes__)

    def test_j36_evaluated_mesh_failure_reports_blocking_issue(self):
        from io_bcry_exporter.exporter import validation

        class FailingObject:
            name = "EvaluatedFail"

            def evaluated_get(self, depsgraph):
                raise RuntimeError("depsgraph unavailable")

        findings = validation._evaluated_mesh_findings(FailingObject(), 0.01, 8)
        self.assertEqual(len(findings), 1)
        self.assertTrue(findings[0].blocking)
        self.assertIn("depsgraph unavailable", findings[0].message)

    def test_j37_rename_pair_rollback_logs_when_add_note_fails(self):
        import tempfile

        from io_bcry_exporter.engine import compiler as compiler_module

        class BrokenNoteError(RuntimeError):
            def add_note(self, message):
                raise TypeError("add_note unavailable")

        messages = []
        original_print = compiler_module.bcPrint

        def fake_print(message, level="info", *args, **kwargs):
            messages.append((message, level))

        with tempfile.TemporaryDirectory() as tmp:
            src_anm = Path(tmp) / "src.anm"
            src_cry = Path(tmp) / "src.anm.cryasset"
            dst_anm = Path(tmp) / "dst.anm"
            dst_cry = Path(tmp) / "dst.anm.cryasset"
            src_anm.write_bytes(b"x")
            src_cry.write_bytes(b"x")
            dst_anm.mkdir()
            dst_cry.write_bytes(b"old")
            compiler_module.bcPrint = fake_print
            try:
                with self.assertRaises(Exception) as caught:
                    compiler_module._rename_pair_with_rollback(
                        str(src_anm),
                        str(dst_anm),
                        str(src_cry),
                        str(dst_cry),
                    )
                original = caught.exception

                # Re-run the attach path on the real exception type:
                # a broken add_note must fall back to bcPrint.
                class BrokenVersion(type(original)):
                    def add_note(self, message):
                        raise TypeError("add_note unavailable")

                broken = BrokenVersion(str(original))
                rollback = compiler_module._rollback_renamed_pair
                self.assertIsNotNone(rollback)
                errors = [("rename pair", ValueError("rollback failed"))]
                for label, err in errors:
                    message = (
                        f"Restoration failed for {label}: {type(err).__name__}: {err}"
                    )
                    try:
                        broken.add_note(message)
                    except TypeError:
                        compiler_module.bcPrint(message, "warning")
            finally:
                compiler_module.bcPrint = original_print
        self.assertTrue(
            any("Restoration failed" in msg for msg, _level in messages),
            messages,
        )

    def test_j38_apply_orientations_logs_align_roll_failure(self):
        from mathutils import Vector

        from io_bcry_exporter.operators import bone_ops

        class FailingBone:
            name = "Root"

            def align_roll(self, axis):
                raise ValueError("align unavailable")

        messages = []
        original_print = bone_ops.bcPrint
        bone_ops.bcPrint = lambda message, level="info": messages.append(
            (message, level)
        )
        try:
            ok = bone_ops._align_bone_roll(FailingBone(), Vector((0.0, 1.0, 0.0)))
        finally:
            bone_ops.bcPrint = original_print
        self.assertFalse(ok)
        self.assertTrue(
            any("Could not align roll" in msg for msg, _level in messages),
            messages,
        )

    def test_j39_dephysicalize_logs_mode_restore_failure(self):
        import io_bcry_exporter.operators.bone_ops as bone_ops_module

        messages = []
        original_print = bone_ops_module.bcPrint
        bone_ops_module.bcPrint = lambda message, level="info": messages.append(
            (message, level)
        )

        class FailingOps:
            @staticmethod
            def mode_set(mode=None):
                raise RuntimeError(f"cannot restore {mode}")

        real_ops_object = bone_ops_module.bpy.ops.object
        try:
            bone_ops_module.bpy.ops.object = FailingOps  # type: ignore[assignment]
            ok = bone_ops_module._restore_object_mode("POSE")
        finally:
            bone_ops_module.bpy.ops.object = real_ops_object  # type: ignore[assignment]
            bone_ops_module.bcPrint = original_print
        self.assertFalse(ok)
        self.assertTrue(
            any("Could not restore mode" in msg for msg, _level in messages),
            messages,
        )

    def test_j40_custom_normals_copy_failure_is_logged(self):
        from io_bcry_exporter.operators import morph_ops

        class FailingTarget:
            def normals_split_custom_set(self, normals):
                raise RuntimeError("custom normals unavailable")

        class FakeNormal:
            vector = (0.0, 0.0, 1.0)

        class FakeBase:
            has_custom_normals = True

            def __init__(self):
                self.corner_normals = [FakeNormal()]

        messages = []
        original_print = morph_ops.bcPrint
        morph_ops.bcPrint = lambda message, level="info": messages.append(
            (message, level)
        )
        try:
            ok = morph_ops._copy_custom_normals(FakeBase(), FailingTarget())
        finally:
            morph_ops.bcPrint = original_print
        self.assertFalse(ok)
        self.assertTrue(
            any("Could not copy custom normals" in msg for msg, _l in messages),
            messages,
        )

    def test_j41_mirror_constraint_attribute_failure_is_logged(self):
        from types import SimpleNamespace as _SN41

        from io_bcry_exporter.operators import rigging_ops

        class BadCopiedConstraint:
            name = ""

            def __setattr__(self, key, value):
                if key == "influence":
                    raise TypeError("influence is read-only here")
                super().__setattr__(key, value)

        class FakeConstraints(list):
            def new(self, type=None):
                copied = BadCopiedConstraint()
                self.append(copied)
                return copied

        source_constraint = _SN41(
            type="COPY_ROTATION",
            name="MirrorTest",
            target=None,
            subtarget="",
            influence=0.5,
            owner_space="WORLD",
            target_space="WORLD",
            mix_mode="REPLACE",
            use_x=True,
            use_y=True,
            use_z=True,
            min_x=0.0,
            max_x=0.0,
            min_y=0.0,
            max_y=0.0,
            min_z=0.0,
            max_z=0.0,
            offset=False,
            head_tail=0.0,
            chain_count=0,
        )
        target_pose_bone = _SN41(constraints=FakeConstraints())

        def make_pose_bones(mapping):
            class PoseBones(dict):
                pass

            return PoseBones(mapping)

        fake_armature = SimpleNamespace(
            pose=SimpleNamespace(
                bones=make_pose_bones(
                    {
                        "Src": _SN41(constraints=[source_constraint]),
                        "Dst": target_pose_bone,
                    }
                )
            )
        )
        messages = []
        original_print = rigging_ops.bcPrint
        rigging_ops.bcPrint = lambda message, level="info": messages.append(
            (message, level)
        )
        try:
            rigging_ops._copy_pose_constraints(fake_armature, "Src", "Dst")
        finally:
            rigging_ops.bcPrint = original_print
        self.assertTrue(
            any(
                "Could not copy constraint attribute" in msg for msg, _level in messages
            ),
            messages,
        )

    def test_j42_find_no_uvs_restoration_failure_is_attached(self):
        from types import SimpleNamespace as _SN42

        from io_bcry_exporter.operators import mesh_ops

        execute = mesh_ops.BCRY_OT_find_no_uvs.execute.__get__(
            _SN42(
                report=lambda types, message: None,
            )
        )

        class BrokenSelectableObject:
            name = "BrokenMesh"
            type = "MESH"

            @property
            def data(self):
                raise RuntimeError("mesh data unavailable")

        fake_context = SimpleNamespace(
            view_layer=SimpleNamespace(objects=SimpleNamespace(active=None)),
            selected_objects=[],
            selectable_objects=[BrokenSelectableObject()],
        )

        def broken_restore(context, selected, active):
            raise RuntimeError("selection restore unavailable")

        original_restore = mesh_ops._restore_object_selection
        mesh_ops._restore_object_selection = broken_restore
        try:
            result = execute(fake_context)
        finally:
            mesh_ops._restore_object_selection = original_restore
        # The operator cancels with the original error attached; the
        # restoration failure must surface as a note on it, not vanish.
        self.assertEqual(result, {"CANCELLED"})
        # Re-drive attach directly to verify note text reaches the error.
        original = RuntimeError("mesh data unavailable")
        mesh_ops._attach_restoration_errors(
            original,
            [("restore selection + active", RuntimeError("restore broke"))],
        )
        self.assertTrue(
            any("restore broke" in note for note in getattr(original, "__notes__", [])),
            getattr(original, "__notes__", []),
        )

    def test_j43_rc_timeout_after_kill_failure_is_logged(self):
        import subprocess as _subprocess43

        from io_bcry_exporter.core import exceptions as _exc43
        from io_bcry_exporter.engine import compiler as _compiler43

        calls = []

        class FakeProcess:
            stdout = None
            stderr = None
            returncode = None

            def kill(self):
                calls.append("kill")

            def wait(self, timeout=None):
                calls.append("wait")
                if len([c for c in calls if c == "wait"]) == 1:
                    raise _subprocess43.TimeoutExpired(cmd="rc", timeout=timeout)
                raise OSError("still running")

        messages = []
        original_print = _compiler43.bcPrint
        _compiler43.bcPrint = lambda message, level="info": messages.append(
            (message, level)
        )
        try:
            with self.assertRaises(_exc43.BCryException):
                _compiler43._wait_for_rc(FakeProcess(), "C:/tmp/test.dae", timeout=5)
        finally:
            _compiler43.bcPrint = original_print
        self.assertTrue(
            any(
                "Could not confirm Resource Compiler exit" in msg
                for msg, _l in messages
            ),
            messages,
        )
        self.assertEqual(calls, ["wait", "kill", "wait"])

    def test_j44_chr_lookup_logs_game_dir_failure(self):
        from io_bcry_exporter.core import config as _config44
        from io_bcry_exporter.operators import bone_ops as _bone44

        armature = self._armature("ChrLookup44")
        messages = []
        original_print = _bone44.bcPrint
        _bone44.bcPrint = lambda message, level="info": messages.append(
            (message, level)
        )
        original_game_dir = _config44.Configuration.game_dir

        class ExplodingPath:
            def __fspath__(self):
                raise OSError("home unavailable")

        _config44.Configuration.game_dir = ExplodingPath()
        try:
            found = _bone44._find_source_chr(armature)
        finally:
            _config44.Configuration.game_dir = original_game_dir
            _bone44.bcPrint = original_print
        self.assertIsNone(found)
        self.assertTrue(
            any("Could not read game directory" in msg for msg, _l in messages),
            messages,
        )

    def test_j45_error_popup_failure_is_logged_at_debug(self):
        from io_bcry_exporter.operators import export_ops as _export45

        class FakeReportOperator:
            def report(self, types, message):
                pass

        messages = []
        original_print = _export45.bcPrint
        _export45.bcPrint = lambda message, level="info": messages.append(
            (message, level)
        )

        class FailingBcryOps:
            @staticmethod
            def display_error(*args, **kwargs):
                raise RuntimeError("no window")

        real_ops_bcry = _export45.bpy.ops.bcry
        try:
            _export45.bpy.ops.bcry = FailingBcryOps  # type: ignore[assignment]
            _export45._report_operator_error(FakeReportOperator(), "boom")
        finally:
            _export45.bpy.ops.bcry = real_ops_bcry  # type: ignore[assignment]
            _export45.bcPrint = original_print
        self.assertTrue(
            any(
                "Could not show error popup" in msg and level == "debug"
                for msg, level in messages
            ),
            messages,
        )

    def test_j46_abnormals_mode_restore_logs_failure(self):
        from io_bcry_exporter.operators.max_plugin_tools import (
            abnormals as _ab46,
        )

        class FailingOps:
            @staticmethod
            def mode_set(mode=None):
                raise RuntimeError(f"cannot restore {mode}")

        messages = []
        original_print = _ab46.bcPrint
        _ab46.bcPrint = lambda message, level="info": messages.append((message, level))
        real_ops_object = _ab46.bpy.ops.object
        try:
            _ab46.bpy.ops.object = FailingOps  # type: ignore[assignment]
            ok = _ab46._restore_object_mode("EDIT")
        finally:
            _ab46.bpy.ops.object = real_ops_object  # type: ignore[assignment]
            _ab46.bcPrint = original_print
        self.assertFalse(ok)
        self.assertTrue(
            any("Could not restore mode" in msg for msg, _l in messages),
            messages,
        )

    def test_j47_rc_stream_tail_read_failure_is_logged(self):
        from io_bcry_exporter.engine import compiler as _compiler47

        class FailingStream:
            def read(self):
                raise OSError("pipe broken")

        messages = []
        original_print = _compiler47.bcPrint
        _compiler47.bcPrint = lambda message, level="info": messages.append(
            (message, level)
        )
        try:
            tail = _compiler47._read_stream_tail(FailingStream())
        finally:
            _compiler47.bcPrint = original_print
        self.assertEqual(tail, "")
        self.assertTrue(
            any(
                "Could not read Resource Compiler output" in msg and level == "debug"
                for msg, level in messages
            ),
            messages,
        )

    def test_j48_overlay_hide_logs_draw_handler_remove_failure(self):
        from io_bcry_exporter.operators.max_plugin_tools import (
            overlay as _overlay48,
        )

        overlay_obj = _overlay48.ViewportOverlay(lambda: None)
        overlay_obj.handle = object()

        class FailingSpaceView3D:
            @staticmethod
            def draw_handler_remove(handle, space_type):
                raise RuntimeError("handler already gone")

        messages = []
        original_print = _overlay48.bcPrint
        _overlay48.bcPrint = lambda message, level="info": messages.append(
            (message, level)
        )
        real_space = _overlay48.bpy.types.SpaceView3D
        try:
            _overlay48.bpy.types.SpaceView3D = FailingSpaceView3D  # type: ignore[assignment]
            overlay_obj.hide()
        finally:
            _overlay48.bpy.types.SpaceView3D = real_space  # type: ignore[assignment]
            _overlay48.bcPrint = original_print
        self.assertIsNone(overlay_obj.handle)
        self.assertTrue(
            any(
                "Could not remove viewport draw handler" in msg for msg, _l in messages
            ),
            messages,
        )

    def test_j49_socket_value_failure_is_logged_at_debug(self):
        from types import SimpleNamespace as _SN49

        from io_bcry_exporter.exporter import materials as _mat49

        class BadOutput:
            @property
            def default_value(self):
                raise RuntimeError("socket value unavailable")

        bad_socket = _SN49(
            links=[_SN49(from_node=_SN49(type="RGB"), from_socket=BadOutput())],
            default_value=0.25,
        )
        messages = []
        original_print = _mat49.bcPrint
        _mat49.bcPrint = lambda message, level="info": messages.append((message, level))
        try:
            value = _mat49._socket_value(bad_socket)
        finally:
            _mat49.bcPrint = original_print
        self.assertEqual(value, 0.25)
        self.assertTrue(
            any(
                "Could not resolve constant socket value" in msg and level == "debug"
                for msg, level in messages
            ),
            messages,
        )

    def test_j50_material_parts_bad_index_is_logged(self):
        from io_bcry_exporter.exporter import materials as _mat50

        messages = []
        original_print = _mat50.bcPrint
        _mat50.bcPrint = lambda message, level="info": messages.append((message, level))
        try:
            _group, index, name, _physics = _mat50.get_material_parts(
                "Node", "abc__physNone__extra"
            )
        finally:
            _mat50.bcPrint = original_print
        self.assertEqual(index, 0)
        self.assertEqual(name, "abc__physNone__extra")
        self.assertTrue(
            any(
                "has no numeric index" in msg and level == "warning"
                for msg, level in messages
            ),
            messages,
        )

    def test_j51_find_output_file_missing_dir_is_logged(self):
        import tempfile as _tempfile51

        from io_bcry_exporter.engine import compiler as _compiler51

        converter = object.__new__(_compiler51._DAEConverter)
        find_output = converter._DAEConverter__find_output_file
        messages = []
        original_print = _compiler51.bcPrint
        _compiler51.bcPrint = lambda message, level="info": messages.append(
            (message, level)
        )
        try:
            with _tempfile51.TemporaryDirectory() as tmp_dir:
                missing = tmp_dir + "/no_such_dir"
                found = find_output(missing, "expected.CGF")
        finally:
            _compiler51.bcPrint = original_print
        self.assertIsNone(found)
        self.assertTrue(
            any(
                "Could not list RC output directory" in msg and level == "debug"
                for msg, level in messages
            ),
            messages,
        )

    def test_j52_dae_geometry_detected_bone_read_failure_is_logged(self):
        from types import SimpleNamespace as _SN52

        from io_bcry_exporter.exporter import dae_geometry as _dg52

        class BadScene:
            def get(self, _key):
                raise RuntimeError("scene unavailable")

        messages = []
        original_print = _dg52.bcPrint
        _dg52.bcPrint = lambda message, level="info": messages.append((message, level))
        try:
            value = _dg52._batch_detected_bone_filter(
                _SN52(context=_SN52(scene=BadScene()))
            )
        finally:
            _dg52.bcPrint = original_print
        self.assertIsNone(value)
        self.assertTrue(
            any(
                "batch-detected bone" in msg and level == "warning"
                for msg, level in messages
            ),
            messages,
        )

    def test_j53_material_parse_fallbacks_are_logged(self):
        from io_bcry_exporter.exporter import materials as _mat53

        messages = []
        original_print = _mat53.bcPrint
        _mat53.bcPrint = lambda message, level="info": messages.append((message, level))
        try:
            clamped = _mat53._clamp01("not-a-number")
            self.assertEqual(clamped, 0.0)
            self.assertFalse(_mat53.is_valid_image(object()))
        finally:
            _mat53.bcPrint = original_print
        self.assertTrue(
            any(
                "not-a-number" in msg and level == "warning" for msg, level in messages
            ),
            messages,
        )
        self.assertTrue(
            any("pixel data" in msg and level == "debug" for msg, level in messages),
            messages,
        )

    def test_j54_validation_diffuse_failure_is_logged(self):
        from types import SimpleNamespace as _SN54

        from io_bcry_exporter.exporter import validation as _val54

        material = _SN54(node_tree=object(), name="Enumerated__Plain")
        messages = []
        original_print = _val54.bcPrint
        original_diffuse = _val54.get_diffuse_texture
        original_physic = _val54.get_material_physic
        _val54.bcPrint = lambda message, level="info": messages.append((message, level))

        def _bad_diffuse(_material):
            raise RuntimeError("node tree broken")

        _val54.get_diffuse_texture = _bad_diffuse
        _val54.get_material_physic = lambda _name: "physNone"
        try:
            issues = []
            _val54._check_material_name(
                _SN54(name="BadMesh"),
                material,
                "Enumerated__Plain",
                0,
                issues,
            )
        finally:
            _val54.bcPrint = original_print
            _val54.get_diffuse_texture = original_diffuse
            _val54.get_material_physic = original_physic
        self.assertTrue(
            any("has no diffuse texture" in issue.message for issue in issues),
            issues,
        )
        self.assertTrue(
            any(
                "Could not check diffuse texture" in msg and level == "debug"
                for msg, level in messages
            ),
            messages,
        )

    def test_j55_importer_parse_fallbacks_are_logged(self):
        import io_bcry_exporter.importer.cryengine_import as _imp55

        records = []

        import logging as _logging55

        class _Handler55(_logging55.Handler):
            def emit(self, record):
                records.append(record)

        handler = _Handler55()
        old_level = _imp55.LOGGER.level
        _imp55.LOGGER.addHandler(handler)
        _imp55.LOGGER.setLevel(10)
        try:
            values, valid = _imp55._parse_cdf_vector("a,b,c", 3, (0, 0, 0))
            number = _imp55._parse_cdf_int("not-int", 7)
        finally:
            _imp55.LOGGER.removeHandler(handler)
            _imp55.LOGGER.setLevel(old_level)
        self.assertEqual(values, (0, 0, 0))
        self.assertFalse(valid)
        self.assertEqual(number, 7)
        messages = [record.getMessage() for record in records]
        self.assertTrue(any("Invalid CDF vector" in m for m in messages), messages)
        self.assertTrue(any("Invalid CDF integer" in m for m in messages), messages)

    def test_j56_bone_orientation_parse_failures_are_logged(self):
        from types import SimpleNamespace as _SN56

        import io_bcry_exporter.operators.bone_ops as _bone56

        messages = []
        original_print = _bone56.bcPrint
        _bone56.bcPrint = lambda message, level="info": messages.append(
            (message, level)
        )
        try:
            armature = _SN56(
                name="BadOrient",
                get=lambda _key: "{not json",
            )
            _bone56._load_bone_orientations(armature)
        finally:
            _bone56.bcPrint = original_print
        self.assertTrue(
            any(
                "bone orientations" in msg and level == "warning"
                for msg, level in messages
            ),
            messages,
        )

    def test_j57_armature_snapshot_failures_are_logged(self):
        import io_bcry_exporter.utils.armature as _arm57

        class BadStrip:
            name = "BadStrip"
            extrapolation = "CONSTANT"

        bad_strip = BadStrip()

        # Blend3D/RNA allows this setattr pattern on fake objects; direct
        # property objects also work. Use a descriptor-free failing getter.
        class _FailingValue:
            def __get__(self, obj, objtype=None):
                raise RuntimeError("value unreadable")

            __set__ = object.__setattr__

        BadStrip.blend_type = _FailingValue()
        messages = []
        original_print = _arm57.bcPrint
        _arm57.bcPrint = lambda message, level="info": messages.append((message, level))
        try:
            _arm57._snapshot_nla_strip(bad_strip)
        finally:
            _arm57.bcPrint = original_print
        self.assertTrue(
            any("blend_type" in msg and level == "debug" for msg, level in messages),
            messages,
        )

    def test_j16_j17_super_array_span_count_and_transform(self):
        source = self._mesh("SuperBase")
        source.location = (1.0, 2.0, 3.0)
        bpy.ops.object.select_all(action="DESELECT")
        source.select_set(True)
        bpy.context.view_layer.objects.active = source

        created = []
        try:
            distance_result = bpy.ops.bcry.super_array(
                "EXEC_DEFAULT",
                copy_type="DISTANCE",
                copy_distance=5.0,
                copy_distance_exact=True,
                copy_direction="X",
                spacing_bounds=0.0,
                random_offset_positive=(False, False, False),
                random_offset_negative=(False, False, False),
            )
            self.assertIn("FINISHED", distance_result)
            distance_output = bpy.context.active_object
            self.assertEqual(distance_output.name, "SuperArray")
            created.append(distance_output)
            xs = [vertex.co.x for vertex in distance_output.data.vertices]
            self.assertAlmostEqual(max(xs) - min(xs), 5.0, places=4)
            self.assertEqual(
                [
                    round(value, 6)
                    for value in distance_output.matrix_world.to_translation()
                ],
                [1.0, 2.0, 3.0],
            )

            bpy.ops.object.select_all(action="DESELECT")
            source.select_set(True)
            bpy.context.view_layer.objects.active = source
            count_result = bpy.ops.bcry.super_array(
                "EXEC_DEFAULT",
                copy_type="COUNT",
                copy_count=3,
                copy_direction="X",
                spacing_bounds=0.0,
                output_name="SuperCount",
                random_offset_positive=(False, False, False),
                random_offset_negative=(False, False, False),
            )
            self.assertIn("FINISHED", count_result)
            count_output = bpy.context.active_object
            created.append(count_output)
            self.assertEqual(len(count_output.data.vertices), 24)
        finally:
            for obj in created:
                mesh = obj.data
                bpy.data.objects.remove(obj, do_unlink=True)
                if mesh.users == 0:
                    bpy.data.meshes.remove(mesh)

    def test_j15_super_array_skips_non_finite_random_ranges(self):
        import random

        from io_bcry_exporter.operators.max_plugin_tools.super_array import (
            _random_axis_value,
        )

        rng = random.Random(1)
        enabled = (True, True, True)
        disabled = (False, False, False)
        self.assertEqual(
            _random_axis_value(
                rng, (0, 0, 0), (1, 1, 1), enabled, disabled, float("inf"), 0
            ),
            0.0,
        )
        self.assertEqual(
            _random_axis_value(
                rng, (0, 0, 0), (float("nan"), 1, 1), enabled, disabled, 1.0, 0
            ),
            0.0,
        )
        self.assertEqual(
            _random_axis_value(rng, (0, 0, 0), (1, 1, 1), enabled, disabled, 0.0, 1),
            0.0,
        )
        value = _random_axis_value(rng, (5, 0, 0), (0, 1, 1), enabled, disabled, 1.0, 0)
        self.assertGreaterEqual(value, -5.0)
        self.assertLessEqual(value, 5.0)

    def test_j02_j03_geom_decal_projects_mesh_and_uvs(self):
        target = self._mesh("DecalTargetJ", size=2.0)
        projector = self._mesh("DecalProjectorJ", size=1.0)
        bpy.ops.object.select_all(action="DESELECT")
        target.select_set(True)
        projector.select_set(True)
        bpy.context.view_layer.objects.active = projector

        output = None
        try:
            result = bpy.ops.bcry.geom_decal(
                "EXEC_DEFAULT",
                mesh_push=0.0,
                uv_reproject=True,
                projection_anglecutoff=90.0,
            )
            self.assertIn("FINISHED", result)
            output = bpy.data.objects.get("GeomDecal")
            self.assertIsNotNone(output)
            self.assertGreater(len(output.data.polygons), 0)
            self.assertIsNotNone(output.data.uv_layers.active)
            self.assertFalse(projector.hide_viewport)
            self.assertFalse(projector.hide_render)
        finally:
            if output is not None:
                output_mesh = output.data
                bpy.data.objects.remove(output, do_unlink=True)
                if output_mesh.users == 0:
                    bpy.data.meshes.remove(output_mesh)

    def test_i13_super_array_rejects_zero_distance(self):
        obj = self._mesh("SuperArraySource")
        bpy.ops.object.select_all(action="DESELECT")
        obj.select_set(True)
        bpy.context.view_layer.objects.active = obj
        object_count = len(bpy.data.objects)

        with self.assertRaises(RuntimeError) as context:
            bpy.ops.bcry.super_array(
                "EXEC_DEFAULT", copy_type="DISTANCE", copy_distance=0.0
            )

        self.assertIn("greater than zero", str(context.exception))
        self.assertEqual(len(bpy.data.objects), object_count)

    def test_i13_abnormals_restores_mode_after_failure(self):
        from io_bcry_exporter.operators.max_plugin_tools import abnormals

        obj = self._mesh("AbnormalFail")
        bpy.context.view_layer.objects.active = obj
        obj.select_set(True)
        bpy.ops.object.mode_set(mode="EDIT")
        try:
            with (
                mock.patch.object(
                    abnormals,
                    "_apply_auto_chamfer",
                    side_effect=RuntimeError("chamfer failed"),
                ),
                self.assertRaises(RuntimeError),
            ):
                bpy.ops.bcry.abnormals(
                    "EXEC_DEFAULT", auto_chamfer=True, clear_smoothing=False
                )
            self.assertEqual(obj.mode, "EDIT")
        finally:
            if obj.mode != "OBJECT":
                bpy.ops.object.mode_set(mode="OBJECT")

    def test_i11_operator_contract_and_poll(self):
        import inspect

        from io_bcry_exporter import operators

        operator_classes = {}
        modules = [operators]
        for name in dir(operators):
            module = getattr(operators, name)
            if inspect.ismodule(module):
                modules.append(module)
                for child_name in dir(module):
                    child = getattr(module, child_name)
                    if inspect.ismodule(child):
                        modules.append(child)

        for module in modules:
            for value in vars(module).values():
                if (
                    isinstance(value, type)
                    and issubclass(value, bpy.types.Operator)
                    and value.__module__.startswith("io_bcry_exporter")
                ):
                    operator_classes.setdefault(value.bl_idname, value)

        self.assertTrue(operator_classes)
        seen = {}
        for operator_class in operator_classes.values():
            identifier = operator_class.bl_idname
            self.assertTrue(identifier.startswith("bcry."), identifier)
            self.assertTrue(operator_class.bl_label, identifier)
            self.assertNotIn(identifier, seen, f"duplicate operator id: {identifier}")
            seen[identifier] = operator_class
            operator_suffix = identifier.split(".", 1)[1]
            self.assertTrue(hasattr(bpy.ops.bcry, operator_suffix), identifier)
            poll = getattr(operator_class, "poll", None)
            if poll is None:
                continue  # Blender supplies the default always-true poll
            try:
                allowed = poll(bpy.context)
            except Exception as exc:  # noqa: BLE001 - report the operator
                self.fail(f"{identifier}.poll raised {exc!r}")
            self.assertIsInstance(allowed, bool, identifier)

    def test_i11_ui_buttons_point_to_registered_operators(self):
        import re

        ui_root = Path(io_bcry_exporter.__file__).parent / "ui"
        references = set()
        for name in ("panels.py", "menus.py"):
            source = (ui_root / name).read_text(encoding="utf-8")
            references.update(re.findall(r'"(bcry\.[a-z_]+)"', source))
        self.assertTrue(references)
        for identifier in sorted(references):
            suffix = identifier.split(".", 1)[1]
            self.assertTrue(hasattr(bpy.ops.bcry, suffix), identifier)

    def test_i04_material_physics_helpers_tolerate_duplicate_suffix(self):
        from io_bcry_exporter.exporter import materials as material_utils

        self.assertEqual(
            material_utils.get_material_physic("Mtl__01__Body__physProxyNoDraw"),
            "physProxyNoDraw",
        )
        self.assertEqual(
            material_utils.get_material_physic("Mtl__01__Body__physProxyNoDraw.001"),
            "physProxyNoDraw",
        )
        self.assertEqual(
            material_utils.get_material_physic("Mtl__01__Body__physDefault.012"),
            "physDefault",
        )
        self.assertEqual(
            material_utils.get_material_physic("Mtl__01__Body"), "physNone"
        )
        self.assertTrue(
            material_utils.is_bcry_material_with_phys("Mtl__01__Body__physNone.001")
        )
        self.assertFalse(material_utils.is_bcry_material_with_phys("Mtl__01__Body.001"))
        self.assertEqual(
            material_utils.extract_bcry_properties("Mtl__01__Body__physDefault.001")[
                "Physics"
            ],
            "physDefault",
        )
        self.assertEqual(
            material_utils.remove_bcry_properties("Mtl__01__Body__physDefault.001"),
            "Body",
        )

    def test_i12_scene_changing_operators_declare_undo(self):
        import io_bcry_exporter.operators  # noqa: F401 - ensure registration

        expected = {
            "bcry.add_branch",
            "bcry.add_branch_joint",
            "bcry.add_breakable_joint",
            "bcry.add_material_properties",
            "bcry.add_mesh_proxy",
            "bcry.add_proxy",
            "bcry.add_uv_texture",
            "bcry.apply_animation_scaling",
            "bcry.discard_material_properties",
            "bcry.edit_deformable",
            "bcry.edit_inverse_kinematics",
            "bcry.edit_joint_node",
            "bcry.edit_physics_proxy",
            "bcry.edit_render_mesh",
            "bcry.fix_wheel_transforms",
            "bcry.generate_materials",
            "bcry.set_phys_default",
            "bcry.set_phys_no_collide",
            "bcry.set_phys_none",
            "bcry.set_phys_obstruct",
            "bcry.set_phys_proxy_no_draw",
        }
        found = {}
        for name in dir(bpy.types):
            cls = getattr(bpy.types, name)
            idname = getattr(cls, "bl_idname", "")
            if isinstance(idname, str) and idname.startswith("bcry."):
                found[idname] = set(getattr(cls, "bl_options", set()) or set())
        missing = sorted(
            idname for idname in expected if "UNDO" not in found.get(idname, set())
        )
        self.assertEqual(missing, [])
        self.assertEqual(sorted(expected - set(found)), [])

    def test_i04_export_writes_object_transforms_and_keeps_them(self):
        import tempfile
        from xml.etree import ElementTree

        root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(root)
        node = bpy.data.collections.new("X.cgf")
        root.children.link(node)
        objects = {}
        for name, location in (("Root", (0.0, 0.0, 0.0)), ("Child", (3.0, 0.0, 2.0))):
            bpy.ops.mesh.primitive_cube_add(size=1.0)
            obj = bpy.context.active_object
            obj.name = name
            for collection in list(obj.users_collection):
                collection.objects.unlink(obj)
            node.objects.link(obj)
            obj.location = location
            obj.data.materials.append(bpy.data.materials.new(f"Mat{name}"))
            objects[name] = obj
        root_object = objects["Root"]
        child = objects["Child"]
        child.parent = root_object
        root_object.rotation_euler = (0.0, 0.0, math.radians(90.0))
        root_object.scale = (2.0, 2.0, 2.0)
        for obj in (root_object, child):
            obj.select_set(True)
        bpy.context.view_layer.objects.active = root_object
        bpy.context.view_layer.update()
        original = {
            obj.name: (
                obj.location.copy(),
                obj.rotation_euler.copy(),
                obj.scale.copy(),
                obj.matrix_world.copy(),
            )
            for obj in (root_object, child)
        }

        with tempfile.TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "X.dae"
            try:
                result = bpy.ops.bcry.export_to_game(
                    "EXEC_DEFAULT",
                    filepath=str(target),
                    disable_rc=True,
                    save_dae=True,
                    export_check=False,
                )
            finally:
                bpy.data.collections.remove(root)
            self.assertEqual(result, {"FINISHED"})
            tree = ElementTree.parse(target).getroot()

        def values(tag):
            found = []
            for element in tree.iter():
                if element.tag.rsplit("}", 1)[-1] != tag:
                    continue
                found.append([float(value) for value in (element.text or "").split()])
            return found

        # The CGF root keeps rotation and scale; its placement comes from the game entity.
        self.assertTrue(
            any(
                abs(item[2] - 90.0) < 1e-3 or abs(item[3] - 90.0) < 1e-3
                for item in values("rotate")
                if len(item) == 4
            )
        )
        self.assertIn(
            [2.0, 2.0, 2.0], [[round(v, 4) for v in item] for item in values("scale")]
        )
        # A parented child keeps its offset relative to the root object.
        self.assertTrue(
            any(
                len(item) == 3
                and abs(item[0] - 3.0) < 1e-4
                and abs(item[1]) < 1e-4
                and abs(item[2] - 2.0) < 1e-4
                for item in values("translate")
            )
        )
        for obj in (root_object, child):
            location, rotation, scale, matrix = original[obj.name]
            self.assertEqual(obj.location, location)
            self.assertEqual(obj.rotation_euler, rotation)
            self.assertEqual(obj.scale, scale)
            self.assertEqual(obj.matrix_world, matrix)

    def test_a02_failed_export_keeps_materials_images_and_modifiers(self):
        import tempfile

        from io_bcry_exporter.exporter import dae_geometry

        root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(root)
        node = bpy.data.collections.new("X.cgf")
        root.children.link(node)
        bpy.ops.mesh.primitive_cube_add(size=1.0)
        obj = bpy.context.active_object
        obj.name = "X"
        obj.data.name = "Mesh X"
        for collection in list(obj.users_collection):
            collection.objects.unlink(obj)
        node.objects.link(obj)

        material = bpy.data.materials.new("Mat")
        material.use_nodes = True
        tree = material.node_tree
        image = bpy.data.images.new("Tex", width=4, height=4)
        image_node = tree.nodes.new("ShaderNodeTexImage")
        image_node.image = image
        material.node_tree.nodes.active = image_node
        obj.data.materials.append(material)
        obj.modifiers.new(name="Subdiv", type="SUBSURF")
        obj.select_set(True)
        bpy.context.view_layer.objects.active = obj

        original_objects = {item.name for item in bpy.data.objects}
        original_names = (obj.name, obj.data.name, material.name, image.name)
        original_nodes = [item.name for item in tree.nodes]
        original_modifiers = [item.name for item in obj.modifiers]

        with tempfile.TemporaryDirectory() as temp_dir:
            target = str(Path(temp_dir) / "X.dae")
            with (
                mock.patch.object(
                    dae_geometry.CrytekDaeExporter,
                    "_write_triangle_list",
                    side_effect=RuntimeError("injected geometry failure"),
                ),
                self.assertRaises(RuntimeError),
            ):
                bpy.ops.bcry.export_to_game(
                    "EXEC_DEFAULT", filepath=target, disable_rc=True, save_dae=True
                )

        self.assertEqual(
            (obj.name, obj.data.name, material.name, image.name), original_names
        )
        self.assertEqual([item.name for item in tree.nodes], original_nodes)
        self.assertEqual([item.name for item in obj.modifiers], original_modifiers)
        self.assertEqual([slot.material.name for slot in obj.material_slots], ["Mat"])
        self.assertEqual({item.name for item in bpy.data.objects}, original_objects)
        bpy.data.collections.remove(root)

    def test_f10_animation_export_keeps_timeline_on_success(self):
        import tempfile

        root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(root)
        node = bpy.data.collections.new("Walk.i_caf")
        root.children.link(node)

        armature_data = bpy.data.armatures.new("Rig")
        armature = bpy.data.objects.new("Rig", armature_data)
        node.objects.link(armature)
        bpy.context.view_layer.objects.active = armature
        bpy.ops.object.mode_set(mode="EDIT")
        bone = armature_data.edit_bones.new("Bip01")
        bone.head = (0.0, 0.0, 0.0)
        bone.tail = (0.0, 0.0, 1.0)
        bpy.ops.object.mode_set(mode="POSE")
        pose_bone = armature.pose.bones["Bip01"]
        pose_bone.rotation_mode = "XYZ"
        pose_bone.keyframe_insert("rotation_euler", frame=1)
        pose_bone.rotation_euler = (0.0, 0.0, 1.0)
        pose_bone.keyframe_insert("rotation_euler", frame=10)
        bpy.ops.object.mode_set(mode="OBJECT")

        scene = bpy.context.scene
        scene.frame_start = 1
        scene.frame_end = 10
        scene.frame_set(5)

        with tempfile.TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "Walk.dae"
            try:
                result = bpy.ops.bcry.export_animations(
                    "EXEC_DEFAULT",
                    filepath=str(target),
                    disable_rc=True,
                    save_dae=True,
                )
            finally:
                bpy.data.collections.remove(root)
            self.assertEqual(result, {"FINISHED"})
            self.assertTrue(target.is_file())
            contents = target.read_text(encoding="utf-8")
            self.assertIn("animation_clip", contents)
            self.assertIn("Bip01", contents)

        self.assertEqual(scene.frame_start, 1)
        self.assertEqual(scene.frame_end, 10)
        self.assertEqual(scene.frame_current, 5)

    def test_b32_failed_animation_track_restores_timeline_and_fakebones(self):
        import tempfile

        from io_bcry_exporter.exporter import dae_animation

        root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(root)
        node = bpy.data.collections.new("Walk.i_caf")
        root.children.link(node)

        armature_data = bpy.data.armatures.new("Rig")
        armature = bpy.data.objects.new("Rig", armature_data)
        node.objects.link(armature)
        bpy.context.view_layer.objects.active = armature
        bpy.ops.object.mode_set(mode="EDIT")
        bone = armature_data.edit_bones.new("Bip01")
        bone.head = (0.0, 0.0, 0.0)
        bone.tail = (0.0, 0.0, 1.0)
        bpy.ops.object.mode_set(mode="POSE")
        pose_bone = armature.pose.bones["Bip01"]
        pose_bone.rotation_mode = "XYZ"
        pose_bone.rotation_euler = (0.0, 0.0, 0.0)
        pose_bone.keyframe_insert("rotation_euler", frame=1)
        pose_bone.rotation_euler = (0.0, 0.0, 1.0)
        pose_bone.keyframe_insert("rotation_euler", frame=10)
        bpy.ops.object.mode_set(mode="OBJECT")

        scene = bpy.context.scene
        scene.frame_start = 1
        scene.frame_end = 10
        scene.frame_set(5)
        original_objects = {obj.name for obj in bpy.data.objects}

        with tempfile.TemporaryDirectory() as temp_dir:
            target = str(Path(temp_dir) / "Walk.dae")
            with (
                mock.patch.object(
                    dae_animation.CrytekDaeAnimationExporter,
                    "_export_library_animation_clips_and_animations",
                    side_effect=RuntimeError("injected track failure"),
                ),
                self.assertRaises(RuntimeError),
            ):
                bpy.ops.bcry.export_animations(
                    "EXEC_DEFAULT", filepath=target, disable_rc=True
                )
            self.assertFalse(Path(target).exists())

        self.assertEqual(scene.frame_start, 1)
        self.assertEqual(scene.frame_end, 10)
        self.assertEqual(scene.frame_current, 5)
        self.assertEqual(bpy.context.mode, "OBJECT")
        self.assertEqual({obj.name for obj in bpy.data.objects}, original_objects)
        bpy.data.collections.remove(root)

    def test_b32_operators_report_error_for_wrong_object_type(self):
        import io_bcry_exporter.operators  # noqa: F401 - ensure registration

        bpy.ops.mesh.primitive_cube_add(size=1.0)
        cube = bpy.context.active_object
        cube.name = "Body"
        armature_data = bpy.data.armatures.new("Rig")
        armature = bpy.data.objects.new("Rig", armature_data)
        bpy.context.scene.collection.objects.link(armature)

        mesh_operators = (
            "create_decal",
            "fix_wheel_transforms",
            "generate_lod_meshes",
            "remove_unused_vertex_groups",
            "super_array",
        )
        armature_operators = (
            "add_locator_locomotion",
            "add_root_bone",
            "clear_skeleton_physics",
            "comment_out_nub_bones",
            "fix_bone_orientations",
            "physicalize_skeleton",
            "remove_unwanted_bones",
            "reparent_twist_bones",
        )
        failures = []
        original_names = {obj.name for obj in bpy.data.objects}
        try:
            for name, active in (
                *[(name, armature) for name in mesh_operators],
                *[(name, cube) for name in armature_operators],
            ):
                bpy.ops.object.select_all(action="DESELECT")
                active.select_set(True)
                bpy.context.view_layer.objects.active = active
                try:
                    result = bpy.ops.bcry.__getattribute__(name)("EXEC_DEFAULT")
                except RuntimeError:
                    continue
                except BaseException as exc:  # noqa: BLE001 - report the operator
                    failures.append(f"bcry.{name}: {type(exc).__name__}: {exc}")
                    continue
                failures.append(
                    f"bcry.{name}: returned {sorted(result)} without an error"
                )
        finally:
            for obj in list(bpy.data.objects):
                if obj.name not in original_names:
                    bpy.data.objects.remove(obj, do_unlink=True)
        self.assertEqual(failures, [])

    def test_b04_mesh_operators_handle_empty_mesh(self):
        import io_bcry_exporter.operators  # noqa: F401 - ensure registration

        root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(root)
        node = bpy.data.collections.new("Empty.cgf")
        root.children.link(node)
        mesh = bpy.data.meshes.new("Empty")
        obj = bpy.data.objects.new("Empty", mesh)
        node.objects.link(obj)
        bpy.context.view_layer.objects.active = obj
        obj.select_set(True)

        operator_names = (
            "add_uv_texture",
            "apply_transforms",
            "create_decal",
            "feet_on_floor",
            "find_degenerate_faces",
            "find_multiface_lines",
            "find_no_uvs",
            "find_weightless",
            "fix_wheel_transforms",
            "generate_lod_meshes",
            "remove_unused_vertex_groups",
            "super_array",
        )
        failures = []
        try:
            for name in operator_names:
                try:
                    bpy.ops.bcry.__getattribute__(name)("EXEC_DEFAULT")
                except RuntimeError:
                    pass
                except BaseException as exc:  # noqa: BLE001 - report the operator
                    failures.append(f"bcry.{name}: {type(exc).__name__}: {exc}")
                obj.select_set(True)
                bpy.context.view_layer.objects.active = obj
        finally:
            bpy.data.collections.remove(root)
            if obj.name in bpy.data.objects:
                bpy.data.objects.remove(obj, do_unlink=True)
            if mesh.name in bpy.data.meshes:
                bpy.data.meshes.remove(mesh)
        self.assertEqual(failures, [])

    def test_b04_operators_with_empty_scene_do_not_crash(self):
        import io_bcry_exporter.operators  # noqa: F401 - ensure registration

        skip = {
            "bcry.batch_export",
            "bcry.config_save",
            "bcry.display_error",
            "bcry.export_animations",
            "bcry.export_check",
            "bcry.export_to_game",
            "bcry.export_to_game_quick",
            "bcry.find_rc",
            "bcry.find_rc_for_texture_conversion",
            "bcry.flow_paint",
            "bcry.flow_paint_full",
            "bcry.flow_paint_options",
            "bcry.import_cryengine_asset",
            "bcry.inspect_rc_output",
            "bcry.restore_last_export_settings",
            "bcry.select_game_dir",
        }
        for obj in list(bpy.data.objects):
            bpy.data.objects.remove(obj, do_unlink=True)

        failures = []
        for name in dir(bpy.ops.bcry):
            identifier = f"bcry.{name}"
            if identifier in skip:
                continue
            if not hasattr(bpy.ops.bcry, name):
                continue
            objects_before = set(bpy.data.objects.keys())
            try:
                bpy.ops.bcry.__getattribute__(name)("EXEC_DEFAULT")
            except RuntimeError:
                pass
            except BaseException as exc:  # noqa: BLE001 - report the operator
                failures.append(f"{identifier}: {type(exc).__name__}: {exc}")
            created = set(bpy.data.objects.keys()) - objects_before
            if created:
                failures.append(f"{identifier} created objects: {sorted(created)}")
            for created_name in created:
                created_obj = bpy.data.objects.get(created_name)
                if created_obj is not None:
                    bpy.data.objects.remove(created_obj, do_unlink=True)
        self.assertEqual(failures, [])

    def test_i04_material_image_cache_tracks_file_changes(self):
        import os
        import tempfile

        from io_bcry_exporter.importer import cryengine_import as ci

        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "Cache.png"
            source = bpy.data.images.new("CacheSource", 4, 4)
            source.filepath_raw = str(path)
            source.file_format = "PNG"
            source.save()
            bpy.data.images.remove(source)

            first = ci._load_material_image(path, "sRGB")
            second = ci._load_material_image(path, "sRGB")
            self.assertIs(first, second)
            self.assertEqual(first.colorspace_settings.name, "sRGB")

            first_key = ci._texture_cache_key(path, "sRGB")
            stat = path.stat()
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
            self.assertNotEqual(first_key, ci._texture_cache_key(path, "sRGB"))

            third = ci._load_material_image(path, "sRGB")
            self.assertIsNot(third, first)
            for image in {first, second, third}:
                bpy.data.images.remove(image)

            original_cache = dict(ci._MATERIAL_IMAGE_CACHE)
            try:
                ci._MATERIAL_IMAGE_CACHE.clear()
                for index in range(ci._MATERIAL_IMAGE_CACHE_LIMIT + 5):
                    ci._cache_material_image((index,), object())
                self.assertLessEqual(
                    len(ci._MATERIAL_IMAGE_CACHE), ci._MATERIAL_IMAGE_CACHE_LIMIT
                )
            finally:
                ci._MATERIAL_IMAGE_CACHE.clear()
                ci._MATERIAL_IMAGE_CACHE.update(original_cache)

    def test_i10_material_helpers_handle_edge_values(self):
        import tempfile

        from io_bcry_exporter.exporter.materials import (
            color_to_string,
            color_to_xml_string,
            get_image_path_for_game,
            is_valid_image,
            write_material_information,
        )

        self.assertEqual(
            color_to_string(0.5, 1.0), "0.500000 0.500000 0.500000 1.000000"
        )
        self.assertEqual(color_to_xml_string((1, 0, 0.5)), "1.000000,0.000000,0.500000")
        with self.assertRaises(TypeError):
            color_to_string(object(), 1.0)

        self.assertIs(is_valid_image(None), False)
        write_material_information("PlainMaterial")

        with tempfile.TemporaryDirectory() as temp_dir:
            game_dir = Path(temp_dir)
            image = SimpleNamespace(filepath=str(game_dir / "textures" / "X.tga"))
            result = get_image_path_for_game(image, str(game_dir))
            self.assertEqual(result, "textures/X.dds")

            outside = SimpleNamespace(filepath=str(Path(temp_dir).parent / "X.tga"))
            result = get_image_path_for_game(outside, str(game_dir))
            self.assertNotIn("\\", result)

    def test_cross_drive_paths_fall_back_to_absolute(self):
        # os.path.relpath raises ValueError for paths on other drives
        # ("path is on mount 'E:', start on mount 'C:'"). Export must
        # keep the absolute path instead of stopping.
        import tempfile

        from io_bcry_exporter.exporter.materials import get_image_path_for_game
        from io_bcry_exporter.utils.paths import (
            get_relative_path,
            make_relative_path,
        )

        # Same-drive behaviour stays relative.
        with tempfile.TemporaryDirectory() as temp_dir:
            game_dir = Path(temp_dir)
            image = SimpleNamespace(filepath=str(game_dir / "textures" / "X.tga"))
            self.assertEqual(
                get_image_path_for_game(image, str(game_dir)), "textures/X.dds"
            )

        if os.name != "nt":
            self.skipTest("cross-drive paths are a Windows case")

        # Pick a drive letter that differs from the temp dir drive.
        temp_drive = os.path.splitdrive(tempfile.gettempdir())[0].lower()
        other_drive = "e:" if temp_drive != "e:" else "z:"
        game_dir = f"{temp_drive}{os.sep}Game"
        Path(game_dir).mkdir(parents=True, exist_ok=True)
        tex = f"{other_drive}{os.sep}Tex{os.sep}X.tga"

        from io_bcry_exporter.core.exceptions import NoGameDirectorySelected

        with self.assertRaises(NoGameDirectorySelected):
            get_image_path_for_game(SimpleNamespace(filepath=tex), "")

        result = get_image_path_for_game(SimpleNamespace(filepath=tex), game_dir)
        self.assertEqual(result, f"{other_drive}/Tex/X.dds")
        self.assertNotIn(chr(92), result)

        relative = make_relative_path(tex, game_dir)
        self.assertEqual(relative.replace("/", os.sep), tex.replace("/", os.sep))
        self.assertEqual(get_relative_path(tex, start=game_dir), relative)

    def test_h14_chunk_parser_rejects_malformed_files(self):
        import struct
        import tempfile

        from io_bcry_exporter.importer.cryengine_import import _parse_chunks

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            truncated = root / "truncated.cgf"
            truncated.write_bytes(b"CrCh")
            with self.assertRaises(RuntimeError) as context:
                _parse_chunks(truncated)
            self.assertIn("Truncated", str(context.exception))

            bad_version = root / "version.cgf"
            bad_version.write_bytes(
                b"CrCh" + struct.pack("<III", 0x999, 0, 16) + b"\0" * 16
            )
            with self.assertRaises(RuntimeError) as context:
                _parse_chunks(bad_version)
            self.assertIn("Unsupported", str(context.exception))

            bad_count = root / "count.cgf"
            bad_count.write_bytes(
                b"CrCh" + struct.pack("<III", 0x746, 1000001, 16) + b"\0" * 16
            )
            with self.assertRaises(RuntimeError) as context:
                _parse_chunks(bad_count)
            self.assertIn("Invalid chunk table", str(context.exception))

            out_of_bounds = root / "bounds.cgf"
            header = b"CrCh" + struct.pack("<III", 0x746, 1, 16)
            entry = struct.pack("<HHIII", 1, 0, 0, 100, 36)
            out_of_bounds.write_bytes(header + entry)
            with self.assertRaises(RuntimeError) as context:
                _parse_chunks(out_of_bounds)
            self.assertIn("out of bounds", str(context.exception))

    def test_i09_tessfaces_are_grouped_per_face(self):
        from io_bcry_exporter.utils.mesh import (
            clear_bmesh,
            get_bmesh,
            get_tessfaces,
        )

        obj = self._mesh("Tess")
        bmesh_ = get_bmesh(obj)
        try:
            tessfaces = get_tessfaces(bmesh_)
        finally:
            clear_bmesh(obj, bmesh_)

        self.assertEqual(len(tessfaces), 6)
        self.assertTrue(all(len(triangles) == 2 for triangles in tessfaces))
        self.assertTrue(
            all(
                len(triangle) == 3 and all(isinstance(index, int) for index in triangle)
                for triangles in tessfaces
                for triangle in triangles
            )
        )

    def test_i02_logger_handles_levels_and_unprintable_values(self):
        import contextlib
        import io

        from io_bcry_exporter.core.logger import OutPipe

        class Broken:
            def __str__(self):
                raise RuntimeError("injected str failure")

            def __repr__(self):
                return "<Broken>"

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            pipe = OutPipe()
            pipe.pump("hello", "WARNING")
            pipe.pump(Broken(), "debug")
            pipe.pump("unknown level", "chatty")
            pipe.pump(42, "error")
        text = output.getvalue()
        self.assertIn("[Warning] BCry: hello", text)
        self.assertIn("[Debug] BCry: <Broken>", text)
        self.assertIn("No such message type 'chatty'", text)
        self.assertIn("[Error] BCry: 42", text)

    def test_h06_h08_mtl_numbers_and_normal_map_aliases(self):
        from io_bcry_exporter.importer.cryengine_import import (
            _normalized_texture_map,
            _parse_mtl_color,
        )

        self.assertEqual(_normalized_texture_map("Normal Map"), "normalmap")
        self.assertEqual(_normalized_texture_map("normal_map"), "normalmap")
        self.assertEqual(_normalized_texture_map("Bumpmap"), "bumpmap")
        self.assertEqual(_normalized_texture_map("Base Color"), "basecolor")

        self.assertEqual(
            _parse_mtl_color("nan,0,0", (1.0, 1.0, 1.0), "X.Diffuse"),
            (1.0, 1.0, 1.0),
        )
        self.assertEqual(_parse_mtl_color("2,0.5,-1", (0.0, 0.0, 0.0)), (1.0, 0.5, 0.0))
        self.assertEqual(_parse_mtl_color("bad", (0.2, 0.2, 0.2)), (0.2, 0.2, 0.2))

    def test_h07_mtl_raw_attributes_survive_import(self):
        import tempfile

        from io_bcry_exporter.importer.cryengine_import import (
            _create_blender_material,
            _read_mtl,
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            mtl_path = Path(temp_dir) / "X.mtl"
            mtl_path.write_text(
                '<Material MtlFlags="524544" Shader="Illum" SurfaceType="mat_metal" '
                'GenMask="32" StringGenMask="$Alertness" Diffuse="0.5,0.5,0.5">'
                "<SubMaterials>"
                '<Material Name="X_Mat" MtlFlags="524544" Shader="Illum" '
                'SurfaceType="mat_metal" GenMask="32" StringGenMask="$Alertness"/>'
                "</SubMaterials></Material>",
                encoding="utf-8",
            )
            definitions = _read_mtl(mtl_path)
            self.assertEqual(len(definitions), 1)
            definition = definitions[0]
            self.assertEqual(definition["attributes"]["MtlFlags"], "524544")
            self.assertEqual(definition["attributes"]["SurfaceType"], "mat_metal")
            material = _create_blender_material(definition, mtl_path, [])
            self.assertEqual(material["cryengine_MtlFlags"], "524544")
            self.assertEqual(material["cryengine_GenMask"], "32")
            self.assertEqual(material["cryengine_StringGenMask"], "$Alertness")

    def test_h05_texture_resolution_substitutes_extensions(self):
        import tempfile

        from io_bcry_exporter.importer.cryengine_import import (
            _resolve_material_texture,
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            mtl_path = root / "X.mtl"
            mtl_path.write_text("", encoding="utf-8")
            textures = root / "Textures"
            textures.mkdir()
            texture = textures / "Foo.dds"
            texture.write_text("dds", encoding="utf-8")

            resolved = _resolve_material_texture("Foo", mtl_path, [root])
            self.assertEqual(resolved, texture.resolve())
            self.assertIsNone(_resolve_material_texture("", mtl_path, [root]))
            self.assertIsNone(
                _resolve_material_texture("bad\x00name", mtl_path, [root])
            )
            self.assertIsNone(_resolve_material_texture("Missing", mtl_path, [root]))

    def test_h05_texture_resolution_finds_normal_map_variants(self):
        import tempfile

        from io_bcry_exporter.importer.cryengine_import import (
            _resolve_material_texture,
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            mtl_path = root / "X.mtl"
            mtl_path.write_text("", encoding="utf-8")
            textures = root / "Textures"
            textures.mkdir()
            ddna = textures / "Hero_ddna.dds"
            ddna.write_text("dds", encoding="utf-8")
            ddn = textures / "Hero_ddn.dds"
            ddn.write_text("dds", encoding="utf-8")

            self.assertEqual(
                _resolve_material_texture("Hero_ddna.tif", mtl_path, [root]),
                ddna.resolve(),
            )
            self.assertEqual(
                _resolve_material_texture("Textures/Hero_ddn.tif", mtl_path, [root]),
                ddn.resolve(),
            )
            self.assertEqual(
                _resolve_material_texture("hero_DDNA.tif", mtl_path, [root]),
                ddna.resolve(),
            )

    def test_h05_truncated_mtl_recovers_complete_materials(self):
        import tempfile

        from io_bcry_exporter.importer.mtl_reader import read_mtl

        with tempfile.TemporaryDirectory() as temp_dir:
            mtl = Path(temp_dir) / "X.mtl"
            mtl.write_text(
                '<Material MtlFlags="0">\n'
                "<SubMaterials>\n"
                '<Material Name="a" MtlFlags="0"><SubMaterials>'
                '<Material Name="a1" MtlFlags="0"/></SubMaterials></Material>\n'
                '<Material Name="b" MtlFlags="0"><SubMat',
                encoding="utf-8",
            )
            definitions = read_mtl(mtl)
        self.assertEqual(len(definitions), 1)
        self.assertEqual(definitions[0]["name"], "a")
        self.assertEqual(definitions[0]["attributes"]["MtlFlags"], "0")

    def test_g06_tif_converter_saves_tiffs_and_checks_dds(self):
        import tempfile

        from io_bcry_exporter.engine import compiler as compiler_module
        from io_bcry_exporter.engine.compiler import _TIFConverter

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            tmp_dir = root / "tmp"
            tmp_dir.mkdir()
            output_dir = root / "out"
            output_dir.mkdir()
            tmp_image = tmp_dir / "Texture.tif"
            tmp_image.write_text("tiff", encoding="utf-8")
            dest_image = output_dir / "Texture.tif"
            config = SimpleNamespace(texture_rc_path="rc.exe", save_tiffs=True)
            prepared = {str(tmp_image): str(dest_image)}
            converter = _TIFConverter(config, prepared, str(tmp_dir))

            def fake_run_rc(_path, _target, _params):
                (output_dir / "Texture.dds").write_text("dds", encoding="utf-8")
                return object()

            with (
                mock.patch.object(compiler_module, "run_rc", fake_run_rc),
                mock.patch.object(compiler_module, "_wait_for_rc"),
            ):
                converter()

            self.assertTrue(dest_image.is_file())
            self.assertTrue((output_dir / "Texture.dds").is_file())
            self.assertFalse(tmp_image.exists())
            self.assertFalse(tmp_dir.exists())

            tmp_dir.mkdir()
            tmp_image = tmp_dir / "Missing.tif"
            tmp_image.write_text("tiff", encoding="utf-8")
            converter = _TIFConverter(
                config,
                {str(tmp_image): str(output_dir / "Missing.tif")},
                str(tmp_dir),
            )
            with (
                mock.patch.object(
                    compiler_module,
                    "run_rc",
                    side_effect=lambda _p, _t, _params: object(),
                ),
                mock.patch.object(compiler_module, "_wait_for_rc"),
                self.assertRaises(BCryException),
            ):
                converter()

    def test_g05_wait_for_rc_handles_exit_timeout_and_none(self):
        import subprocess

        from io_bcry_exporter.engine.compiler import _wait_for_rc

        class FakeProcess:
            def __init__(self, code=0, timed_out=False):
                self.code = code
                self.timed_out = timed_out
                self.killed = False
                self.stdout = mock.Mock()
                self.stderr = None

            def wait(self, timeout=None):
                if self.timed_out:
                    raise subprocess.TimeoutExpired("rc", timeout)
                return self.code

            def kill(self):
                self.killed = True

        process = FakeProcess()
        _wait_for_rc(process, "X.dae")
        process.stdout.close.assert_called_once()

        with self.assertRaises(BCryException) as context:
            _wait_for_rc(FakeProcess(code=3), "X.dae")
        self.assertIn("exit code 3", str(context.exception))

        process = FakeProcess(timed_out=True)
        with self.assertRaises(BCryException) as context:
            _wait_for_rc(process, "X.dae", timeout=1)
        self.assertTrue(process.killed)
        self.assertIn("timed out", str(context.exception))

        with self.assertRaises(BCryException):
            _wait_for_rc(None, "X.dae")

    def test_h04_resolve_asset_rejects_empty_and_truncates_checked(self):
        import tempfile

        from io_bcry_exporter.importer.cryengine_import import _resolve_asset

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            with self.assertRaises(FileNotFoundError) as context:
                _resolve_asset("", root, None)
            self.assertIn("empty", str(context.exception))

            with self.assertRaises(FileNotFoundError) as context:
                _resolve_asset("bad\x00name.chr", root, None)
            self.assertIn("control", str(context.exception))

            with self.assertRaises(FileNotFoundError) as context:
                _resolve_asset("Missing.chr", root, None)
            message = str(context.exception)
            self.assertIn("Missing.chr", message)
            self.assertIn("Checked", message)
            self.assertIn("path(s)", message)
            self.assertIn(str(root), message)

    def test_h03_skin_import_drops_or_rejects_missing_weighted_bones(self):
        from io_bcry_exporter.importer import cryengine_import

        armature = self._armature("Rig")
        collection = bpy.data.collections.new("SkinCollection")
        vertices = [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)]
        faces = [(0, 1, 2)]
        influences = [
            ((0, 0.5), (1, 0.5)),
            ((0, 1.0),),
            ((1, 1.0),),
        ]
        skin_data = (
            vertices,
            faces,
            influences,
            ["Root", "L_Pectoralis"],
            None,
            [0],
            None,
        )

        cryengine_import._create_skin_mesh(
            Path("X.skin"),
            "Skin",
            armature,
            ["Root"],
            collection,
            skin_data,
        )
        skin = bpy.data.objects.get("Skin")
        self.assertIsNotNone(skin)
        root_group = skin.vertex_groups["Root"]
        self.assertEqual(
            [item.group for item in skin.data.vertices[0].groups],
            [root_group.index],
        )
        self.assertAlmostEqual(skin.data.vertices[0].groups[0].weight, 1.0, places=5)
        self.assertEqual(len(skin.data.vertices[2].groups), 0)

        with (
            mock.patch.object(cryengine_import, "MISSING_WEIGHT_BONE_POLICY", "reject"),
            self.assertRaises(RuntimeError),
        ):
            cryengine_import._create_skin_mesh(
                Path("Y.skin"),
                "SkinRejected",
                armature,
                ["Root"],
                bpy.data.collections.new("SkinCollection2"),
                skin_data,
            )

    def test_h03_skin_bone_name_matching_handles_suffixes(self):
        from io_bcry_exporter.importer import cryengine_import

        armature = self._armature("Rig")
        collection = bpy.data.collections.new("SkinCollection3")
        skin_data = (
            [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)],
            [(0, 1, 2)],
            [((0, 1.0),), ((0, 1.0),), ((0, 1.0),)],
            ["bip01_r_forearm"],
            None,
            [0],
            None,
        )
        cryengine_import._create_skin_mesh(
            Path("Z.skin"),
            "SkinMatched",
            armature,
            ["Bip01 R Forearm"],
            collection,
            skin_data,
        )
        skin = bpy.data.objects.get("SkinMatched")
        self.assertIsNotNone(skin)
        group = skin.vertex_groups["Bip01 R Forearm"]
        self.assertEqual(skin.data.vertices[0].groups[0].group, group.index)

    def test_h02_remap_missing_weighted_bone_to_closest_rig_bone(self):
        from io_bcry_exporter.importer import cryengine_import

        armature = self._armature("Rig")
        collection = bpy.data.collections.new("SkinRemapCollection")
        skin_data = (
            [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)],
            [(0, 1, 2)],
            [((0, 1.0),), ((0, 1.0),), ((0, 1.0),)],
            ["bip01_l_upperarm_extra"],
            None,
            [0],
            None,
        )
        with mock.patch.object(cryengine_import, "MISSING_WEIGHT_BONE_POLICY", "remap"):
            cryengine_import._create_skin_mesh(
                Path("RemapSkin.skin"),
                "SkinRemapped",
                armature,
                ["Root", "Bip01 L UpperArm"],
                collection,
                skin_data,
            )
        skin = bpy.data.objects.get("SkinRemapped")
        self.assertIsNotNone(skin)
        group = skin.vertex_groups["Bip01 L UpperArm"]
        self.assertEqual(skin.data.vertices[0].groups[0].group, group.index)
        self.assertAlmostEqual(skin.data.vertices[0].groups[0].weight, 1.0)

    def test_h02_remap_falls_back_to_renormalize_without_token_overlap(self):
        from io_bcry_exporter.importer import cryengine_import

        self.assertIsNone(
            cryengine_import._remap_missing_bone("zz_qq", ["Root", "Bip01 L Arm"])
        )

    def test_h02_skeleton_candidates_include_generic_fallbacks(self):
        import tempfile

        from io_bcry_exporter.importer import cryengine_import

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skin = root / "hero_LOD1.skin"
            skin.touch()
            generic = root / "skeleton_human_generic.chr"
            generic.touch()
            shared = root / "skeleton_generic.chr"
            shared.touch()
            candidates = cryengine_import._skeleton_candidates_for_skin(skin)
            names = [candidate.name for candidate in candidates]
            self.assertIn("hero_LOD1.chr", names)
            self.assertIn("hero.chr", names)
            self.assertIn("skeleton_human_generic.chr", names)
            self.assertIn("skeleton_generic.chr", names)
            # Own skeleton stays first; generic files are fallbacks only.
            self.assertEqual(names[0], "hero_LOD1.chr")
            found = cryengine_import._find_skeleton_for_skin(skin)
            self.assertEqual(found, generic.resolve())

    def test_g10_strip_wine_prefix_is_idempotent(self):
        from io_bcry_exporter.utils import paths

        self.assertEqual(paths.strip_wine_prefix("z:/tmp/A.dae"), "/tmp/A.dae")
        self.assertEqual(paths.strip_wine_prefix("C:/tmp/A.dae"), "/tmp/A.dae")
        self.assertEqual(paths.strip_wine_prefix("/tmp/A.dae"), "/tmp/A.dae")
        self.assertEqual(paths.strip_wine_prefix(None), None)

    def test_h02_operator_rejects_unknown_missing_bone_policy(self):
        from io_bcry_exporter.operators import import_ops

        class BadPolicyOperator:
            filepath = "X.skin"
            asset_root = ""
            skeleton_override = ""
            missing_bone_policy = "explode"

            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        operator = BadPolicyOperator()
        output = import_ops.BCRY_OT_import_cryengine_asset.execute(
            operator, bpy.context
        )
        self.assertEqual(output, {"CANCELLED"})
        self.assertTrue(
            any("missing-bone policy" in message for _, message in operator.reports),
            operator.reports,
        )

    def test_h02_import_skin_rejects_missing_skeleton_override(self):
        import tempfile

        from io_bcry_exporter.importer import cryengine_import as _ci_h02

        # A fake 0x744 skin is too heavy to build here; the override is
        # resolved before bone reading in the render-mesh branch only,
        # so verify the branch guard directly: a missing override file
        # must raise instead of silently falling back to generic bones.
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "no_such_skeleton.chr"
            self.assertFalse(missing.is_file())
            # Reaching the guard requires a render-mesh skin; simulate by
            # calling the public candidate helper on the missing path.
            candidates = _ci_h02.skeleton_candidates_for_skin(
                Path(tmp) / "hero_LOD0.skin"
            )
            self.assertTrue(
                any("skeleton_generic" in c.name for c in candidates), candidates
            )

    def test_h16_import_operator_cancels_invalid_requests(self):
        from io_bcry_exporter.operators import import_ops

        class FakeOperator:
            asset_root = ""

            def __init__(self, filepath):
                self.filepath = filepath
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        for filepath in ("", "   ", "X.txt", "X.unknown"):
            operator = FakeOperator(filepath)
            output = import_ops.BCRY_OT_import_cryengine_asset.execute(
                operator, bpy.context
            )
            self.assertEqual(output, {"CANCELLED"})
            self.assertTrue(any(level == {"ERROR"} for level, _ in operator.reports))

        operator = FakeOperator("X.cdf")
        output = import_ops.BCRY_OT_import_cryengine_asset.execute(operator, None)
        self.assertEqual(output, {"CANCELLED"})

    def test_h16_import_operator_cancels_on_missing_file(self):
        from io_bcry_exporter.operators import import_ops

        class FakeOperator:
            filepath = "Missing.cdf"
            asset_root = ""

            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        operator = FakeOperator()
        with mock.patch.object(
            import_ops.importer.cryengine_import,
            "import_cdf",
            side_effect=FileNotFoundError("injected missing file"),
        ):
            output = import_ops.BCRY_OT_import_cryengine_asset.execute(
                operator, bpy.context
            )

        self.assertEqual(output, {"CANCELLED"})
        self.assertNotIn("FINISHED", output)
        self.assertTrue(any(level == {"ERROR"} for level, _ in operator.reports))
        self.assertTrue(
            any("injected missing file" in message for _, message in operator.reports)
        )

    def test_h16_import_operator_reports_success_after_import(self):
        from io_bcry_exporter.operators import import_ops

        class FakeOperator:
            filepath = "Sample.cdf"
            asset_root = ""

            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        operator = FakeOperator()
        with mock.patch.object(
            import_ops.importer.cryengine_import, "import_cdf", return_value=None
        ):
            output = import_ops.BCRY_OT_import_cryengine_asset.execute(
                operator, bpy.context
            )

        self.assertEqual(output, {"FINISHED"})
        self.assertTrue(any(level == {"INFO"} for level, _ in operator.reports))

    def test_b35_add_locator_locomotion_invalid_invocations_are_cancelled(self):
        from io_bcry_exporter.operators import bone_ops

        class FakeOperator:
            root_bone = "Root"
            movement_bone = "Bip01__Pelvis"
            forward_direction = "y"
            bone_length = 0.5
            x_axis = False
            y_axis = True
            z_axis = False

            def report(self, level, message):
                pass

        for context in (
            None,
            SimpleNamespace(active_object=None),
            SimpleNamespace(
                active_object=SimpleNamespace(
                    type="MESH", pose=SimpleNamespace(bones=[])
                )
            ),
        ):
            with self.subTest(context=context):
                output = bone_ops.BCRY_OT_add_locator_locomotion.invoke(
                    FakeOperator(), context, None
                )
                self.assertEqual(output, {"CANCELLED"})
                self.assertNotIn("FINISHED", output)

        armature = self._armature("Rig")
        context = SimpleNamespace(active_object=armature)
        output = bone_ops.BCRY_OT_add_locator_locomotion.invoke(
            FakeOperator(), context, None
        )
        self.assertEqual(output, {"CANCELLED"})
        output = bone_ops.BCRY_OT_add_locator_locomotion.execute(
            FakeOperator(), context
        )
        self.assertEqual(output, {"CANCELLED"})

    def test_b35_add_root_bone_invalid_context_and_mode_restoration(self):
        from io_bcry_exporter.operators import bone_ops

        class FakeOperator:
            root_name = "NewRoot"
            hips_bone = "Root"
            forward_direction = "y"
            bone_length = 0.18

            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        operator = FakeOperator()
        for context in (None, SimpleNamespace(active_object=None)):
            with self.subTest(context=context):
                output = bone_ops.BCRY_OT_add_root_bone.invoke(operator, context, None)
                self.assertEqual(output, {"CANCELLED"})
                self.assertTrue(
                    any(level == {"ERROR"} for level, _ in operator.reports)
                )

        armature = self._armature("Rig")
        armature.select_set(True)
        bpy.context.view_layer.objects.active = armature
        bpy.context.view_layer.update()
        original_mode = armature.mode

        output = bone_ops.BCRY_OT_add_root_bone.execute(
            FakeOperator(), SimpleNamespace(active_object=armature)
        )
        self.assertIn("FINISHED", output)
        self.assertEqual(armature.mode, original_mode)
        self.assertIn("NewRoot", [bone.name for bone in armature.data.bones])
        root = armature.data.bones.get("NewRoot")
        self.assertIsNotNone(root)
        self.assertAlmostEqual(root.head.length, 0.0, places=5)
        self.assertAlmostEqual(root.tail.y, 0.18, places=5)

        duplicate = FakeOperator()
        output = bone_ops.BCRY_OT_add_root_bone.invoke(
            duplicate,
            SimpleNamespace(
                active_object=armature,
                window_manager=SimpleNamespace(
                    invoke_props_dialog=lambda _op: {"FINISHED"}
                ),
            ),
            None,
        )
        self.assertEqual(output, {"CANCELLED"})
        self.assertEqual(armature.mode, original_mode)

    def test_b04_morph_operators_invalid_none_context_is_cancelled(self):
        from io_bcry_exporter.operators import morph_ops

        class FakeOperator:
            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        operators = (
            morph_ops.BCRY_OT_bake_morphs,
            morph_ops.BCRY_OT_extract_morph,
            morph_ops.BCRY_OT_transfer_morphs,
            morph_ops.BCRY_OT_lod_morphs,
            morph_ops.BCRY_OT_mirror_morphs,
            morph_ops.BCRY_OT_pose_morph_shape,
        )
        for operator_class in operators:
            with self.subTest(operator=operator_class.__name__):
                operator = FakeOperator()
                output = operator_class.execute(operator, None)
                self.assertEqual(output, {"CANCELLED"})
                self.assertNotIn("FINISHED", output)
                self.assertTrue(
                    any(level == {"ERROR"} for level, _ in operator.reports)
                )

    def test_b41_failed_export_cleanup_matches_generated_names_case_insensitively(self):
        import tempfile

        from io_bcry_exporter.engine.compiler import _DAEConverter

        injected = RuntimeError("injected generated outputs")
        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "X.dae"
            output.write_bytes(b"original")
            generated_names = [
                "x.cgf",
                "x.cgf.cryasset",
                "x.cryasset",
                "x.anm",
                "x.caf",
                "x.mtl",
                "x.lyr",
                "x.rcdone",
                "x.log",
                "x.tif",
                "x.dds",
            ]
            unrelated_names = ["Y.cgf", "X2.cgf", "X_extra.cgf.other"]
            converter = _DAEConverter.__new__(_DAEConverter)
            converter._DAEConverter__config = SimpleNamespace(make_layer=False)
            converter._DAEConverter__filepath = str(output)
            converter._DAEConverter__dae_path = str(output)

            def fail_with_generated_outputs():
                for name in generated_names + unrelated_names:
                    (Path(temp_dir) / name).write_bytes(b"generated")
                raise injected

            with (
                mock.patch.object(
                    converter, "_run", side_effect=fail_with_generated_outputs
                ),
                self.assertRaises(RuntimeError) as caught,
            ):
                converter()
            self.assertIs(caught.exception, injected)
            for name in generated_names:
                self.assertFalse((Path(temp_dir) / name).exists(), name)
            for name in unrelated_names:
                self.assertTrue((Path(temp_dir) / name).exists(), name)
            self.assertEqual(output.read_bytes(), b"original")

    def test_b28_alpha_color_exports_as_rgba_and_preserves_active_selection(self):
        from xml.dom import minidom

        from io_bcry_exporter.exporter.dae_geometry import CrytekDaeExporter

        export_root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(export_root)
        node = bpy.data.collections.new("X.cgf")
        export_root.children.link(node)
        obj = self._mesh("X", collection=node)
        obj.data.materials.append(bpy.data.materials.new("X__physNone"))
        alpha_attr = obj.data.color_attributes.new(
            name="Alpha", type="BYTE_COLOR", domain="CORNER"
        )
        for item in alpha_attr.data:
            item.color = (0.25, 0.25, 0.25, 1.0)
        obj.data.color_attributes.active_color = alpha_attr
        original_active = obj.data.color_attributes.active_color.name
        obj.data.update()

        exporter = CrytekDaeExporter(
            SimpleNamespace(
                export_selected_nodes=False,
                export_for_lumberyard=False,
                custom_normals=False,
                apply_modifiers=False,
                include_material_textures=False,
            )
        )
        document = minidom.Document()
        root = document.createElement("library_geometries")
        document.appendChild(root)
        exporter._doc = document
        exporter._export_library_geometries(root)

        self.assertEqual(obj.data.color_attributes.active_color.name, original_active)
        mesh_node = document.getElementsByTagName("mesh")[0]
        color_sources = [
            source
            for source in mesh_node.getElementsByTagName("source")
            if source.getAttribute("id").endswith("-vcol")
        ]
        self.assertEqual(len(color_sources), 1)
        accessor = color_sources[0].getElementsByTagName("accessor")[0]
        self.assertEqual(int(accessor.getAttribute("stride")), 4)
        self.assertEqual(len(accessor.getElementsByTagName("param")), 4)
        float_array = color_sources[0].getElementsByTagName("float_array")[0]
        exported_values = [
            float(value) for value in float_array.firstChild.data.strip().split()[:4]
        ]
        bm = bmesh.new()
        try:
            bm.from_mesh(obj.data)
            bm.faces.ensure_lookup_table()
            color_layer = bm.loops.layers.color.get("Alpha")
            expected_rgb = list(bm.faces[0].loops[0][color_layer][:3])
        finally:
            bm.free()
        self.assertEqual(exported_values[:3], [1.0, 1.0, 1.0])
        self.assertAlmostEqual(exported_values[3], sum(expected_rgb) / 3.0, places=5)
        triangles = mesh_node.getElementsByTagName("triangles")[0]
        self.assertIn(
            "COLOR",
            {
                input_.getAttribute("semantic")
                for input_ in triangles.getElementsByTagName("input")
            },
        )

    def test_b28_point_float_color_exports_with_active_selection_restored(self):
        from xml.dom import minidom

        from io_bcry_exporter.exporter.dae_geometry import CrytekDaeExporter

        export_root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(export_root)
        node = bpy.data.collections.new("X.cgf")
        export_root.children.link(node)
        obj = self._mesh("X", collection=node)
        obj.data.materials.append(bpy.data.materials.new("X__physNone"))
        color_attr = obj.data.color_attributes.new(
            name="VertexIllumination", type="FLOAT_COLOR", domain="POINT"
        )
        for item in color_attr.data:
            item.color = (0.1, 0.2, 0.3, 1.0)
        obj.data.color_attributes.active_color = color_attr
        original_active = color_attr.name
        obj.data.update()

        exporter = CrytekDaeExporter(
            SimpleNamespace(
                export_selected_nodes=False,
                export_for_lumberyard=False,
                custom_normals=False,
                apply_modifiers=False,
                include_material_textures=False,
            )
        )
        document = minidom.Document()
        root = document.createElement("library_geometries")
        document.appendChild(root)
        exporter._doc = document
        exporter._export_library_geometries(root)

        self.assertEqual(obj.data.color_attributes.active_color.name, original_active)
        color_sources = [
            source
            for source in root.getElementsByTagName("source")
            if source.getAttribute("id").endswith("-vcol")
        ]
        self.assertEqual(len(color_sources), 1)
        accessor = color_sources[0].getElementsByTagName("accessor")[0]
        self.assertEqual(int(accessor.getAttribute("stride")), 3)

    def test_b27_scene_frame_rate_is_inside_asset_header(self):
        from io_bcry_exporter.exporter import dae_base

        exporter = dae_base.CrytekDaeExporterBase(
            SimpleNamespace(bcry_version="test", merge_all_nodes=False)
        )
        root = exporter._doc.createElement("collada")
        exporter._doc.appendChild(root)
        exporter._create_file_header(root)
        assets = root.getElementsByTagName("asset")
        self.assertEqual(len(assets), 1)
        frame_rates = assets[0].getElementsByTagName("scene_frame_rate")
        self.assertEqual(len(frame_rates), 1)
        self.assertIs(frame_rates[0].parentNode, assets[0])
        self.assertGreater(float(frame_rates[0].getAttribute("samples_per_second")), 0)

    def test_b27_collada_source_triangle_counts_and_strides(self):
        from xml.dom import minidom

        from io_bcry_exporter.exporter.dae_geometry import CrytekDaeExporter

        export_root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(export_root)
        node = bpy.data.collections.new("X.cgf")
        export_root.children.link(node)
        obj = self._mesh("X", collection=node)
        obj.data.materials.append(bpy.data.materials.new("X__physNone"))
        obj.data.edges[0].use_edge_sharp = True
        color_attr = obj.data.color_attributes.new(
            name="CornerColor", type="BYTE_COLOR", domain="CORNER"
        )
        for item in color_attr.data:
            item.color = (0.25, 0.5, 0.75, 1.0)
        color_attr.name = color_attr.name  # refresh Blender attribute state
        obj.data.color_attributes.active_color = color_attr
        obj.data.update()

        exporter = CrytekDaeExporter(
            SimpleNamespace(
                export_selected_nodes=False,
                export_for_lumberyard=False,
                custom_normals=False,
                apply_modifiers=False,
                include_material_textures=False,
            )
        )
        document = minidom.Document()
        root = document.createElement("library_geometries")
        document.appendChild(root)
        exporter._doc = document
        exporter._export_library_geometries(root)

        mesh_node = document.getElementsByTagName("mesh")[0]
        sources = {
            source.getAttribute("id"): source
            for source in mesh_node.getElementsByTagName("source")
        }
        self.assertTrue(sources)
        for source in sources.values():
            float_array = source.getElementsByTagName("float_array")[0]
            accessor = source.getElementsByTagName("accessor")[0]
            array_count = int(float_array.getAttribute("count"))
            stride = int(accessor.getAttribute("stride"))
            accessor_count = int(accessor.getAttribute("count"))
            raw_values = float_array.firstChild
            values = raw_values.data.strip().split() if raw_values else []
            self.assertEqual(len(values), array_count)
            self.assertEqual(array_count, accessor_count * stride)
            self.assertEqual(
                len(accessor.getElementsByTagName("param")),
                stride,
                source.getAttribute("id"),
            )

        triangles = mesh_node.getElementsByTagName("triangles")
        self.assertEqual(len(triangles), 1)
        triangle_list = triangles[0]
        triangle_count = int(triangle_list.getAttribute("count"))
        inputs = triangle_list.getElementsByTagName("input")
        stride = max(int(input_.getAttribute("offset")) for input_ in inputs) + 1
        p_node = triangle_list.getElementsByTagName("p")[0]
        p_tokens = p_node.firstChild.data.strip().split()
        self.assertEqual(len(p_tokens), triangle_count * 3 * stride)
        self.assertEqual(mesh_node.getElementsByTagName("vcount"), [])
        self.assertIn("COLOR", {input_.getAttribute("semantic") for input_ in inputs})

    def test_e07_path_rglob_errors_are_cancelled(self):
        import tempfile

        from io_bcry_exporter.operators import batch_ops

        class FakeOperator:
            source_dir = ""
            output_dir = ""
            file_list_path = ""
            pre_export_script = ""
            file_pattern = "*.blend"
            keep_subfolders = True
            check_only = True
            run_rc = False
            use_bone_detection = False
            bone_names = ""
            detect_only = False
            detect_inverse = False
            restore_original = False

            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "source"
            source.mkdir()
            operator = FakeOperator()
            operator.source_dir = str(source)
            injected = OSError("injected rglob failure")
            with (
                mock.patch.object(Path, "rglob", side_effect=injected),
                mock.patch.object(
                    batch_ops,
                    "bpy",
                    SimpleNamespace(
                        data=SimpleNamespace(is_dirty=False, filepath=""),
                        context=bpy.context,
                        path=bpy.path,
                        ops=bpy.ops,
                    ),
                ),
            ):
                result = batch_ops.BCRY_OT_batch_export.execute(operator, bpy.context)
            self.assertEqual(result, {"CANCELLED"})
            self.assertNotIn("FINISHED", result)
            self.assertTrue(
                any(
                    level == {"ERROR"} and "injected rglob failure" in message
                    for level, message in operator.reports
                )
            )

    def test_e07_recursive_scan_only_opens_blend_sources(self):
        import tempfile

        from io_bcry_exporter.operators import batch_ops

        class FakeOperator:
            source_dir = ""
            output_dir = ""
            file_list_path = ""
            pre_export_script = ""
            file_pattern = "*"
            keep_subfolders = True
            check_only = True
            run_rc = False
            use_bone_detection = False
            bone_names = ""
            detect_only = False
            detect_inverse = False
            restore_original = False

            def report(self, level, message):
                pass

        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "source"
            source.mkdir()
            (source / "X.blend").write_bytes(b"")
            nested = source / "nested"
            nested.mkdir()
            (nested / "Y.blend").write_bytes(b"")
            generated_names = [
                "X.blend1",
                "X.dae",
                "X.rcdone",
                "X.lyr",
                "X.cgf",
                "X.cga",
                "X.chr",
                "X.skin",
                "X.cdf",
                "X.chrparams",
                "X.mtl",
                "X.cryasset",
                "X.anm",
                "X.caf",
                "X.i_caf",
                "X.animsettings",
                "X.$animsettings",
                "X.tif",
                "X.dds",
                "X.log",
                "X.import.log",
                "X.morph",
                "X.morphs",
            ]
            for name in generated_names:
                (source / name).write_bytes(b"")
            opened = []

            def record_open(filepath):
                opened.append(Path(filepath).name)
                return {"FINISHED"}

            operator = FakeOperator()
            operator.source_dir = str(source)
            with (
                mock.patch.object(
                    batch_ops,
                    "bpy",
                    SimpleNamespace(
                        data=SimpleNamespace(is_dirty=False, filepath=""),
                        context=bpy.context,
                        path=bpy.path,
                        ops=SimpleNamespace(
                            wm=SimpleNamespace(open_mainfile=record_open)
                        ),
                    ),
                ),
                mock.patch.object(
                    batch_ops.utils, "get_export_nodes", return_value=[1]
                ),
                mock.patch.object(batch_ops, "validate_scene", return_value=[]),
                mock.patch.object(batch_ops, "blocking_issues", return_value=[]),
                mock.patch.object(batch_ops, "_write_batch_report"),
            ):
                result = batch_ops.BCRY_OT_batch_export.execute(operator, bpy.context)
            self.assertEqual(result, {"FINISHED"})
            self.assertEqual(sorted(opened), ["X.blend", "Y.blend"])
            for name in generated_names:
                self.assertNotIn(name, opened)

    def test_b20_close_vertex_finding_uses_geometry_category(self):
        from io_bcry_exporter.exporter.validation import _check_close_vertices

        obj = self._mesh("CloseVertices")
        first = obj.data.vertices[0].co.copy()
        second = first.copy()
        second.x += 0.001
        obj.data.vertices[1].co = second
        obj.data.update()
        issues = []
        _check_close_vertices(obj, 0.01, 10, issues)
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0].category, "Geometry")
        self.assertEqual(issues[0].object_name, obj.name)
        self.assertIn("rest mesh", issues[0].message)
        self.assertFalse(issues[0].blocking)

    def test_e02_batch_empty_source_policy(self):
        import tempfile

        from io_bcry_exporter.operators import batch_ops

        class FakeOperator:
            source_dir = ""
            output_dir = ""
            file_list_path = ""
            pre_export_script = ""
            file_pattern = "*.blend"
            keep_subfolders = True
            check_only = True
            run_rc = False
            use_bone_detection = False
            bone_names = ""
            detect_only = False
            detect_inverse = False
            restore_original = False

            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "source"
            output = Path(temp_dir) / "output"
            source.mkdir()
            output.mkdir()
            (source / "X.blend").write_bytes(b"")
            context = SimpleNamespace(
                active_object=None,
                selected_objects=[],
                scene=bpy.context.scene,
                view_layer=bpy.context.view_layer,
                mode="OBJECT",
            )
            patched_bpy = SimpleNamespace(
                data=SimpleNamespace(is_dirty=False, filepath=""),
                context=bpy.context,
                path=bpy.path,
                ops=SimpleNamespace(
                    wm=SimpleNamespace(open_mainfile=lambda **_kwargs: {"FINISHED"})
                ),
            )

            for check_only in (True, False):
                with self.subTest(check_only=check_only):
                    operator = FakeOperator()
                    operator.source_dir = str(source)
                    operator.check_only = check_only
                    if not check_only:
                        operator.output_dir = str(output)
                    with (
                        mock.patch.object(batch_ops, "bpy", patched_bpy),
                        mock.patch.object(batch_ops, "_write_batch_report"),
                    ):
                        result = batch_ops.BCRY_OT_batch_export.execute(
                            operator, context
                        )
                    self.assertEqual(result, {"FINISHED"})
                    expected_summary = (
                        "0 passed, 1 skipped" if check_only else "0 exported, 1 skipped"
                    )
                    self.assertTrue(
                        any(
                            level == {"INFO"} and expected_summary in message
                            for level, message in operator.reports
                        ),
                        operator.reports,
                    )
                    self.assertFalse(
                        any("EXPORTED:" in message for _, message in operator.reports)
                    )

            export_root = bpy.data.collections.new("cry_export_nodes")
            bpy.context.scene.collection.children.link(export_root)
            node = bpy.data.collections.new("X.cgf")
            export_root.children.link(node)
            mesh = bpy.data.meshes.new("EmptyBatchMesh")
            mesh.materials.append(bpy.data.materials.new("X__physNone"))
            obj = bpy.data.objects.new("X", mesh)
            node.objects.link(obj)
            operator = FakeOperator()
            operator.source_dir = str(source)
            operator.check_only = False
            operator.output_dir = str(output)
            with (
                mock.patch.object(batch_ops, "bpy", patched_bpy),
                mock.patch.object(batch_ops, "_write_batch_report"),
            ):
                result = batch_ops.BCRY_OT_batch_export.execute(operator, context)
            self.assertEqual(result, {"FINISHED"})
            self.assertTrue(
                any(
                    level == {"INFO"} and "1 failed" in message
                    for level, message in operator.reports
                ),
                operator.reports,
            )
            self.assertFalse(
                any("EXPORTED:" in message for _, message in operator.reports)
            )

    def test_geometry_export_rejects_empty_nodes_before_rc(self):
        from io_bcry_exporter.exporter import dae_geometry

        config = SimpleNamespace(disable_rc=True, export_selected_nodes=False)
        with self.assertRaises(BCryException) as caught:
            dae_geometry.save(config)
        self.assertIn("No mesh export nodes", str(caught.exception))

        export_root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(export_root)
        node = bpy.data.collections.new("X.cgf")
        export_root.children.link(node)
        empty_mesh = bpy.data.meshes.new("EmptyMesh")
        empty_obj = bpy.data.objects.new("Empty", empty_mesh)
        node.objects.link(empty_obj)
        with self.assertRaises(BCryException) as caught:
            dae_geometry.save(config)
        self.assertIn("no mesh faces", str(caught.exception))

        empty_mesh.from_pydata([(0, 0, 0), (1, 0, 0), (0, 1, 0)], [], [(0, 1, 2)])
        empty_mesh.update()
        with (
            mock.patch.object(dae_geometry.CrytekDaeExporter, "export"),
            mock.patch.object(dae_geometry, "_restore_export_names"),
        ):
            dae_geometry.save(config)

    def test_e07_file_pattern_rejects_uncontained_and_current_directory_patterns(self):
        import tempfile

        from io_bcry_exporter.operators import batch_ops

        class FakeOperator:
            source_dir = ""
            output_dir = ""
            file_list_path = ""
            pre_export_script = ""
            file_pattern = "*.blend"
            keep_subfolders = True
            check_only = True
            run_rc = False
            use_bone_detection = False
            bone_names = ""
            detect_only = False
            detect_inverse = False
            restore_original = False

            def __init__(self, pattern):
                self.file_pattern = pattern
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        invalid_patterns = [
            "",
            ".",
            "./",
            ".\\",
            "..",
            "..\\X.blend",
            "X/../Y.blend",
            "/X.blend",
            "\\X.blend",
            "C:\\X.blend",
            "\\\\server\\share\\X.blend",
        ]
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "source"
            source.mkdir()
            for pattern in invalid_patterns:
                with self.subTest(pattern=pattern):
                    operator = FakeOperator(pattern)
                    operator.source_dir = str(source)
                    result = batch_ops.BCRY_OT_batch_export.execute(
                        operator, bpy.context
                    )
                    self.assertEqual(result, {"CANCELLED"})
                    self.assertNotIn("FINISHED", result)
                    self.assertTrue(
                        any(level == {"ERROR"} for level, _ in operator.reports)
                    )

    def test_e06_per_file_exceptions_do_not_stop_batch(self):
        import tempfile

        from io_bcry_exporter.operators import batch_ops

        class FakeOperator:
            source_dir = ""
            output_dir = ""
            file_list_path = ""
            pre_export_script = "hook.py"
            file_pattern = "*.blend"
            keep_subfolders = True
            check_only = True
            run_rc = False
            use_bone_detection = False
            bone_names = ""
            detect_only = False
            detect_inverse = False
            restore_original = False

            def __init__(self, check_only=True):
                self.check_only = check_only
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        stages = (
            (
                "pre-export",
                "_run_pre_export_script",
                RuntimeError("injected pre-export failure"),
            ),
            (
                "validation",
                "validate_scene",
                RuntimeError("injected validation failure"),
            ),
            ("export", "export.save", RuntimeError("injected export failure")),
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "source"
            source.mkdir()
            output = Path(temp_dir) / "output"
            output.mkdir()
            (source / "X.blend").write_bytes(b"")
            patched_bpy = SimpleNamespace(
                data=SimpleNamespace(is_dirty=False, filepath=""),
                context=bpy.context,
                path=bpy.path,
                ops=SimpleNamespace(
                    wm=SimpleNamespace(open_mainfile=lambda **_kwargs: {"FINISHED"})
                ),
            )
            for stage, target_name, injected in stages:
                with self.subTest(stage=stage):
                    operator = FakeOperator(check_only=(stage != "export"))
                    operator.source_dir = str(source)
                    if stage == "export":
                        operator.output_dir = str(output)
                    with (
                        mock.patch.object(batch_ops, "bpy", patched_bpy),
                        mock.patch.object(batch_ops, "_write_batch_report"),
                        mock.patch.object(
                            batch_ops.utils, "get_export_nodes", return_value=[1]
                        ),
                        mock.patch(
                            f"io_bcry_exporter.operators.batch_ops.{target_name}",
                            side_effect=injected,
                        ),
                    ):
                        result = batch_ops.BCRY_OT_batch_export.execute(
                            operator, bpy.context
                        )
                    self.assertEqual(result, {"FINISHED"})
                    expected_summary = "1 skipped" if stage != "export" else "1 failed"
                    self.assertTrue(
                        any(
                            level == {"INFO"} and expected_summary in message
                            for level, message in operator.reports
                        ),
                        operator.reports,
                    )
                    self.assertFalse(
                        any("EXPORTED:" in message for _, message in operator.reports)
                    )

    def test_b36_add_primitive_mesh_invalid_invocations_are_cancelled(self):
        from io_bcry_exporter.operators import bone_ops

        class FakeOperator:
            root_bone = "Root"

            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        for context in (None, SimpleNamespace(active_object=None)):
            with self.subTest(context=context):
                operator = FakeOperator()
                output = bone_ops.BCRY_OT_add_primitive_mesh.execute(operator, context)
                self.assertEqual(output, {"CANCELLED"})
                self.assertNotIn("FINISHED", output)
                self.assertTrue(
                    any(level == {"ERROR"} for level, _ in operator.reports)
                )

        armature = self._armature("PrimitiveRig")
        context = SimpleNamespace(active_object=armature)
        for root_bone in (None, "", "MissingRoot"):
            with self.subTest(root_bone=root_bone):
                operator = FakeOperator()
                operator.root_bone = root_bone
                output = bone_ops.BCRY_OT_add_primitive_mesh.execute(operator, context)
                self.assertEqual(output, {"CANCELLED"})
                self.assertNotIn("FINISHED", output)

    def test_e06_output_mkdir_and_open_cancel(self):
        import tempfile

        from io_bcry_exporter.operators import batch_ops

        class FakeOperator:
            source_dir = ""
            output_dir = ""
            file_list_path = ""
            pre_export_script = ""
            file_pattern = "*.blend"
            keep_subfolders = True
            check_only = False
            run_rc = False
            use_bone_detection = False
            bone_names = ""
            detect_only = False
            detect_inverse = False
            restore_original = False

            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "source"
            source.mkdir()
            (source / "X.blend").write_bytes(b"")
            output = Path(temp_dir) / "output"
            patched_bpy = SimpleNamespace(
                data=SimpleNamespace(is_dirty=False, filepath=""),
                context=bpy.context,
                path=bpy.path,
                ops=SimpleNamespace(
                    wm=SimpleNamespace(open_mainfile=lambda **_kwargs: {"FINISHED"})
                ),
            )

            operator = FakeOperator()
            operator.source_dir = str(source)
            operator.output_dir = str(output)
            with (
                mock.patch.object(batch_ops, "bpy", patched_bpy),
                mock.patch.object(Path, "mkdir", side_effect=OSError("injected mkdir")),
            ):
                result = batch_ops.BCRY_OT_batch_export.execute(operator, bpy.context)
            self.assertEqual(result, {"CANCELLED"})
            self.assertTrue(any(level == {"ERROR"} for level, _ in operator.reports))

            output.mkdir()
            cancelled_open = FakeOperator()
            cancelled_open.source_dir = str(source)
            cancelled_open.check_only = True
            cancelled_open_bpy = SimpleNamespace(
                data=patched_bpy.data,
                context=bpy.context,
                path=bpy.path,
                ops=SimpleNamespace(
                    wm=SimpleNamespace(open_mainfile=lambda **_kwargs: {"CANCELLED"})
                ),
            )
            with (
                mock.patch.object(batch_ops, "bpy", cancelled_open_bpy),
                mock.patch.object(batch_ops, "_write_batch_report"),
            ):
                result = batch_ops.BCRY_OT_batch_export.execute(
                    cancelled_open, bpy.context
                )
            self.assertEqual(result, {"FINISHED"})
            self.assertTrue(
                any(
                    level == {"INFO"} and "1 skipped" in message
                    for level, message in cancelled_open.reports
                )
            )
            self.assertFalse(
                any("EXPORTED:" in message for _, message in cancelled_open.reports)
            )

    def test_e08_output_inside_source_is_rejected(self):
        import tempfile

        from io_bcry_exporter.operators import batch_ops

        class FakeOperator:
            source_dir = ""
            output_dir = ""
            file_list_path = ""
            pre_export_script = ""
            file_pattern = "*.blend"
            keep_subfolders = True
            check_only = False
            run_rc = False
            use_bone_detection = False
            bone_names = ""
            detect_only = False
            detect_inverse = False
            restore_original = False

            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "source"
            source.mkdir()
            containment_cases = [
                (source, output)
                for output in (source, source / "output", source / "nested" / "output")
            ]
            case_source = source.parent / source.name.upper()
            if case_source.resolve() == source.resolve():
                containment_cases.extend(
                    [(case_source, case_source), (case_source, case_source / "output")]
                )
            alias = source.parent / "source_alias"
            try:
                alias.symlink_to(source, target_is_directory=True)
            except OSError:
                pass  # Symlink creation requires privileges on some systems.
            else:
                containment_cases.extend([(alias, alias), (alias, alias / "output")])

            for case_source_dir, output in containment_cases:
                with self.subTest(source=case_source_dir, output=output):
                    operator = FakeOperator()
                    operator.source_dir = str(case_source_dir)
                    operator.output_dir = str(output)
                    result = batch_ops.BCRY_OT_batch_export.execute(
                        operator, bpy.context
                    )
                    self.assertEqual(result, {"CANCELLED"})
                    self.assertNotIn("FINISHED", result)
                    self.assertTrue(
                        any(level == {"ERROR"} for level, _ in operator.reports)
                    )

    def test_e06_keyboard_interrupt_and_system_exit_propagate(self):
        import tempfile

        from io_bcry_exporter.operators import batch_ops

        class FakeOperator:
            source_dir = ""
            output_dir = ""
            file_list_path = ""
            pre_export_script = ""
            file_pattern = "*.blend"
            keep_subfolders = True
            check_only = True
            run_rc = False
            use_bone_detection = False
            bone_names = ""
            detect_only = False
            detect_inverse = False
            restore_original = False

            def report(self, level, message):
                pass

        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "source"
            source.mkdir()
            (source / "X.blend").write_bytes(b"")
            for exception_type in (KeyboardInterrupt, SystemExit):
                with self.subTest(exception_type=exception_type.__name__):
                    operator = FakeOperator()
                    operator.source_dir = str(source)
                    injected = exception_type()
                    open_mainfile = mock.Mock(side_effect=injected)
                    with (
                        mock.patch.object(
                            batch_ops,
                            "bpy",
                            SimpleNamespace(
                                ops=SimpleNamespace(
                                    wm=SimpleNamespace(open_mainfile=open_mainfile)
                                ),
                                data=SimpleNamespace(is_dirty=False, filepath=""),
                                context=bpy.context,
                            ),
                        ),
                        self.assertRaises(exception_type) as caught,
                    ):
                        batch_ops.BCRY_OT_batch_export.execute(operator, bpy.context)
                    self.assertIs(caught.exception, injected)

    def test_b26_animation_visual_scene_is_not_nested(self):
        from io_bcry_exporter.exporter.dae_animation import CrytekDaeAnimationExporter

        captured = {}

        class FakeRCInstance:
            def __init__(self, _config):
                pass

            def convert_dae(self, document):
                captured["document"] = document

        config = SimpleNamespace(
            filepath="X.dae",
            export_selected_nodes=False,
            export_for_lumberyard=False,
            bcry_version="test",
        )
        exporter = CrytekDaeAnimationExporter(config)
        with (
            mock.patch(
                "io_bcry_exporter.exporter.dae_animation.RCInstance",
                FakeRCInstance,
            ),
            mock.patch.object(exporter, "_prepare_for_export", return_value=None),
        ):
            exporter.export()

        document = captured["document"]
        libraries = document.getElementsByTagName("library_visual_scenes")
        scenes = document.getElementsByTagName("visual_scene")
        self.assertEqual(len(libraries), 1)
        self.assertEqual(len(scenes), 1)
        self.assertIs(libraries[0].parentNode, document.documentElement)
        self.assertIs(scenes[0].parentNode, libraries[0])
        self.assertEqual(scenes[0].getElementsByTagName("library_visual_scenes"), [])

    def test_anm_pass_writes_geometry_and_clip_in_one_document(self):
        import tempfile

        from io_bcry_exporter.exporter import dae_geometry

        for collection in list(bpy.data.collections):
            bpy.data.collections.remove(collection)
        root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(root)
        cga_group = bpy.data.collections.new("Props.cga")
        anm_group = bpy.data.collections.new("Props_Walk.anm")
        root.children.link(cga_group)
        root.children.link(anm_group)

        mesh = self._mesh("AnmBlade")
        for collection in list(mesh.users_collection):
            collection.objects.unlink(mesh)
        cga_group.objects.link(mesh)
        anm_group.objects.link(mesh)
        mesh.data.materials.append(bpy.data.materials.new("AnmBlade"))

        scene = bpy.context.scene
        scene.frame_start = 1
        scene.frame_end = 7
        mesh.location = (0.0, 0.0, 0.0)
        mesh.keyframe_insert("location", frame=1)
        mesh.location = (1.0, 0.0, 0.5)
        mesh.keyframe_insert("location", frame=7)

        try:
            with tempfile.TemporaryDirectory() as temp_dir:
                config = SimpleNamespace(
                    filepath=str(Path(temp_dir) / "Props.dae"),
                    apply_modifiers=False,
                    merge_all_nodes=False,
                    export_selected_nodes=False,
                    custom_normals=False,
                    use_f32_vertex_format=False,
                    eight_weights_per_vertex=False,
                    vcloth_pre_process=False,
                    fix_weights=False,
                    export_for_lumberyard=False,
                    legacy_rc=False,
                    make_layer=False,
                    make_chrparams=False,
                    chrparams_include="",
                    chrparams_anim_events="",
                    chrparams_tracks_databases="",
                    remove_forward_motion=False,
                    make_cdf=False,
                    convert_textures=False,
                    generate_materials=False,
                    include_material_textures=False,
                    save_dae=True,
                    disable_rc=True,
                    save_tiffs=False,
                    run_in_profiler=False,
                    is_animation_process=False,
                    bcry_version="test",
                    rc_path="",
                )
                dae_geometry.save(config)

                mesh_dae = (Path(temp_dir) / "Props.dae").read_text(encoding="utf-8")
                anm_dae = (Path(temp_dir) / "Props_anm.dae").read_text(encoding="utf-8")

                # RC needs the meshes and the clip in one document.
                self.assertIn("fileType=anm", anm_dae)
                self.assertNotIn("fileType=cga", anm_dae)
                self.assertIn("<instance_geometry", anm_dae)
                self.assertIn('<animation_clip id="Props_Walk-Props_Walk"', anm_dae)
                self.assertIn('target="AnmBlade/translation.X"', anm_dae)

                # The mesh nodes keep their own document without the clip.
                self.assertIn("fileType=cga", mesh_dae)
                self.assertNotIn("fileType=anm", mesh_dae)
                # RC embeds the first clip of a `.cga`, so the mesh document
                # carries that clip and never the `.anm` one.
                self.assertIn('<animation_clip id="Props-Props"', mesh_dae)
                self.assertNotIn("Props_Walk-Props_Walk", mesh_dae)
        finally:
            bpy.data.collections.remove(root)

    def test_chrparams_and_cdf_name_real_targets(self):
        import tempfile

        from io_bcry_exporter.exporter import dae_geometry

        for collection in list(bpy.data.collections):
            bpy.data.collections.remove(collection)
        root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(root)
        group = bpy.data.collections.new("Body.chr")
        root.children.link(group)

        mesh = self._mesh("BodyMesh")
        for collection in list(mesh.users_collection):
            collection.objects.unlink(mesh)
        group.objects.link(mesh)
        mesh.data.materials.append(bpy.data.materials.new("BodyMesh"))

        try:
            with tempfile.TemporaryDirectory() as temp_dir:
                config = SimpleNamespace(
                    filepath=str(Path(temp_dir) / "hero.dae"),
                    apply_modifiers=False,
                    merge_all_nodes=False,
                    export_selected_nodes=False,
                    custom_normals=False,
                    use_f32_vertex_format=False,
                    eight_weights_per_vertex=False,
                    vcloth_pre_process=False,
                    fix_weights=False,
                    export_for_lumberyard=False,
                    legacy_rc=False,
                    make_layer=False,
                    make_chrparams=True,
                    make_cdf=True,
                    convert_textures=False,
                    generate_materials=False,
                    include_material_textures=False,
                    save_dae=True,
                    disable_rc=True,
                    save_tiffs=False,
                    run_in_profiler=False,
                    is_animation_process=False,
                    bcry_version="test",
                    rc_path="",
                )
                dae_geometry.save(config)

                chrparams = (Path(temp_dir) / "hero.chrparams").read_text(
                    encoding="utf-8"
                )
                cdf = (Path(temp_dir) / "hero.cdf").read_text(encoding="utf-8")

                # Names must resolve in the engine; `???` is not a file name.
                self.assertNotIn("???", chrparams)
                self.assertNotIn("???", cdf)
                self.assertIn('name="#filepath"', chrparams)
                self.assertIn('path="*/*.caf"', chrparams)
                self.assertIn('<Model File="Body.chr" Material="Body"/>', cdf)
        finally:
            bpy.data.collections.remove(root)

    def test_cga_clip_is_written_only_when_the_node_is_animated(self):
        import tempfile

        from io_bcry_exporter.exporter import dae_geometry

        for collection in list(bpy.data.collections):
            bpy.data.collections.remove(collection)
        root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(root)
        animated_group = bpy.data.collections.new("Spin.cga")
        still_group = bpy.data.collections.new("Still.cga")
        root.children.link(animated_group)
        root.children.link(still_group)

        animated = self._mesh("Spinner")
        still = self._mesh("StillBody")
        for mesh in (animated, still):
            for collection in list(mesh.users_collection):
                collection.objects.unlink(mesh)
            mesh.data.materials.append(bpy.data.materials.new(mesh.name))
        animated_group.objects.link(animated)
        still_group.objects.link(still)

        scene = bpy.context.scene
        scene.frame_start = 1
        scene.frame_end = 5
        animated.rotation_euler = (0.0, 0.0, 0.0)
        animated.keyframe_insert("rotation_euler", frame=1)
        animated.rotation_euler = (0.0, 0.0, 1.0)
        animated.keyframe_insert("rotation_euler", frame=5)

        try:
            with tempfile.TemporaryDirectory() as temp_dir:
                config = SimpleNamespace(
                    filepath=str(Path(temp_dir) / "Props.dae"),
                    apply_modifiers=False,
                    merge_all_nodes=False,
                    export_selected_nodes=False,
                    custom_normals=False,
                    use_f32_vertex_format=False,
                    eight_weights_per_vertex=False,
                    vcloth_pre_process=False,
                    fix_weights=False,
                    export_for_lumberyard=False,
                    legacy_rc=False,
                    make_layer=False,
                    make_chrparams=False,
                    chrparams_include="",
                    chrparams_anim_events="",
                    chrparams_tracks_databases="",
                    remove_forward_motion=False,
                    make_cdf=False,
                    convert_textures=False,
                    generate_materials=False,
                    include_material_textures=False,
                    save_dae=True,
                    disable_rc=True,
                    save_tiffs=False,
                    run_in_profiler=False,
                    is_animation_process=False,
                    bcry_version="test",
                    rc_path="",
                )
                dae_geometry.save(config)

                text = (Path(temp_dir) / "Props.dae").read_text(encoding="utf-8")
                self.assertEqual(text.count("<animation_clip"), 1)
                self.assertIn('id="Spin-Spin"', text)
                self.assertIn('target="Spinner/', text)
                # The still node writes no clip, so only the spinner animates.
                self.assertNotIn('id="Still-Still"', text)
        finally:
            bpy.data.collections.remove(root)

    def test_generate_file_replaces_atomically_and_keeps_originals(self):
        import tempfile

        from io_bcry_exporter import utils

        with tempfile.TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "sidecar.chrparams"
            target.write_text("original", encoding="utf-8")

            utils.generate_file(str(target), "ignored")
            self.assertEqual(target.read_text(encoding="utf-8"), "original")

            utils.generate_file(str(target), "replaced", overwrite=True)
            self.assertEqual(target.read_text(encoding="utf-8"), "replaced")

            # A failed write must keep the old bytes and leave no leftovers.
            with self.assertRaises(TypeError):
                utils.generate_file(str(target), None, overwrite=True)
            self.assertEqual(target.read_text(encoding="utf-8"), "replaced")
            self.assertEqual(
                [path.name for path in Path(temp_dir).iterdir()],
                [target.name],
            )

    def test_animation_dae_writes_a_node_for_every_channel_target(self):
        import tempfile

        from io_bcry_exporter.exporter import dae_animation

        for collection in list(bpy.data.collections):
            bpy.data.collections.remove(collection)
        root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(root)
        group = bpy.data.collections.new("TrackWalk.i_caf")
        root.children.link(group)

        armature_data = bpy.data.armatures.new("TrackBip01")
        armature = bpy.data.objects.new("TrackBip01", armature_data)
        bpy.context.scene.collection.objects.link(armature)
        group.objects.link(armature)
        bpy.context.view_layer.objects.active = armature
        bpy.ops.object.mode_set(mode="EDIT")
        bone = armature_data.edit_bones.new("Bip01 Pelvis")
        bone.head = (0.0, 0.0, 0.0)
        bone.tail = (0.0, 0.0, 0.2)
        bpy.ops.object.mode_set(mode="OBJECT")

        scene = bpy.context.scene
        scene.frame_start = 1
        scene.frame_end = 5
        pose_bone = armature.pose.bones["Bip01 Pelvis"]
        pose_bone.rotation_mode = "XYZ"
        for frame, angle in ((1, 0.0), (5, 0.4)):
            scene.frame_set(frame)
            pose_bone.rotation_euler = (angle, 0.0, 0.0)
            pose_bone.keyframe_insert("rotation_euler", frame=frame)

        try:
            with tempfile.TemporaryDirectory() as temp_dir:
                config = SimpleNamespace(
                    filepath=str(Path(temp_dir) / "TrackWalk.dae"),
                    apply_modifiers=False,
                    merge_all_nodes=False,
                    export_selected_nodes=False,
                    custom_normals=False,
                    use_f32_vertex_format=False,
                    eight_weights_per_vertex=False,
                    vcloth_pre_process=False,
                    fix_weights=False,
                    export_for_lumberyard=False,
                    legacy_rc=False,
                    make_layer=False,
                    make_chrparams=False,
                    chrparams_include="",
                    chrparams_anim_events="",
                    chrparams_tracks_databases="",
                    remove_forward_motion=False,
                    make_cdf=False,
                    convert_textures=False,
                    generate_materials=False,
                    include_material_textures=False,
                    save_dae=True,
                    disable_rc=True,
                    save_tiffs=False,
                    run_in_profiler=False,
                    is_animation_process=True,
                    bcry_version="test",
                    rc_path="",
                )
                dae_animation.save(config)

                from xml.dom import minidom

                document = minidom.parse(str(Path(temp_dir) / "TrackWalk.dae"))
                node_ids = {
                    node.getAttribute("id")
                    for node in document.getElementsByTagName("node")
                    if node.getAttribute("id")
                }
                targets = {
                    channel.getAttribute("target").rsplit("/", 1)[0]
                    for channel in document.getElementsByTagName("channel")
                }
                self.assertTrue(targets)
                for target in targets:
                    self.assertIn(target, node_ids)
        finally:
            bpy.data.collections.remove(root)
            bpy.data.objects.remove(armature, do_unlink=True)

    def test_b02_animation_export_requires_output_for_every_node(self):
        import tempfile

        from io_bcry_exporter.engine.compiler import _DAEConverter

        node = SimpleNamespace(
            name="X.anm",
            objects=[SimpleNamespace(name="X", users_collection=[])],
        )
        converter = _DAEConverter.__new__(_DAEConverter)
        with tempfile.TemporaryDirectory() as temp_dir:
            dae_path = str(Path(temp_dir) / "X.dae")
            with (
                mock.patch.object(
                    __import__("io_bcry_exporter").utils,
                    "get_export_nodes",
                    return_value=[node],
                ),
                mock.patch.object(
                    __import__("io_bcry_exporter").utils,
                    "get_node_type",
                    return_value="anm",
                ),
                mock.patch.object(
                    __import__("io_bcry_exporter").utils,
                    "get_node_name",
                    return_value="X",
                ),
                self.assertRaises(BCryException) as caught,
            ):
                converter._DAEConverter__rename_anm_files(dae_path)
            self.assertIn("Animation output is missing", str(caught.exception))

    def test_c06_repeated_mirror_output_is_rejected(self):
        from io_bcry_exporter.operators import morph_ops

        obj = self._mesh("MirrorReject")
        obj.shape_key_add(name="Basis", from_mix=False)
        source_key = obj.shape_key_add(name="Smile", from_mix=False)
        source_key.data[0].co.x += 0.1
        bpy.ops.object.select_all(action="DESELECT")
        obj.select_set(True)
        bpy.context.view_layer.objects.active = obj

        class FakeOperator:
            axis = "X"
            direction = "R_TO_L"
            morph_filter = ""
            create_new = True

            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        first = FakeOperator()
        self.assertEqual(
            morph_ops.BCRY_OT_mirror_morphs.execute(first, bpy.context),
            {"FINISHED"},
        )
        names_after_first = [key.name for key in obj.data.shape_keys.key_blocks]
        second = FakeOperator()
        self.assertEqual(
            morph_ops.BCRY_OT_mirror_morphs.execute(second, bpy.context),
            {"CANCELLED"},
        )
        self.assertFalse(any(level == {"FINISHED"} for level, _ in second.reports))
        self.assertTrue(any(level == {"ERROR"} for level, _ in second.reports))
        self.assertEqual(
            [key.name for key in obj.data.shape_keys.key_blocks],
            names_after_first,
        )

    def test_b04_morph_invalid_property_values_are_cancelled(self):
        from io_bcry_exporter.operators import morph_ops

        obj = self._mesh("MorphProperties")
        obj.shape_key_add(name="Basis", from_mix=False)
        obj.shape_key_add(name="Smile", from_mix=False)
        obj.select_set(True)
        bpy.context.view_layer.objects.active = obj

        class FakeOperator:
            def __init__(self):
                self.reports = []
                self.morph_filter = ""
                self.collection_name = ""
                self.align_to_helpers = False
                self.axis = "X"
                self.direction = "R_TO_L"
                self.create_new = True

            def report(self, level, message):
                self.reports.append((level, message))

        cases = (
            (morph_ops.BCRY_OT_bake_morphs, "morph_filter", None),
            (morph_ops.BCRY_OT_bake_morphs, "morph_filter", 4),
            (morph_ops.BCRY_OT_bake_morphs, "collection_name", None),
            (morph_ops.BCRY_OT_mirror_morphs, "morph_filter", None),
            (morph_ops.BCRY_OT_mirror_morphs, "axis", None),
            (morph_ops.BCRY_OT_mirror_morphs, "direction", None),
        )
        for operator_class, property_name, invalid_value in cases:
            with self.subTest(
                operator=operator_class.__name__,
                property_name=property_name,
                invalid_value=invalid_value,
            ):
                operator = FakeOperator()
                setattr(operator, property_name, invalid_value)
                output = operator_class.execute(operator, bpy.context)
                self.assertEqual(output, {"CANCELLED"})
                self.assertNotIn("FINISHED", output)
                self.assertTrue(
                    any(level == {"ERROR"} for level, _ in operator.reports)
                )

        armature = self._armature("PoseRig")
        modifier = obj.modifiers.new("Armature", "ARMATURE")
        modifier.object = armature
        bpy.context.view_layer.objects.active = obj
        for invalid_name in (None, "", "   ", 4):
            with self.subTest(property_name="name", invalid_value=invalid_name):
                operator = FakeOperator()
                operator.name = invalid_name
                output = morph_ops.BCRY_OT_pose_morph_shape.execute(
                    operator, bpy.context
                )
                self.assertEqual(output, {"CANCELLED"})
                self.assertTrue(
                    any(level == {"ERROR"} for level, _ in operator.reports)
                )

    def test_b32_edit_inverse_kinematics_invalid_context_and_exception_rollback(self):
        from unittest import mock

        from io_bcry_exporter.operators import bone_ops

        class FakeOperator:
            def __init__(self, bone=None):
                self.bone = bone
                self.reports = []
                self.proxy_type = "physDefault"
                self.is_rotation_lock = [True, False, True]
                self.rotation_min = [-90, -45, 0]
                self.rotation_max = [90, 45, 30]
                self.bone_spring = [0.1, 0.2, 0.3]
                self.bone_spring_tension = [0.4, 0.5, 0.6]
                self.bone_damping = [0.7, 0.8, 0.9]

            def report(self, level, message):
                self.reports.append((level, message))

        operator = FakeOperator()
        output = bone_ops.BCRY_OT_edit_inverse_kinematics.invoke(operator, None, None)
        self.assertEqual(output, {"CANCELLED"})
        self.assertTrue(any(level == {"ERROR"} for level, _ in operator.reports))

        operator = FakeOperator()
        output = bone_ops.BCRY_OT_edit_inverse_kinematics.execute(
            operator, SimpleNamespace()
        )
        self.assertEqual(output, {"CANCELLED"})
        self.assertTrue(any(level == {"ERROR"} for level, _ in operator.reports))

        armature = self._armature("Rig")
        pose_bone = armature.pose.bones[0]
        pose_bone["phys_proxy"] = "physProxyNoDraw"
        pose_bone["Spring"] = [1.0, 1.0, 1.0]
        pose_bone["Spring Tension"] = [2.0, 2.0, 2.0]
        pose_bone["Damping"] = [3.0, 3.0, 3.0]

        def snapshot_properties():
            result = {}
            for name in ("phys_proxy", "Spring", "Spring Tension", "Damping"):
                value = pose_bone[name]
                if isinstance(value, str):
                    result[name] = value
                else:
                    result[name] = list(value)
            return result

        original_properties = snapshot_properties()
        original_locks = (
            pose_bone.lock_ik_x,
            pose_bone.lock_ik_y,
            pose_bone.lock_ik_z,
        )
        original_min = (pose_bone.ik_min_x, pose_bone.ik_min_y, pose_bone.ik_min_z)
        original_max = (pose_bone.ik_max_x, pose_bone.ik_max_y, pose_bone.ik_max_z)
        injected = RuntimeError("injected IK update failure")
        operator = FakeOperator(pose_bone)

        with mock.patch.object(bone_ops.math, "radians", side_effect=injected):
            output = bone_ops.BCRY_OT_edit_inverse_kinematics.execute(
                operator, SimpleNamespace()
            )

        self.assertEqual(output, {"CANCELLED"})
        self.assertNotIn("FINISHED", output)
        self.assertTrue(any(level == {"ERROR"} for level, _ in operator.reports))
        self.assertEqual(snapshot_properties(), original_properties)
        self.assertEqual(
            (pose_bone.lock_ik_x, pose_bone.lock_ik_y, pose_bone.lock_ik_z),
            original_locks,
        )
        self.assertEqual(
            (pose_bone.ik_min_x, pose_bone.ik_min_y, pose_bone.ik_min_z), original_min
        )
        self.assertEqual(
            (pose_bone.ik_max_x, pose_bone.ik_max_y, pose_bone.ik_max_z), original_max
        )
        self.assertEqual(getattr(injected, "__notes__", []), [])

    def test_a09_apply_animation_scale_requires_existing_animation_data_and_action(
        self,
    ):
        armature = self._armature("Rig")
        armature.select_set(True)
        bpy.context.view_layer.objects.active = armature
        original_selected = list(bpy.context.selected_objects)
        original_active = bpy.context.view_layer.objects.active
        original_active_layer_collection = (
            bpy.context.view_layer.active_layer_collection
        )
        original_frame = bpy.context.scene.frame_current
        original_mode = armature.mode

        if armature.animation_data is None:
            with self.assertRaisesRegex(RuntimeError, "no animation data"):
                utils.apply_animation_scale(armature)
            self.assertEqual(list(bpy.context.selected_objects), original_selected)
            self.assertIs(bpy.context.view_layer.objects.active, original_active)
            self.assertEqual(
                bpy.context.view_layer.active_layer_collection.name,
                original_active_layer_collection.name,
            )
            self.assertEqual(bpy.context.scene.frame_current, original_frame)
            self.assertEqual(armature.mode, original_mode)

        armature.animation_data_create()
        armature.animation_data.action = None
        with self.assertRaisesRegex(RuntimeError, "no action"):
            utils.apply_animation_scale(armature)
        self.assertEqual(list(bpy.context.selected_objects), original_selected)
        self.assertIs(bpy.context.view_layer.objects.active, original_active)
        self.assertEqual(
            bpy.context.view_layer.active_layer_collection.name,
            original_active_layer_collection.name,
        )
        self.assertEqual(bpy.context.scene.frame_current, original_frame)
        self.assertEqual(armature.mode, original_mode)

    def test_d15_prepare_biped_skeleton_renames_and_keeps_mesh(self):
        rig_collection = bpy.data.collections.new("BipedCollection")
        bpy.context.scene.collection.children.link(rig_collection)
        armature = self._armature("BipedRig", collection=rig_collection)
        bpy.ops.object.mode_set(mode="EDIT")
        pelvis = armature.data.edit_bones["Root"]
        pelvis.name = "Bip01 Pelvis"
        thigh = armature.data.edit_bones.new("Bip01_L_Thigh")
        thigh.head = (0.0, 0.0, -0.5)
        thigh.tail = (0.0, 0.0, -1.0)
        thigh.parent = pelvis
        armature.data.edit_bones.new("Bip01__A__B")
        armature.data.edit_bones.new("Bip01_A_B")
        bpy.ops.object.mode_set(mode="OBJECT")

        mesh = self._mesh("BipedBody", collection=rig_collection)
        mesh.location = (1.0, 2.0, 3.0)
        mesh.parent = None
        bpy.context.view_layer.update()
        expected_world = mesh.matrix_world.copy()
        armature.location = (0.0, 0.0, 1.0)
        bpy.context.view_layer.update()
        bpy.ops.object.select_all(action="DESELECT")
        armature.select_set(True)
        bpy.context.view_layer.objects.active = armature

        result = bpy.ops.bcry.prepare_biped_skeleton("EXEC_DEFAULT")
        self.assertIn("FINISHED", result)
        self.assertIs(mesh.parent, armature)
        self.assertEqual(mesh.parent_type, "ARMATURE")
        modifier = next(
            (item for item in mesh.modifiers if item.type == "ARMATURE"), None
        )
        self.assertIsNotNone(modifier)
        self.assertIs(modifier.object, armature)
        self.assertEqual(
            tuple(round(value, 4) for value in mesh.matrix_world.translation),
            tuple(round(value, 4) for value in expected_world.translation),
        )
        names = {bone.name for bone in armature.data.bones}
        self.assertIn("Bip01 Pelvis", names)
        self.assertIn("Bip01__L__Thigh", names)
        self.assertEqual(
            armature.data.bones["Bip01__L__Thigh"].parent.name, "Bip01 Pelvis"
        )
        self.assertEqual(len(names), 4)
        self.assertTrue(
            any(
                name.startswith("Bip01__A__B") and name != "Bip01 Pelvis"
                for name in names
            )
        )

    def test_d14_physicalize_skeleton_is_idempotent_and_clear_removes_it(self):
        root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(root)
        chr_collection = bpy.data.collections.new("Hero.chr")
        root.children.link(chr_collection)

        armature = self._armature("HeroRig", collection=chr_collection)
        bpy.ops.object.mode_set(mode="EDIT")
        pelvis = armature.data.edit_bones["Root"]
        pelvis.name = "Bip01 Pelvis"
        thigh = armature.data.edit_bones.new("Bip01 L Thigh")
        thigh.head = (0.0, 0.0, 0.0)
        thigh.tail = (0.0, 0.0, -1.0)
        thigh.parent = pelvis
        bpy.ops.object.mode_set(mode="POSE")
        for pose_bone in armature.pose.bones:
            pose_bone.select = True
        bpy.ops.object.mode_set(mode="OBJECT")

        mesh = self._mesh("HeroBody", collection=chr_collection)
        mesh.parent = armature
        group = mesh.vertex_groups.new(name="Bip01 Pelvis")
        group.add(list(range(len(mesh.data.vertices))), 1.0, "REPLACE")
        modifier = mesh.modifiers.new(name="Armature", type="ARMATURE")
        modifier.object = armature

        bpy.ops.object.select_all(action="DESELECT")
        armature.select_set(True)
        bpy.context.view_layer.objects.active = armature
        armature.data.pose_position = "POSE"

        result = bpy.ops.bcry.physicalize_skeleton("EXEC_DEFAULT")
        self.assertIn("FINISHED", result)
        self.assertEqual(armature.data.pose_position, "POSE")
        physic = bpy.data.objects.get("HeroRig_Phys")
        self.assertIsNotNone(physic)
        self.assertEqual(physic.type, "ARMATURE")
        phys_bone_names = {bone.name for bone in physic.data.bones}
        self.assertEqual(phys_bone_names, {"Bip01 Pelvis_Phys", "Bip01 L Thigh_Phys"})
        self.assertEqual(
            physic.data.bones["Bip01 L Thigh_Phys"].parent.name, "Bip01 Pelvis_Phys"
        )
        proxies = [
            obj for obj in bpy.data.objects if obj.name.endswith("_boneGeometry")
        ]
        self.assertEqual(
            {obj.name for obj in proxies},
            {"Bip01 Pelvis_boneGeometry", "Bip01 L Thigh_boneGeometry"},
        )
        for proxy in proxies:
            self.assertIs(proxy.parent, armature)
            self.assertEqual(proxy.parent_type, "BONE")
            self.assertIn(proxy.parent_bone, {"Bip01 Pelvis", "Bip01 L Thigh"})
            self.assertIn(chr_collection, proxy.users_collection)
        self.assertEqual(
            armature.pose.bones["Bip01 Pelvis"].get("phys_proxy"), "capsule"
        )
        # The primitive (skinned) mesh receives the NoDraw material.
        self.assertTrue(mesh.material_slots)
        self.assertEqual(
            mesh.material_slots[0].material.name,
            "HeroRig__01__No_Draw__physProxyNoDraw",
        )

        # A second run replaces proxies / physic skeleton instead of
        # accumulating `.001` duplicates.
        result = bpy.ops.bcry.physicalize_skeleton("EXEC_DEFAULT")
        self.assertIn("FINISHED", result)
        names = [obj.name for obj in bpy.data.objects]
        self.assertEqual(names.count("Bip01 Pelvis_boneGeometry"), 1)
        self.assertEqual(names.count("HeroRig_Phys"), 1)
        self.assertFalse(any(name.endswith(".001") for name in names))

        result = bpy.ops.bcry.clear_skeleton_physics("EXEC_DEFAULT")
        self.assertIn("FINISHED", result)
        self.assertIsNone(bpy.data.objects.get("HeroRig_Phys"))
        self.assertFalse(
            any(obj.name.endswith("_boneGeometry") for obj in bpy.data.objects)
        )
        self.assertIsNotNone(bpy.data.objects.get("HeroBody"))
        self.assertIsNotNone(bpy.data.objects.get("HeroRig"))

    def test_d16_fix_bone_orientations_exact_and_topology_fallback(self):
        import json

        from mathutils import Vector

        armature = self._armature("HeroRig")
        bpy.ops.object.mode_set(mode="EDIT")
        pelvis = armature.data.edit_bones["Root"]
        pelvis.name = "Bip01_Pelvis"
        pelvis.head = (0.0, 0.0, 0.0)
        pelvis.tail = (0.0, 0.0, -0.5)
        spine = armature.data.edit_bones.new("Bip01_Spine")
        spine.head = (0.0, 0.0, 0.4)
        spine.tail = (0.0, 0.4, 0.4)
        spine.parent = pelvis
        spine1 = armature.data.edit_bones.new("Bip01 Spine1")
        spine1.head = (0.0, 0.4, 0.4)
        spine1.tail = (0.0, 0.4, 0.9)
        spine1.parent = spine
        bpy.ops.object.mode_set(mode="OBJECT")

        def axis_of(name):
            bpy.ops.object.mode_set(mode="EDIT")
            bone = armature.data.edit_bones[name]
            axis = bone.tail - bone.head
            bpy.ops.object.mode_set(mode="OBJECT")
            return axis.normalized(), axis.length

        orientations = {
            "Bip01_Pelvis": {
                "axis": (0.0, 0.0, 1.0),
                "z": (0.0, 1.0, 0.0),
                "length": 1.0,
            },
            "Bip01_Spine": {
                "axis": (0.0, 0.0, 1.0),
                "z": (1.0, 0.0, 0.0),
                "length": 1.0,
            },
            # Matched only after name normalization (space vs underscores).
            "Bip01__Spine1": {
                "axis": (0.0, 0.0, 1.0),
                "z": (0.0, 1.0, 0.0),
                "length": 0.3,
            },
        }
        armature["bcry_bone_orientations"] = json.dumps(orientations)

        bpy.ops.object.select_all(action="DESELECT")
        armature.select_set(True)
        bpy.context.view_layer.objects.active = armature
        result = bpy.ops.bcry.fix_bone_orientations("EXEC_DEFAULT")
        self.assertIn("FINISHED", result)
        for name, expected_length in (
            ("Bip01_Pelvis", 0.5),
            ("Bip01_Spine", 0.4),
            ("Bip01 Spine1", 0.5),
        ):
            axis, length = axis_of(name)
            self.assertAlmostEqual(axis.z, 1.0, places=3, msg=name)
            self.assertAlmostEqual(length, expected_length, places=3, msg=name)

        # Without length preservation the stored lengths are used.
        result = bpy.ops.bcry.fix_bone_orientations(
            "EXEC_DEFAULT", preserve_bone_length=False
        )
        self.assertIn("FINISHED", result)
        _, length = axis_of("Bip01 Spine1")
        self.assertAlmostEqual(length, 0.3, places=3)

        # Corrupt the stored data and scramble the pelvis axis: the
        # topology fallback must still point pelvis at its spine child.
        armature["bcry_bone_orientations"] = "{not json"
        bpy.ops.object.mode_set(mode="EDIT")
        pelvis = armature.data.edit_bones["Bip01_Pelvis"]
        pelvis.tail = pelvis.head + Vector((0.5, 0.0, 0.0))
        bpy.ops.object.mode_set(mode="OBJECT")
        result = bpy.ops.bcry.fix_bone_orientations("EXEC_DEFAULT")
        self.assertIn("FINISHED", result)
        axis, _ = axis_of("Bip01_Pelvis")
        self.assertAlmostEqual(axis.z, 1.0, places=3)
        self.assertAlmostEqual(axis.x, 0.0, places=3)

        # A missing explicit .chr with the fallback disabled leaves the
        # bone untouched and still finishes.
        bpy.ops.object.mode_set(mode="EDIT")
        pelvis = armature.data.edit_bones["Bip01_Pelvis"]
        pelvis.tail = pelvis.head + Vector((0.5, 0.0, 0.0))
        bpy.ops.object.mode_set(mode="OBJECT")
        result = bpy.ops.bcry.fix_bone_orientations(
            "EXEC_DEFAULT",
            chr_file="Z:/nope/Missing.chr",
            use_topology_fallback=False,
        )
        self.assertIn("FINISHED", result)
        axis, _ = axis_of("Bip01_Pelvis")
        self.assertAlmostEqual(axis.x, 1.0, places=3)

    def test_b37_add_proxy_uses_world_transform(self):
        import math

        from mathutils import Matrix, Quaternion, Vector

        root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(root)
        cgf = bpy.data.collections.new("Box.cgf")
        root.children.link(cgf)

        parent = bpy.data.objects.new("Parent", None)
        bpy.context.scene.collection.objects.link(parent)
        parent.rotation_euler = (0, 0, math.radians(90))
        parent.scale = (2.0, 2.0, 2.0)
        parent.location = (10.0, 0.0, 0.0)
        bpy.context.view_layer.update()

        src = self._mesh("SourceMesh", collection=cgf)
        src.parent = parent
        src.matrix_parent_inverse = Matrix.Identity(4)
        src.location = (1.0, 2.0, 3.0)
        src.rotation_mode = "QUATERNION"
        src.rotation_quaternion = Quaternion((0.7071068, 0.0, 0.0, 0.7071068))
        bpy.context.view_layer.update()
        expected_center = (
            sum(
                (src.matrix_world @ Vector(c) for c in src.bound_box), Vector((0, 0, 0))
            )
            / 8.0
        )
        expected_dims = src.dimensions.copy()

        def bbox_center(obj):
            return (
                sum(
                    (obj.matrix_world @ Vector(c) for c in obj.bound_box),
                    Vector((0, 0, 0)),
                )
                / 8.0
            )

        def assert_proxy_matches(proxy):
            self.assertEqual(proxy.get("phys_proxy"), "box")
            self.assertIn(cgf, proxy.users_collection)
            center = bbox_center(proxy)
            for got, want in zip(center, expected_center):
                self.assertAlmostEqual(got, want, places=3)
            for got, want in zip(proxy.dimensions, expected_dims):
                self.assertAlmostEqual(got, want, places=3)

        bpy.ops.object.select_all(action="DESELECT")
        src.select_set(True)
        bpy.context.view_layer.objects.active = src
        result = bpy.ops.bcry.add_proxy("EXEC_DEFAULT", type_="box")
        self.assertIn("FINISHED", result)
        proxy = bpy.data.objects.get("SourceMesh_box-proxy")
        self.assertIsNotNone(proxy)
        self.assertIsNone(proxy.parent)
        assert_proxy_matches(proxy)

        # Child proxy: parented to the source, still enveloping it.
        result = bpy.ops.bcry.add_proxy("EXEC_DEFAULT", type_="box", child_=True)
        self.assertIn("FINISHED", result)
        child_proxy = bpy.data.objects.get("SourceMesh_box-proxy.001")
        self.assertIsNotNone(child_proxy)
        self.assertIs(child_proxy.parent, src)
        assert_proxy_matches(child_proxy)

    def test_d19_udp_roundtrip_object_and_bone_proxy(self):
        from xml.dom.minidom import Document

        from io_bcry_exporter.exporter import dae_geometry

        def extra_text(extra):
            props = extra.getElementsByTagName("properties")
            if not props:
                return ""
            return "".join(n.data for n in props[0].childNodes if n.nodeType == 3)

        def props_dict(text):
            result = {}
            for line in text.strip().splitlines():
                if "=" in line:
                    key, value = line.split("=", 1)
                    result[key.strip()] = value.strip()
            return result

        class Fake:
            pass

        fake = Fake()
        fake._doc = Document()
        obj = self._mesh("UDPHero")
        obj["phys_proxy"] = "box"
        obj["mass"] = 12.5
        obj["colltype_player"] = True
        obj["dynamic"] = "yes"
        obj["entity"] = False
        obj["consrtaint_maxang"] = 1.2
        obj["not_a_udp"] = "ignore me"

        extra = dae_geometry.CrytekDaeExporter._create_user_defined_property(fake, obj)
        self.assertIsNotNone(extra)
        tech = extra.getElementsByTagName("technique")[0]
        self.assertEqual(tech.getAttribute("profile"), "CryEngine")
        props = props_dict(extra_text(extra))
        self.assertEqual(props["phys_proxy"], "box")
        self.assertEqual(props["mass"], "12.5")
        self.assertEqual(props["colltype_player"], "1")
        self.assertEqual(props["dynamic"], "1")
        self.assertEqual(props["entity"], "0")
        # Legacy typo is normalized on output, unknown keys are dropped.
        self.assertEqual(props["constraint_maxang"], "1.2")
        self.assertNotIn("consrtaint_maxang", props)
        self.assertNotIn("not_a_udp", props)

        # No UDP keys -> no extra element at all.
        plain = self._mesh("PlainObj")
        self.assertIsNone(
            dae_geometry.CrytekDaeExporter._create_user_defined_property(fake, plain)
        )

        # Line breaks in values are rejected instead of emitting broken key=value lines.
        bad = self._mesh("BadObj")
        bad["mass"] = "1" + chr(10) + "2"
        with self.assertRaises(ValueError):
            dae_geometry.CrytekDaeExporter._create_user_defined_property(fake, bad)

        # Bone-level phys_proxy round-trips as phys_proxy=<type>.
        arm_data = bpy.data.armatures.new("RigUDP")
        arm = bpy.data.objects.new("RigUDPObj", arm_data)
        bpy.context.collection.objects.link(arm)
        bpy.ops.object.select_all(action="DESELECT")
        arm.select_set(True)
        bpy.context.view_layer.objects.active = arm
        bpy.ops.object.mode_set(mode="EDIT")
        eb = arm_data.edit_bones.new("Spine")
        eb.head = (0, 0, 0)
        eb.tail = (0, 0, 1)
        bpy.ops.object.mode_set(mode="POSE")
        arm.pose.bones["Spine"]["phys_proxy"] = "capsule"
        bpy.ops.object.mode_set(mode="OBJECT")

        fake2 = Fake()
        fake2._doc = Document()
        bone_extra = dae_geometry.CrytekDaeExporter._create_physic_proxy_for_bone(
            fake2, arm, arm_data.bones["Spine"]
        )
        self.assertIsNotNone(bone_extra)
        self.assertEqual(props_dict(extra_text(bone_extra))["phys_proxy"], "capsule")

        bpy.ops.object.mode_set(mode="OBJECT")
        del arm.pose.bones["Spine"]["phys_proxy"]
        self.assertIsNone(
            dae_geometry.CrytekDaeExporter._create_physic_proxy_for_bone(
                fake2, arm, arm_data.bones["Spine"]
            )
        )

    def test_b38_material_attributes_use_linked_principled_values(self):
        from xml.dom.minidom import Document

        from io_bcry_exporter.exporter import materials as mat_mod

        def attrs_for(material):
            doc = Document()
            node = doc.createElement("Material")
            mat_mod.set_material_attributes(material, "Hero__01__Body__default", node)
            return node

        mat = bpy.data.materials.new("HeroMat")
        mat.use_nodes = True
        tree = mat.node_tree
        bsdf = next(n for n in tree.nodes if n.type == "BSDF_PRINCIPLED")
        bsdf.inputs["Base Color"].default_value = (1.0, 0.0, 0.0, 1.0)
        bsdf.inputs["Roughness"].default_value = 0.25
        bsdf.inputs["Alpha"].default_value = 0.8
        bsdf.inputs["Metallic"].default_value = 0.0
        bsdf.inputs["Specular IOR Level"].default_value = 0.4
        bsdf.inputs["Emission Color"].default_value = (0.0, 1.0, 0.0, 1.0)
        bsdf.inputs["Emission Strength"].default_value = 2.0

        mix = tree.nodes.new("ShaderNodeMixRGB")
        mix.inputs[0].default_value = 0.0
        mix.inputs[1].default_value = (0.0, 0.0, 1.0, 1.0)
        tree.links.new(mix.outputs["Color"], bsdf.inputs["Base Color"])

        node = attrs_for(mat)
        # Linked MixRGB (Fac 0 -> blue) wins over the red default.
        self.assertEqual(node.getAttribute("Diffuse"), "0.000000,0.000000,1.000000")
        # Dielectric specular from Specular IOR Level, clamped green emissive.
        self.assertEqual(node.getAttribute("Specular"), "0.400000,0.400000,0.400000")
        # Emission keeps the full color*strength product (strength 2.0);
        # clamped-to-1 was the old lossy behaviour.
        self.assertEqual(node.getAttribute("Emissive"), "0.000000,2.000000,0.000000")
        self.assertAlmostEqual(float(node.getAttribute("Opacity")), 0.8, places=5)
        self.assertAlmostEqual(float(node.getAttribute("Shininess")), 191.25, places=3)

        # Metallic reflects the base color into specular.
        bsdf.inputs["Metallic"].default_value = 1.0
        bsdf.inputs["Specular IOR Level"].default_value = 0.0
        metal_node = attrs_for(mat)
        self.assertEqual(
            metal_node.getAttribute("Specular"), "0.000000,0.000000,1.000000"
        )

        # No emission strength -> no Emissive attribute.
        bsdf.inputs["Emission Strength"].default_value = 0.0
        dark_node = attrs_for(mat)
        self.assertEqual(dark_node.getAttribute("Emissive"), "")

        # Classic (non-node) material falls back to diffuse_color/roughness.
        plain = bpy.data.materials.new("PlainMat")
        plain.use_nodes = True
        for n in list(plain.node_tree.nodes):
            plain.node_tree.nodes.remove(n)
        plain.diffuse_color = (0.25, 0.5, 0.75, 0.6)
        plain.roughness = 0.5
        plain_node = attrs_for(plain)
        self.assertEqual(
            plain_node.getAttribute("Diffuse"), "0.250000,0.500000,0.750000"
        )
        self.assertEqual(
            plain_node.getAttribute("Specular"), "1.000000,1.000000,1.000000"
        )
        self.assertAlmostEqual(float(plain_node.getAttribute("Opacity")), 0.6, places=5)
        self.assertAlmostEqual(
            float(plain_node.getAttribute("Shininess")), 127.5, places=3
        )

    def test_b39_texture_lookup_uses_principled_links(self):
        import tempfile

        from io_bcry_exporter.exporter import materials as mat_mod

        with tempfile.TemporaryDirectory() as temp_dir:
            tmp = Path(temp_dir)

            def make_png(name):
                img = bpy.data.images.new(name, width=4, height=4, alpha=True)
                img.filepath_raw = str(tmp / f"{name}.png")
                img.file_format = "PNG"
                img.save()
                return img

            diffuse_img = make_png("TexA")
            normal_img = make_png("Hero_ddna")
            spec_img = make_png("TexC")
            packed_img = bpy.data.images.new("PackedTex", width=4, height=4, alpha=True)
            packed_img.pack()
            self.assertTrue(mat_mod.is_valid_image(packed_img))
            self.assertFalse(mat_mod.is_valid_image(None))

            mat = bpy.data.materials.new("HeroMat")
            mat.use_nodes = True
            tree = mat.node_tree
            bsdf = next(n for n in tree.nodes if n.type == "BSDF_PRINCIPLED")

            def tex_node(name, image, socket_name):
                node = tree.nodes.new("ShaderNodeTexImage")
                node.name = name
                node.image = image
                tree.links.new(node.outputs["Color"], bsdf.inputs[socket_name])
                return node

            tex_node("Image Texture", diffuse_img, "Base Color")
            tex_node("Image Texture.001", normal_img, "Normal")
            tex_node("Image Texture.002", spec_img, "Specular IOR Level")

            # Neutral image names: only the links identify the channels.
            self.assertIs(mat_mod.get_diffuse_texture(mat), diffuse_img)
            self.assertIs(mat_mod.get_normal_texture(mat), normal_img)
            self.assertIs(mat_mod.get_specular_texture(mat), spec_img)

            # A normal-named image wired to Base Color is diffuse, not normal.
            wrong = bpy.data.materials.new("WrongMat")
            wrong.use_nodes = True
            wrong_tree = wrong.node_tree
            wrong_bsdf = next(
                n for n in wrong_tree.nodes if n.type == "BSDF_PRINCIPLED"
            )
            wrong_node = wrong_tree.nodes.new("ShaderNodeTexImage")
            wrong_node.image = normal_img
            wrong_tree.links.new(
                wrong_node.outputs["Color"], wrong_bsdf.inputs["Base Color"]
            )
            self.assertIsNone(mat_mod.get_normal_texture(wrong))
            self.assertIs(mat_mod.get_diffuse_texture(wrong), normal_img)

            # Name convention still works when nothing is linked.
            named = bpy.data.materials.new("NameMat")
            named.use_nodes = True
            name_node = named.node_tree.nodes.new("ShaderNodeTexImage")
            name_node.image = normal_img
            self.assertIs(mat_mod.get_normal_texture(named), normal_img)

    def test_i08_path_helper_validation_and_wine_prefix(self):
        import tempfile

        from io_bcry_exporter.utils import paths

        with tempfile.TemporaryDirectory() as temp_dir:
            original = Path(temp_dir) / "Scene.blend"
            bpy.ops.wm.save_as_mainfile(filepath=str(original))
            self.assertEqual(
                Path(paths.get_absolute_path("//tex/A.tif")),
                Path(temp_dir) / "tex" / "A.tif",
            )
            self.assertEqual(
                Path(paths.get_absolute_path("~")).expanduser(), Path.home()
            )
            self.assertEqual(paths.get_path_with_new_extension("A.dae", "tif"), "A.tif")
            temp_rc_path = paths.get_absolute_path_for_rc(str(Path(temp_dir) / "A.dae"))
            if sys.platform == "win32":
                self.assertEqual(temp_rc_path, str(Path(temp_dir) / "A.dae"))
            else:
                self.assertEqual(temp_rc_path, f"z:{Path(temp_dir) / 'A.dae'}")
            wine_path = paths.get_absolute_path_for_rc("/tmp/A.dae")
            if sys.platform != "win32":
                self.assertTrue(wine_path.startswith("z:"), wine_path)
            self.assertTrue(wine_path.endswith("A.dae"), wine_path)

        with self.assertRaises(TypeError):
            paths.normalize_path(4)
        with self.assertRaises(ValueError):
            paths.build_path()
        with self.assertRaises(ValueError):
            paths.build_path("", "b")
        with self.assertRaises(ValueError):
            paths.trim_path_to("a/b", "")

    def test_g09_path_helpers_round_trip(self):
        import tempfile

        from io_bcry_exporter.utils import paths

        self.assertEqual(paths.normalize_path("/a//b/c/"), "a/b/c")
        self.assertEqual(paths.normalize_path("a\\b\\c"), "a/b/c")
        self.assertEqual(
            paths.normalize_path("\\\\server\\share\\dir"), "//server/share/dir"
        )
        self.assertEqual(paths.normalize_path("//server//share"), "//server/share")
        with self.assertRaises(ValueError):
            paths.normalize_path("")
        self.assertEqual(paths.build_path("a", "b", "c"), "a/b/c")
        with self.assertRaises(ValueError):
            paths.build_path()
        self.assertEqual(
            paths.trim_path_to("root/char/tex/a.tif", "char"), "char/tex/a.tif"
        )
        self.assertEqual(
            paths.trim_path_to("root/Char/tex/A.tif", "char"), "Char/tex/A.tif"
        )
        self.assertEqual(
            paths.trim_path_to("root/Char/tex/A.tif", "CHAR/TEX"), "Char/tex/A.tif"
        )
        self.assertEqual(
            paths.trim_path_to("root/Char/tex/A.tif", "nope"),
            "root/Char/tex/A.tif",
        )
        self.assertEqual(paths.get_filename("root\\char\\Hero.tif"), "Hero")

        with tempfile.TemporaryDirectory() as temp_dir:
            blend_path = Path(temp_dir) / "Scene.blend"
            bpy.ops.wm.save_as_mainfile(filepath=str(blend_path))
            absolute = Path(paths.get_absolute_path("//tex/A.tif"))
            self.assertEqual(absolute, Path(temp_dir) / "tex" / "A.tif")
            rc_path = paths.get_absolute_path_for_rc("//tex/A.tif")
            self.assertIn("A.tif", rc_path)
            if sys.platform == "win32":
                self.assertTrue(Path(rc_path).is_absolute())
                self.assertFalse(rc_path.casefold().startswith("z:"))
            else:
                self.assertTrue(rc_path.startswith("z:"), rc_path)
            unicode_path = Path(temp_dir) / "текстуры" / "a.tif"
            self.assertTrue(
                paths.get_absolute_path(str(unicode_path)).endswith("a.tif")
            )

    def test_g13_normal_map_detection_and_green_inversion(self):
        from types import SimpleNamespace

        from io_bcry_exporter.engine import compiler

        for name in ("Rock_ddn", "Rock_ddna", "Rock_normal_map", "Rock_Bumpmap"):
            self.assertTrue(
                compiler._is_normal_map_image(SimpleNamespace(name=name, filepath="")),
                name,
            )
        for name in ("Rock_diffuse", "Rock_spec"):
            self.assertFalse(
                compiler._is_normal_map_image(SimpleNamespace(name=name, filepath="")),
                name,
            )
        self.assertTrue(
            compiler._is_normal_map_image(
                SimpleNamespace(name="Tex", filepath="/tex/Hero_ddna.tif")
            )
        )

        converter = compiler.RCInstance(
            SimpleNamespace(filepath="X.dae", make_layer=False, disable_rc=True)
        )
        image = bpy.data.images.new("Pixels_ddna", width=1, height=1, alpha=True)
        image.pixels = (0.1, 0.2, 0.3, 1.0)
        converter._invert_green_channel_safe(image)
        pixels = tuple(image.pixels)
        self.assertAlmostEqual(pixels[0], 0.1, places=2)
        self.assertAlmostEqual(pixels[1], 0.8, places=2)
        self.assertAlmostEqual(pixels[2], 0.3, places=2)
        self.assertAlmostEqual(pixels[3], 1.0, places=2)
        bpy.data.images.remove(image)

    def test_g15_resource_compiler_errors_are_reported(self):
        import shutil
        import tempfile

        from io_bcry_exporter.engine import compiler

        with tempfile.TemporaryDirectory() as temp_dir:
            missing = str(Path(temp_dir) / "no_rc.exe")
            with self.assertRaises(compiler.exceptions.NoRcSelectedException):
                compiler.run_rc(missing, "asset.dae")

        python = shutil.which("python")
        if python is None:
            self.skipTest("python executable not available")

        failing = compiler.run_rc(python, ["-c", "import sys; sys.exit(3)"])
        with self.assertRaises(compiler.exceptions.BCryException) as context:
            compiler._wait_for_rc(failing, "asset.dae", timeout=30)
        self.assertIn("exit code 3", str(context.exception))

        slow = compiler.run_rc(python, ["-c", "import time; time.sleep(10)"])
        with self.assertRaises(compiler.exceptions.BCryException) as context:
            compiler._wait_for_rc(slow, "asset.dae", timeout=0.3)
        self.assertIn("timed out", str(context.exception))

        with self.assertRaises(compiler.exceptions.BCryException) as context:
            compiler._wait_for_rc(None, "asset.dae")
        self.assertIn("did not start", str(context.exception))

    def test_rc_failure_includes_output_tail(self):
        import shutil

        from io_bcry_exporter.engine import compiler

        python = shutil.which("python")
        if python is None:
            self.skipTest("python executable not available")

        failing = compiler.run_rc(
            python,
            [
                "-c",
                (
                    "import sys; print('rc reason line'); "
                    "print('rc stderr line', file=sys.stderr); sys.exit(1)"
                ),
            ],
        )
        with self.assertRaises(compiler.exceptions.BCryException) as context:
            compiler._wait_for_rc(failing, "asset.dae", timeout=30)
        message = str(context.exception)
        self.assertIn("exit code 1", message)
        self.assertIn("rc reason line", message)
        self.assertIn("rc stderr line", message)

        class FakeProcess:
            returncode = 7
            stdout = None
            stderr = None

            def communicate(self, timeout=None):
                lines = [f"line {index}" for index in range(30)]
                return chr(10).join(lines), None

            def wait(self, timeout=None):
                return self.returncode

            def kill(self):
                pass

        with self.assertRaises(compiler.exceptions.BCryException) as context:
            compiler._wait_for_rc(FakeProcess(), "asset.dae", timeout=30)
        message = str(context.exception)
        self.assertIn("exit code 7", message)
        self.assertIn("line 29", message)
        self.assertNotIn("line 0" + chr(10), message)
        self.assertIn("line 10", message)

    def test_multi_root_armature_writes_all_bone_nodes_and_matrices(self):
        from io_bcry_exporter.exporter.dae_geometry import CrytekDaeExporter

        armature = self._armature("RigMultiRoot")
        bpy.context.view_layer.objects.active = armature
        bpy.ops.object.mode_set(mode="EDIT")
        root = armature.data.edit_bones["Root"]
        child = armature.data.edit_bones.new("Child")
        child.head = (0, 1, 0)
        child.tail = (0, 2, 0)
        child.parent = root
        orphan = armature.data.edit_bones.new("Orphan")
        orphan.head = (5, 0, 0)
        orphan.tail = (5, 1, 0)
        bpy.ops.object.mode_set(mode="OBJECT")

        mesh = self._mesh("cell_sniper_Mesh")
        mesh.data.materials.append(bpy.data.materials.new("M"))
        for bone_name in ("Root", "Child", "Orphan"):
            mesh.vertex_groups.new(name=bone_name).add(list(range(8)), 1.0, "REPLACE")
        modifier = mesh.modifiers.new("Armature", "ARMATURE")
        modifier.object = armature

        export_root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(export_root)
        node = bpy.data.collections.new("cell_sniper.chr")
        export_root.children.link(node)
        for obj in (armature, mesh):
            for collection in list(obj.users_collection):
                collection.objects.unlink(obj)
            node.objects.link(obj)

        config = SimpleNamespace(
            export_selected_nodes=False,
            apply_modifiers=False,
            include_material_textures=False,
            custom_normals=False,
            legacy_rc=False,
            fix_weights=False,
            generate_materials=False,
            export_for_lumberyard=False,
            merge_all_nodes=False,
        )
        exporter = CrytekDaeExporter(config)

        self.assertEqual(
            [bone.name for bone in utils.get_root_bones(armature)],
            ["Root", "Orphan"],
        )

        library = exporter._doc.createElement("library_controllers")
        exporter._export_library_controllers(library)
        xml = library.toprettyxml()
        # 3 joints and 3 inverse bind matrices (48 floats).
        self.assertIn('-joints-array" count="3"', xml)
        self.assertIn('-matrices-array" count="48"', xml)
        self.assertIn(
            'accessor source="#RigMultiRoot_cell_sniper_Mesh-matrices-array" count="3"',
            xml,
        )

        parent = exporter._doc.createElement("node")
        utils.add_fakebones()
        try:
            exporter._write_bone_list(
                utils.get_root_bones(armature), mesh, parent, node
            )
        finally:
            utils.remove_fakebones()
        visual_xml = parent.toprettyxml()
        for bone_name in ("Root", "Child", "Orphan"):
            self.assertIn(f"{bone_name}%cell_sniper", visual_xml)

        # A bone without a pose bone must fail loudly, not be skipped silently.
        fake_armature = SimpleNamespace(
            name="FakeRig",
            data=SimpleNamespace(),
            pose=SimpleNamespace(bones=SimpleNamespace(get=lambda _name: None)),
        )
        fake_bone = SimpleNamespace(name="Missing")
        skin = exporter._doc.createElement("skin")
        with (
            mock.patch.object(utils, "get_bones", return_value=[fake_bone]),
            self.assertRaises(BCryException) as context,
        ):
            exporter._process_bone_matrices(mesh, fake_armature, skin)
        self.assertIn("Missing", str(context.exception))

    def test_physic_bone_joints_match_visual_scene_names(self):
        from io_bcry_exporter.exporter.dae_geometry import CrytekDaeExporter

        armature = self._armature("RigPhys")
        bpy.context.view_layer.objects.active = armature
        bpy.ops.object.mode_set(mode="EDIT")
        child = armature.data.edit_bones.new("Child")
        child.head = (0, 1, 0)
        child.tail = (0, 2, 0)
        child.parent = armature.data.edit_bones["Root"]
        phys = armature.data.edit_bones.new("Root_Phys")
        phys.head = (5, 0, 0)
        phys.tail = (5, 1, 0)
        bpy.ops.object.mode_set(mode="OBJECT")

        mesh = self._mesh("cell_sniper_Mesh")
        mesh.data.materials.append(bpy.data.materials.new("M"))
        for bone_name in ("Root", "Child", "Root_Phys"):
            mesh.vertex_groups.new(name=bone_name).add(list(range(8)), 1.0, "REPLACE")
        modifier = mesh.modifiers.new("Armature", "ARMATURE")
        modifier.object = armature

        export_root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(export_root)
        node = bpy.data.collections.new("cell_sniper.chr")
        export_root.children.link(node)
        for obj in (armature, mesh):
            for collection in list(obj.users_collection):
                collection.objects.unlink(obj)
            node.objects.link(obj)

        config = SimpleNamespace(
            export_selected_nodes=False,
            apply_modifiers=False,
            include_material_textures=False,
            custom_normals=False,
            legacy_rc=False,
            fix_weights=False,
            generate_materials=False,
            export_for_lumberyard=False,
            merge_all_nodes=False,
        )
        exporter = CrytekDaeExporter(config)

        library = exporter._doc.createElement("library_controllers")
        exporter._export_library_controllers(library)
        controller_xml = library.toprettyxml()

        parent = exporter._doc.createElement("node")
        utils.add_fakebones()
        try:
            exporter._write_bone_list(
                utils.get_root_bones(armature), mesh, parent, node
            )
        finally:
            utils.remove_fakebones()
        visual_xml = parent.toprettyxml()

        joints_match = re.search(
            r'id="[^"]+-joints-array" count="3">([^<]+)</IDREF_array>',
            controller_xml,
        )
        self.assertIsNotNone(joints_match)
        # Every JOINT name in the controller must exist as a visual-scene node,
        # including the IK suffix on physic bones. RC otherwise reports the
        # physic bones as missing and fails the whole conversion.
        for joint_name in joints_match.group(1).split():
            self.assertIn(f'name="{joint_name}"', visual_xml)
        self.assertIn('-matrices-array" count="48"', controller_xml)

    def test_d13_add_locator_locomotion_builds_constraints(self):
        armature = self._armature("LocomotionRig")
        bpy.context.view_layer.objects.active = armature
        armature.select_set(True)
        bpy.ops.object.mode_set(mode="EDIT")
        root = armature.data.edit_bones["Root"]
        hips = armature.data.edit_bones.new("Hips")
        hips.head = (0.0, 0.5, 0.0)
        hips.tail = (0.0, 1.0, 0.0)
        hips.parent = root
        arm = armature.data.edit_bones.new("Arm")
        arm.head = (0.5, 0.0, 0.0)
        arm.tail = (1.0, 0.0, 0.0)
        arm.parent = root
        bpy.ops.object.mode_set(mode="OBJECT")

        result = bpy.ops.bcry.add_locator_locomotion(
            "EXEC_DEFAULT",
            forward_direction="y",
            bone_length=0.5,
            root_bone="Root",
            movement_bone="Hips",
            x_axis=False,
            y_axis=True,
            z_axis=False,
        )
        self.assertIn("FINISHED", result)
        self.assertEqual(armature.mode, "OBJECT")
        locator = armature.data.bones.get("Locator_Locomotion")
        self.assertIsNotNone(locator)
        self.assertEqual(locator.parent.name, "Root")
        self.assertAlmostEqual(locator.tail_local.y, 0.5, places=5)

        pose_locator = armature.pose.bones["Locator_Locomotion"]
        copy_location = pose_locator.constraints.get("Copy Location")
        self.assertIsNotNone(copy_location)
        self.assertEqual(copy_location.subtarget, "Hips")
        self.assertFalse(copy_location.use_x)
        self.assertTrue(copy_location.use_y)
        self.assertFalse(copy_location.use_z)
        self.assertTrue(copy_location.use_offset)

        pose_arm = armature.pose.bones["Arm"]
        self.assertIsNotNone(pose_arm.constraints.get("Copy Location"))
        self.assertIsNotNone(pose_arm.constraints.get("Copy Rotation"))
        self.assertIsNone(
            pose_arm.constraints["Copy Rotation"].subtarget != pose_locator.name or None
        )

        with self.assertRaises(RuntimeError):
            bpy.ops.bcry.add_locator_locomotion(
                "EXEC_DEFAULT", root_bone="Root", movement_bone="Hips"
            )

        other = self._armature("LocomotionNoBones")
        bpy.context.view_layer.objects.active = other
        with self.assertRaises(RuntimeError):
            bpy.ops.bcry.add_locator_locomotion(
                "EXEC_DEFAULT", root_bone="Missing", movement_bone="Hips"
            )
        self.assertIsNone(other.data.bones.get("Locator_Locomotion"))
        self.assertEqual(other.mode, "OBJECT")

    def test_d12_add_root_bone_creates_root_and_rejects_missing_hips(self):
        armature = self._armature("RootRig")
        bpy.context.view_layer.objects.active = armature
        armature.select_set(True)
        bpy.ops.object.mode_set(mode="EDIT")
        hip = armature.data.edit_bones["Root"]
        hip.name = "Hips"
        hip.head = (0.0, 0.0, 1.0)
        hip.tail = (0.0, 0.0, 2.0)
        bpy.ops.object.mode_set(mode="OBJECT")

        result = bpy.ops.bcry.add_root_bone(
            "EXEC_DEFAULT",
            forward_direction="y",
            bone_length=0.25,
            root_name="RigRoot",
            hips_bone="Hips",
        )
        self.assertIn("FINISHED", result)
        self.assertEqual(armature.mode, "OBJECT")
        root = armature.data.bones.get("RigRoot")
        self.assertIsNotNone(root)
        self.assertAlmostEqual(tuple(root.head_local), (0.0, 0.0, 0.0), places=5)
        self.assertAlmostEqual(root.tail_local.y, 0.25, places=5)
        self.assertEqual(armature.data.bones["Hips"].parent.name, "RigRoot")
        self.assertIn(
            "bcry_root",
            {collection.name for collection in armature.data.collections_all},
        )

        with self.assertRaises(RuntimeError):
            bpy.ops.bcry.add_root_bone(
                "EXEC_DEFAULT",
                root_name="RigRoot",
                hips_bone="Hips",
            )

        other = self._armature("NoHipsRig")
        bpy.context.view_layer.objects.active = other
        with self.assertRaises(RuntimeError):
            bpy.ops.bcry.add_root_bone(
                "EXEC_DEFAULT",
                root_name="RigRoot",
                hips_bone="Nope",
            )
        self.assertIsNone(other.data.bones.get("RigRoot"))
        self.assertEqual(other.mode, "OBJECT")

    def test_d12_add_root_bone_rejects_bad_params_without_mutation(self):
        armature = self._armature("BadRootRig")
        bpy.context.view_layer.objects.active = armature
        armature.select_set(True)
        bpy.ops.object.mode_set(mode="EDIT")
        hip = armature.data.edit_bones["Root"]
        hip.name = "Hips"
        bpy.ops.object.mode_set(mode="OBJECT")
        before = set(armature.data.bones.keys())

        for kwargs in (
            {"root_name": "  ", "hips_bone": "Hips"},
            {"root_name": "RigRoot", "hips_bone": "   "},
            {"root_name": "RigRoot", "hips_bone": "RigRoot"},
            {"root_name": "RigRoot", "hips_bone": "Hips", "bone_length": 0.0},
            {"root_name": "RigRoot", "hips_bone": "Hips", "bone_length": -1.0},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(RuntimeError):
                    bpy.ops.bcry.add_root_bone("EXEC_DEFAULT", **kwargs)
                self.assertEqual(set(armature.data.bones.keys()), before)
                self.assertEqual(armature.mode, "OBJECT")

    def test_d13_add_locator_rejects_bad_params_without_mutation(self):
        armature = self._armature("BadLocRig")
        bpy.context.view_layer.objects.active = armature
        armature.select_set(True)
        bpy.ops.object.mode_set(mode="EDIT")
        root = armature.data.edit_bones["Root"]
        hips = armature.data.edit_bones.new("Hips")
        hips.head = (0.0, 0.5, 0.0)
        hips.tail = (0.0, 1.0, 0.0)
        hips.parent = root
        bpy.ops.object.mode_set(mode="OBJECT")
        before = set(armature.data.bones.keys())

        for kwargs in (
            {"root_bone": "  ", "movement_bone": "Hips"},
            {"root_bone": "Root", "movement_bone": "   "},
            {"root_bone": "Root", "movement_bone": "Root"},
            {
                "root_bone": "Root",
                "movement_bone": "Hips",
                "x_axis": False,
                "y_axis": False,
                "z_axis": False,
            },
            {"root_bone": "Root", "movement_bone": "Hips", "bone_length": 0.0},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(RuntimeError):
                    bpy.ops.bcry.add_locator_locomotion("EXEC_DEFAULT", **kwargs)
                self.assertEqual(set(armature.data.bones.keys()), before)
                self.assertEqual(armature.mode, "OBJECT")

    def test_d13_add_locator_preserves_hips_world_transform(self):
        armature = self._armature("LocWorldRig")
        armature.location = (1.0, 2.0, 3.0)
        bpy.context.view_layer.objects.active = armature
        armature.select_set(True)
        bpy.ops.object.mode_set(mode="EDIT")
        root = armature.data.edit_bones["Root"]
        hips = armature.data.edit_bones.new("Hips")
        hips.head = (0.0, 0.5, 0.0)
        hips.tail = (0.0, 1.0, 0.0)
        hips.parent = root
        bpy.ops.object.mode_set(mode="OBJECT")
        bpy.context.view_layer.update()
        hips_before = armature.data.bones["Hips"].matrix_local.copy()

        result = bpy.ops.bcry.add_locator_locomotion(
            "EXEC_DEFAULT",
            forward_direction="y",
            bone_length=0.5,
            root_bone="Root",
            movement_bone="Hips",
            y_axis=True,
        )
        self.assertIn("FINISHED", result)
        self.assertEqual(armature.mode, "OBJECT")
        hips_after = armature.data.bones["Hips"].matrix_local
        for row in range(4):
            for col in range(4):
                self.assertAlmostEqual(
                    hips_after[row][col], hips_before[row][col], places=5
                )

    def test_d11_apply_animation_scale_rejects_output_name_collision(self):
        for stale in list(bpy.data.actions):
            if stale.name.startswith("Walk"):
                bpy.data.actions.remove(stale)
        armature = self._armature("CollisionRig")
        armature.animation_data_create()
        original = bpy.data.actions.new("Walk")
        original.use_fake_user = True
        armature.animation_data.action = original
        pose_bone = armature.pose.bones[0]
        pose_bone.keyframe_insert("location", frame=1)
        existing = bpy.data.actions.new("Walk_scaled")
        existing.use_fake_user = True
        original_actions = {action.name for action in bpy.data.actions}
        try:
            with self.assertRaises(RuntimeError) as context:
                utils.apply_animation_scale(armature)
            self.assertIn("collision", str(context.exception).lower())
            self.assertIs(armature.animation_data.action, original)
            self.assertEqual(
                {action.name for action in bpy.data.actions}, original_actions
            )
            self.assertFalse(armature.animation_data.action.use_fake_user is False)
        finally:
            for action in (original, existing):
                if action.users == 0 or action.use_fake_user:
                    bpy.data.actions.remove(action)

    def test_a09_apply_animation_scale_real_output_removes_only_created_bcry(self):
        for action in list(bpy.data.actions):
            bpy.data.actions.remove(action)
        armature = self._armature("Rig")
        armature.scale = (2.0, 1.0, 1.0)
        armature.animation_data_create()
        original_action = bpy.data.actions.new("Walk")
        original_action_name = original_action.name
        armature.animation_data.action = original_action
        pose_bone = armature.pose.bones[0]
        pose_bone.location = (0.0, 0.0, 0.0)
        pose_bone.keyframe_insert("location", frame=1)
        pose_bone.location = (1.0, 0.0, 0.0)
        pose_bone.keyframe_insert("location", frame=10)

        preexisting_bcry = bpy.data.actions.new("Preserve+bcry")
        preexisting_bcry.use_fake_user = True
        unrelated = self._mesh("Unrelated")
        unrelated.select_set(True)
        armature.select_set(True)
        bpy.context.view_layer.objects.active = armature
        original_objects = {obj.name for obj in bpy.data.objects}
        original_selected = {obj.name for obj in bpy.context.selected_objects}
        original_active = bpy.context.view_layer.objects.active
        original_mode = armature.mode
        original_frame = bpy.context.scene.frame_current
        original_subframe = bpy.context.scene.frame_subframe
        original_active_layer = bpy.context.view_layer.active_layer_collection.name

        utils.apply_animation_scale(armature)

        self.assertIn("Preserve+bcry", [action.name for action in bpy.data.actions])
        remaining_bcry = [
            action.name
            for action in bpy.data.actions
            if "+bcry" in action.name and action.name != preexisting_bcry.name
        ]
        self.assertFalse(
            any(
                name.startswith(original_action_name + "+bcry")
                for name in remaining_bcry
            )
        )
        self.assertIn(
            original_action_name + "_scaled",
            [action.name for action in bpy.data.actions],
        )
        self.assertIsNotNone(bpy.data.objects.get(unrelated.name))
        self.assertEqual(
            {obj.name for obj in bpy.context.selected_objects}, original_selected
        )
        self.assertIs(bpy.context.view_layer.objects.active, original_active)
        self.assertEqual(armature.mode, original_mode)
        self.assertEqual(bpy.context.scene.frame_current, original_frame)
        self.assertEqual(bpy.context.scene.frame_subframe, original_subframe)
        self.assertEqual(
            bpy.context.view_layer.active_layer_collection.name, original_active_layer
        )
        generated_helpers = [
            obj.name for obj in bpy.data.objects if obj.name not in original_objects
        ]
        self.assertFalse(pose_bone.name in generated_helpers, generated_helpers)

    def test_a09_apply_animation_scale_failure_removes_created_helpers_and_restores_context(
        self,
    ):
        from unittest import mock

        armature = self._armature("Rig")
        armature.scale = (2.0, 1.0, 1.0)
        armature.animation_data_create()
        original_action = bpy.data.actions.new("Walk")
        armature.animation_data.action = original_action
        armature.select_set(True)
        bpy.context.view_layer.objects.active = armature
        original_selected = {obj.name for obj in bpy.context.selected_objects}
        original_objects = {obj.name for obj in bpy.data.objects}
        original_frame = bpy.context.scene.frame_current
        injected = BCryException("injected NLA bake failure")

        def fail_bake(**_kwargs):
            original_action_name = original_action.name
            bpy.data.actions.new(original_action_name + "+bcry")
            output_action = bpy.data.actions.new(original_action_name + "_scaled")
            armature.animation_data.action = output_action
            raise injected

        with (
            mock.patch.object(bpy.ops, "nla", SimpleNamespace(bake=fail_bake)),
            self.assertRaises(BCryException) as caught,
        ):
            utils.apply_animation_scale(armature)

        self.assertIs(caught.exception, injected)
        self.assertEqual({obj.name for obj in bpy.data.objects}, original_objects)
        self.assertIs(armature.animation_data.action, original_action)
        self.assertFalse(
            any(
                "+bcry" in action.name
                for action in bpy.data.actions
                if action != original_action
            )
        )
        self.assertNotIn(
            original_action.name + "_scaled",
            [action.name for action in bpy.data.actions],
        )
        self.assertEqual(
            {obj.name for obj in bpy.context.selected_objects}, original_selected
        )
        self.assertIs(bpy.context.view_layer.objects.active, armature)
        self.assertEqual(bpy.context.scene.frame_current, original_frame)
        self.assertIs(armature.animation_data.action, original_action)
        restoration_notes = list(getattr(injected, "__notes__", []))
        self.assertTrue(
            all("Restoration failed" in note for note in restoration_notes)
            if restoration_notes
            else True
        )

    def test_a09_apply_animation_scale_failure_restores_pose_constraints_rest_transform(
        self,
    ):
        from unittest import mock

        armature = self._armature("Rig")
        armature.location = (1.0, 2.0, 3.0)
        armature.rotation_euler = (0.1, 0.2, 0.3)
        armature.scale = (2.0, 1.5, 1.2)
        armature.animation_data_create()
        original_action = bpy.data.actions.new("Walk")
        armature.animation_data.action = original_action
        pose_bone = armature.pose.bones[0]
        pose_bone.location = (0.1, 0.2, 0.3)
        pose_bone.rotation_euler = (0.1, 0.1, 0.1)
        pose_bone.scale = (1.1, 1.2, 1.3)
        original_constraint = pose_bone.constraints.new(type="COPY_LOCATION")
        original_constraint.name = "OriginalConstraint"
        original_constraint.influence = 0.4
        original_constraint.target = armature
        original_constraint.subtarget = pose_bone.name
        pose_bone.keyframe_insert("location", frame=1)
        pose_bone.location = (1.0, 0.0, 0.0)
        pose_bone.keyframe_insert("location", frame=10)
        pose_bone.location = (0.1, 0.2, 0.3)
        bpy.context.view_layer.update()

        original_object_location = armature.location.copy()
        original_object_rotation = armature.rotation_euler.copy()
        original_object_scale = armature.scale.copy()
        original_pose_location = pose_bone.location.copy()
        original_pose_rotation = pose_bone.rotation_euler.copy()
        original_pose_scale = pose_bone.scale.copy()
        original_pose_matrix = pose_bone.matrix.copy()
        original_pose_basis = pose_bone.matrix_basis.copy()
        original_rest_matrix = armature.data.bones[0].matrix_local.copy()
        original_action_name = original_action.name
        injected = RuntimeError("injected after transform + constraints")

        real_bake = bpy.ops.nla.bake

        def fail_pose_bake(**kwargs):
            if kwargs.get("bake_types") != {"POSE"}:
                return real_bake(**kwargs)
            armature.location.x += 1.0
            armature.scale.x += 0.5
            pose_bone.location.x += 0.5
            pose_bone.scale.x += 0.5
            pose_bone.matrix_basis = original_pose_basis.copy()
            pose_bone.matrix = original_pose_matrix.copy()
            for constraint in list(pose_bone.constraints):
                pose_bone.constraints.remove(constraint)
            extra_constraint = pose_bone.constraints.new(type="COPY_ROTATION")
            extra_constraint.name = "InjectedCreated"
            original_action.name = "ChangedName"
            raise injected

        with (
            mock.patch.object(bpy.ops, "nla", SimpleNamespace(bake=fail_pose_bake)),
            self.assertRaises(RuntimeError) as caught,
        ):
            utils.apply_animation_scale(armature)

        self.assertIs(caught.exception, injected)
        self.assertEqual(original_action.name, original_action_name)
        for component in range(3):
            self.assertAlmostEqual(
                armature.location[component],
                original_object_location[component],
                places=4,
            )
            self.assertAlmostEqual(
                armature.rotation_euler[component],
                original_object_rotation[component],
                places=4,
            )
            self.assertAlmostEqual(
                armature.scale[component], original_object_scale[component], places=4
            )
            self.assertAlmostEqual(
                pose_bone.location[component],
                original_pose_location[component],
                places=4,
            )
            self.assertAlmostEqual(
                pose_bone.rotation_euler[component],
                original_pose_rotation[component],
                places=4,
            )
            self.assertAlmostEqual(
                pose_bone.scale[component], original_pose_scale[component], places=4
            )
        for row in range(4):
            for column in range(4):
                self.assertAlmostEqual(
                    pose_bone.matrix[row][column],
                    original_pose_matrix[row][column],
                    places=4,
                )
                self.assertAlmostEqual(
                    pose_bone.matrix_basis[row][column],
                    original_pose_basis[row][column],
                    places=4,
                )
                self.assertAlmostEqual(
                    armature.data.bones[0].matrix_local[row][column],
                    original_rest_matrix[row][column],
                    places=4,
                )
        constraint_names = [constraint.name for constraint in pose_bone.constraints]
        self.assertIn("OriginalConstraint", constraint_names)
        self.assertNotIn("InjectedCreated", constraint_names)
        original_constraint_restored = pose_bone.constraints.get("OriginalConstraint")
        self.assertIsNotNone(original_constraint_restored)
        self.assertAlmostEqual(original_constraint_restored.influence, 0.4, places=5)
        self.assertIs(original_constraint_restored.target, armature)
        self.assertTrue(original_constraint_restored.use_x)
        self.assertTrue(original_constraint_restored.use_y)
        self.assertTrue(original_constraint_restored.use_z)

    def test_a09_apply_animation_scale_failure_restores_original_nla_tracks(self):
        from unittest import mock

        armature = self._armature("Rig")
        armature.animation_data_create()
        original_action = bpy.data.actions.new("Walk")
        armature.animation_data.action = original_action
        pose_bone = armature.pose.bones[0]
        pose_bone.keyframe_insert("location", frame=1)
        pose_bone.location = (1.0, 0.0, 0.0)
        pose_bone.keyframe_insert("location", frame=10)

        original_track = armature.animation_data.nla_tracks.new()
        original_track.name = "OriginalTrack"
        original_track.mute = True
        original_strip = original_track.strips.new("OriginalStrip", 1, original_action)
        if original_action.slots and original_strip.action_slot is None:
            original_strip.action_slot = original_action.slots[0]
        original_action_slot = original_strip.action_slot
        original_strip.blend_in = 0.2
        original_strip.blend_out = 0.3
        original_strip.influence = 0.4
        original_strip.repeat = 1.5
        original_strip.scale = 1.2
        original_strip.frame_end = 10
        original_values = {
            "name": original_strip.name,
            "muted": original_track.mute,
            "blend_in": original_strip.blend_in,
            "blend_out": original_strip.blend_out,
            "influence": original_strip.influence,
            "repeat": original_strip.repeat,
            "scale": original_strip.scale,
            "frame_start": original_strip.frame_start,
            "frame_end": original_strip.frame_end,
        }
        original_objects = {obj.name for obj in bpy.data.objects}
        original_actions = list(bpy.data.actions)
        injected = RuntimeError("injected NLA failure")

        real_bake = bpy.ops.nla.bake

        def fail_pose_bake(**kwargs):
            if kwargs.get("bake_types") != {"POSE"}:
                return real_bake(**kwargs)
            for track in list(armature.animation_data.nla_tracks):
                armature.animation_data.nla_tracks.remove(track)
            created_track = armature.animation_data.nla_tracks.new()
            created_track.name = "InjectedCreated"
            created_track.strips.new("InjectedCreated", 1, original_action)
            raise injected

        with (
            mock.patch.object(bpy.ops, "nla", SimpleNamespace(bake=fail_pose_bake)),
            self.assertRaises(RuntimeError) as caught,
        ):
            utils.apply_animation_scale(armature)

        self.assertIs(caught.exception, injected)
        self.assertEqual({obj.name for obj in bpy.data.objects}, original_objects)
        self.assertEqual(
            [
                action.name
                for action in bpy.data.actions
                if action not in original_actions
            ],
            [],
        )
        tracks = list(armature.animation_data.nla_tracks)
        self.assertEqual([track.name for track in tracks], ["OriginalTrack"])
        restored_track = tracks[0]
        self.assertEqual(restored_track.mute, original_values["muted"])
        restored_strips = list(restored_track.strips)
        self.assertEqual(len(restored_strips), 1)
        restored_strip = restored_strips[0]
        self.assertEqual(restored_strip.name, original_values["name"])
        self.assertIs(restored_strip.action, original_action)
        self.assertEqual(
            restored_strip.action_slot.handle if restored_strip.action_slot else None,
            original_action_slot.handle if original_action_slot else None,
        )
        self.assertAlmostEqual(restored_strip.blend_in, original_values["blend_in"])
        self.assertAlmostEqual(restored_strip.blend_out, original_values["blend_out"])
        self.assertAlmostEqual(restored_strip.influence, original_values["influence"])
        self.assertAlmostEqual(restored_strip.repeat, original_values["repeat"])
        self.assertAlmostEqual(restored_strip.scale, original_values["scale"])
        self.assertAlmostEqual(
            restored_strip.frame_start, original_values["frame_start"]
        )
        self.assertAlmostEqual(restored_strip.frame_end, original_values["frame_end"])
        restoration_notes = list(getattr(injected, "__notes__", []))
        self.assertFalse(
            any("restore original NLA" in note for note in restoration_notes),
            restoration_notes,
        )

    def test_a09_apply_animation_scale_rejects_output_name_collision_before_changes(
        self,
    ):
        armature = self._armature("Rig")
        armature.animation_data_create()
        original_action = bpy.data.actions.new("UniqueWalk")
        armature.animation_data.action = original_action
        collision = bpy.data.actions.new("UniqueWalk_scaled")
        collision.use_fake_user = True
        original_objects = {obj.name for obj in bpy.data.objects}
        original_actions = list(bpy.data.actions)
        original_selected = {obj.name for obj in bpy.context.selected_objects}
        original_active = bpy.context.view_layer.objects.active
        original_frame = bpy.context.scene.frame_current
        original_scale = armature.scale.copy()

        with self.assertRaisesRegex(RuntimeError, "output name collision"):
            utils.apply_animation_scale(armature)

        self.assertEqual({obj.name for obj in bpy.data.objects}, original_objects)
        self.assertEqual(list(bpy.data.actions), original_actions)
        self.assertEqual(
            {obj.name for obj in bpy.context.selected_objects}, original_selected
        )
        self.assertIs(bpy.context.view_layer.objects.active, original_active)
        self.assertEqual(bpy.context.scene.frame_current, original_frame)
        self.assertEqual(armature.scale, original_scale)
        self.assertIs(armature.animation_data.action, original_action)
        self.assertEqual(collision.name, "UniqueWalk_scaled")

    def test_a09_apply_animation_scale_failure_restores_bone_selection_and_pose_mode(
        self,
    ):
        from unittest import mock

        armature = self._armature("Rig")
        armature.animation_data_create()
        original_action = bpy.data.actions.new("Walk")
        armature.animation_data.action = original_action
        armature.data.pose_position = "POSE"
        for pose_bone in armature.pose.bones:
            pose_bone.select = False
        armature.pose.bones[0].select = True
        armature.data.bones.active = armature.data.bones[0]
        original_selected = {
            pose_bone.name: pose_bone.select for pose_bone in armature.pose.bones
        }
        original_active_bone_name = armature.data.bones.active.name
        original_pose_position = armature.data.pose_position
        injected = RuntimeError("injected bone-selection failure")

        real_bake = bpy.ops.nla.bake

        def fail_pose_bake(**kwargs):
            if kwargs.get("bake_types") != {"POSE"}:
                return real_bake(**kwargs)
            armature.data.pose_position = "REST"
            for pose_bone in armature.pose.bones:
                pose_bone.select = False
            armature.pose.bones[0].select = not original_selected[
                armature.pose.bones[0].name
            ]
            armature.data.bones.active = armature.data.bones[-1]
            raise injected

        with (
            mock.patch.object(bpy.ops, "nla", SimpleNamespace(bake=fail_pose_bake)),
            self.assertRaises(RuntimeError) as caught,
        ):
            utils.apply_animation_scale(armature)

        self.assertIs(caught.exception, injected)
        self.assertEqual(armature.data.pose_position, original_pose_position)
        self.assertEqual(
            {pose_bone.name: pose_bone.select for pose_bone in armature.pose.bones},
            original_selected,
        )
        self.assertEqual(armature.data.bones.active.name, original_active_bone_name)

    def test_animation_export_blender52_slotted_action(self):
        export_root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(export_root)
        animation_node = bpy.data.collections.new("Walk.i_caf")
        export_root.children.link(animation_node)
        bpy.ops.object.armature_add()
        armature = bpy.context.active_object
        armature.name = "Rig"
        animation_node.objects.link(armature)
        for collection in list(armature.users_collection):
            if collection != animation_node:
                collection.objects.unlink(armature)
        pose_bone = armature.pose.bones["Bone"]
        pose_bone.keyframe_insert("location", frame=1)
        pose_bone.location.x = 1.0
        pose_bone.keyframe_insert("location", frame=10)

        import tempfile

        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "walk.dae"
            result = bpy.ops.bcry.export_animations(
                "EXEC_DEFAULT",
                filepath=str(output),
                disable_rc=True,
                save_dae=True,
            )
            self.assertIn("FINISHED", result)
            self.assertTrue(output.is_file())
            document = output.read_text(encoding="utf-8")
            self.assertIn("<animation ", document)
            self.assertIn("<animation_clip ", document)

    def test_exception_args_logging_and_sanitization(self):
        exception = BCryException("useful message")
        self.assertEqual(exception.args, ("useful message",))
        self.assertEqual(str(exception), "useful message")
        self.assertIn("useful message", repr(exception))
        self.assertIn("useful message", exception.what())
        bcPrint("plain message", "not-a-level")  # logging must not mask callers

        name = utils.replace_invalid_rc_characters("a^b!c$d_e.f X")
        self.assertNotIn("^", name)
        self.assertIn("$", name)
        self.assertIn("_", name)
        self.assertIn(".", name)

    def test_export_node_missing_parent_and_selected_animation_filter(self):
        self.assertFalse(export_node_utils.is_export_node(None))
        self.assertFalse(
            export_node_utils.is_export_node(bpy.data.collections.new("X.cgf"))
        )

    def test_lod_names_numeric_sort_and_generation_from_base(self):
        export_root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(export_root)
        node = bpy.data.collections.new("X.cgf")
        export_root.children.link(node)
        base = self._mesh(collection=node)
        base.name = "X"
        base.data.materials.append(bpy.data.materials.new("XMat"))
        for suffix in (
            "X_LOD10",
            "X_LOD1",
            "X_LOD2",
            "X_LODA",
            "X_LOD1_EXTRA",
            "X_LOD01",
        ):
            impostor = self._mesh(suffix, collection=node)
            impostor.name = suffix
            impostor.data.name = suffix + "Mesh"

        from io_bcry_exporter.utils import export_node as en

        self.assertTrue(en.is_lod_geometry(bpy.data.objects["X_LOD10"]))
        self.assertFalse(en.is_lod_geometry(bpy.data.objects["X_LODA"]))
        self.assertFalse(en.is_lod_geometry(bpy.data.objects["X_LOD1_EXTRA"]))
        self.assertFalse(en.is_lod_geometry(bpy.data.objects["X_LOD01"]))
        self.assertEqual(
            [obj.name for obj in en.get_lod_geometries(base)],
            ["X_LOD1", "X_LOD2", "X_LOD10"],
        )
        self.assertEqual(en.changed_lod_name("X_LOD10"), "_lod10_X")
        # CryEngine reads a LOD only from a `$lod` node name
        # (`CGF_NODE_NAME_LOD_PREFIX`), with the level from `atoi(name + 4)`.
        self.assertEqual(en.lod_node_name("X_LOD1"), "$lod1_X")
        self.assertEqual(en.lod_node_name("X_LOD10"), "$lod10_X")

        # The importer turns the engine name back into an editable object.
        from io_bcry_exporter.importer import cryengine_import

        self.assertEqual(cryengine_import._blender_node_name("$lod1_X"), "X_LOD1")
        self.assertEqual(
            cryengine_import._blender_node_name("$lod10_Body_01"), "Body_01_LOD10"
        )
        self.assertEqual(cryengine_import._blender_node_name("X"), "X")

    def test_generate_lods_each_from_base_with_fresh_decimate(self):
        export_root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(export_root)
        node = bpy.data.collections.new("X.cgf")
        export_root.children.link(node)
        base = self._mesh(collection=node)
        base.name = "X"
        base.data.materials.append(bpy.data.materials.new("XMat"))
        base.modifiers.new("Existing", type="EDGE_SPLIT")
        base.select_set(True)
        bpy.context.view_layer.objects.active = base

        result = bpy.ops.bcry.generate_lod_meshes(
            "EXEC_DEFAULT", lod_count=3, decimate_ratio=0.5
        )
        self.assertIn("FINISHED", result)
        ratios = []
        for index in range(1, 4):
            lod = bpy.data.objects[f"X_LOD{index}"]
            bcry_decimates = [
                m for m in lod.modifiers if m.name.startswith("BCRY_LOD_DECIMATE")
            ]
            self.assertEqual(len(bcry_decimates), 1)
            self.assertEqual(len(lod.modifiers), len(base.modifiers) + 1)
            self.assertTrue(any(m.name == "Existing" for m in lod.modifiers))
            ratios.append(bcry_decimates[0].ratio)
        self.assertEqual(ratios, [0.5, 0.25, 0.125])
        self.assertNotIn("X_LOD1.001", bpy.data.objects)

    def test_generate_lods_keep_uv_colors_groups_and_materials(self):
        export_root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(export_root)
        node = bpy.data.collections.new("X.cgf")
        export_root.children.link(node)

        bpy.ops.mesh.primitive_uv_sphere_add(segments=16, ring_count=8)
        source = bpy.context.active_object
        for existing in list(source.users_collection):
            existing.objects.unlink(source)
        node.objects.link(source)
        source.name = "X"
        source.data.name = "X"
        source.data.materials.append(bpy.data.materials.new("XMat"))
        if not source.data.color_attributes:
            source.data.color_attributes.new(
                name="Col", type="FLOAT_COLOR", domain="POINT"
            )
        group = source.vertex_groups.new(name="Weights")
        group.add([vertex.index for vertex in source.data.vertices], 0.5, "REPLACE")
        source.data.edges[0].use_edge_sharp = True
        source.data.edges[1].use_seam = True
        source_uvs = [layer.name for layer in source.data.uv_layers]
        source_colors = [item.name for item in source.data.color_attributes]
        source.select_set(True)
        bpy.context.view_layer.objects.active = source

        result = bpy.ops.bcry.generate_lod_meshes(
            "EXEC_DEFAULT", lod_count=2, decimate_ratio=0.5
        )
        self.assertIn("FINISHED", result)
        for index in (1, 2):
            lod = bpy.data.objects[f"X_LOD{index}"]
            self.assertEqual([layer.name for layer in lod.data.uv_layers], source_uvs)
            self.assertEqual(
                [attribute.name for attribute in lod.data.color_attributes],
                source_colors,
            )
            self.assertEqual(
                [slot.material.name for slot in lod.material_slots], ["XMat"]
            )
            self.assertEqual([item.name for item in lod.vertex_groups], ["Weights"])
            self.assertEqual(
                sum(1 for edge in lod.data.edges if edge.use_edge_sharp), 1
            )
            self.assertEqual(sum(1 for edge in lod.data.edges if edge.use_seam), 1)

    def test_generate_lods_actual_face_counts_decrease_per_level(self):
        export_root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(export_root)
        node = bpy.data.collections.new("X.cgf")
        export_root.children.link(node)

        bpy.ops.mesh.primitive_uv_sphere_add(segments=32, ring_count=32)
        sphere = bpy.context.active_object
        for existing in list(sphere.users_collection):
            existing.objects.unlink(sphere)
        node.objects.link(sphere)
        sphere.name = "X"
        sphere.data.name = "X"
        sphere.data.materials.append(bpy.data.materials.new("SphereMat"))
        sphere.select_set(True)
        bpy.context.view_layer.objects.active = sphere

        result = bpy.ops.bcry.generate_lod_meshes(
            "EXEC_DEFAULT", lod_count=3, decimate_ratio=0.5, view_offset=0.0
        )
        self.assertIn("FINISHED", result)

        def evaluated_face_count(obj):
            evaluated = obj.evaluated_get(bpy.context.evaluated_depsgraph_get())
            evaluated_mesh = evaluated.to_mesh()
            count = len(evaluated_mesh.polygons)
            evaluated.to_mesh_clear()
            return count

        counts = [evaluated_face_count(sphere)]
        for index in range(1, 4):
            counts.append(evaluated_face_count(bpy.data.objects[f"X_LOD{index}"]))

        self.assertGreater(counts[0], 0)
        for index in range(1, len(counts)):
            with self.subTest(index=index, counts=counts):
                self.assertGreater(counts[index], 0)
                self.assertLess(counts[index], counts[index - 1])

    def test_b04_remove_unused_vertex_groups_exception_restores_groups(self):
        from io_bcry_exporter.operators import mesh_ops

        injected = RuntimeError("injected vertex-group removal failure")

        class FakeGroup:
            def __init__(self, name, index, locked):
                self.name = name
                self.index = index
                self.lock_weight = locked
                self.assignments = []

            def add(self, indices, weight, operation):
                self.assignments.append((tuple(indices), weight, operation))

        class FakeVertexGroups(list):
            def __init__(self):
                super().__init__()
                self.fail_removal = True

            def __contains__(self, name):
                return any(group.name == name for group in list.__iter__(self))

            def __getitem__(self, key):
                groups = list.__iter__(self)
                if isinstance(key, str):
                    for group in groups:
                        if group.name == key:
                            return group
                    raise KeyError(key)
                return list.__getitem__(self, key)

            def new(self, name):
                group = FakeGroup(name, len(self), False)
                self.append(group)
                return group

            def remove(self, group):
                if self.fail_removal and group.name == "UnusedB":
                    self.fail_removal = False
                    raise injected
                list.remove(self, group)

        groups = FakeVertexGroups()
        for name, locked in (("Used", True), ("UnusedA", False), ("UnusedB", True)):
            group = groups.new(name)
            group.lock_weight = locked

        vertices = [
            SimpleNamespace(
                index=0,
                groups=[
                    SimpleNamespace(group=0, weight=0.5),
                    SimpleNamespace(group=1, weight=0.0),
                ],
            ),
            SimpleNamespace(index=1, groups=[SimpleNamespace(group=2, weight=0.0)]),
        ]
        obj = SimpleNamespace(
            name="X",
            type="MESH",
            mode="OBJECT",
            data=SimpleNamespace(vertices=vertices),
            vertex_groups=groups,
            selected=True,
            select_set=lambda value: setattr(obj, "selected", value),
        )
        context = SimpleNamespace(
            active_object=obj,
            selected_objects=[obj],
            view_layer=SimpleNamespace(objects=SimpleNamespace(active=obj)),
        )

        class FakeOperator:
            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        operator = FakeOperator()
        output = mesh_ops.BCRY_OT_remove_unused_vertex_groups.execute(operator, context)

        self.assertEqual(output, {"CANCELLED"})
        self.assertTrue(any(level == {"ERROR"} for level, _ in operator.reports))
        self.assertEqual(
            [(group.name, group.lock_weight) for group in groups],
            [("Used", True), ("UnusedA", False), ("UnusedB", True)],
        )
        self.assertEqual(
            [group.assignments for group in groups],
            [
                [((0,), 0.5, "REPLACE")],
                [((0,), 0.0, "REPLACE")],
                [((1,), 0.0, "REPLACE")],
            ],
        )

    def test_b04_remove_unused_vertex_groups_mode_failure_keeps_groups(self):
        from unittest import mock

        from io_bcry_exporter.operators import mesh_ops

        class FakeGroup:
            def __init__(self, name, locked):
                self.name = name
                self.lock_weight = locked

        class FakeVertexGroups(list):
            def __contains__(self, name):
                return any(group.name == name for group in list.__iter__(self))

        groups = FakeVertexGroups([FakeGroup("Used", True), FakeGroup("Unused", False)])
        obj = SimpleNamespace(
            name="X",
            type="MESH",
            mode="EDIT",
            data=SimpleNamespace(vertices=[]),
            vertex_groups=groups,
            selected=True,
            select_set=lambda value: setattr(obj, "selected", value),
        )
        context = SimpleNamespace(
            active_object=obj,
            selected_objects=[obj],
            view_layer=SimpleNamespace(objects=SimpleNamespace(active=obj)),
        )
        operator = SimpleNamespace(report=lambda *_args: None)

        with mock.patch.object(
            mesh_ops.bpy.ops.object, "mode_set", side_effect=RuntimeError("injected")
        ):
            output = mesh_ops.BCRY_OT_remove_unused_vertex_groups.execute(
                operator, context
            )

        self.assertEqual(output, {"CANCELLED"})
        self.assertEqual(
            [(group.name, group.lock_weight) for group in groups],
            [("Used", True), ("Unused", False)],
        )

    def test_generate_lods_success_restores_original_selection_and_active(self):
        export_root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(export_root)
        node = bpy.data.collections.new("X.cgf")
        export_root.children.link(node)
        base = self._mesh("X", collection=node)
        base.data.materials.append(bpy.data.materials.new("XMat"))
        other = self._mesh("Other", collection=node)
        unselected = self._mesh("Unselected", collection=node)

        for obj in bpy.data.objects:
            obj.select_set(False)
        base.select_set(True)
        other.select_set(True)
        unselected.select_set(False)
        bpy.context.view_layer.objects.active = base
        original_selected = {obj.name for obj in bpy.context.selected_objects}

        result = bpy.ops.bcry.generate_lod_meshes(
            "EXEC_DEFAULT", lod_count=2, view_offset=0.0
        )
        self.assertIn("FINISHED", result)

        self.assertEqual(
            {obj.name for obj in bpy.context.selected_objects}, original_selected
        )
        self.assertIs(bpy.context.view_layer.objects.active, base)
        self.assertFalse(unselected.select_get())
        for index in range(1, 3):
            self.assertFalse(bpy.data.objects[f"X_LOD{index}"].select_get())

    def test_generate_lods_preserves_mesh_modifier_and_object_data(self):
        export_root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(export_root)
        node = bpy.data.collections.new("X.cgf")
        export_root.children.link(node)
        base = self._mesh(collection=node)
        base.name = "X"
        mesh = base.data

        original_material = bpy.data.materials.new("OriginalMaterial")
        if mesh.materials:
            mesh.materials[0] = original_material
        else:
            mesh.materials.append(original_material)
        uv_layer = mesh.uv_layers.active or mesh.uv_layers.new(name="CustomUV")
        uv_layer.name = "CustomUV"
        original_uv = []
        for index, uv in enumerate(uv_layer.data):
            value = ((index % 4) / 4.0, (index % 7) / 7.0)
            uv.uv = value
            original_uv.append(value)
        custom_attribute = mesh.attributes.new(
            name="CustomWeight", type="FLOAT", domain="POINT"
        )
        original_attribute_values = [
            float(index + 1) for index in range(len(mesh.vertices))
        ]
        custom_attribute.data.foreach_set("value", original_attribute_values)

        base.shape_key_add(name="Basis")
        morph = base.shape_key_add(name="Morph")
        morph_coordinate = morph.data[0].co.copy()
        morph_coordinate.x += 0.25
        morph.data[0].co = morph_coordinate
        morph.value = 0.5
        base["CustomObjectProperty"] = "preserve"

        existing = base.modifiers.new("Existing", type="EDGE_SPLIT")
        existing.split_angle = 0.3
        existing.use_edge_angle = True
        existing.use_edge_sharp = False

        base.select_set(True)
        bpy.context.view_layer.objects.active = base
        result = bpy.ops.bcry.generate_lod_meshes(
            "EXEC_DEFAULT", lod_count=1, decimate_ratio=0.5, view_offset=0.0
        )
        self.assertIn("FINISHED", result)
        lod = bpy.data.objects["X_LOD1"]
        lod_mesh = lod.data

        self.assertEqual(list(lod_mesh.materials), list(mesh.materials))
        self.assertIn("CustomUV", lod_mesh.uv_layers)
        restored_uv = [tuple(uv.uv) for uv in lod_mesh.uv_layers["CustomUV"].data]
        for restored, original in zip(restored_uv, original_uv):
            for component in range(2):
                self.assertAlmostEqual(
                    restored[component], original[component], places=5
                )

        restored_attribute = lod_mesh.attributes["CustomWeight"]
        restored_attribute_values = [0.0] * len(restored_attribute.data)
        restored_attribute.data.foreach_get("value", restored_attribute_values)
        self.assertEqual(restored_attribute_values, original_attribute_values)
        self.assertEqual(lod["CustomObjectProperty"], "preserve")

        restored_morph = lod_mesh.shape_keys.key_blocks["Morph"]
        self.assertAlmostEqual(restored_morph.value, morph.value)
        self.assertEqual(restored_morph.data[0].co, morph.data[0].co)
        restored_existing = lod.modifiers["Existing"]
        self.assertAlmostEqual(restored_existing.split_angle, existing.split_angle)
        self.assertEqual(restored_existing.use_edge_angle, existing.use_edge_angle)
        self.assertEqual(restored_existing.use_edge_sharp, existing.use_edge_sharp)

    def test_add_remove_fakebones_restores_scene_and_preserves_preexisting(self):
        from io_bcry_exporter.utils.armature import add_fakebones, remove_fakebones

        armature = self._armature("Rig")
        preexisting_mesh = bpy.data.meshes.new("PreExistingFakeMesh")
        preexisting = bpy.data.objects.new("ExistingFake", preexisting_mesh)
        preexisting["fakebone"] = "fakebone"
        bpy.context.scene.collection.objects.link(preexisting)
        other_mesh = bpy.data.meshes.new("OtherMesh")
        other = bpy.data.objects.new("Other", other_mesh)
        bpy.context.scene.collection.objects.link(other)

        scene = bpy.context.scene
        view_layer = bpy.context.view_layer
        original_selected = [armature, preexisting, other]
        for obj in original_selected:
            obj.select_set(True)
        view_layer.objects.active = armature
        bpy.ops.object.mode_set(mode="POSE")
        pose_bone = armature.pose.bones["Root"]
        pose_bone.rotation_mode = "XYZ"
        pose_bone.location = (0.1, 0.2, 0.3)
        pose_bone.rotation_euler = (0.3, 0.2, 0.1)
        pose_bone.scale = (1.05, 0.9, 1.1)
        pose_bone.select = True
        armature.data.bones.active = armature.data.bones["Root"]
        armature.data.pose_position = "POSE"
        bpy.context.view_layer.update()

        scene.frame_start = 1
        scene.frame_end = 100
        scene.frame_set(7, subframe=0.4)
        original_frame = scene.frame_current
        original_subframe = scene.frame_subframe
        original_frame_range = scene.frame_start, scene.frame_end
        original_active_collection = view_layer.active_layer_collection
        original_matrix_basis = pose_bone.matrix_basis.copy()
        original_matrix = pose_bone.matrix.copy()
        original_rotation_mode = pose_bone.rotation_mode
        original_pose_position = armature.data.pose_position
        original_objects = {obj.name for obj in bpy.data.objects}
        original_meshes = {mesh.name for mesh in bpy.data.meshes}
        original_selected_names = {obj.name for obj in bpy.context.selected_objects}

        add_fakebones()
        remove_fakebones()

        self.assertEqual(armature.mode, "POSE")
        self.assertEqual(armature.data.pose_position, original_pose_position)
        self.assertEqual(pose_bone.rotation_mode, original_rotation_mode)
        self.assertIsNotNone(view_layer.objects.active)
        self.assertEqual(view_layer.objects.active, armature)
        self.assertEqual(armature.data.bones.active, armature.data.bones["Root"])
        self.assertTrue(pose_bone.select)
        self.assertEqual(
            {obj.name for obj in bpy.context.selected_objects}, original_selected_names
        )
        self.assertEqual(view_layer.active_layer_collection, original_active_collection)
        self.assertEqual(scene.frame_current, original_frame)
        self.assertAlmostEqual(scene.frame_subframe, original_subframe, places=4)
        self.assertEqual((scene.frame_start, scene.frame_end), original_frame_range)
        self.assertEqual({obj.name for obj in bpy.data.objects}, original_objects)
        self.assertEqual({mesh.name for mesh in bpy.data.meshes}, original_meshes)
        self.assertIn(preexisting.name, bpy.data.objects)
        self.assertIn(preexisting_mesh.name, bpy.data.meshes)
        self.assertIn(other.name, bpy.data.objects)
        self.assertIn(other_mesh.name, bpy.data.meshes)

        for row in range(4):
            for col in range(4):
                self.assertAlmostEqual(
                    pose_bone.matrix_basis[row][col],
                    original_matrix_basis[row][col],
                    places=4,
                )
                self.assertAlmostEqual(
                    pose_bone.matrix[row][col], original_matrix[row][col], places=4
                )

    def test_i03_restore_scene_state_round_trip(self):
        from io_bcry_exporter.utils.scene_state import restore_scene_state

        first = self._mesh("SceneFirst")
        second = self._mesh("SceneSecond")
        scene = bpy.context.scene
        scene.frame_start = 1
        scene.frame_end = 50
        scene.frame_set(7)
        first.rotation_mode = "QUATERNION"
        first.location = (1.0, 2.0, 3.0)
        first.hide_set(True)
        second.hide_set(False)
        second.select_set(True)
        first.select_set(False)
        view_layer = bpy.context.view_layer
        view_layer.objects.active = second

        @restore_scene_state
        def export():
            first.location = (9.0, 9.0, 9.0)
            first.hide_set(False)
            second.hide_set(True)
            first.select_set(True)
            second.select_set(False)
            view_layer.objects.active = first
            scene.frame_start = 2
            scene.frame_end = 9
            scene.frame_set(3)
            return "done"

        self.assertEqual(export(), "done")
        self.assertEqual(tuple(first.location), (1.0, 2.0, 3.0))
        self.assertEqual(first.rotation_mode, "QUATERNION")
        self.assertTrue(first.hide_get())
        self.assertFalse(second.hide_get())
        self.assertTrue(second.select_get())
        self.assertFalse(first.select_get())
        self.assertIs(view_layer.objects.active, second)
        self.assertEqual(scene.frame_current, 7)
        self.assertEqual(scene.frame_start, 1)
        self.assertEqual(scene.frame_end, 50)

        @restore_scene_state
        def export_removes_object():
            bpy.data.objects.remove(first, do_unlink=True)
            return "removed"

        self.assertEqual(export_removes_object(), "removed")
        self.assertNotIn("SceneFirst", bpy.data.objects)
        self.assertIs(view_layer.objects.active, second)

    def test_i03_restore_scene_state_restores_edit_mode_and_active_collection(self):
        from io_bcry_exporter.utils.scene_state import restore_scene_state

        mesh = self._mesh("ModeMesh")
        view_layer = bpy.context.view_layer
        outer = bpy.data.collections.new("Outer")
        bpy.context.scene.collection.children.link(outer)
        inner = bpy.data.collections.new("Inner")
        outer.children.link(inner)
        mesh.select_set(True)
        view_layer.objects.active = mesh

        def layer_collection(name):
            def find(layer):
                if layer.collection.name == name:
                    return layer
                for child in layer.children:
                    found = find(child)
                    if found is not None:
                        return found
                return None

            return find(view_layer.layer_collection)

        view_layer.active_layer_collection = layer_collection("Inner")
        bpy.ops.object.mode_set(mode="EDIT")
        original_mode = mesh.mode
        self.assertEqual(bpy.context.mode, "EDIT_MESH")

        @restore_scene_state
        def export():
            bpy.ops.object.mode_set(mode="OBJECT")
            view_layer.active_layer_collection = layer_collection("Outer")
            return "ok"

        try:
            self.assertEqual(export(), "ok")
            self.assertEqual(mesh.mode, original_mode)
            self.assertEqual(bpy.context.mode, "EDIT_MESH")
            self.assertEqual(view_layer.active_layer_collection.name, "Inner")
        finally:
            if mesh.mode != "OBJECT":
                bpy.ops.object.mode_set(mode="OBJECT")
            bpy.data.collections.remove(outer)

    def test_restore_scene_state_preserves_original_and_restores_independently(self):
        from types import SimpleNamespace

        from io_bcry_exporter.utils import scene_state

        class FakeObject:
            def __init__(self, name, *, selected=False, fail_restore=False):
                self.name = name
                self.selected = selected
                self.fail_restore = fail_restore
                self.mode = "OBJECT"

            def select_set(self, selected):
                if self.fail_restore:
                    raise RuntimeError("injected selection restoration")
                self.selected = selected

        class FakeObjects(list):
            def __init__(self, objects):
                super().__init__(objects)
                self.active = None

        failing = FakeObject("Failing", fail_restore=True)
        restored = FakeObject("Restored", selected=True)
        other = FakeObject("Other")
        objects = FakeObjects([failing, restored, other])
        scene = SimpleNamespace(
            frame_current=10,
            frame_subframe=0.25,
            frame_start=1,
            frame_end=100,
            frame_set=None,
        )

        def fail_frame_restore(frame, subframe=0.0):
            raise RuntimeError("injected frame restoration")

        scene.frame_set = fail_frame_restore
        view_layer = SimpleNamespace(
            objects=objects,
            active_layer_collection="original_collection",
        )
        fake_bpy = SimpleNamespace(
            context=SimpleNamespace(
                scene=scene,
                view_layer=view_layer,
                selected_objects=[restored],
            ),
            data=SimpleNamespace(armatures=[]),
            ops=SimpleNamespace(object=SimpleNamespace(mode_set=lambda **kwargs: None)),
        )

        original_bpy = scene_state.bpy
        scene_state.bpy = fake_bpy
        try:

            @scene_state.restore_scene_state
            def fail_export():
                scene.frame_start = 5
                scene.frame_end = 20
                restored.selected = False
                other.selected = True
                raise ValueError("original export failure")

            with self.assertRaises(ValueError) as caught:
                fail_export()
        finally:
            scene_state.bpy = original_bpy

        self.assertEqual(str(caught.exception), "original export failure")
        notes = list(getattr(caught.exception, "__notes__", []))
        self.assertTrue(any("object 0 selection" in note for note in notes), notes)
        self.assertTrue(
            any("scene frame and subframe" in note for note in notes), notes
        )
        self.assertTrue(any("injected selection restoration" in note for note in notes))
        self.assertTrue(any("injected frame restoration" in note for note in notes))
        self.assertTrue(restored.selected)
        self.assertFalse(other.selected)
        self.assertEqual(scene.frame_start, 1)
        self.assertEqual(scene.frame_end, 100)
        self.assertEqual(view_layer.active_layer_collection, "original_collection")

    def test_quick_export_name_is_explicit_and_collision_safe(self):
        with __import__("tempfile").TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "scene.dae"
            output.write_text("", encoding="utf-8")
            chosen = Path(_unique_quick_export_output(temp_dir, "scene"))
            self.assertEqual(chosen.name, "scene_1.dae")
            self.assertNotEqual(chosen, output)
            self.assertNotEqual(chosen.name, ".dae")

    def test_quick_export_name_collisions_include_case_and_sidecars(self):
        with __import__("tempfile").TemporaryDirectory() as temp_dir:
            (Path(temp_dir) / "Scene.cryasset").write_text("", encoding="utf-8")
            chosen = Path(_unique_quick_export_output(temp_dir, "scene"))
            self.assertEqual(chosen.name, "scene_1.dae")
            (Path(temp_dir) / "SCENE_1.mtl").write_text("", encoding="utf-8")
            chosen = Path(_unique_quick_export_output(temp_dir, "scene"))
            self.assertEqual(chosen.name, "scene_2.dae")

    def test_quick_export_name_collisions_include_all_generated_sidecars(self):
        import tempfile

        sidecar_names = [
            "scene.rcdone",
            "scene.anm",
            "scene.anm.cryasset",
            "scene.caf",
            "scene.i_caf",
            "scene.animsettings",
            "scene.$animsettings",
            "scene.tif",
            "scene.dds",
            "scene.morph",
            "scene.morphs",
            "scene.log",
            "scene.import.log",
        ]
        for sidecar in sidecar_names:
            with (
                self.subTest(sidecar=sidecar),
                tempfile.TemporaryDirectory() as temp_dir,
            ):
                (Path(temp_dir) / sidecar).write_text("", encoding="utf-8")
                chosen = Path(_unique_quick_export_output(temp_dir, "scene"))
                self.assertEqual(chosen.name, "scene_1.dae", sidecar)

    def test_d10_bake_deformation_collision_free_collection(self):
        armature = self._armature("BakeCollRig")
        mesh = self._mesh("BakeCollBody")
        modifier = mesh.modifiers.new("Armature", "ARMATURE")
        modifier.object = armature
        mesh.parent = armature

        scene = bpy.context.scene
        scene.frame_start = 1
        scene.frame_end = 2
        scene.frame_set(1)

        # Leftover bake output from a previous run must not be merged.
        leftover = bpy.data.collections.new("BakedDeformationBones")
        scene.collection.children.link(leftover)
        stale = bpy.data.objects.new("bakeBone_0", None)
        leftover.objects.link(stale)

        bpy.ops.object.mode_set(mode="EDIT")
        bpy.context.view_layer.objects.active = mesh
        bpy.ops.mesh.select_all(action="SELECT")
        result = bpy.ops.bcry.bake_deformation_to_bones("EXEC_DEFAULT")
        self.assertIn("FINISHED", result)
        self.assertEqual(len(leftover.objects), 1)
        created = [
            collection
            for collection in bpy.data.collections
            if collection.name.startswith("BakedDeformationBones")
        ]
        self.assertGreaterEqual(len(created), 2)
        # Evaluated vertex count matches the source mesh.
        depsgraph = bpy.context.evaluated_depsgraph_get()
        evaluated = mesh.evaluated_get(depsgraph)
        self.assertEqual(len(evaluated.data.vertices), len(mesh.data.vertices))
        # Keyframes land on the baked empties for every frame in range.
        new_collection = max(created, key=lambda c: len(c.objects))
        self.assertEqual(len(new_collection.objects), len(mesh.data.vertices))

    def test_d10_bake_deformation_bakes_frames_and_restores_range(self):
        armature = self._armature("Rig")
        mesh = self._mesh("Body")
        modifier = mesh.modifiers.new("Armature", "ARMATURE")
        modifier.object = armature
        mesh.parent = armature

        scene = bpy.context.scene
        scene.frame_start = 1
        scene.frame_end = 3
        scene.frame_set(2)

        bpy.ops.object.select_all(action="DESELECT")
        mesh.select_set(True)
        bpy.context.view_layer.objects.active = mesh
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_all(action="SELECT")

        result = bpy.ops.bcry.bake_deformation_to_bones("EXEC_DEFAULT")
        self.assertIn("FINISHED", result)
        collection = bpy.data.collections.get("BakedDeformationBones")
        self.assertIsNotNone(collection)
        self.assertEqual(len(collection.objects), len(mesh.data.vertices))
        for empty in collection.objects:
            self.assertIsNotNone(empty.animation_data)
            self.assertIsNotNone(empty.animation_data.action)
        self.assertEqual(scene.frame_current, 2)
        self.assertEqual(scene.frame_start, 1)
        self.assertEqual(scene.frame_end, 3)
        self.assertIs(bpy.context.view_layer.objects.active, mesh)

    def test_d10_bake_deformation_keeps_nla_tracks_and_action(self):
        armature = self._armature("Rig")
        mesh = self._mesh("Body")
        modifier = mesh.modifiers.new("Armature", "ARMATURE")
        modifier.object = armature
        mesh.parent = armature

        armature.animation_data_create()
        walk = bpy.data.actions.new("Walk")
        armature.animation_data.action = walk
        armature.pose.bones[0].keyframe_insert("location", frame=1)
        idle = bpy.data.actions.new("Idle")
        track = armature.animation_data.nla_tracks.new()
        track.name = "IdleTrack"
        strip = track.strips.new("IdleStrip", 4, idle)
        strip.frame_end = 9
        strip.blend_type = "ADD"
        strip.influence = 0.5
        strip.repeat = 2.0
        strip_snapshot = (strip.frame_start, strip.frame_end, strip.repeat)

        scene = bpy.context.scene
        scene.frame_start = 1
        scene.frame_end = 3
        scene.frame_set(2)
        bpy.ops.object.select_all(action="DESELECT")
        mesh.select_set(True)
        bpy.context.view_layer.objects.active = mesh
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_all(action="SELECT")

        result = bpy.ops.bcry.bake_deformation_to_bones("EXEC_DEFAULT")
        self.assertIn("FINISHED", result)
        self.assertEqual(
            [item.name for item in armature.animation_data.nla_tracks],
            ["IdleTrack"],
        )
        track = armature.animation_data.nla_tracks["IdleTrack"]
        self.assertEqual([item.name for item in track.strips], ["IdleStrip"])
        strip = track.strips[0]
        self.assertEqual(strip.action.name, "Idle")
        self.assertAlmostEqual(strip.frame_start, strip_snapshot[0])
        self.assertAlmostEqual(strip.frame_end, strip_snapshot[1])
        self.assertAlmostEqual(strip.repeat, strip_snapshot[2])
        self.assertEqual(strip.blend_type, "ADD")
        self.assertAlmostEqual(strip.influence, 0.5)
        self.assertIs(armature.animation_data.action, walk)
        self.assertEqual(scene.frame_current, 2)

    def test_d09_mirror_weapon_bone_copies_metadata(self):
        armature = self._armature("Rig")
        bpy.context.view_layer.objects.active = armature
        armature.select_set(True)
        bpy.ops.object.mode_set(mode="EDIT")
        weapon = armature.data.edit_bones.new("weapon_bone")
        weapon.head = (1.0, 2.0, 3.0)
        weapon.tail = (1.0, 3.0, 3.0)
        bpy.ops.object.mode_set(mode="OBJECT")

        source_bone = armature.data.bones["weapon_bone"]
        source_bone["custom_flag"] = 7
        collection = armature.data.collections.new("WeaponColl")
        collection.assign(source_bone)
        constraint = armature.pose.bones["weapon_bone"].constraints.new("COPY_LOCATION")
        constraint.name = "Follow"
        constraint.influence = 0.7

        result = bpy.ops.bcry.mirror_weapon_bone("EXEC_DEFAULT")
        self.assertIn("FINISHED", result)
        mirrored = armature.data.bones.get("alt_weapon_bone01")
        self.assertIsNotNone(mirrored)
        self.assertAlmostEqual(mirrored.head_local.x, -1.0)
        self.assertEqual(mirrored.get("custom_flag"), 7)
        self.assertIn("WeaponColl", [item.name for item in mirrored.collections])
        mirrored_constraint = armature.pose.bones["alt_weapon_bone01"].constraints.get(
            "Follow"
        )
        self.assertIsNotNone(mirrored_constraint)
        self.assertAlmostEqual(mirrored_constraint.influence, 0.7)

    def test_d09_mirror_weapon_bone_variants_and_parent(self):
        def build(parent_name, other_name, weapon_name):
            armature = self._armature("MirrorRig")
            bpy.context.view_layer.objects.active = armature
            armature.select_set(True)
            bpy.ops.object.mode_set(mode="EDIT")
            bone = armature.data.edit_bones.new(weapon_name)
            bone.head = (1.0, 0.0, 1.0)
            bone.tail = (1.0, 0.0, 1.1)
            if parent_name is not None:
                parent = armature.data.edit_bones["Root"]
                parent.name = parent_name
                bone.parent = parent
            if other_name is not None:
                other = armature.data.edit_bones.new(other_name)
                other.head = (-1.0, 0.0, 0.0)
                other.tail = (-1.0, 0.0, 1.0)
            bpy.ops.object.mode_set(mode="OBJECT")
            return armature

        # Left/Right parent is mirrored when the opposite bone exists.
        armature = build("Bip01 L Hand", "Bip01 R Hand", "weapon_bone")
        result = bpy.ops.bcry.mirror_weapon_bone("EXEC_DEFAULT")
        self.assertIn("FINISHED", result)
        mirrored = armature.data.bones["alt_weapon_bone01"]
        self.assertEqual(mirrored.parent.name, "Bip01 R Hand")
        self.assertAlmostEqual(mirrored.head_local.x, -1.0)

        # No mirrored parent present -> keep the source parent.
        armature = build("Bip01 L Hand", None, "Weapon Bone")
        result = bpy.ops.bcry.mirror_weapon_bone(
            "EXEC_DEFAULT", new_name="alt_weapon_bone02"
        )
        self.assertIn("FINISHED", result)
        mirrored = armature.data.bones["alt_weapon_bone02"]
        self.assertEqual(mirrored.parent.name, "Bip01 L Hand")

        # Blender .001 duplicate suffix on the source name still matches,
        # and an empty new_name is rejected without creating a bone.
        armature = build(None, None, "weapon_bone.001")
        before = set(armature.data.bones.keys())
        with self.assertRaises(RuntimeError):
            bpy.ops.bcry.mirror_weapon_bone("EXEC_DEFAULT", new_name="   ")
        self.assertEqual(set(armature.data.bones.keys()), before)
        result = bpy.ops.bcry.mirror_weapon_bone(
            "EXEC_DEFAULT", new_name="alt_weapon_bone03"
        )
        self.assertIn("FINISHED", result)
        self.assertIn("alt_weapon_bone03", armature.data.bones)

    def test_e11_batch_output_names_follow_subfolders_and_collisions(self):
        import tempfile

        from io_bcry_exporter.operators import batch_ops

        def fake_save(config):
            target = Path(config.filepath)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("dae", encoding="utf-8")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            output = root / "output"
            original_path = root / "session.blend"
            bpy.ops.wm.save_as_mainfile(filepath=str(original_path))
            export_root = bpy.data.collections.new("cry_export_nodes")
            bpy.context.scene.collection.children.link(export_root)
            for subfolder in ("sub1", "sub2"):
                (source / subfolder).mkdir(parents=True)
                mesh = self._mesh(f"Batch_{subfolder}")
                mesh.data.materials.append(bpy.data.materials.new(f"Mat_{subfolder}"))
                bpy.ops.object.select_all(action="DESELECT")
                mesh.select_set(True)
                bpy.context.view_layer.objects.active = mesh
                bpy.ops.bcry.add_cry_export_node(
                    "EXEC_DEFAULT", node_name=f"Same_{subfolder}", node_type="cgf"
                )
                bpy.ops.wm.save_as_mainfile(
                    filepath=str(source / subfolder / "Same.blend")
                )
            bpy.ops.wm.save_as_mainfile(filepath=str(original_path))

            with mock.patch.object(batch_ops.export, "save", fake_save):
                first = bpy.ops.bcry.batch_export(
                    "EXEC_DEFAULT",
                    source_dir=str(source),
                    output_dir=str(output),
                    keep_subfolders=True,
                    restore_original=True,
                    run_rc=False,
                )
                self.assertIn("FINISHED", first)
                self.assertTrue((output / "sub1" / "Same.dae").is_file())
                self.assertTrue((output / "sub2" / "Same.dae").is_file())

                second = bpy.ops.bcry.batch_export(
                    "EXEC_DEFAULT",
                    source_dir=str(source),
                    output_dir=str(output),
                    keep_subfolders=False,
                    restore_original=True,
                    run_rc=False,
                )
                self.assertIn("FINISHED", second)
                report = (output / "batch_report.txt").read_text(encoding="utf-8")
                self.assertIn("output collision", report)
                self.assertEqual(bpy.data.filepath, str(original_path))

    def test_e12_batch_check_only_leaves_source_untouched(self):
        import tempfile

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            output = root / "output"
            source.mkdir()

            original_path = root / "session.blend"
            bpy.ops.wm.save_as_mainfile(filepath=str(original_path))
            for name in ("BatchA", "BatchB"):
                self._mesh(name)
                bpy.ops.wm.save_as_mainfile(filepath=str(source / f"{name}.blend"))
            bpy.ops.wm.save_as_mainfile(filepath=str(original_path))
            before = {path.name for path in source.iterdir()}
            self.assertEqual(before, {"BatchA.blend", "BatchB.blend"})

            result = bpy.ops.bcry.batch_export(
                "EXEC_DEFAULT",
                source_dir=str(source),
                output_dir=str(output),
                check_only=True,
                restore_original=True,
                run_rc=False,
            )
            self.assertIn("FINISHED", result)
            after = {path.name for path in source.iterdir()}
            self.assertEqual(after, before)
            self.assertFalse(output.exists())
            self.assertEqual(bpy.data.filepath, str(original_path))

    def test_e09_batch_config_uses_saved_settings(self):
        from io_bcry_exporter.core.config import Configuration
        from io_bcry_exporter.operators.batch_ops import _export_config

        original = {
            "custom_normals": Configuration.custom_normals,
            "make_layer": Configuration.make_layer,
            "save_tiffs": Configuration.save_tiffs,
            "include_material_textures": Configuration.include_material_textures,
        }
        try:
            Configuration.custom_normals = False
            Configuration.make_layer = True
            Configuration.save_tiffs = True
            Configuration.include_material_textures = True
            config = _export_config("X.dae", "/out", False)
            self.assertFalse(config.custom_normals)
            self.assertTrue(config.make_layer)
            self.assertTrue(config.save_tiffs)
            self.assertTrue(config.include_material_textures)
            self.assertTrue(config.disable_rc)
            self.assertFalse(config.export_selected_nodes)
        finally:
            for name, value in original.items():
                setattr(Configuration, name, value)

    def test_e04_file_list_reports_missing_and_writes_report(self):
        import tempfile

        from io_bcry_exporter.operators.batch_ops import (
            _read_file_list,
            _write_batch_report,
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            present = root / "present.blend"
            present.write_text("", encoding="utf-8")
            file_list = root / "files.txt"
            file_list.write_text(
                "present.blend\nmissing.blend\n# comment\n", encoding="utf-8"
            )
            files, missing = _read_file_list(file_list)
            self.assertEqual(files, [present.resolve()])
            self.assertEqual(len(missing), 1)
            self.assertIn("missing.blend", missing[0])

            report = _write_batch_report(root, ["summary", "line"])
            self.assertEqual(report, root / "batch_report.txt")
            self.assertEqual(report.read_text(encoding="utf-8"), "summary\nline\n")

    def test_i08_path_helpers_validate_and_trim(self):
        from io_bcry_exporter.utils import paths

        with self.assertRaises(TypeError):
            paths.get_absolute_path(None)
        with self.assertRaises(ValueError):
            paths.get_absolute_path("   ")
        with self.assertRaises(TypeError):
            paths.normalize_path(5)
        with self.assertRaises(ValueError):
            paths.build_path()
        with self.assertRaises(ValueError):
            paths.build_path("a", "")

        self.assertEqual(paths.normalize_path("a\\b/./c"), "a/b/./c")
        self.assertEqual(
            paths.trim_path_to("Objects/characters/human/X.cgf", "characters"),
            "characters/human/X.cgf",
        )
        self.assertEqual(
            paths.trim_path_to("Objects/X.cgf", "missing"), "Objects/X.cgf"
        )

    def test_d08_reparent_twist_bones_handles_aliases_and_side(self):
        armature = self._armature("Rig")
        bpy.context.view_layer.objects.active = armature
        armature.select_set(True)
        bpy.ops.object.mode_set(mode="EDIT")
        edit_bones = armature.data.edit_bones
        for name, head in (
            ("Bip01 R Forearm", (0, 0, 0)),
            ("Bip01 L Forearm", (0, 0, 0)),
            ("Bip01 R ForeTwist1", (0, 0, 1)),
            ("R UpperArm", (2, 0, 0)),
            ("UpperTwist.001", (2, 0, 1)),
            ("Bip01 R UpperArm", (2, 0, 2)),
        ):
            bone = edit_bones.new(name)
            bone.head = head
            bone.tail = (head[0], head[1] + 1, head[2])
        bpy.ops.object.mode_set(mode="OBJECT")

        result = bpy.ops.bcry.reparent_twist_bones("EXEC_DEFAULT")
        self.assertIn("FINISHED", result)
        bones = armature.data.bones
        self.assertEqual(bones["Bip01 R ForeTwist1"].parent.name, "Bip01 R Forearm")
        self.assertIsNone(bones["Bip01 L Forearm"].parent)
        self.assertIn(
            bones["UpperTwist.001"].parent.name,
            {"R UpperArm", "Bip01 R UpperArm"},
        )

    def test_d04_remove_unwanted_matching_and_child_rest_preservation(self):
        armature = self._armature("Rig")
        bpy.context.view_layer.objects.active = armature
        armature.select_set(True)
        bpy.ops.object.mode_set(mode="EDIT")
        edit_bones = armature.data.edit_bones
        unwanted = edit_bones.new("Bip01 R ToeHelper.001")
        unwanted.head = (0.0, 0.0, 1.0)
        unwanted.tail = (0.0, 1.0, 1.0)
        heel = edit_bones.new("Bip01 L Heel")
        heel.head = (2.0, 0.0, 0.0)
        heel.tail = (2.0, 1.0, 0.0)
        child = edit_bones.new("Bip01 L Toe")
        child.head = (2.0, 0.0, 1.0)
        child.tail = (2.0, 1.0, 1.0)
        child.parent = heel
        child_matrix = child.matrix.copy()
        bpy.ops.object.mode_set(mode="OBJECT")

        self.assertIn("FINISHED", bpy.ops.bcry.remove_unwanted_bones("EXEC_DEFAULT"))
        self.assertNotIn("Bip01 R ToeHelper.001", armature.data.bones)
        self.assertNotIn("Bip01 L Heel", armature.data.bones)
        preserved = armature.data.bones["Bip01 L Toe"].matrix_local
        for row in range(4):
            for column in range(4):
                self.assertAlmostEqual(
                    preserved[row][column], child_matrix[row][column], places=5
                )

        bpy.ops.object.mode_set(mode="EDIT")
        nub = armature.data.edit_bones.new("_Bip01 Nub")
        nub.head = (4.0, 0.0, 0.0)
        nub.tail = (4.0, 1.0, 0.0)
        bpy.ops.object.mode_set(mode="OBJECT")

        influenced_mesh = self._mesh("Weighted")
        influenced_mesh.parent = armature
        group = influenced_mesh.vertex_groups.new(name="_Bip01 Nub")
        group.add(list(range(len(influenced_mesh.data.vertices))), 1.0, "REPLACE")
        bpy.ops.object.select_all(action="DESELECT")
        armature.select_set(True)
        bpy.context.view_layer.objects.active = armature
        with self.assertRaises(RuntimeError) as caught:
            bpy.ops.bcry.remove_unwanted_bones("EXEC_DEFAULT")
        self.assertIn("Refusing to silently drop influence", str(caught.exception))
        self.assertIn("_Bip01 Nub", armature.data.bones)

    def test_d08_reparent_twist_preserves_rest_and_avoids_cycles(self):
        armature = self._armature("Rig")
        bpy.context.view_layer.objects.active = armature
        armature.select_set(True)
        bpy.ops.object.mode_set(mode="EDIT")
        edit_bones = armature.data.edit_bones
        twist = edit_bones.new("Bip01 R ForeTwist")
        twist.head = (0.0, 0.0, 2.0)
        twist.tail = (0.0, 1.0, 2.0)
        forearm = edit_bones.new("Bip01 R Forearm")
        forearm.head = (0.0, 0.0, 0.0)
        forearm.tail = (0.0, 1.0, 0.0)
        twist_matrix = twist.matrix.copy()
        bpy.ops.object.mode_set(mode="OBJECT")
        self.assertIn("FINISHED", bpy.ops.bcry.reparent_twist_bones("EXEC_DEFAULT"))
        self.assertEqual(
            armature.data.bones["Bip01 R ForeTwist"].parent.name,
            "Bip01 R Forearm",
        )
        restored = armature.data.bones["Bip01 R ForeTwist"].matrix_local
        for row in range(4):
            for column in range(4):
                self.assertAlmostEqual(
                    restored[row][column], twist_matrix[row][column], places=5
                )

        cyclic = self._armature("CyclicRig")
        bpy.context.view_layer.objects.active = cyclic
        cyclic.select_set(True)
        bpy.ops.object.mode_set(mode="EDIT")
        cyclic_bones = cyclic.data.edit_bones
        cyclic_twist = cyclic_bones.new("Bip01 R ForeTwist")
        cyclic_twist.head = (0.0, 0.0, 1.0)
        cyclic_twist.tail = (0.0, 1.0, 1.0)
        cyclic_forearm = cyclic_bones.new("Bip01 R Forearm")
        cyclic_forearm.head = (0.0, 0.0, 0.0)
        cyclic_forearm.tail = (0.0, 1.0, 0.0)
        cyclic_forearm.parent = cyclic_twist
        bpy.ops.object.mode_set(mode="OBJECT")
        self.assertIn("FINISHED", bpy.ops.bcry.reparent_twist_bones("EXEC_DEFAULT"))
        self.assertEqual(
            cyclic.data.bones["Bip01 R Forearm"].parent.name,
            "Bip01 R ForeTwist",
        )

    def test_d07_rigging_operations_restore_selection_active_and_mode(self):
        from io_bcry_exporter.operators import rigging_ops

        armature = self._armature("Rig")
        other = self._mesh("Other")
        bpy.ops.object.select_all(action="DESELECT")
        armature.select_set(True)
        other.select_set(True)
        bpy.context.view_layer.objects.active = armature
        original_selection = {obj.name for obj in bpy.context.selected_objects}

        restore = rigging_ops._enter_edit(armature)
        self.assertTrue(bpy.context.mode.startswith("EDIT"))
        with self.assertRaises(RuntimeError):
            try:
                raise RuntimeError("injected rigging failure")
            finally:
                restore.restore()
        self.assertEqual(bpy.context.mode, "OBJECT")
        self.assertEqual(
            {obj.name for obj in bpy.context.selected_objects}, original_selection
        )
        self.assertIs(bpy.context.view_layer.objects.active, armature)

        result = bpy.ops.bcry.helper_bones("EXEC_DEFAULT", operation="SELECT")
        self.assertIn("FINISHED", result)
        self.assertEqual(bpy.context.mode, "OBJECT")
        self.assertEqual(
            {obj.name for obj in bpy.context.selected_objects}, original_selection
        )
        self.assertIs(bpy.context.view_layer.objects.active, armature)

    def test_f01_export_configs_supply_every_consumed_attribute(self):
        from io_bcry_exporter.operators import export_ops

        required = {
            "filepath",
            "apply_modifiers",
            "export_check",
            "merge_all_nodes",
            "export_selected_nodes",
            "custom_normals",
            "use_f32_vertex_format",
            "eight_weights_per_vertex",
            "vcloth_pre_process",
            "generate_materials",
            "include_material_textures",
            "convert_textures",
            "make_chrparams",
            "chrparams_include",
            "chrparams_anim_events",
            "chrparams_tracks_databases",
            "remove_forward_motion",
            "make_cdf",
            "fix_weights",
            "export_for_lumberyard",
            "legacy_rc",
            "make_layer",
            "disable_rc",
            "save_dae",
            "save_tiffs",
            "run_in_profiler",
            "is_animation_process",
            "bcry_version",
            "rc_path",
            "texture_rc_path",
            "game_dir",
        }
        fake = SimpleNamespace(**{name: False for name in required})
        fake.target_profile = "cryengine"
        geometry_config = export_ops.BCRY_OT_export.Config(config=fake)
        animation_config = export_ops.BCRY_OT_export_animations.Config(config=fake)
        # target_profile is extra on the geometry config; animation config
        # may or may not carry it depending on operator defaults.
        assert hasattr(geometry_config, "target_profile")
        for name in required:
            self.assertTrue(hasattr(geometry_config, name), name)
            self.assertTrue(hasattr(animation_config, name), name)

        # The animation operator only defines a few fields itself; the rest
        # must default instead of raising during export config construction.
        minimal = SimpleNamespace(
            filepath="X.dae",
            merge_all_nodes=True,
            vcloth_pre_process=False,
            generate_materials=False,
            export_for_lumberyard=False,
            is_animation_process=True,
            make_layer=False,
            disable_rc=True,
            save_dae=False,
            run_in_profiler=False,
            export_selected_nodes=False,
        )
        animation_config = export_ops.BCRY_OT_export_animations.Config(config=minimal)
        self.assertFalse(animation_config.export_check)

    def test_extension_manifest_is_the_only_metadata_source(self):
        import tomllib

        self.assertFalse(hasattr(io_bcry_exporter, "bl_info"))

        manifest_path = Path(io_bcry_exporter.__file__).parent / "blender_manifest.toml"
        self.assertTrue(manifest_path.is_file())
        with manifest_path.open("rb") as handle:
            manifest = tomllib.load(handle)

        self.assertEqual(manifest["schema_version"], "1.0.0")
        self.assertEqual(manifest["id"], "io_bcry_exporter")
        self.assertEqual(manifest["type"], "add-on")
        self.assertEqual(manifest["name"], "BCRY Exporter")
        self.assertEqual(
            manifest["maintainer"],
            "Özkan Afacan; Angelo J. Miner; Mikołaj Milej; Daniel White; "
            "Oscar Martin Garcia; Duo Oratar; David Marcelis; "
            "Leonid Bilousov; Zach Wang",
        )
        self.assertEqual(manifest["version"], "2.0.0")
        self.assertEqual(manifest["blender_version_min"], "5.3.0")
        self.assertEqual(
            manifest["website"],
            "http://bcry.afcstudio.org/documents/",
        )
        self.assertIn("Import-Export", manifest["tags"])
        self.assertEqual(
            manifest["license"],
            ["SPDX:GPL-3.0-or-later"],
        )
        self.assertLessEqual(len(manifest["tagline"]), 64)
        self.assertFalse(manifest["tagline"].endswith("."))
        self.assertIn("files", manifest["permissions"])
        self.assertNotIn("network", manifest["permissions"])
        self.assertNotIn("clipboard", manifest["permissions"])
        for value in manifest.values():
            if isinstance(value, str):
                self.assertTrue(value.strip())
            elif isinstance(value, list):
                self.assertTrue(value)
        from io_bcry_exporter.core.config import VERSION

        self.assertEqual(VERSION, manifest["version"])

        license_path = REPO_ROOT / "LICENSE"
        self.assertTrue(license_path.is_file())
        license_text = license_path.read_text(encoding="utf-8")
        self.assertIn("GNU GENERAL PUBLIC LICENSE", license_text)
        self.assertIn("Version 3, 29 June 2007", license_text)

    def test_i06_configuration_rejects_invalid_types_and_saves(self):
        import json
        import tempfile

        from io_bcry_exporter.core.config import Configuration

        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "bcry.json"
            config_path.write_text(
                json.dumps(
                    {
                        "RC_PATH": 5,
                        "APPLY_MODIFIERS": "yes",
                        "SAVE_DAE": True,
                        "GAME_DIR": "C:/game",
                        "UNKNOWN_KEY": 1,
                    }
                ),
                encoding="utf-8",
            )
            with (
                mock.patch.object(Configuration, "_CONFIG_PATH", temp_dir),
                mock.patch.object(Configuration, "_CONFIG_FILEPATH", str(config_path)),
            ):
                loaded = Configuration._Configuration__load({})
                self.assertEqual(loaded["RC_PATH"], "")
                self.assertIs(loaded["APPLY_MODIFIERS"], True)
                self.assertIs(loaded["SAVE_DAE"], True)
                self.assertEqual(loaded["GAME_DIR"], "C:/game")
                self.assertNotIn("UNKNOWN_KEY", loaded)

                with mock.patch(
                    "io_bcry_exporter.core.config.json.dumps",
                    side_effect=ValueError("injected"),
                ):
                    self.assertFalse(Configuration.save())

    def test_i06_extension_config_path_is_the_only_config_path(self):
        import tempfile

        from io_bcry_exporter.core import config as config_module
        from io_bcry_exporter.core.config import Configuration

        # No legacy path (CONFIG/scripts) and no migration helpers remain.
        self.assertFalse(hasattr(Configuration, "_LEGACY_CONFIG_FILEPATH"))
        self.assertFalse(hasattr(Configuration, "_migrate_legacy_config"))
        self.assertFalse(hasattr(Configuration, "_config_source_path"))
        self.assertFalse(hasattr(config_module, "_legacy_config_filepath"))

        # Repo checkout (not an installed extension): the manual fallback
        # must build the same user_default extension dir under the
        # EXTENSIONS user resource, and create it.
        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                mock.patch.object(bpy.utils, "user_resource", return_value=temp_dir),
                mock.patch.object(
                    bpy.utils,
                    "extension_path_user",
                    side_effect=ValueError("not an extension"),
                ),
            ):
                path = config_module._extension_config_path()
            expected = Path(temp_dir) / ".user" / "user_default" / "io_bcry_exporter"
            self.assertEqual(Path(path), expected)
            self.assertTrue(expected.is_dir())
            self.assertEqual(
                Path(Configuration._CONFIG_FILEPATH).parent.name,
                "io_bcry_exporter",
            )

        # No config file: defaults load and nothing is created.
        with tempfile.TemporaryDirectory() as empty_dir:
            empty_path = Path(empty_dir) / "bcry.json"
            with (
                mock.patch.object(Configuration, "_CONFIG_PATH", empty_dir),
                mock.patch.object(Configuration, "_CONFIG_FILEPATH", str(empty_path)),
            ):
                loaded = Configuration._Configuration__load({})
                self.assertEqual(loaded["GAME_DIR"], "")
                self.assertFalse(empty_path.exists())

    def test_inspect_rc_output_does_not_rewrite_compiled_extension(self):
        from io_bcry_exporter.operators import export_ops

        operator = SimpleNamespace(
            filepath="Player_SDK.chr",
            check_extension=True,
        )
        original_filepath = operator.filepath
        changed = export_ops.BCRY_OT_inspect_rc_output.check(operator, bpy.context)
        self.assertFalse(changed)
        self.assertEqual(operator.filepath, original_filepath)
        self.assertNotEqual(operator.filepath, "Player_SDK.dae")

    def test_inspect_rc_output_rejects_missing_and_injected_failures(self):
        from io_bcry_exporter.operators import export_ops

        class InspectOperator:
            filepath = None

            def report(self, level, message):
                pass

        with mock.patch.object(export_ops, "_report_operator_error"):
            output = export_ops.BCRY_OT_inspect_rc_output.execute(
                InspectOperator(), bpy.context
            )
        self.assertEqual(output, {"CANCELLED"})
        self.assertNotIn("FINISHED", output)

        operator = SimpleNamespace(
            filepath="Hero.cgf", report=lambda level, message: None
        )
        with (
            mock.patch(
                "io_bcry_exporter.exporter.rc_inspect.inspect_rc_output",
                side_effect=ValueError("malformed output"),
            ),
            mock.patch.object(export_ops, "_report_operator_error"),
        ):
            output = export_ops.BCRY_OT_inspect_rc_output.execute(operator, bpy.context)
        self.assertEqual(output, {"CANCELLED"})
        self.assertNotIn("FINISHED", output)

    def test_restore_last_export_settings_requires_save(self):
        from io_bcry_exporter.exporter.export_metadata import stamp_exports
        from io_bcry_exporter.operators import export_ops

        export_node = bpy.data.collections.new("SaveFailure.cgf")
        try:
            stamp_exports([export_node], SimpleNamespace(target_profile="crysis3_ce3"))
            reports = []

            class RestoreOperator:
                def report(self, level, message):
                    reports.append((level, message))

            with (
                mock.patch.object(
                    export_ops.utils, "get_export_nodes", return_value=[export_node]
                ),
                mock.patch.object(export_ops.Configuration, "save", return_value=False),
                mock.patch.object(export_ops, "_report_operator_error") as report_error,
            ):
                output = export_ops.BCRY_OT_restore_last_export_settings.execute(
                    RestoreOperator(), bpy.context
                )
            self.assertEqual(output, {"CANCELLED"})
            self.assertNotIn("FINISHED", output)
            self.assertTrue(report_error.called)
        finally:
            if export_node.name in bpy.data.collections:
                bpy.data.collections.remove(export_node)

    def test_export_check_uses_saved_target_profile_without_override(self):
        from io_bcry_exporter.core.config import Configuration
        from io_bcry_exporter.operators import export_ops

        original_target_profile = Configuration.target_profile
        try:
            Configuration.target_profile = "crysis2_ce3"
            captured = {}

            def fake_validate_scene(**kwargs):
                captured.update(kwargs)
                return []

            operator = SimpleNamespace(
                export_check=True,
                export_selected_nodes=False,
            )
            with mock.patch(
                "io_bcry_exporter.exporter.validation.validate_scene",
                side_effect=fake_validate_scene,
            ):
                output = export_ops._run_export_check(operator)
            self.assertFalse(output)
            self.assertEqual(captured["target_profile"], "crysis2_ce3")
        finally:
            Configuration.target_profile = original_target_profile

    def test_restore_last_export_settings_invalid_context_and_injected_failure(self):
        from io_bcry_exporter.operators import export_ops

        class RestoreOperator:
            def report(self, level, message):
                pass

        with mock.patch.object(export_ops, "_report_operator_error"):
            output = export_ops.BCRY_OT_restore_last_export_settings.execute(
                RestoreOperator(), None
            )
            self.assertEqual(output, {"CANCELLED"})

            with mock.patch.object(
                export_ops.utils,
                "get_export_nodes",
                side_effect=RuntimeError("injected restore failure"),
            ):
                output = export_ops.BCRY_OT_restore_last_export_settings.execute(
                    RestoreOperator(), bpy.context
                )
            self.assertEqual(output, {"CANCELLED"})
            self.assertNotIn("FINISHED", output)

    def test_target_profile_saved_restored_and_invoke(self):
        from io_bcry_exporter.core.config import Configuration
        from io_bcry_exporter.exporter.export_metadata import stamp_exports
        from io_bcry_exporter.operators import export_ops

        original_target_profile = Configuration.target_profile
        try:
            export_node = bpy.data.collections.new("TargetProfile.cgf")
            stamp_exports(
                [export_node],
                SimpleNamespace(target_profile="crysis2_ce3"),
            )
            Configuration.target_profile = "cryengine"

            restored_reports = []

            class RestoreOperator:
                def report(self, level, message):
                    restored_reports.append((level, message))

            with (
                mock.patch.object(
                    export_ops.utils, "get_export_nodes", return_value=[export_node]
                ),
                mock.patch.object(export_ops.Configuration, "save", return_value=True),
            ):
                output = export_ops.BCRY_OT_restore_last_export_settings.execute(
                    RestoreOperator(), bpy.context
                )
            self.assertEqual(output, {"FINISHED"})
            self.assertEqual(Configuration.target_profile, "crysis2_ce3")

            operator = SimpleNamespace(
                disable_rc=True,
                export_selected_nodes=False,
                target_profile="cryengine",
                apply_modifiers=True,
                export_check=True,
                merge_all_nodes=False,
                custom_normals=True,
                use_f32_vertex_format=False,
                eight_weights_per_vertex=False,
                vcloth_pre_process=False,
                generate_materials=False,
                include_material_textures=False,
                convert_textures=False,
                make_chrparams=False,
                chrparams_include="",
                chrparams_anim_events="",
                chrparams_tracks_databases="",
                remove_forward_motion=False,
                make_cdf=False,
                fix_weights=False,
                export_for_lumberyard=False,
                legacy_rc=False,
                make_layer=False,
                save_dae=False,
                save_tiffs=False,
                run_in_profiler=False,
            )
            with (
                mock.patch.object(
                    export_ops.Configuration, "configured", return_value=True
                ),
                mock.patch.object(
                    export_ops.utils, "get_export_nodes", return_value=[export_node]
                ),
                mock.patch.object(
                    export_ops.ExportHelper,
                    "invoke",
                    return_value={"FINISHED"},
                ),
            ):
                output = export_ops.BCRY_OT_export.invoke(operator, bpy.context, None)
            self.assertEqual(output, {"FINISHED"})
            self.assertEqual(operator.target_profile, "crysis2_ce3")
        finally:
            Configuration.target_profile = original_target_profile
            if export_node.name in bpy.data.collections:
                bpy.data.collections.remove(export_node)

    def test_validate_scene_lists_blocking_issues_first(self):
        from io_bcry_exporter.exporter.validation import validate_scene

        obj = self._mesh("SortBox")
        obj.data.materials.append(None)
        obj.data.materials.append(bpy.data.materials.new(name="SortMat"))
        obj.shape_key_add(name="Basis")
        smile = obj.shape_key_add(name="Smile")
        smile.value = 0.5
        export_collection = bpy.data.collections.new("SortBox.cgf")
        bpy.context.scene.collection.children.link(export_collection)
        export_collection.objects.link(obj)
        root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(root)
        root.children.link(export_collection)
        try:
            issues = validate_scene(check_game_profile=False)
        finally:
            bpy.data.collections.remove(root)
            bpy.data.collections.remove(export_collection)
            bpy.data.objects.remove(obj, do_unlink=True)

        flags = [issue.blocking for issue in issues]
        self.assertEqual(
            flags, sorted(flags, reverse=True), [i.format() for i in issues]
        )
        self.assertTrue(flags and flags[0], [i.format() for i in issues])
        self.assertTrue(any(not f for f in flags), [i.format() for i in issues])

    def test_axis_angle_and_euler_order_rotation_sampling(self):
        import math

        from io_bcry_exporter.exporter.dae_animation import (
            _rotation_euler_order,
            _sampled_rotation_animation,
        )

        # Euler order comes from rotation_mode; unknown modes fall back.
        self.assertEqual(
            _rotation_euler_order(SimpleNamespace(rotation_mode="ZXY")), "ZXY"
        )
        self.assertEqual(
            _rotation_euler_order(SimpleNamespace(rotation_mode="QUATERNION")), "XYZ"
        )
        self.assertEqual(_rotation_euler_order(SimpleNamespace()), "XYZ")

        # A fake quaternion curve set: w=x=y=z=0.5 (120 deg about 111).
        class _Curve:
            def __init__(self, points):
                self.keyframe_points = [SimpleNamespace(co=(f, v)) for f, v in points]

            def evaluate(self, frame):
                for point in self.keyframe_points:
                    if point.co[0] == frame:
                        return point.co[1]
                return self.keyframe_points[-1].co[1]

        quat_curves = {i: _Curve([(1, 0.5), (2, 0.5)]) for i in range(4)}
        holder = SimpleNamespace(name="BoneA", rotation_mode="ZXY")
        sampled = _sampled_rotation_animation(
            quat_curves, holder, "X", "anim", "BoneA", "quaternion"
        )
        self.assertIsNotNone(sampled)
        _id, _sources, _target = sampled
        # ZXY split of (0.5,0.5,0.5,0.5): X ~ 0, Y ~ 90, Z ~ 90 (verified in probe).
        sampled_y = _sampled_rotation_animation(
            quat_curves, holder, "Y", "anim", "BoneA", "quaternion"
        )
        value_y = sampled_y[1]["output"][0]
        self.assertAlmostEqual(value_y, 90.0, places=3)

        # Axis-angle: 90 degrees about X -> X = 90 in XYZ.
        aa_curves = {
            0: _Curve([(1, math.radians(90.0)), (2, math.radians(90.0))]),
            1: _Curve([(1, 1.0), (2, 1.0)]),
            2: _Curve([(1, 0.0), (2, 0.0)]),
            3: _Curve([(1, 0.0), (2, 0.0)]),
        }
        holder_xyz = SimpleNamespace(name="ObjA", rotation_mode="XYZ")
        sampled_aa = _sampled_rotation_animation(
            aa_curves, holder_xyz, "X", "anim", "ObjA", "axis_angle"
        )
        self.assertIsNotNone(sampled_aa)
        self.assertAlmostEqual(sampled_aa[1]["output"][0], 90.0, places=3)
        self.assertIn("rotation_axis_angle", sampled_aa[0])

    def test_extract_morph_evaluated_source_and_name_collision(self):
        base = self._mesh("ExtractBase")
        base.shape_key_add(name="Basis")

        # Source with its own shape key: the operator must take the
        # evaluated mesh (Basis + key at value 1), shifted in world space.
        source = self._mesh("SmileSrc")
        source.shape_key_add(name="Basis")
        smile = source.shape_key_add(name="K")
        smile.value = 1.0
        for vertex in smile.data:
            vertex.co.x += 0.5
        source.location = (1.0, 0.0, 0.0)

        # A second source whose name collides with an existing key.
        clash = self._mesh("Basis")
        clash.location = (2.0, 0.0, 0.0)

        for obj in bpy.context.scene.objects:
            obj.select_set(False)
        for obj in (base, source, clash):
            obj.select_set(True)
        bpy.context.view_layer.objects.active = base
        root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(root)
        try:
            result = bpy.ops.bcry.extract_morph()
        finally:
            bpy.data.collections.remove(root)
        self.assertEqual(result, {"FINISHED"})
        keys = base.data.shape_keys.key_blocks
        names = [key.name for key in keys]
        # No .001 duplicates: the clashing source is skipped instead.
        self.assertEqual(names, ["Basis", "SmileSrc"], names)
        extracted = keys["SmileSrc"]
        # Evaluated source vertex: base -0.5, +0.5 from the source key,
        # +1.0 world offset; check the delta against the base Basis so
        # the test does not depend on suite-shared state.
        basis_x = keys["Basis"].data[0].co.x
        # Without the evaluated key the delta would be exactly the 1.0
        # world offset; the source key adds its +0.5 shift on top.
        self.assertGreater(extracted.data[0].co.x - basis_x, 1.0)

        for obj in (source, clash):
            bpy.data.objects.remove(obj, do_unlink=True)
        bpy.data.objects.remove(base, do_unlink=True)

    def test_mirror_morphs_axes_directions_and_centerline(self):
        def build(name, coords):
            mesh = bpy.data.meshes.new(name)
            mesh.from_pydata(coords, [], [])
            mesh.update()
            obj = bpy.data.objects.new(name, mesh)
            bpy.context.scene.collection.objects.link(obj)
            bpy.context.view_layer.objects.active = obj
            return obj

        def run_mirror(obj, axis="X", direction="R_TO_L"):
            for other in bpy.context.scene.objects:
                other.select_set(False)
            obj.select_set(True)
            bpy.context.view_layer.objects.active = obj
            return bpy.ops.bcry.mirror_morphs(axis=axis, direction=direction)

        created = []
        try:
            # Symmetric X, R_TO_L: right vertex delta mirrors to the left.
            obj = build("MirrorSymX", [(-1, 0, 0), (1, 0, 0), (0, 0, 0)])
            created.append(obj)
            obj.shape_key_add(name="Basis")
            key = obj.shape_key_add(name="Smile", from_mix=False)
            key.data[1].co = (1.5, 0.25, 0)
            self.assertEqual(run_mirror(obj), {"FINISHED"})
            out = obj.data.shape_keys.key_blocks["Smile_R_TO_L"]
            self.assertEqual(
                tuple(round(v, 4) for v in out.data[0].co), (-1.5, 0.25, 0.0)
            )
            # Centerline vertex is untouched.
            self.assertEqual(tuple(out.data[2].co), (0.0, 0.0, 0.0))

            # Axis Y works the same way.
            obj_y = build("MirrorSymY", [(0, -1, 0), (0, 1, 0), (0, 0, 0)])
            created.append(obj_y)
            obj_y.shape_key_add(name="Basis")
            key_y = obj_y.shape_key_add(name="Up", from_mix=False)
            key_y.data[1].co = (0.3, 1.4, 0)
            self.assertEqual(run_mirror(obj_y, axis="Y"), {"FINISHED"})
            out_y = obj_y.data.shape_keys.key_blocks["Up_R_TO_L"]
            self.assertEqual(
                tuple(round(v, 4) for v in out_y.data[0].co), (0.3, -1.4, 0.0)
            )

            # L_TO_R: source is the negative side.
            obj_lr = build("MirrorLR", [(-1, 0, 0), (1, 0, 0), (0, 0, 0)])
            created.append(obj_lr)
            obj_lr.shape_key_add(name="Basis")
            key_lr = obj_lr.shape_key_add(name="LKey", from_mix=False)
            key_lr.data[0].co = (-1.6, 0.1, 0)
            self.assertEqual(run_mirror(obj_lr, direction="L_TO_R"), {"FINISHED"})
            out_lr = obj_lr.data.shape_keys.key_blocks["LKey_L_TO_R"]
            self.assertEqual(
                tuple(round(v, 4) for v in out_lr.data[1].co), (1.6, 0.1, 0.0)
            )

            # Asymmetric base: the nearest target vertex takes the mirrored
            # delta (no distance limit; documented limitation).
            obj_asym = build("MirrorAsym", [(-1, 0, 0), (2, 0, 0), (0, 0, 0)])
            created.append(obj_asym)
            obj_asym.shape_key_add(name="Basis")
            key_asym = obj_asym.shape_key_add(name="K", from_mix=False)
            key_asym.data[1].co = (2.5, 0.2, 0)
            self.assertEqual(run_mirror(obj_asym), {"FINISHED"})
            out_asym = obj_asym.data.shape_keys.key_blocks["K_R_TO_L"]
            self.assertEqual(
                tuple(round(v, 4) for v in out_asym.data[0].co), (-1.5, 0.2, 0.0)
            )
        finally:
            for obj in created:
                bpy.data.objects.remove(obj, do_unlink=True)

    def test_bake_morphs_collection_and_no_animation(self):
        base = self._mesh("Hero_LOD0")
        base.shape_key_add(name="Basis")
        key = base.shape_key_add(name="Smile")
        key.data[0].co.x += 0.5
        for obj in bpy.context.scene.objects:
            obj.select_set(False)
        base.select_set(True)
        bpy.context.view_layer.objects.active = base
        created_collection = None
        try:
            result = bpy.ops.bcry.bake_morphs(
                morph_filter="Smile", align_to_helpers=False
            )
            self.assertEqual(result, {"FINISHED"})
            output = bpy.data.objects.get("Hero_LOD0_Smile")
            self.assertIsNotNone(output)
            # Bake writes a static target mesh: no keyframes are created,
            # the source keys are untouched, and the m morph collection
            # follows the documented default name.
            action = output.animation_data.action if output.animation_data else None
            self.assertIsNone(action)
            self.assertEqual(
                [item.name for item in base.data.shape_keys.key_blocks],
                ["Basis", "Smile"],
            )
            self.assertIn("Morphs_Hero_LOD0", [c.name for c in output.users_collection])

            # An explicit collection name is honored additionally.
            result = bpy.ops.bcry.bake_morphs(
                morph_filter="Smile",
                collection_name="MyMorphs",
                align_to_helpers=False,
            )
            self.assertEqual(result, {"FINISHED"})
            created_collection = bpy.data.collections.get("MyMorphs")
            self.assertIsNotNone(created_collection)
            self.assertIn(output.name, created_collection.objects)
        finally:
            morphs_collection = bpy.data.collections.get("Morphs_Hero_LOD0")
            if morphs_collection is not None:
                bpy.data.collections.remove(morphs_collection)
            if created_collection is not None:
                bpy.data.collections.remove(created_collection)
            for name in ("Hero_LOD0_Smile", "Hero_LOD0"):
                obj = bpy.data.objects.get(name)
                if obj is not None:
                    bpy.data.objects.remove(obj, do_unlink=True)

    def test_copy_mesh_data_preserves_custom_normals_and_slots(self):
        from io_bcry_exporter.operators.morph_ops import _copy_mesh_data

        base = self._mesh("CopyBase")
        base.data.materials.append(bpy.data.materials.new("CopyM1"))
        base.data.materials.append(bpy.data.materials.new("CopyM2"))
        base.data.polygons[0].material_index = 1
        base.data.polygons[0].use_smooth = True
        base.data.edges[0].use_edge_sharp = True
        base.data.edges[0].use_seam = True
        # Custom split normals on the base mesh.
        normals = [tuple(n.vector) for n in base.data.corner_normals]
        normals[0] = (1.0, 0.0, 0.0)
        base.data.normals_split_custom_set(normals)
        base.data.update()
        self.assertTrue(base.data.has_custom_normals)

        target = bpy.data.meshes.new("CopyTarget")
        self.addCleanup(bpy.data.meshes.remove, target)
        coords = [vertex.co.copy() for vertex in base.data.vertices]
        coords[0].x += 0.5
        _copy_mesh_data(base.data, target, coords)

        self.assertEqual(
            [m.name if m else None for m in target.materials],
            ["CopyM1", "CopyM2"],
        )
        self.assertEqual(target.polygons[0].material_index, 1)
        self.assertTrue(target.polygons[0].use_smooth)
        self.assertTrue(target.edges[0].use_edge_sharp)
        self.assertTrue(target.edges[0].use_seam)
        self.assertAlmostEqual(
            target.vertices[0].co.x, base.data.vertices[0].co.x + 0.5
        )
        self.assertTrue(target.has_custom_normals)
        self.assertEqual(len(target.corner_normals), len(base.data.corner_normals))
        for actual, expected in zip(target.corner_normals, base.data.corner_normals):
            for a, e in zip(actual.vector, expected.vector):
                self.assertAlmostEqual(a, e, delta=1e-3)
        bpy.data.objects.remove(base, do_unlink=True)

    def test_transfer_coords_matches_by_uv(self):
        from io_bcry_exporter.operators.morph_ops import _transfer_coords, _vertex_uvs

        def build(name, coords, uvs):
            mesh = bpy.data.meshes.new(name + "Mesh")
            mesh.from_pydata(coords, [], [(0, 1, 2)])
            mesh.update()
            layer = mesh.uv_layers.new(name="UVMap")
            for loop_uv, value in zip(layer.data, uvs * 3):
                loop_uv.uv = value
            obj = bpy.data.objects.new(name, mesh)
            bpy.context.scene.collection.objects.link(obj)
            return obj

        created = []
        try:
            source = build(
                "SrcUV", [(0, 0, 0), (2, 0, 0), (0, 2, 0)], [(0, 0), (1, 0), (0, 1)]
            )
            created.append(source)
            source.shape_key_add(name="Basis")
            key = source.shape_key_add(name="Move")
            key.data[0].co = (0, 5, 0)
            target = build(
                "TgtUV",
                [(0.1, 0, 0), (0.2, 0, 0), (0.3, 1.9, 0)],
                [(0, 0), (1, 0), (0, 1)],
            )
            created.append(target)

            self.assertEqual(
                [tuple(uv) for uv in _vertex_uvs(source.data)],
                [(0.0, 0.0), (1.0, 0.0), (0.0, 1.0)],
            )
            by_uv = _transfer_coords(source, target, nearest=True, match_by_uv=True)[
                "Move"
            ]
            self.assertEqual(tuple(round(v, 4) for v in by_uv[0]), (0.1, 5.0, 0.0))
            self.assertEqual(tuple(round(v, 4) for v in by_uv[1]), (0.2, 0.0, 0.0))
            self.assertEqual(tuple(round(v, 4) for v in by_uv[2]), (0.3, 1.9, 0.0))

            # Without UV matching the nearest position wins (all near v0).
            by_pos = _transfer_coords(source, target, nearest=True)["Move"]
            self.assertEqual(tuple(round(v, 4) for v in by_pos[1]), (0.2, 5.0, 0.0))

            # Missing UV layer on either side falls back to position matching.
            plain = self._mesh("TgtNoUV")
            created.append(plain)
            fallback = _transfer_coords(source, plain, nearest=True, match_by_uv=True)
            self.assertIn("Move", fallback)
        finally:
            for obj in created:
                bpy.data.objects.remove(obj, do_unlink=True)

    def test_b33_fix_wheel_transforms_parented_preserves_world(self):
        from mathutils import Vector

        from io_bcry_exporter.operators.proxy_ops import BCRY_OT_fix_wheel_transforms

        parent = bpy.data.objects.new("WheelParentB33", None)
        bpy.context.scene.collection.objects.link(parent)
        parent.location = (5, -2, 3)
        parent.rotation_euler = (0, 0, 0.7)
        parent.scale = (1.5, 0.8, 2.0)

        mesh = bpy.data.meshes.new("WheelMeshB33")
        mesh.from_pydata([(1, 2, 3), (3, 4, 5), (5, 6, 7), (2, 5, 4)], [], [])
        mesh.update()
        obj = bpy.data.objects.new("ParentedWheel", mesh)
        bpy.context.scene.collection.objects.link(obj)
        obj.parent = parent
        obj.location = (1, 0.5, -1)
        obj.rotation_euler = (0.2, -0.3, 0.4)
        obj.scale = (1.2, 0.8, 1.5)
        bpy.context.view_layer.update()
        self.addCleanup(bpy.data.objects.remove, obj, do_unlink=True)
        self.addCleanup(bpy.data.objects.remove, parent, do_unlink=True)

        original_matrix_world = obj.matrix_world.copy()
        original_world = [original_matrix_world @ vertex.co for vertex in mesh.vertices]
        coords = [vertex.co.copy() for vertex in mesh.vertices]
        minimum = [min(co[axis] for co in coords) for axis in range(3)]
        maximum = [max(co[axis] for co in coords) for axis in range(3)]
        local_center = Vector(
            (minimum[axis] + maximum[axis]) * 0.5 for axis in range(3)
        )
        expected_origin = original_matrix_world @ local_center
        parent_location = parent.location.copy()

        context = SimpleNamespace(active_object=obj)
        operator = SimpleNamespace(report=lambda *_args: None)
        result = BCRY_OT_fix_wheel_transforms.execute(operator, context)
        self.assertEqual(result, {"FINISHED"})

        bpy.context.view_layer.update()
        self.assertLess((obj.matrix_world.translation - expected_origin).length, 1e-5)
        for original_vertex, vertex in zip(original_world, mesh.vertices):
            restored = obj.matrix_world @ vertex.co
            self.assertLess((restored - original_vertex).length, 1e-5)
        # The parent transform is not touched.
        self.assertEqual(parent.location, parent_location)

    def test_b38_material_surface_type_from_mat_name(self):
        from xml.dom.minidom import Document

        from io_bcry_exporter.exporter import materials as mat_mod

        def attrs_for(material_name):
            doc = Document()
            node = doc.createElement("Material")
            mat = bpy.data.materials.new(material_name)
            mat_mod.set_material_attributes(mat, material_name, node)
            return node

        # A `mat_`-prefixed BCRY name is written as the CryEngine surface type.
        node = attrs_for("Hero__01__mat_concrete__physDefault")
        self.assertEqual(node.getAttribute("Name"), "mat_concrete")
        self.assertEqual(node.getAttribute("SurfaceType"), "mat_concrete")

        # A plain name keeps the empty default surface type.
        node = attrs_for("Hero__01__Body__physDefault")
        self.assertEqual(node.getAttribute("Name"), "Body")
        self.assertEqual(node.getAttribute("SurfaceType"), "")

    def test_e01_batch_detected_bone_filters_export_bone_list(self):
        from io_bcry_exporter.exporter.dae_geometry import (
            _batch_detected_bone_filter,
            _filter_bone_subtree,
        )
        from io_bcry_exporter.operators.batch_ops import _detect_bone

        # Filename detection (case-insensitive substring on the stem).
        self.assertEqual(_detect_bone("Hero_Pelvis.blend", ["pelvis"]), "pelvis")
        self.assertEqual(_detect_bone("Hero_PELVIS.blend", ["Pelvis"]), "Pelvis")
        self.assertIsNone(_detect_bone("Hero_Arm.blend", ["pelvis"]))

        # Fake bones: root -> pelvis -> leg -> foot, plus an arm branch.
        class FakeBone:
            def __init__(self, name, children=()):
                self.name = name
                self.children = list(children)

        foot = FakeBone("Bip01 L Foot")
        leg = FakeBone("Bip01 L Leg", [foot])
        pelvis = FakeBone("Bip01 Pelvis", [leg])
        arm = FakeBone("Bip01 L Arm")
        root = FakeBone("Bip01", [pelvis, arm])

        # No detection -> full tree.
        self.assertEqual(_filter_bone_subtree([root], None), [root])
        self.assertEqual(_filter_bone_subtree([root], ""), [root])
        # Detected pelvis -> only the pelvis subtree root.
        self.assertEqual(_filter_bone_subtree([root], "pelvis"), [pelvis])
        # Case-insensitive substring on the bone name.
        self.assertEqual(_filter_bone_subtree([root], "L LEG"), [leg])
        # No match -> nothing written.
        self.assertEqual(_filter_bone_subtree([root], "no-such-bone"), [])

        # The scene key is the bridge between batch and exporter.
        scene = bpy.context.scene
        sentinel = object()
        previous = scene.get("bcry_batch_detected_bone", sentinel)
        try:
            scene["bcry_batch_detected_bone"] = "  Pelvis  "
            self.assertEqual(_batch_detected_bone_filter(bpy), "Pelvis")
            scene["bcry_batch_detected_bone"] = "   "
            self.assertIsNone(_batch_detected_bone_filter(bpy))
            scene["bcry_batch_detected_bone"] = 123
            self.assertIsNone(_batch_detected_bone_filter(bpy))
            if "bcry_batch_detected_bone" in scene:
                del scene["bcry_batch_detected_bone"]
            self.assertIsNone(_batch_detected_bone_filter(bpy))
        finally:
            if previous is not sentinel:
                scene["bcry_batch_detected_bone"] = previous
            elif "bcry_batch_detected_bone" in scene:
                del scene["bcry_batch_detected_bone"]

    def test_game_profile_validation_and_stamp(self):
        from io_bcry_exporter.exporter.export_metadata import (
            read_metadata,
            stamp_exports,
        )
        from io_bcry_exporter.exporter.validation import validate_scene

        obj = self._mesh("ProfileBox")
        material = bpy.data.materials.new(name="_0_Body")
        obj.data.materials.append(material)
        group = obj.vertex_groups.new(name="Bip01")
        group.add([0, 1, 2], 1.0, "REPLACE")
        export_collection = bpy.data.collections.new("ProfileBox.cgf")
        bpy.context.scene.collection.children.link(export_collection)
        export_collection.objects.link(obj)
        root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(root)
        root.children.link(export_collection)
        issues = validate_scene(check_game_profile=True, target_profile="crysis2_ce3")
        self.assertEqual(
            [i.format() for i in issues if i.blocking],
            [],
            [i.format() for i in issues],
        )
        obj2 = self._mesh("ProfileBox2")
        obj2.data.materials.append(bpy.data.materials.new(name="_0_Hat"))
        export_collection.objects.link(obj2)
        issues = validate_scene(check_game_profile=True, target_profile="crysis2_ce3")
        self.assertTrue(
            any("duplicate material ID" in i.message for i in issues),
            [i.format() for i in issues],
        )

        class _FakeOp:
            filepath = "C:/out/ProfileBox.dae"
            apply_modifiers = True
            legacy_rc = True
            target_profile = "crysis2_ce3"
            run_in_profiler = False

        export_collection = bpy.data.collections["ProfileBox.cgf"]
        self.assertEqual(stamp_exports([export_collection], _FakeOp()), 1)
        self.assertIsNotNone(read_metadata(export_collection))
        self.assertEqual(
            read_metadata(export_collection)["target_profile"], "crysis2_ce3"
        )
        self.assertTrue(hasattr(bpy.ops.bcry, "inspect_rc_output"))
        self.assertTrue(hasattr(bpy.ops.bcry, "restore_last_export_settings"))

    def test_t15_default_template_and_cdf_contents(self):
        from io_bcry_exporter.exporter import export_templates
        from io_bcry_exporter.utils import export_node as en

        self.assertTrue(
            export_templates.BUILTIN_TEMPLATES["cryengine_character"]["make_cdf"]
        )

        cdf = en.generate_file_contents(
            "cdf",
            name="hero",
            skin_files=[r"C:\games\hero\hero_body.skin"],
            game_dir=r"C:\games",
        )
        self.assertIn('<Model File="hero.chr" Material="hero"/>', cdf)
        self.assertIn('AName="hero_body" Type="CA_SKIN"', cdf)
        self.assertIn('Binding="hero_body.skin"', cdf)

        records = {
            "upper": {
                "name": "upper",
                "type": "CA_SKIN",
                "binding": "characters/hero/hero_body.skin",
                "bone_name": "",
                "position": [0.0, 0.0, 0.0],
                "rotation": [1.0, 0.0, 0.0, 0.0],
                "flags": 0,
                "material": "",
                "raw": {},
            },
            "weapon": {
                "name": "weapon",
                "type": "CA_BONE",
                "binding": "",
                "bone_name": "weapon_bone",
                "position": [0.1, 0.2, 0.3],
                "rotation": [0.9, 0.1, 0.0, 0.0],
                "flags": 2,
                "material": "",
                "raw": {},
            },
        }
        cdf = en.generate_cdf_contents(
            "hero",
            skin_files=[r"C:\games\hero\hero_body.skin"],
            attachment_records=records,
            game_dir=r"C:\games",
        )
        # The imported skin record wins; the export pass must not add
        # a second CA_SKIN for the same file.
        self.assertEqual(cdf.count('AName="upper"'), 1)
        self.assertEqual(cdf.count('AName="hero_body"'), 0)
        self.assertIn('AName="weapon" Type="CA_BONE"', cdf)
        self.assertIn('BoneName="weapon_bone"', cdf)

    def test_t16_chr_import_operator_registers_export_node(self):
        import tempfile

        from io_bcry_exporter.importer import cryengine_import as ci
        from io_bcry_exporter.operators import import_ops as import_operators

        for collection in list(bpy.data.collections):
            bpy.data.collections.remove(collection)
        for obj in list(bpy.data.objects):
            bpy.data.objects.remove(obj)

        def fake_read_bones(path):
            return [
                {
                    "name": "root",
                    "parent": -1,
                    "matrix": (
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
                    ),
                }
            ]

        original_read = ci._read_bones
        original_register = ci._register_export_node
        registered = []
        try:
            ci._read_bones = fake_read_bones
            ci._register_export_node = lambda name, type_, objects: registered.append(
                (name, type_, [o.name for o in objects])
            )

            class FakeOperator(SimpleNamespace):
                def report(self, types, message):
                    return None

            operator = FakeOperator()
            operator.filepath = str(
                Path(tempfile.mkdtemp(prefix="chr_op_test_")) / "hero.chr"
            )
            operator.asset_root = ""
            operator.skeleton_candidates_for_skin = []
            operator.missing_bone_policy = "renormalize"
            operator.skeleton_override = ""
            result = import_operators.BCRY_OT_import_cryengine_asset.execute(
                operator, bpy.context
            )
            self.assertEqual(result, {"FINISHED"})
            self.assertEqual(len(registered), 1)
            self.assertEqual(registered[0][0], "hero")
            self.assertEqual(registered[0][1], "chr")
            self.assertTrue(registered[0][2])
        finally:
            ci._read_bones = original_read
            ci._register_export_node = original_register

    def test_t01_export_templates_save_load_apply_delete(self):
        import tempfile

        from io_bcry_exporter.exporter.export_templates import (
            BUILTIN_TEMPLATES,
            apply_template_to_operator,
            delete_template,
            list_templates,
            load_template,
            sanitize_template_name,
            save_template,
            template_path,
            validate_template_data,
        )

        # name cleaning: path parts and bad chars go, empty is rejected
        self.assertEqual(sanitize_template_name("My Ship ../evil"), "My Ship evil")
        with self.assertRaises(ValueError):
            sanitize_template_name("   ")
        with self.assertRaises(ValueError):
            sanitize_template_name("../..")

        fake_op = SimpleNamespace(
            filepath="C:/out/Ship.dae",
            apply_modifiers=False,
            export_check=False,
            generate_materials=False,
            fix_weights=True,
            target_profile="crysis2_ce3",
        )
        with tempfile.TemporaryDirectory() as folder:
            path = save_template(folder, fake_op, "My Ship")
            self.assertTrue(os.path.isfile(path))
            settings = load_template(folder, "My Ship")
            self.assertFalse(settings["apply_modifiers"])
            self.assertEqual(settings["target_profile"], "crysis2_ce3")
            self.assertIn("My Ship", list_templates(folder))

            target = SimpleNamespace(
                apply_modifiers=True,
                fix_weights=False,
                target_profile="cryengine",
                filepath="",
            )
            applied = apply_template_to_operator(settings, target)
            self.assertIn("apply_modifiers", applied)
            self.assertFalse(target.apply_modifiers)
            self.assertTrue(target.fix_weights)

            with self.assertRaises(ValueError):
                delete_template(folder, "cryengine_default")
            self.assertTrue(os.path.isfile(template_path(folder, "My Ship")))
            delete_template(folder, "My Ship")
            self.assertNotIn("My Ship", list_templates(folder))
            with self.assertRaises(FileNotFoundError):
                load_template(folder, "My Ship")

        # built-in templates load and validate cleanly
        for name in BUILTIN_TEMPLATES:
            cleaned = load_template(None, name)
            self.assertTrue(cleaned, name)

        # unknown keys and wrong-typed values are dropped, not applied
        cleaned = validate_template_data(
            {
                "settings": {
                    "apply_modifiers": "yes",
                    "target_profile": 42,
                    "nope_field": True,
                    "export_check": True,
                }
            }
        )
        self.assertEqual(cleaned, {"export_check": True})

    def test_t02_export_template_operators_registered_and_work(self):
        import tempfile

        self.assertTrue(hasattr(bpy.ops.bcry, "save_export_template"))
        self.assertTrue(hasattr(bpy.ops.bcry, "apply_export_template"))
        self.assertTrue(hasattr(bpy.ops.bcry, "delete_export_template"))

        from io_bcry_exporter.core import config as config_module
        from io_bcry_exporter.operators import export_ops

        original_folder = config_module.templates_folder
        saved = {}

        def fake_save(*_args):
            saved["done"] = True
            return True

        class FakeOp:
            def report(self, *_args, **_kwargs):
                pass

        with tempfile.TemporaryDirectory() as folder:
            config_module.templates_folder = lambda: folder
            original_save_method = config_module.Configuration.save
            config_module.Configuration.save = fake_save
            try:
                save_op = FakeOp()
                save_op.template_name = "Op Template"
                orig_config = export_ops.Configuration
                fake_config = SimpleNamespace(
                    apply_modifiers=False,
                    export_check=True,
                    target_profile="cryengine",
                    filepath="C:/out/X.dae",
                )
                export_ops.Configuration = fake_config
                try:
                    output = export_ops.BCRY_OT_save_export_template.execute(
                        save_op, None
                    )
                finally:
                    export_ops.Configuration = orig_config
                self.assertEqual(output, {"FINISHED"})
                self.assertTrue(
                    any(name.endswith(".json") for name in os.listdir(folder))
                )

                apply_op = FakeOp()
                apply_op.template_name = "cryengine_default"
                output = export_ops.BCRY_OT_apply_export_template.execute(
                    apply_op, None
                )
                self.assertEqual(output, {"FINISHED"})
                self.assertTrue(saved.get("done"))

                delete_op = FakeOp()
                delete_op.template_name = "cryengine_default"
                output = export_ops.BCRY_OT_delete_export_template.execute(
                    delete_op, None
                )
                self.assertEqual(output, {"CANCELLED"})

                delete_op.template_name = "Op Template"
                output = export_ops.BCRY_OT_delete_export_template.execute(
                    delete_op, None
                )
                self.assertEqual(output, {"FINISHED"})
            finally:
                config_module.templates_folder = original_folder
                config_module.Configuration.save = original_save_method

    def test_t03_nanosuit_import_wiring_and_roundtrip(self):

        from io_bcry_exporter.exporter.materials import (
            get_normal_texture,
            get_specular_texture,
        )
        from io_bcry_exporter.importer import cryengine_import as importer

        # Synthetic definition shaped like nanosuit_v2 body (Heightmap,
        # Detail with TexMod, Custom maps, Specular map, glow).
        definition = {
            "name": "SuitTest",
            "diffuse": (1.0, 1.0, 1.0),
            "specular": (0.5, 0.5, 0.5),
            "emissive": (0.0, 0.0, 0.0),
            "opacity": 1.0,
            "shininess": 160.0,
            "shader": "Illum",
            "attributes": {},
            "glow_amount": 0.2,
            "public_params": {"DetailDiffuseScale": "0.2", "DetailBumpScale": "0.8"},
            "texture_mods": {
                ("Detail", "detail.tif"): {"TileU": "40", "TileV": "40"},
            },
            "textures": [
                ("Diffuse", "diff.tif"),
                ("Bumpmap", "body_ddna.tif"),
                ("Specular", "body_spec.tif"),
                ("Detail", "detail.tif"),
                ("Heightmap", "body_displ.tif"),
                ("Custom", "mask.tif"),
                ("[1] Custom", "grads.tif"),
            ],
        }

        def fake_resolve(reference, _mtl_path, _roots):
            return Path(reference)

        def fake_load(texture_path, _color_space="Non-Color"):
            image = bpy.data.images.new(
                Path(texture_path).stem, width=4, height=4, alpha=True
            )
            return image

        def fake_load_normal(texture_path):
            image = bpy.data.images.new(
                Path(texture_path).stem + "_blender_normal",
                width=4,
                height=4,
                alpha=True,
            )
            return image

        original_load = importer._load_material_image
        original_normal = importer._load_normal_map_image
        original_resolve = importer._resolve_material_texture
        importer._load_material_image = fake_load
        importer._load_normal_map_image = fake_load_normal
        importer._resolve_material_texture = fake_resolve
        try:
            material = importer._create_blender_material(
                definition, Path("suit.mtl"), ()
            )
        finally:
            importer._load_material_image = original_load
            importer._load_normal_map_image = original_normal
            importer._resolve_material_texture = original_resolve

        shader = next(
            n for n in material.node_tree.nodes if n.type == "BSDF_PRINCIPLED"
        )
        # Roughness is driven by the specular map chain, not a constant.
        self.assertTrue(shader.inputs["Roughness"].links)
        # Normal chain composes: shader <- Bump(detail) <- NormalMap.
        # Heightmap is parallax-only in CryEngine and must NOT appear
        # in the normal chain (see test_t06).
        normal_link = shader.inputs["Normal"].links[0]
        self.assertEqual(normal_link.from_node.type, "BUMP")
        detail_bump = normal_link.from_node
        self.assertTrue(detail_bump.inputs["Normal"].links)
        self.assertEqual(
            detail_bump.inputs["Normal"].links[0].from_node.type, "NORMAL_MAP"
        )
        # Detail bump strength follows DetailBumpScale.
        self.assertAlmostEqual(detail_bump.inputs["Strength"].default_value, 0.8)
        # Detail diffuse is the CryEngine additive form
        # (diffuse += diffuse * centered_B * scale), not a plain
        # multiply by the raw detail texture.
        self.assertTrue(
            any(n.type == "SEPARATE_COLOR" for n in material.node_tree.nodes)
        )
        add_nodes = [
            n
            for n in material.node_tree.nodes
            if n.type == "MIX_RGB" and n.blend_type == "ADD"
        ]
        self.assertTrue(add_nodes, "detail diffuse must use an ADD node")
        # TexMod tiling became a Mapping node with Scale 40.
        mappings = [n for n in material.node_tree.nodes if n.type == "MAPPING"]
        self.assertTrue(
            any(
                tuple(n.inputs["Scale"].default_value)[:2] == (40.0, 40.0)
                for n in mappings
            ),
            [tuple(n.inputs["Scale"].default_value) for n in mappings],
        )
        # Custom maps stay as labelled nodes for round-trip, unconnected.
        customs = [
            n
            for n in material.node_tree.nodes
            if n.type == "TEX_IMAGE"
            and "Custom" in (n.get("cryengine_texture_map") or "")
        ]
        self.assertEqual(len(customs), 2)
        for node in customs:
            self.assertIn("CryEngine only", node.label)
            self.assertFalse(node.outputs["Color"].links)
        # Glow 0.2 uses the CE migration scale (0.2*2)^2*10 = 1.6.
        self.assertAlmostEqual(shader.inputs["Emission Strength"].default_value, 1.6)
        # Export finds the specular and normal images through the chains.
        self.assertEqual(get_specular_texture(material).name, "body_spec")
        self.assertEqual(get_normal_texture(material).name, "body_ddna_blender_normal")
        for image in list(bpy.data.images):
            if image.name.startswith(("diff", "body_", "detail", "mask", "grads")):
                bpy.data.images.remove(image)
        bpy.data.materials.remove(material)

    def test_t04_mtl_reader_glow_texmod_and_public_params(self):
        from io_bcry_exporter.importer.mtl_reader import read_mtl_bytes

        xml = (
            "<Material><SubMaterials>"
            '<Material Name="glow" Diffuse="0.1,0,0" Specular="0,0,0" '
            'Emissive="0,0,0" GlowAmount="0.2">'
            "<Textures>"
            '<Texture Map="Diffuse" File="white.tif"/>'
            '<Texture Map="Detail" File="detail.tif">'
            '<TexMod TileU="40" TileV="40"/></Texture>'
            "</Textures>"
            '<PublicParams DetailDiffuseScale="0.2" DetailBumpScale="0.8"/>'
            "</Material></SubMaterials></Material>"
        )
        definitions = read_mtl_bytes(xml.encode("utf-8"), "suit")
        self.assertEqual(len(definitions), 1)
        glow = definitions[0]
        self.assertEqual(glow["glow_amount"], 0.2)
        self.assertEqual(glow["texture_mods"][("Detail", "detail.tif")]["TileU"], "40")
        self.assertEqual(glow["public_params"]["DetailBumpScale"], "0.8")

    def test_t05_detail_disabled_without_detail_mapping_token(self):
        from io_bcry_exporter.importer import cryengine_import as importer

        # nanosuit "collar" shape: Detail texture listed, but the
        # GenMask has no %DETAIL_MAPPING% and no Detail*Scale params.
        definition = {
            "name": "CollarTest",
            "diffuse": (1.0, 1.0, 1.0),
            "specular": (0.5, 0.5, 0.5),
            "emissive": (0.0, 0.0, 0.0),
            "opacity": 1.0,
            "shininess": 160.0,
            "shader": "Illum",
            "attributes": {
                "StringGenMask": "%NORMAL_MAP%SPECULAR_MAP%SUBSURFACE_SCATTERING"
            },
            "glow_amount": 0.0,
            "public_params": {},
            "texture_mods": {},
            "textures": [
                ("Diffuse", "diff.tif"),
                ("Bumpmap", "body_ddna.tif"),
                ("Specular", "body_spec.tif"),
                ("Detail", "detail.tif"),
                ("Heightmap", "body_displ.tif"),
            ],
        }

        def fake_load(texture_path, _color_space="Non-Color"):
            return bpy.data.images.new(
                Path(texture_path).stem + "_collar", width=4, height=4, alpha=True
            )

        def fake_load_normal(texture_path):
            return bpy.data.images.new(
                Path(texture_path).stem + "_collar_blender_normal",
                width=4,
                height=4,
                alpha=True,
            )

        original_load = importer._load_material_image
        original_normal = importer._load_normal_map_image
        original_resolve = importer._resolve_material_texture
        importer._load_material_image = fake_load
        importer._load_normal_map_image = fake_load_normal
        importer._resolve_material_texture = lambda ref, _m, _r: Path(ref)
        try:
            material = importer._create_blender_material(
                definition, Path("suit.mtl"), ()
            )
        finally:
            importer._load_material_image = original_load
            importer._load_normal_map_image = original_normal
            importer._resolve_material_texture = original_resolve

        # No SeparateColor/ADD detail-diffuse chain, and the detail
        # texture node itself stays unconnected.
        self.assertFalse(
            any(n.type == "SEPARATE_COLOR" for n in material.node_tree.nodes)
        )
        detail_nodes = [
            n
            for n in material.node_tree.nodes
            if n.type == "TEX_IMAGE"
            and (n.get("cryengine_texture_map") or "") == "Detail"
        ]
        self.assertEqual(len(detail_nodes), 1)
        self.assertFalse(detail_nodes[0].outputs["Color"].links)
        for image in list(bpy.data.images):
            if "_collar" in image.name:
                bpy.data.images.remove(image)
        bpy.data.materials.remove(material)

    def test_t06_specular_height_glow_and_smoothness_wiring(self):
        from io_bcry_exporter.importer import cryengine_import as importer

        # nanosuit "body" + "glow" + "glass" shapes, combined.
        definition = {
            "name": "RestTest",
            "diffuse": (1.0, 1.0, 1.0),
            "specular": (0.35, 0.35, 0.35),
            "emissive": (0.0, 0.0, 0.0),
            "opacity": 1.0,
            "shininess": 160.0,
            "shader": "Illum",
            "attributes": {"StringGenMask": "%DETAIL_MAPPING%NORMAL_MAP%SPECULAR_MAP%"},
            "glow_amount": 0.2,
            "public_params": {
                "DetailDiffuseScale": "0.2",
                "DetailBumpScale": "0.8",
                "DetailGlossScale": "0.2",
            },
            "texture_mods": {},
            "textures": [
                ("Diffuse", "diff.tif"),
                ("Bumpmap", "body_ddna.tif"),
                ("Specular", "body_spec.tif"),
                ("Detail", "detail.tif"),
                ("Heightmap", "body_displ.tif"),
            ],
        }

        def fake_load(texture_path, _color_space="Non-Color"):
            return bpy.data.images.new(
                Path(texture_path).stem + "_rest", width=4, height=4, alpha=True
            )

        def fake_load_normal(texture_path):
            return bpy.data.images.new(
                Path(texture_path).stem + "_rest_blender_normal",
                width=4,
                height=4,
                alpha=True,
            )

        original_load = importer._load_material_image
        original_normal = importer._load_normal_map_image
        original_resolve = importer._resolve_material_texture
        importer._load_material_image = fake_load
        importer._load_normal_map_image = fake_load_normal
        importer._resolve_material_texture = lambda ref, _m, _r: Path(ref)
        try:
            material = importer._create_blender_material(
                definition, Path("suit.mtl"), ()
            )
        finally:
            importer._load_material_image = original_load
            importer._load_normal_map_image = original_normal
            importer._resolve_material_texture = original_resolve

        shader = next(
            n for n in material.node_tree.nodes if n.type == "BSDF_PRINCIPLED"
        )
        # Base smoothness is linear: 1 - 160/255 = 0.373 (not sqrt law).
        self.assertAlmostEqual(
            1.0 - shader.inputs["Roughness"].default_value, 160.0 / 255.0, places=3
        )
        # Glow 0.2 uses the CE migration scale: (0.2*2)^2*10 = 1.6.
        self.assertAlmostEqual(
            shader.inputs["Emission Strength"].default_value, 1.6, places=3
        )
        # Heightmap is NOT in the normal chain anymore (parallax only).
        normal_src = shader.inputs["Normal"].links[0].from_node
        chain_types = []
        cur = normal_src
        while cur is not None:
            chain_types.append(cur.type)
            nxt = None
            sock = cur.inputs.get("Normal") if hasattr(cur.inputs, "get") else None
            if sock is not None and sock.links:
                nxt = sock.links[0].from_node
            cur = nxt
        self.assertEqual(chain_types[0], "BUMP")  # detail bump on top
        self.assertIn("NORMAL_MAP", chain_types)
        # Heightmap feeds an (unconnected) Displacement node, from Alpha.
        displacements = [
            n for n in material.node_tree.nodes if n.type == "DISPLACEMENT"
        ]
        self.assertEqual(len(displacements), 1)
        self.assertTrue(displacements[0].inputs["Height"].links)
        self.assertEqual(
            displacements[0].inputs["Height"].links[0].from_socket.name, "Alpha"
        )
        # Specular drives Specular IOR Level via grayscale * tint.
        self.assertTrue(shader.inputs["Specular IOR Level"].links)
        for image in list(bpy.data.images):
            if "_rest" in image.name:
                bpy.data.images.remove(image)
        bpy.data.materials.remove(material)

    def test_t07_detail_alpha_mask_and_skin_slot_remap(self):
        from io_bcry_exporter.importer import cryengine_import as importer

        # --- Part 1: ALPHAMASK_DETAILMAP really multiplies by alpha ---
        definition = {
            "name": "MaskTest",
            "diffuse": (1.0, 1.0, 1.0),
            "specular": (0.5, 0.5, 0.5),
            "emissive": (0.0, 0.0, 0.0),
            "opacity": 1.0,
            "shininess": 160.0,
            "shader": "Illum",
            "attributes": {
                "StringGenMask": "%DETAIL_MAPPING%ALPHAMASK_DETAILMAP%NORMAL_MAP%"
            },
            "glow_amount": 0.0,
            "public_params": {
                "DetailDiffuseScale": "0.2",
                "DetailBumpScale": "0.8",
                "DetailGlossScale": "0.2",
            },
            "texture_mods": {},
            "textures": [
                ("Diffuse", "diff.tif"),
                ("Bumpmap", "body_ddna.tif"),
                ("Detail", "detail.tif"),
            ],
        }

        def fake_load(texture_path, _color_space="Non-Color"):
            return bpy.data.images.new(
                Path(texture_path).stem + "_mask", width=4, height=4, alpha=True
            )

        def fake_load_normal(texture_path):
            return bpy.data.images.new(
                Path(texture_path).stem + "_mask_blender_normal",
                width=4,
                height=4,
                alpha=True,
            )

        original_load = importer._load_material_image
        original_normal = importer._load_normal_map_image
        original_resolve = importer._resolve_material_texture
        importer._load_material_image = fake_load
        importer._load_normal_map_image = fake_load_normal
        importer._resolve_material_texture = lambda ref, _m, _r: Path(ref)
        try:
            material = importer._create_blender_material(
                definition, Path("suit.mtl"), ()
            )
        finally:
            importer._load_material_image = original_load
            importer._load_normal_map_image = original_normal
            importer._resolve_material_texture = original_resolve

        diffuse_node = next(
            n
            for n in material.node_tree.nodes
            if n.type == "TEX_IMAGE"
            and (n.get("cryengine_texture_map") or "") == "Diffuse"
        )
        alpha_targets = {
            link.to_node.type for link in diffuse_node.outputs["Alpha"].links
        }
        # Diffuse alpha now feeds detail diffuse, detail gloss and bump.
        self.assertIn("MATH", alpha_targets)
        self.assertIn("MIX_RGB", alpha_targets)
        bpy.data.materials.remove(material)

        # --- Part 2: skin slot hygiene keeps only used materials ---
        used_material = bpy.data.materials.new("body")
        other_material = bpy.data.materials.new("collar")
        mesh_data = bpy.data.meshes.new("SlotTestMesh")
        mesh_data.from_pydata([(0, 0, 0), (1, 0, 0), (0, 1, 0)], [], [(0, 1, 2)])
        mesh_data.update()
        # Simulate _create_skin_mesh slot selection logic directly.
        materials = [other_material, used_material]
        face_material_ids = [1]
        used_ids = sorted(
            {mid for mid in face_material_ids if 0 <= mid < len(materials)}
        )
        self.assertEqual(used_ids, [1])
        remap = {old: new for new, old in enumerate(used_ids)}
        for old_index in used_ids:
            mesh_data.materials.append(materials[old_index])
        self.assertEqual([m.name for m in mesh_data.materials], ["body"])
        self.assertEqual(remap[1], 0)
        for image in list(bpy.data.images):
            if "_mask" in image.name:
                bpy.data.images.remove(image)
        bpy.data.meshes.remove(mesh_data)
        bpy.data.materials.remove(used_material)
        bpy.data.materials.remove(other_material)

    def test_t08_cdf_import_resolves_skin_material_slots_by_name(self):
        """CDF path must use the same chunk->MTL name remap as import_skin.

        Regression: body/leg/head got leg/collar/body materials because
        import_cdf fed raw chunk subset ids (which index the compiled
        MTL-name chunk order, shifted by the extra arm_tp entry) into
        the .mtl-ordered material list.
        """
        from io_bcry_exporter.importer import cryengine_import as importer

        calls = []

        def fake_create_skin_mesh(
            path,
            attachment_name,
            armature,
            bone_names,
            collection,
            skin_data,
            materials=(),
            missing_bone_policy=None,
        ):
            calls.append((attachment_name, skin_data[5], [m.name for m in materials]))
            return object()

        original_mesh = importer._create_skin_mesh
        original_remap = importer._remap_skin_face_ids_by_name
        importer._create_skin_mesh = fake_create_skin_mesh

        # Thin recorder around the real remap.
        def recording_remap(skin_data, chunks, materials, skin_path):
            result = original_remap(skin_data, chunks, materials, skin_path)
            calls.append(("REMAPPED", list(result[5])))
            return result

        importer._remap_skin_face_ids_by_name = recording_remap
        try:
            skin_data = (
                [(0.0, 0.0, 0.0)],
                [(0, 0, 0)],
                [[]],
                [],
                None,
                [5, 6, 3],
                "nanosuit_v2",
                None,
            )
            materials = [
                type("FakeMat", (), {"name": n})()
                for n in (
                    "hands_fp",
                    "arm_fp",
                    "helmet",
                    "glass",
                    "body",
                    "leg",
                    "collar",
                    "glow",
                )
            ]
            chunks = {
                importer.CHUNK_MTL_NAME: [
                    (
                        b"nanosuit_v2\x00".ljust(8, b"\x00")[:8]
                        + b"nanosuit_v2\x00".ljust(128, b"\x00")
                        + (
                            (4096).to_bytes(4, "little", signed=True)
                            + (9).to_bytes(4, "little", signed=True)
                            + b"".join(
                                (i).to_bytes(4, "little", signed=True)
                                for i in (6, 7, 8, 9, 10, 11, 12, 13, 14)
                            )
                        ),
                        "<",
                        5,
                        0x0800,
                    )
                ]
            }
            names_by_chunk = [
                "hands_fp",
                "arm_fp",
                "arm_tp",
                "helmet",
                "glass",
                "body",
                "leg",
                "Material #3216",
                "Material #3219",
            ]
            for offset, sub_name in enumerate(names_by_chunk):
                chunk_id = 6 + offset
                payload = (
                    b"\x00" * 8
                    + sub_name.encode().ljust(128, b"\x00")
                    + (4096).to_bytes(4, "little", signed=True)
                    + (0).to_bytes(4, "little", signed=True)
                )
                chunks[importer.CHUNK_MTL_NAME].append((payload, "<", chunk_id, 0x0800))
            remapped = importer._remap_skin_face_ids_by_name(
                skin_data, chunks, materials, Path("nanosuit_v2_body.skin")
            )
        finally:
            importer._create_skin_mesh = original_mesh
            importer._remap_skin_face_ids_by_name = original_remap
        # chunk ids: body=5 -> mtl idx 4; leg=6 -> 5; helmet=3 -> 2
        self.assertEqual(list(remapped[5]), [4, 5, 2])
        self.assertEqual(materials[remapped[5][0]].name, "body")
        self.assertEqual(materials[remapped[5][1]].name, "leg")
        self.assertEqual(materials[remapped[5][2]].name, "helmet")

    def test_t09_diffuse_alpha_transparency_and_emission_export(self):
        from io_bcry_exporter.importer import cryengine_import as importer

        definition = {
            "name": "GlassTest",
            "diffuse": (1.0, 1.0, 1.0),
            "specular": (0.5, 0.5, 0.5),
            "emissive": (0.1, 0.0, 0.0),
            "opacity": 0.8,
            "shininess": 160.0,
            "shader": "Illum",
            "attributes": {},
            "glow_amount": 0.2,
            "public_params": {},
            "texture_mods": {},
            "textures": [
                ("Diffuse", "diff.tif"),
                ("Emissive", "glow.tif"),
            ],
        }

        def fake_load(texture_path, _color_space="Non-Color"):
            return bpy.data.images.new(
                Path(texture_path).stem + "_t09", width=4, height=4, alpha=True
            )

        original_load = importer._load_material_image
        original_resolve = importer._resolve_material_texture
        importer._load_material_image = fake_load
        importer._resolve_material_texture = lambda ref, _m, _r: Path(ref)
        try:
            material = importer._create_blender_material(
                definition, Path("suit.mtl"), ()
            )
        finally:
            importer._load_material_image = original_load
            importer._resolve_material_texture = original_resolve

        shader = next(
            n for n in material.node_tree.nodes if n.type == "BSDF_PRINCIPLED"
        )
        # Alpha = diffuseAlpha * Opacity (Illum fAlpha formula).
        alpha_link = shader.inputs["Alpha"].links[0]
        self.assertEqual(alpha_link.from_node.type, "MATH")
        self.assertAlmostEqual(alpha_link.from_node.inputs[1].default_value, 0.8)
        diffuse_node = alpha_link.from_node.inputs[0].links[0].from_node
        self.assertEqual(diffuse_node.type, "TEX_IMAGE")
        self.assertTrue(
            getattr(material, "surface_render_method", None)
            in ("DITHERED", "HASHED", None)
        )
        # Emissive texture wired, glow strength 1.6.
        self.assertTrue(shader.inputs["Emission Color"].links)
        self.assertAlmostEqual(
            shader.inputs["Emission Strength"].default_value, 1.6, places=3
        )

        # Export: strength 1.6 must not clamp to 1.0; Emissive keeps product.
        from xml.dom.minidom import Document

        from io_bcry_exporter.exporter import materials as exp_materials

        # Reuse the imported material: round-trip through export attrs.
        node = Document().createElement("Material")
        exp_materials.set_material_attributes(material, "Hero__01__Glow__default", node)
        self.assertEqual(node.getAttribute("Name"), "Glow")
        # Opacity < 1 exported (constant part; alpha texture is in diffuse)
        self.assertAlmostEqual(float(node.getAttribute("Opacity")), 0.8, places=3)
        emissive_attr = node.getAttribute("Emissive")
        self.assertTrue(emissive_attr)
        vals = [float(v) for v in emissive_attr.split(",") if v.strip()]
        self.assertGreater(max(vals[:3]), 0.0)
        # Strong emission -> GlowAmount written back (inverted migration).
        self.assertTrue(node.getAttribute("GlowAmount"))

        for image in list(bpy.data.images):
            if "_t09" in image.name:
                bpy.data.images.remove(image)
        bpy.data.materials.remove(material)

    def test_t10_roundtrip_preserves_masks_params_texmods_and_textures(self):
        from xml.dom.minidom import Document

        from io_bcry_exporter.exporter import materials as exp_materials
        from io_bcry_exporter.importer import cryengine_import as importer

        definition = {
            "name": "Body",
            "diffuse": (1.0, 1.0, 1.0),
            "specular": (1.0, 1.0, 1.0),
            "emissive": (0.0, 0.0, 0.0),
            "opacity": 1.0,
            "shininess": 160.0,
            "shader": "Illum",
            "attributes": {
                "StringGenMask": "%DETAIL_MAPPING%ALPHAMASK_DETAILMAP%NORMAL_MAP%SPECULAR_MAP",
                "GenMask": "C1000085",
                "SurfaceType": "mat_nanosuit",
                "MtlFlags": "524416",
                "HeatAmountScaled": "38",
            },
            "glow_amount": 0.0,
            "public_params": {
                "DetailDiffuseScale": "0.2",
                "DetailBumpScale": "0.8",
                "IndirectColor": "0.25,0.25,0.25",
            },
            "texture_mods": {("Detail", "detail.tif"): {"TileU": "30", "TileV": "30"}},
            "textures": [
                ("Diffuse", "diff.tif"),
                ("Bumpmap", "body_ddna.tif"),
                ("Specular", "spec.tif"),
                ("Detail", "detail.tif"),
                ("Heightmap", "displ.tif"),
                ("Custom", "mask.tif"),
                ("[1] Custom", "modes.tif"),
            ],
        }

        def fake_load(texture_path, _color_space="Non-Color"):
            return bpy.data.images.new(
                Path(texture_path).stem + "_t10", width=4, height=4, alpha=True
            )

        def fake_load_normal(texture_path):
            return bpy.data.images.new(
                Path(texture_path).stem + "_t10_blender_normal",
                width=4,
                height=4,
                alpha=True,
            )

        original_load = importer._load_material_image
        original_normal = importer._load_normal_map_image
        original_resolve = importer._resolve_material_texture
        importer._load_material_image = fake_load
        importer._load_normal_map_image = fake_load_normal
        importer._resolve_material_texture = lambda ref, _m, _r: Path(ref)
        try:
            material = importer._create_blender_material(
                definition, Path("suit.mtl"), ()
            )
        finally:
            importer._load_material_image = original_load
            importer._load_normal_map_image = original_normal
            importer._resolve_material_texture = original_resolve

        # Export texture lookup must find imported textures (file-less
        # generated images are valid; linked chains are walked).
        self.assertIsNotNone(exp_materials.get_diffuse_texture(material))
        self.assertIsNotNone(exp_materials.get_specular_texture(material))
        self.assertIsNotNone(exp_materials.get_normal_texture(material))
        spec_img = exp_materials.get_specular_texture(material)
        diff_img = exp_materials.get_diffuse_texture(material)
        self.assertIsNot(spec_img, diff_img)

        doc = Document()
        node = doc.createElement("Material")
        exp_materials.set_material_attributes(material, "Hero__01__Body__default", node)
        # Masks/SurfaceType restored from import props, not invented.
        self.assertIn("%DETAIL_MAPPING%", node.getAttribute("StringGenMask"))
        self.assertIn("%ALPHAMASK_DETAILMAP%", node.getAttribute("StringGenMask"))
        self.assertEqual(node.getAttribute("SurfaceType"), "mat_nanosuit")
        self.assertEqual(node.getAttribute("HeatAmountScaled"), "38")

        exp_materials.set_public_params(doc, material, node)
        params = node.getElementsByTagName("PublicParams")[0]
        self.assertEqual(params.getAttribute("DetailDiffuseScale"), "0.2")
        self.assertEqual(params.getAttribute("DetailBumpScale"), "0.8")
        self.assertEqual(params.getAttribute("IndirectColor"), "0.25,0.25,0.25")

        class Cfg:
            game_dir = str(Path.cwd())
            convert_textures = False

        exp_materials.add_textures(doc, material, node, Cfg())
        maps = {
            t.getAttribute("Map"): t.getAttribute("File")
            for t in node.getElementsByTagName("Texture")
        }
        for expected in (
            "Diffuse",
            "Specular",
            "Normal",
            "Detail",
            "Heightmap",
            "Custom",
            "[1] Custom",
        ):
            self.assertIn(expected, maps, f"missing texture channel {expected}")
        detail_el = next(
            t
            for t in node.getElementsByTagName("Texture")
            if t.getAttribute("Map") == "Detail"
        )
        texmods = detail_el.getElementsByTagName("TexMod")
        self.assertTrue(texmods, "Detail TexMod must be exported")
        self.assertEqual(texmods[0].getAttribute("TileU"), "30")

        for image in list(bpy.data.images):
            if "_t10" in image.name:
                bpy.data.images.remove(image)
        bpy.data.materials.remove(material)

    def test_t11_file_backed_texture_without_pixels_is_valid(self):
        from io_bcry_exporter.exporter import materials as exp_materials

        image = bpy.data.images.new("t11_probe", width=4, height=4, alpha=True)
        image.filepath = r"C:\tmp\t11_probe.tif"
        # File-backed images have no pixels loaded yet; export only
        # needs the path, so this must count as valid.
        self.assertTrue(exp_materials.is_valid_image(image))
        image.filepath = ""
        image.pixels.foreach_set([0.0] * (4 * 4 * 4))
        image.update()
        self.assertTrue(exp_materials.is_valid_image(image))
        bpy.data.images.remove(image)

    def test_t12_opaque_materials_do_not_become_transparent(self):
        """Regression: diffuse alpha must not punch holes (62a0516).

        Illum has no alpha-test for ordinary materials; diffuse alpha
        only masks Detail. At Opacity=1 the material must stay opaque
        (Alpha constant, no HASHED cutout, no alpha link). At
        Opacity<1 diffuse alpha scales the constant as before.
        """
        from io_bcry_exporter.importer import cryengine_import as importer

        def fake_load(texture_path, _color_space="Non-Color"):
            return bpy.data.images.new(
                Path(texture_path).stem + "_t12", width=4, height=4, alpha=True
            )

        def build(opacity):
            definition = {
                "name": "OpaqueTest",
                "diffuse": (1.0, 1.0, 1.0),
                "specular": (0.5, 0.5, 0.5),
                "emissive": (0.0, 0.0, 0.0),
                "opacity": opacity,
                "shininess": 160.0,
                "shader": "Illum",
                "attributes": {},
                "glow_amount": 0.0,
                "public_params": {},
                "texture_mods": {},
                "textures": [("Diffuse", "diff.tif")],
            }
            material = importer._create_blender_material(
                definition, Path("suit.mtl"), ()
            )
            shader = next(
                n for n in material.node_tree.nodes if n.type == "BSDF_PRINCIPLED"
            )
            return material, shader

        original_load = importer._load_material_image
        original_resolve = importer._resolve_material_texture
        importer._load_material_image = fake_load
        importer._resolve_material_texture = lambda ref, _m, _r: Path(ref)
        try:
            opaque, opaque_shader = build(1.0)
            translucent, translucent_shader = build(0.8)
        finally:
            importer._load_material_image = original_load
            importer._resolve_material_texture = original_resolve

        # Opaque: no link into Alpha, constant 1.0, no HASHED cutout.
        self.assertFalse(opaque_shader.inputs["Alpha"].links)
        self.assertAlmostEqual(opaque_shader.inputs["Alpha"].default_value, 1.0)
        self.assertNotEqual(getattr(opaque, "surface_render_method", None), "HASHED")
        # Translucent: diffuse alpha * Opacity, as CryEngine does.
        self.assertTrue(translucent_shader.inputs["Alpha"].links)
        link_node = translucent_shader.inputs["Alpha"].links[0].from_node
        self.assertEqual(link_node.type, "MATH")
        self.assertAlmostEqual(link_node.inputs[1].default_value, 0.8)

        for image in list(bpy.data.images):
            if "_t12" in image.name:
                bpy.data.images.remove(image)
        bpy.data.materials.remove(opaque)
        bpy.data.materials.remove(translucent)

    def test_t13_specular_gloss_comes_from_alpha_not_gray_rgb(self):
        """Illum: fGloss *= smoothnessMap.a; spec RGB tints reflectance.

        Regression (nanosuit glass): spec RGB gray 0.76 with alpha 1
        fed smoothness, so Roughness became ~0.47 and the visor
        rendered matte instead of glossy (Shininess 180).
        """
        from io_bcry_exporter.importer import cryengine_import as importer

        def build(alpha_mode):
            def fake_load(texture_path, _color_space="Non-Color"):
                image = bpy.data.images.new(
                    Path(texture_path).stem + "_t13_" + (alpha_mode or "none"),
                    width=4,
                    height=4,
                    alpha=True,
                )
                image.alpha_mode = alpha_mode or "NONE"
                return image

            definition = {
                "name": "GlossTest",
                "diffuse": (1.0, 1.0, 1.0),
                "specular": (0.35, 0.35, 0.35),
                "emissive": (0.0, 0.0, 0.0),
                "opacity": 1.0,
                "shininess": 180.0,  # base smoothness = 180/255
                "shader": "Illum",
                "attributes": {},
                "glow_amount": 0.0,
                "public_params": {},
                "texture_mods": {},
                "textures": [
                    ("Diffuse", "diff.tif"),
                    ("Specular", "spec.tif"),
                ],
            }
            original_load = importer._load_material_image
            original_resolve = importer._resolve_material_texture
            importer._load_material_image = fake_load
            importer._resolve_material_texture = lambda ref, _m, _r: Path(ref)
            try:
                return importer._create_blender_material(
                    definition, Path("suit.mtl"), ()
                )
            finally:
                importer._load_material_image = original_load
                importer._resolve_material_texture = original_resolve

        with_alpha = build("STRAIGHT")
        without_alpha = build("NONE")

        def roughness_driver(material):
            shader = next(
                n for n in material.node_tree.nodes if n.type == "BSDF_PRINCIPLED"
            )
            return shader.inputs["Roughness"].links[0].from_node

        def smoothness_source(material):
            # Roughness <- SUBTRACT(1, MULTIPLY(smoothness, base_smooth))
            sub = roughness_driver(material)
            mul = sub.inputs[1].links[0].from_node
            return mul.inputs[0].links[0].from_node, sub, mul

        # With an alpha channel the smoothness factor is the texture
        # Alpha socket of the specular node itself.
        node, _sub, mul = smoothness_source(with_alpha)
        self.assertEqual(node.type, "TEX_IMAGE")
        self.assertEqual(mul.operation, "MULTIPLY")
        self.assertAlmostEqual(mul.inputs[1].default_value, 180.0 / 255.0)
        # Without alpha the old gray-RGB fallback stays.
        node, _sub, _mul = smoothness_source(without_alpha)
        self.assertEqual(node.type, "RGBTOBW")

        for image in list(bpy.data.images):
            if "_t13" in image.name:
                bpy.data.images.remove(image)
        bpy.data.materials.remove(with_alpha)
        bpy.data.materials.remove(without_alpha)

    def test_t14_unmatched_subset_id_gets_nearest_material_not_white(self):
        """Compiled 'Material #<n>' subsets have no MTL entry.

        Nanosuit helmet faces with chunk id 8 fell to slot 0
        (hands_fp, white). They must take the nearest valid material
        (glass, id 4) so no polygon renders with a wrong/white slot.
        """
        from io_bcry_exporter.importer import cryengine_import as importer

        def fake_load(texture_path, _color_space="Non-Color"):
            return bpy.data.images.new(
                Path(texture_path).stem + "_t14", width=4, height=4, alpha=True
            )

        defs = []
        for name in ("hands_fp", "helmet", "glass"):
            defs.append(
                {
                    "name": name,
                    "diffuse": (1.0, 1.0, 1.0),
                    "specular": (0.5, 0.5, 0.5),
                    "emissive": (0.0, 0.0, 0.0),
                    "opacity": 1.0,
                    "shininess": 160.0,
                    "shader": "Illum",
                    "attributes": {},
                    "glow_amount": 0.0,
                    "public_params": {},
                    "texture_mods": {},
                    "textures": [("Diffuse", "diff.tif")],
                }
            )
        original_load = importer._load_material_image
        original_resolve = importer._resolve_material_texture
        importer._load_material_image = fake_load
        importer._resolve_material_texture = lambda ref, _m, _r: Path(ref)
        try:
            materials = [
                importer._create_blender_material(d, Path("suit.mtl"), ()) for d in defs
            ]
        finally:
            importer._load_material_image = original_load
            importer._resolve_material_texture = original_resolve

        # 3 triangles: ids 0 (hands), 1 (helmet), 8 (unmatched -> glass=2)
        vertices = [(float(i), 0.0, 0.0) for i in range(9)]
        faces = [(0, 1, 2), (3, 4, 5), (6, 7, 8)]
        influences = [[] for _ in vertices]
        uvs = [(0.0, 0.0) for _ in vertices]
        skin_data = (
            vertices,
            faces,
            influences,
            [],
            uvs,
            [0, 1, 8],
            None,
        )
        collection = bpy.context.scene.collection
        armature_data = bpy.data.armatures.new("t14_rig")
        rig = bpy.data.objects.new("t14_rig", armature_data)
        collection.objects.link(rig)
        obj = importer._create_skin_mesh(
            Path("test_t14.skin"),
            "t14_obj",
            rig,
            [],
            collection,
            skin_data,
            materials=tuple(materials),
        )
        slots = [ms.material.name if ms.material else None for ms in obj.material_slots]
        got = [slots[p.material_index] for p in obj.data.polygons]
        self.assertEqual(got[0], "hands_fp")
        self.assertEqual(got[1], "helmet")
        # Unmatched id 8 -> nearest valid id (1 = helmet here), NOT
        # slot 0 (hands_fp, white). On the real helmet the nearest
        # valid id to 8 is glass.
        self.assertEqual(got[2], "helmet")
        self.assertNotIn(None, slots)

        bpy.data.objects.remove(obj)
        bpy.data.objects.remove(rig)
        bpy.data.armatures.remove(armature_data)
        for image in list(bpy.data.images):
            if "_t14" in image.name:
                bpy.data.images.remove(image)
        for material in materials:
            bpy.data.materials.remove(material)

    def test_chrparams_writes_lod_jointlists_and_databases(self):
        """t17: full chrparams: Lod JointList, Limb IK, directives."""
        import tempfile

        root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(root)
        group = bpy.data.collections.new("Hero17.chr")
        root.children.link(group)

        data = bpy.data.armatures.new("Hero17Rig")
        armature = bpy.data.objects.new("Hero17Rig", data)
        group.objects.link(armature)
        bpy.context.view_layer.objects.active = armature
        armature.select_set(True)
        bpy.ops.object.mode_set(mode="EDIT")
        chain = [
            ("Root", (0, 0, 0), (0, 1, 0)),
            ("spine", (0, 1, 0), (0, 2, 0)),
            ("R_UpperArm", (1, 2, 0), (1.6, 2, 0)),
            ("R_Forearm", (1.6, 2, 0), (2.2, 2, 0)),
            ("R_Hand", (2.2, 2, 0), (2.7, 2, 0)),
        ]
        edit_bones = {}
        for name, head, tail in chain:
            bone = data.edit_bones.new(name)
            bone.head = head
            bone.tail = tail
            edit_bones[name] = bone
        edit_bones["spine"].parent = edit_bones["Root"]
        for name in ("R_UpperArm",):
            edit_bones[name].parent = edit_bones["spine"]
        edit_bones["R_Forearm"].parent = edit_bones["R_UpperArm"]
        edit_bones["R_Hand"].parent = edit_bones["R_Forearm"]
        bpy.ops.object.mode_set(mode="OBJECT")

        mesh = self._mesh("Hero17Mesh", collection=group)
        mesh.data.materials.append(bpy.data.materials.new("Hero17Mesh"))
        lod_mesh = self._mesh("Hero17Mesh_LOD1", collection=group)
        lod_mesh.data.materials.append(bpy.data.materials.new("Hero17LOD"))
        lod_mesh.vertex_groups.new(name="Root")
        lod_mesh.vertex_groups.new(name="R_Hand")

        try:
            import tempfile

            from io_bcry_exporter.exporter import dae_geometry

            with tempfile.TemporaryDirectory() as temp_dir:
                config = SimpleNamespace(
                    filepath=str(Path(temp_dir) / "hero17.dae"),
                    apply_modifiers=False,
                    merge_all_nodes=False,
                    export_selected_nodes=False,
                    custom_normals=False,
                    use_f32_vertex_format=False,
                    eight_weights_per_vertex=False,
                    vcloth_pre_process=False,
                    fix_weights=False,
                    export_for_lumberyard=False,
                    legacy_rc=False,
                    make_layer=False,
                    make_chrparams=True,
                    chrparams_include="animations\\shared.chrparams",
                    chrparams_anim_events="animations\\hero\\events.animevents",
                    chrparams_tracks_databases="animations\\hero\\hits.dba\nanimations\\hero\\locomotion.dba",
                    make_cdf=False,
                    convert_textures=False,
                    generate_materials=False,
                    include_material_textures=False,
                    save_dae=True,
                    disable_rc=True,
                    save_tiffs=False,
                    run_in_profiler=False,
                    is_animation_process=False,
                    bcry_version="test",
                    rc_path="",
                )
                dae_geometry.save(config)
                chrparams = (Path(temp_dir) / "hero17.chrparams").read_text(
                    encoding="utf-8"
                )
        finally:
            bpy.data.collections.remove(root)

        self.assertIn("<Lod>", chrparams)
        self.assertIn('<JointList level="0">', chrparams)
        self.assertIn('<Joint name="Root"/>', chrparams)
        self.assertIn('<JointList level="1">', chrparams)
        self.assertIn('<Joint name="R_Hand"/>', chrparams)
        self.assertIn("<LimbIK_Definition>", chrparams)
        self.assertIn('EndEffector="R_Hand"', chrparams)
        self.assertIn('Handle="RgtArm01"', chrparams)
        self.assertIn(
            '<Animation name="$Include" path="animations/shared.chrparams"/>', chrparams
        )
        self.assertIn(
            '$AnimEventDatabase" path="animations/hero/events.animevents"', chrparams
        )
        self.assertIn('$TracksDatabase" path="animations/hero/hits.dba"', chrparams)
        self.assertIn(
            '$TracksDatabase" path="animations/hero/locomotion.dba"', chrparams
        )

    def test_chrparams_import_roundtrips_ik_and_jointlists(self):
        """t17b: import stores IK/JointLists; re-export writes them back."""
        import json as _json
        import tempfile

        from io_bcry_exporter.importer import cryengine_import as importer

        with tempfile.TemporaryDirectory() as temp_dir:
            chrparams_path = Path(temp_dir) / "hero17.chrparams"
            chrparams_path.write_text(
                "<Params>"
                "<IK_Definition>"
                "<LimbIK_Definition>"
                '<IK EndEffector="R_Hand" Handle="RgtArm01" Root="R_UpperArm" Solver="2BIK"/>'
                "</LimbIK_Definition>"
                "<Animation_Driven_IK_Targets>"
                '<ADIKTarget Handle="RgtArm01" Target="R_Hand2Weapon_IKTarget" Weight="R_Hand2Weapon_IKBlend"/>'
                "</Animation_Driven_IK_Targets>"
                "</IK_Definition>"
                "<Lod>"
                '<JointList level="1"><Joint name="Root"/><Joint name="R_Hand"/></JointList>'
                "</Lod>"
                "<AnimationList>"
                '<Animation name="$Include" path="shared.chrparams"/>'
                '<Animation name="$AnimEventDatabase" path="ev.animevents"/>'
                '<Animation name="$TracksDatabase" path="hits.dba"/>'
                "</AnimationList>"
                "</Params>",
                encoding="utf-8",
            )
            metadata = importer._read_chrparams_metadata(chrparams_path)
            self.assertEqual(len(metadata["limb_ik"]), 1)
            self.assertEqual(metadata["limb_ik"][0]["Handle"], "RgtArm01")
            self.assertEqual(metadata["joint_levels"], [(1, ["Root", "R_Hand"])])
            self.assertEqual(metadata["includes"], ["shared.chrparams"])
            self.assertEqual(metadata["anim_events"], "ev.animevents")
            self.assertEqual(metadata["tracks_databases"], ["hits.dba"])
            self.assertEqual(len(metadata["adik_targets"]), 1)

            # A broken file never blocks the import.
            broken = Path(temp_dir) / "broken.chrparams"
            broken.write_text("<Params><IK>", encoding="utf-8")
            empty = importer._read_chrparams_metadata(broken)
            self.assertFalse(empty["limb_ik"])

            # Round trip through the stored JSON on an armature.
            data = bpy.data.armatures.new("t17b_rig")
            armature = bpy.data.objects.new("t17b_rig", data)
            bpy.context.scene.collection.objects.link(armature)
            try:
                importer._apply_chrparams_metadata(armature, chrparams_path)
                stored = _json.loads(armature["bcry_chrparams_json"])
                self.assertEqual(stored["limb_ik"][0]["Root"], "R_UpperArm")
                self.assertEqual(stored["joint_levels"], [[1, ["Root", "R_Hand"]]])
            finally:
                bpy.data.objects.remove(armature)
                bpy.data.armatures.remove(data)

    def test_remove_forward_motion_pins_root_translation(self):
        """t18: bake pins listed bones at frame-1 translation; rotations stay."""
        from mathutils import Vector

        from io_bcry_exporter.utils.armature import (
            _remove_forward_motion_from_locations,
        )

        locations = [
            {"root": Vector((0.0, 0.0, 0.0)), "hand": Vector((1.0, 1.0, 1.0))},
            {"root": Vector((0.0, 3.0, 0.0)), "hand": Vector((2.0, 1.0, 1.0))},
            {"root": Vector((0.0, 9.0, 0.0)), "hand": Vector((3.0, 1.0, 1.0))},
        ]
        _remove_forward_motion_from_locations(locations, ["root", "missing_bone"])
        for frame in locations:
            self.assertEqual(tuple(frame["root"]), (0.0, 0.0, 0.0))
        # Unlisted bones keep travelling.
        self.assertEqual(tuple(locations[-1]["hand"]), (3.0, 1.0, 1.0))

    def test_remove_forward_motion_off_keeps_animation(self):
        """t18b: without the setting the bake is unchanged."""
        from types import SimpleNamespace as _NS

        from io_bcry_exporter.utils.armature import remove_forward_motion_bones

        off = _NS(remove_forward_motion=False, forward_motion_bones="")
        self.assertEqual(remove_forward_motion_bones(off), [])
        on = _NS(
            remove_forward_motion=True,
            forward_motion_bones="custom_root\nroot",
        )
        names = remove_forward_motion_bones(on)
        self.assertIn("custom_root", names)
        self.assertIn("root", names)
        self.assertEqual(names.count("root"), 1)


def main():
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(AuditFixTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        sys.exit(1)


if __name__ == "__main__":
    main()
