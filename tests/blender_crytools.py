"""Blender 5.2 tests for Morph Tools, Batch Export and Rigging helpers.

Run:
    blender -b --factory-startup --python tests/blender_crytools.py
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import bpy
from mathutils import Vector

import io_bcry_exporter


class CryToolsTests(unittest.TestCase):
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
            if coll.name != "Collection":
                bpy.data.collections.remove(coll)

    def _mesh(self, name="Base", size=1.0):
        bpy.ops.mesh.primitive_cube_add(size=size)
        obj = bpy.context.active_object
        obj.name = name
        obj.data.materials.append(bpy.data.materials.new(name + "Mat"))
        obj.data.uv_layers.new(name="UVMap")
        return obj

    def _shape_key(self, obj, name, offset):
        if obj.data.shape_keys is None:
            obj.shape_key_add(name="Basis", from_mix=False)
        key = obj.shape_key_add(name=name, from_mix=False)
        for index in range(len(key.data)):
            key.data[index].co = key.data[index].co + Vector(offset)
        return key

    def _armature(self, names):
        data = bpy.data.armatures.new("Rig")
        obj = bpy.data.objects.new("Rig", data)
        bpy.context.scene.collection.objects.link(obj)
        bpy.ops.object.select_all(action="DESELECT")
        obj.select_set(True)
        bpy.context.view_layer.objects.active = obj
        bpy.ops.object.mode_set(mode="EDIT")
        for name in names:
            bone = data.edit_bones.new(name)
            bone.head = (0.0, 0.0, 0.0)
            bone.tail = (0.0, 1.0, 0.0)
        bpy.ops.object.mode_set(mode="OBJECT")
        return obj

    def test_bake_morphs(self):
        base = self._mesh()
        self._shape_key(base, "Smile", (0.1, 0.0, 0.0))
        result = bpy.ops.bcry.bake_morphs(
            "EXEC_DEFAULT", morph_filter="Smile", align_to_helpers=False
        )
        self.assertIn("FINISHED", result)
        output = bpy.data.objects.get("Base_Smile")
        self.assertIsNotNone(output)
        self.assertEqual(len(output.data.vertices), len(base.data.vertices))
        self.assertGreater(output.data.vertices[0].co.x, base.data.vertices[0].co.x)
        self.assertEqual(len(output.data.materials), 1)

    def test_comment_out_nub_bone_name_matching(self):
        from io_bcry_exporter.operators.rigging_ops import _is_unwanted_bone_name

        for name in (
            "Bip01 Nub",
            "Bip01_nub",
            "Bip01__Nub",
            "Bip01 Nub.001",
            "ToeHelper",
            "Bip01 toe_helper",
            "Bip01 toehelper.002",
            "Bip01 L Heel",
            "heel",
            "_Bip01",
            "_Bip01__nub",
        ):
            self.assertTrue(_is_unwanted_bone_name(name), name)
        for name in (
            "Bip01",
            "Bip01 Head",
            "Bip01 Pelvis",
            "Bip01 Heel Twists",
            "Helper_L",
            "Bip01 Spine",
            "Bip01 Heel.001_L",
        ):
            self.assertFalse(_is_unwanted_bone_name(name), name)

    def test_lod_names_are_numeric_and_sorted(self):
        from io_bcry_exporter.utils.export_node import (
            _lod_match,
            changed_lod_name,
            get_lod_geometries,
            lod_node_name,
        )

        for name in ("X_LOD1", "X_LOD2", "X_LOD10", "Body_LOD3"):
            self.assertIsNotNone(_lod_match(name), name)
        for name in (
            "X_LODA",
            "X_LOD01",
            "X_LOD0",
            "X_LOD1_EXTRA",
            "X_LOD1.001",
            "_LOD1",
            "X_LOD",
        ):
            self.assertIsNone(_lod_match(name), name)

        self.assertEqual(changed_lod_name("X_LOD10"), "_lod10_X")
        self.assertEqual(lod_node_name("X_LOD10"), "$lod10_X")
        with self.assertRaises(ValueError):
            changed_lod_name("X_LODA")

        base = self._mesh("LodBase")
        for suffix in ("10", "2", "1"):
            self._mesh(f"LodBase_LOD{suffix}")
        self.assertEqual(
            [obj.name for obj in get_lod_geometries(base)],
            ["LodBase_LOD1", "LodBase_LOD2", "LodBase_LOD10"],
        )

    def test_mirror_morphs_create_new_filter_repeat_and_in_place(self):
        base = self._mesh("MirrorBase")
        base.shape_key_add(name="Basis", from_mix=False)
        smile = base.shape_key_add(name="Smile", from_mix=False)
        other = base.shape_key_add(name="Other", from_mix=False)
        for index, vertex in enumerate(base.data.vertices):
            smile.data[index].co = vertex.co + Vector(
                (0.0, 0.0, 0.5 if vertex.co.x > 0 else 0.0)
            )
            other.data[index].co = vertex.co + Vector(
                (0.0, 0.5 if vertex.co.x > 0 else 0.0, 0.0)
            )
        keys = base.data.shape_keys.key_blocks
        basis = keys["Basis"]
        smile_before = [point.co.copy() for point in keys["Smile"].data]

        bpy.ops.object.select_all(action="DESELECT")
        base.select_set(True)
        bpy.context.view_layer.objects.active = base
        result = bpy.ops.bcry.mirror_morphs(
            "EXEC_DEFAULT",
            axis="X",
            direction="R_TO_L",
            morph_filter="Smile",
            create_new=True,
        )
        self.assertIn("FINISHED", result)
        keys = base.data.shape_keys.key_blocks
        self.assertIn("Smile_R_TO_L", keys)
        self.assertNotIn("Other_R_TO_L", keys)
        mirrored = keys["Smile_R_TO_L"]
        for index, vertex in enumerate(base.data.vertices):
            expected = basis.data[index].co.z + (0.5 if vertex.co.x < 0 else 0.0)
            self.assertAlmostEqual(mirrored.data[index].co.z, expected, places=5)
        self.assertEqual(
            [point.co.z for point in keys["Smile"].data], [co.z for co in smile_before]
        )

        with self.assertRaises(RuntimeError) as context:
            bpy.ops.bcry.mirror_morphs(
                "EXEC_DEFAULT",
                axis="X",
                direction="R_TO_L",
                morph_filter="Smile",
                create_new=True,
            )
        self.assertIn("already exists", str(context.exception))

        left = base.shape_key_add(name="Left", from_mix=False)
        for index, vertex in enumerate(base.data.vertices):
            left.data[index].co = vertex.co + Vector(
                (0.0, 0.0, 0.25 if vertex.co.x < 0 else 0.0)
            )
        key_count = len(base.data.shape_keys.key_blocks)
        left_before = [point.co.copy() for point in left.data]
        result = bpy.ops.bcry.mirror_morphs(
            "EXEC_DEFAULT",
            axis="X",
            direction="L_TO_R",
            morph_filter="Left",
            create_new=False,
        )
        self.assertIn("FINISHED", result)
        self.assertEqual(len(base.data.shape_keys.key_blocks), key_count)
        left = base.data.shape_keys.key_blocks["Left"]
        for index, vertex in enumerate(base.data.vertices):
            if vertex.co.x > 0:
                self.assertAlmostEqual(
                    left.data[index].co.z, left_before[index].z + 0.25, places=5
                )
            else:
                self.assertAlmostEqual(
                    left.data[index].co.z, left_before[index].z, places=5
                )
            self.assertAlmostEqual(
                left.data[index].co.x, basis.data[index].co.x, places=5
            )

    def test_animation_target_uses_visual_scene_node_ids(self):
        from io_bcry_exporter.exporter.dae_animation import (
            CrytekDaeAnimationExporter,
        )

        root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(root)
        mesh = self._mesh("Dust")
        skinned = self._mesh("Body")
        cga = bpy.data.collections.new("Dust.cga")
        root.children.link(cga)
        cga.objects.link(mesh)
        chr_node = bpy.data.collections.new("Dust.chr")
        root.children.link(chr_node)
        chr_node.objects.link(skinned)
        exporter = SimpleNamespace(
            _config=SimpleNamespace(export_selected_nodes=False),
            _create_properties_name=lambda obj, group: f"%{group.name}%--props",
        )
        try:
            self.assertEqual(
                CrytekDaeAnimationExporter._animation_target_name(exporter, mesh, cga),
                "Dust",
            )
            self.assertEqual(
                CrytekDaeAnimationExporter._animation_target_name(
                    exporter, skinned, chr_node
                ),
                "Body%Dust.chr%--props",
            )
        finally:
            bpy.data.collections.remove(root)

    def test_animation_operator_points_anm_nodes_to_geometry_export(self):
        root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(root)
        node = bpy.data.collections.new("Still.anm")
        root.children.link(node)
        mesh = self._mesh("Still")
        for coll in list(mesh.users_collection):
            coll.objects.unlink(mesh)
        node.objects.link(mesh)
        try:
            with tempfile.TemporaryDirectory() as temp_dir:
                target = str(Path(temp_dir) / "still.dae")
                with self.assertRaises(RuntimeError) as context:
                    bpy.ops.bcry.export_animations(
                        "EXEC_DEFAULT", filepath=target, disable_rc=True
                    )
                self.assertIn(
                    ".anm nodes are exported with the geometry export",
                    str(context.exception),
                )
                self.assertFalse(Path(target).exists())
        finally:
            bpy.data.collections.remove(root)

    def test_duplicate_export_nodes_compare_full_type_names(self):
        from io_bcry_exporter import utils

        root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(root)
        obj = self._mesh()
        for name in ("Dust.cga", "Dust.anm"):
            node = bpy.data.collections.new(name)
            root.children.link(node)
            node.objects.link(obj)
        try:
            self.assertFalse(utils.are_duplicate_nodes())
            sibling = bpy.data.collections.new("dust.cga")
            root.children.link(sibling)
            sibling.objects.link(obj)
            self.assertTrue(utils.are_duplicate_nodes())
        finally:
            bpy.data.collections.remove(root)

    def test_bake_morphs_registers_outputs_in_export_node(self):
        root = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(root)
        node = bpy.data.collections.new("X.cgf")
        root.children.link(node)
        base = self._mesh()
        for coll in list(base.users_collection):
            coll.objects.unlink(base)
        node.objects.link(base)
        self._shape_key(base, "Smile", (0.1, 0.0, 0.0))
        try:
            result = bpy.ops.bcry.bake_morphs(
                "EXEC_DEFAULT", morph_filter="Smile", align_to_helpers=False
            )
            self.assertIn("FINISHED", result)
            output = bpy.data.objects.get("Base_Smile")
            self.assertIsNotNone(output)
            self.assertIn(output.name, node.objects)
            self.assertIn(base.name, node.objects)
        finally:
            bpy.data.collections.remove(root)

    def test_bake_morphs_without_export_node_keeps_output_local(self):
        base = self._mesh()
        self._shape_key(base, "Smile", (0.1, 0.0, 0.0))
        result = bpy.ops.bcry.bake_morphs(
            "EXEC_DEFAULT", morph_filter="Smile", align_to_helpers=False
        )
        self.assertIn("FINISHED", result)
        output = bpy.data.objects.get("Base_Smile")
        self.assertIsNotNone(output)
        self.assertEqual(
            [coll.name for coll in output.users_collection], [f"Morphs_{base.name}"]
        )

    def test_extract_morph(self):
        base = self._mesh()
        target = self._mesh("Target")
        for vertex in target.data.vertices:
            vertex.co.y += 0.2
        bpy.ops.object.select_all(action="DESELECT")
        base.select_set(True)
        target.select_set(True)
        bpy.context.view_layer.objects.active = base
        result = bpy.ops.bcry.extract_morph("EXEC_DEFAULT", remove_source=False)
        self.assertIn("FINISHED", result)
        self.assertIsNotNone(base.data.shape_keys.key_blocks.get("Target"))

    def test_extract_morph_exception_restores_shape_keys_and_created_keys(self):
        from io_bcry_exporter.operators import morph_ops

        base = self._mesh()
        base.shape_key_add(name="Basis", from_mix=False)
        base.shape_key_add(name="Existing", from_mix=False)
        original_keys = [
            (key.name, [vertex.co.copy() for vertex in key.data])
            for key in base.data.shape_keys.key_blocks
        ]
        source = self._mesh("Source")
        for vertex in source.data.vertices:
            vertex.co.x += 0.1
        source2 = self._mesh("Source2")
        for vertex in source2.data.vertices:
            vertex.co.y += 0.1
        original_key_names = {name for name, _coordinates in original_keys}
        injected = RuntimeError("injected extract morph failure")
        real_shape_key_add = base.shape_key_add
        real_shape_key_remove = base.shape_key_remove

        class BaseProxy:
            type = "MESH"

            def __init__(self, real):
                self.real = real

            @property
            def data(self):
                return self.real.data

            @property
            def name(self):
                return self.real.name

            @property
            def matrix_world(self):
                return self.real.matrix_world

            def shape_key_add(self, name, from_mix=False):
                key = real_shape_key_add(name=name, from_mix=from_mix)
                if name == source2.name:
                    raise injected
                return key

            def shape_key_remove(self, key):
                real_shape_key_remove(key)

        base_proxy = BaseProxy(base)

        class FakeOperator:
            remove_source = True

            def report(self, level, message):
                pass

        context = SimpleNamespace(
            active_object=base_proxy,
            selected_objects=[base_proxy, source, source2],
            evaluated_depsgraph_get=bpy.context.evaluated_depsgraph_get,
        )
        output = morph_ops.BCRY_OT_extract_morph.execute(FakeOperator(), context)

        self.assertEqual(output, {"CANCELLED"})
        self.assertNotIn("FINISHED", output)
        current_keys = base.data.shape_keys.key_blocks
        self.assertEqual({key.name for key in current_keys}, original_key_names)
        for key_name, original_coordinates in original_keys:
            key = current_keys.get(key_name)
            self.assertIsNotNone(key)
            for key_vertex, original in zip(key.data, original_coordinates):
                self.assertEqual(key_vertex.co, original)
        self.assertIn(source.name, bpy.data.objects)
        self.assertIn(source2.name, bpy.data.objects)
        self.assertEqual(getattr(injected, "__notes__", []), [])

    def test_bake_morphs_exception_removes_created_data_only(self):
        from unittest import mock

        from io_bcry_exporter.operators import morph_ops

        base = self._mesh()
        self._shape_key(base, "Smile", (0.1, 0.0, 0.0))
        base.select_set(True)
        bpy.context.view_layer.objects.active = base
        original_objects = {obj.name for obj in bpy.data.objects}
        original_meshes = {mesh.name for mesh in bpy.data.meshes}
        original_materials = {material.name for material in bpy.data.materials}
        original_images = {image.name for image in bpy.data.images}
        original_collections = {collection.name for collection in bpy.data.collections}
        injected = RuntimeError("injected morph output failure")

        def fail_after_partial_output(*_args, **_kwargs):
            injected_mesh = bpy.data.meshes.new("InjectedMorphMesh")
            injected_output = bpy.data.objects.new("InjectedMorphOutput", injected_mesh)
            bpy.context.scene.collection.objects.link(injected_output)
            bpy.data.materials.new("InjectedMorphMaterial")
            bpy.data.images.new("InjectedMorphImage", width=1, height=1)
            raise injected

        class FakeOperator:
            morph_filter = "Smile"
            collection_name = "InjectedMorphs"
            align_to_helpers = False

            def __init__(self):
                self.reports = []

            def report(self, level, message):
                self.reports.append((level, message))

        operator = FakeOperator()
        with mock.patch.object(
            morph_ops,
            "_make_target_object",
            side_effect=fail_after_partial_output,
        ):
            output = morph_ops.BCRY_OT_bake_morphs.execute(operator, bpy.context)

        self.assertEqual(output, {"CANCELLED"})
        self.assertNotIn("FINISHED", output)
        self.assertTrue(any(level == {"ERROR"} for level, _ in operator.reports))
        self.assertEqual({obj.name for obj in bpy.data.objects}, original_objects)
        self.assertEqual({mesh.name for mesh in bpy.data.meshes}, original_meshes)
        self.assertEqual(
            {material.name for material in bpy.data.materials}, original_materials
        )
        self.assertEqual({image.name for image in bpy.data.images}, original_images)
        self.assertEqual(
            {collection.name for collection in bpy.data.collections},
            original_collections,
        )
        self.assertEqual(getattr(injected, "__notes__", []), [])

    def test_make_target_object_does_not_remove_colliding_original_mesh(self):
        from io_bcry_exporter.operators.morph_ops import _make_target_object

        base = self._mesh()
        original_mesh = bpy.data.meshes.new("OriginalOutputMesh")
        original_mesh.from_pydata([(9.0, 9.0, 9.0)], [], [])
        output = bpy.data.objects.new("Base_Smile", original_mesh)
        original_mesh_name = original_mesh.name
        collection = bpy.data.collections.new("MorphOutput")

        _make_target_object(
            base,
            [(0.0, 0.0, 0.0)] * len(base.data.vertices),
            "Base_Smile",
            collection,
            use_helper=False,
        )

        self.assertIn(original_mesh_name, bpy.data.meshes)
        self.assertEqual(len(original_mesh.vertices), 1)
        self.assertIsNot(output.data, original_mesh)

    def test_transfer_morphs_empty_source_is_skipped(self):
        from io_bcry_exporter.operators.morph_ops import _transfer_coords

        source_mesh = bpy.data.meshes.new("EmptySourceMesh")
        source = bpy.data.objects.new("EmptySource", source_mesh)
        source.shape_key_add(name="Basis", from_mix=False)
        source.shape_key_add(name="Morph", from_mix=False)
        target_mesh = bpy.data.meshes.new("EmptySourceTargetMesh")
        target_mesh.from_pydata(
            [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)],
            [],
            [(0, 1, 2)],
        )
        target = bpy.data.objects.new("EmptySourceTarget", target_mesh)
        self.assertEqual(_transfer_coords(source, target, nearest=True), {})
        self.assertEqual(_transfer_coords(source, target, nearest=False), {})

    def test_transfer_and_lod_morphs(self):
        source = self._mesh()
        self._shape_key(source, "Smile", (0.1, 0.0, 0.0))
        target = self._mesh("LOD1")
        bpy.ops.object.select_all(action="DESELECT")
        source.select_set(True)
        target.select_set(True)
        bpy.context.view_layer.objects.active = source
        result = bpy.ops.bcry.transfer_morphs("EXEC_DEFAULT", nearest=False)
        self.assertIn("FINISHED", result)
        self.assertIsNotNone(target.data.shape_keys.key_blocks.get("Smile"))

        lod = self._mesh("LOD2", size=1.3)
        bpy.ops.object.select_all(action="DESELECT")
        source.select_set(True)
        lod.select_set(True)
        bpy.context.view_layer.objects.active = source
        result = bpy.ops.bcry.lod_morphs("EXEC_DEFAULT")
        self.assertIn("FINISHED", result)
        self.assertIsNotNone(lod.data.shape_keys.key_blocks.get("Smile"))

    def test_mirror_morphs(self):
        base = self._mesh()
        self._shape_key(base, "Smile", (0.1, 0.0, 0.0))
        result = bpy.ops.bcry.mirror_morphs(
            "EXEC_DEFAULT", axis="X", direction="R_TO_L", create_new=True
        )
        self.assertIn("FINISHED", result)
        self.assertIsNotNone(base.data.shape_keys.key_blocks.get("Smile_R_TO_L"))

    def test_pose_morph_shape_exception_restores_keys_values_and_created_key(self):
        from io_bcry_exporter.operators import morph_ops

        real_obj = self._mesh()
        real_obj.shape_key_add(name="Basis", from_mix=False)
        existing = real_obj.shape_key_add(name="Existing", from_mix=False)
        existing_point = existing.data[0].co.copy()
        existing_point.x += 0.25
        existing.data[0].co = existing_point
        existing.value = 0.4
        original_coordinates = [
            [vertex.co.copy() for vertex in key.data]
            for key in real_obj.data.shape_keys.key_blocks
        ]
        original_values = [key.value for key in real_obj.data.shape_keys.key_blocks]
        original_names = {key.name for key in real_obj.data.shape_keys.key_blocks}
        armature = self._armature("PoseRig")
        real_obj.modifiers.new("Armature", "ARMATURE").object = armature
        bpy.context.view_layer.objects.active = real_obj
        injected = RuntimeError("injected pose shape failure")
        real_shape_key_add = real_obj.shape_key_add
        real_shape_key_remove = real_obj.shape_key_remove

        class ObjProxy:
            type = "MESH"

            def __init__(self, real):
                self.real = real
                self.modifiers = [SimpleNamespace(type="ARMATURE")]
                self.name = real.name

            @property
            def data(self):
                return self.real.data

            @property
            def matrix_world(self):
                return self.real.matrix_world

            def shape_key_add(self, name, from_mix=False):
                key = real_shape_key_add(name=name, from_mix=from_mix)
                if name == "PoseShape":
                    raise injected
                return key

            def shape_key_remove(self, key):
                real_shape_key_remove(key)

            def evaluated_get(self, _depsgraph):
                vertex_count = len(self.real.data.vertices)
                evaluated_mesh = SimpleNamespace(
                    vertices=[
                        SimpleNamespace(co=vertex.co.copy())
                        for vertex in self.real.data.vertices[:vertex_count]
                    ]
                )
                return SimpleNamespace(
                    type="MESH",
                    to_mesh=lambda: evaluated_mesh,
                    to_mesh_clear=lambda: None,
                )

        class FakeOperator:
            name = "PoseShape"

            def report(self, level, message):
                pass

        output = morph_ops.BCRY_OT_pose_morph_shape.execute(
            FakeOperator(),
            SimpleNamespace(
                active_object=ObjProxy(real_obj),
                view_layer=bpy.context.view_layer,
                evaluated_depsgraph_get=bpy.context.evaluated_depsgraph_get,
            ),
        )
        self.assertEqual(output, {"CANCELLED"})
        self.assertNotIn("FINISHED", output)
        current_keys = real_obj.data.shape_keys.key_blocks
        self.assertEqual({key.name for key in current_keys}, original_names)
        for key, originals in zip(current_keys, original_coordinates):
            for key_vertex, original in zip(key.data, originals):
                self.assertEqual(key_vertex.co, original)
        self.assertEqual([key.value for key in current_keys], original_values)
        self.assertEqual(getattr(injected, "__notes__", []), [])

    def test_pose_morph_shape_evaluation_exception_restores_original(self):
        from io_bcry_exporter.operators import morph_ops

        obj = self._mesh()
        obj.shape_key_add(name="Basis", from_mix=False)
        key = obj.shape_key_add(name="Existing", from_mix=False)
        key.value = 0.4
        original_coordinates = [
            [vertex.co.copy() for vertex in key_block.data]
            for key_block in obj.data.shape_keys.key_blocks
        ]
        original_values = [
            key_block.value for key_block in obj.data.shape_keys.key_blocks
        ]
        original_names = {
            key_block.name for key_block in obj.data.shape_keys.key_blocks
        }
        injected = RuntimeError("injected pose evaluation failure")

        class ObjProxy:
            type = "MESH"

            def __init__(self, real):
                self.real = real
                self.modifiers = [SimpleNamespace(type="ARMATURE")]
                self.name = real.name

            @property
            def data(self):
                return self.real.data

            def evaluated_get(self, _depsgraph):
                raise injected

        class FakeOperator:
            name = "PoseShape"

            def report(self, level, message):
                pass

        context = SimpleNamespace(
            active_object=ObjProxy(obj),
            view_layer=bpy.context.view_layer,
            evaluated_depsgraph_get=bpy.context.evaluated_depsgraph_get,
        )
        output = morph_ops.BCRY_OT_pose_morph_shape.execute(FakeOperator(), context)
        self.assertEqual(output, {"CANCELLED"})
        current_keys = obj.data.shape_keys.key_blocks
        self.assertEqual({key_block.name for key_block in current_keys}, original_names)
        for key_block, originals in zip(current_keys, original_coordinates):
            for key_vertex, original in zip(key_block.data, originals):
                self.assertEqual(key_vertex.co, original)
        self.assertEqual(
            [key_block.value for key_block in current_keys], original_values
        )
        self.assertEqual(getattr(injected, "__notes__", []), [])

    def test_transfer_morphs_exception_restores_original_and_created_keys(self):
        from unittest import mock

        from io_bcry_exporter.operators import morph_ops

        source = self._mesh("Source")
        source.shape_key_add(name="Basis", from_mix=False)
        source_key = source.shape_key_add(name="Smile", from_mix=False)
        source_key.data[0].co.x += 0.1
        target = self._mesh("Target")
        target.shape_key_add(name="Basis", from_mix=False)
        existing = target.shape_key_add(name="Smile", from_mix=False)
        existing_point = existing.data[0].co.copy()
        existing_point.x += 0.25
        existing.data[0].co = existing_point
        original_coordinates = [vertex.co.copy() for vertex in existing.data]
        other_target = self._mesh("OtherTarget")
        bpy.ops.object.select_all(action="DESELECT")
        source.select_set(True)
        target.select_set(True)
        other_target.select_set(True)
        bpy.context.view_layer.objects.active = source
        injected = RuntimeError("injected transfer morph failure")

        def partial_transfer(_source, current_target, nearest=False):
            if current_target != target:
                raise injected
            vertex_count = len(target.data.vertices)
            return {
                "Smile": [existing_point.copy()] * vertex_count,
                "Created": [existing_point.copy()] * vertex_count,
            }

        class FakeOperator:
            nearest = False
            overwrite_existing = True

            def report(self, level, message):
                pass

        with mock.patch.object(
            morph_ops, "_transfer_coords", side_effect=partial_transfer
        ):
            output = morph_ops.BCRY_OT_transfer_morphs.execute(
                FakeOperator(), bpy.context
            )

        self.assertEqual(output, {"CANCELLED"})
        self.assertNotIn("FINISHED", output)
        current_keys = target.data.shape_keys.key_blocks
        self.assertIsNotNone(current_keys.get("Smile"))
        self.assertIsNone(current_keys.get("Created"))
        for key_vertex, original in zip(
            current_keys["Smile"].data, original_coordinates
        ):
            self.assertEqual(key_vertex.co, original)
        self.assertEqual(getattr(injected, "__notes__", []), [])

    def test_mirror_morphs_exception_restores_shape_keys_and_created_keys(self):
        from io_bcry_exporter.operators import morph_ops

        base = self._mesh()
        base.shape_key_add(name="Basis", from_mix=False)
        source_key = base.shape_key_add(name="Smile", from_mix=False)
        source_point = source_key.data[0].co.copy()
        source_point.x += 0.1
        source_key.data[0].co = source_point
        original_keys = [
            (key.name, [vertex.co.copy() for vertex in key.data])
            for key in base.data.shape_keys.key_blocks
        ]
        original_key_names = {name for name, _coordinates in original_keys}
        injected = RuntimeError("injected mirror morph failure")
        real_shape_key_add = base.shape_key_add
        real_shape_key_remove = base.shape_key_remove

        class BaseProxy:
            type = "MESH"

            def __init__(self, real):
                self.real = real

            @property
            def data(self):
                return self.real.data

            @property
            def name(self):
                return self.real.name

            def shape_key_add(self, name, from_mix=False):
                real_shape_key_add(name=name, from_mix=from_mix)
                raise injected

            def shape_key_remove(self, key):
                real_shape_key_remove(key)

        class FakeOperator:
            axis = "X"
            direction = "R_TO_L"
            morph_filter = ""
            create_new = True

            def report(self, level, message):
                pass

        output = morph_ops.BCRY_OT_mirror_morphs.execute(
            FakeOperator(), SimpleNamespace(active_object=BaseProxy(base))
        )
        self.assertEqual(output, {"CANCELLED"})
        self.assertNotIn("FINISHED", output)
        current_keys = base.data.shape_keys.key_blocks
        self.assertEqual({key.name for key in current_keys}, original_key_names)
        for key_name, original_coordinates in original_keys:
            key = current_keys.get(key_name)
            self.assertIsNotNone(key)
            for key_vertex, original in zip(key.data, original_coordinates):
                self.assertEqual(key_vertex.co, original)
        self.assertEqual(getattr(injected, "__notes__", []), [])

    def test_mirror_morphs_in_place_exception_restores_partial_changes(self):
        from unittest import mock

        from io_bcry_exporter.operators import morph_ops

        base = self._mesh()
        base.shape_key_add(name="Basis", from_mix=False)
        source_key = base.shape_key_add(name="Smile", from_mix=False)
        source_point = source_key.data[0].co.copy()
        source_point.x += 0.1
        source_key.data[0].co = source_point
        original_keys = [
            (key.name, [vertex.co.copy() for vertex in key.data])
            for key in base.data.shape_keys.key_blocks
        ]
        injected = RuntimeError("injected in-place mirror failure")

        class VertexProxy:
            def __init__(self, real_vertex, index):
                self.real_vertex = real_vertex
                self.index = index

            @property
            def co(self):
                return self.real_vertex.co

            @co.setter
            def co(self, value):
                self.real_vertex.co = value
                if self.index == 0:
                    raise injected

        class KeyDataProxy:
            def __init__(self, real_data):
                self.real_data = real_data

            def __getitem__(self, index):
                return VertexProxy(self.real_data[index], index)

            def __len__(self):
                return len(self.real_data)

        class KeyProxy:
            def __init__(self, real_key):
                self.real_key = real_key
                self.name = real_key.name

            @property
            def data(self):
                return KeyDataProxy(self.real_key.data)

        class FakeOperator:
            axis = "X"
            direction = "R_TO_L"
            morph_filter = ""
            create_new = False

            def report(self, level, message):
                pass

        with mock.patch.object(
            morph_ops, "_key_blocks", return_value=[KeyProxy(source_key)]
        ):
            output = morph_ops.BCRY_OT_mirror_morphs.execute(
                FakeOperator(), SimpleNamespace(active_object=base)
            )

        self.assertEqual(output, {"CANCELLED"})
        self.assertNotIn("FINISHED", output)
        current_keys = base.data.shape_keys.key_blocks
        for key_name, original_coordinates in original_keys:
            key = current_keys.get(key_name)
            self.assertIsNotNone(key)
            for key_vertex, original in zip(key.data, original_coordinates):
                self.assertEqual(key_vertex.co, original)
        self.assertEqual(getattr(injected, "__notes__", []), [])

    def test_pose_morph_shape(self):
        mesh = self._mesh()
        armature = self._armature(("Root",))
        modifier = mesh.modifiers.new("Armature", "ARMATURE")
        modifier.object = armature
        bpy.ops.object.select_all(action="DESELECT")
        mesh.select_set(True)
        bpy.context.view_layer.objects.active = mesh
        result = bpy.ops.bcry.pose_morph_shape("EXEC_DEFAULT", name="PoseShape")
        self.assertIn("FINISHED", result)
        self.assertIsNotNone(mesh.data.shape_keys.key_blocks.get("PoseShape"))

    def test_helper_and_nub_bone_tools(self):
        armature = self._armature(("Root", "Bip01 AimTarget", "Bip01 Nub"))
        bpy.ops.object.select_all(action="DESELECT")
        armature.select_set(True)
        bpy.context.view_layer.objects.active = armature
        result = bpy.ops.bcry.helper_bones("EXEC_DEFAULT", operation="HIDE")
        self.assertIn("FINISHED", result)
        self.assertTrue(armature.data.bones["Bip01 AimTarget"].hide)

        result = bpy.ops.bcry.comment_out_nub_bones("EXEC_DEFAULT", rename_groups=False)
        self.assertIn("FINISHED", result)
        self.assertIn("_Bip01 Nub", armature.data.bones)

        result = bpy.ops.bcry.remove_unwanted_bones("EXEC_DEFAULT", remove_groups=True)
        self.assertIn("FINISHED", result)
        self.assertNotIn("_Bip01 Nub", armature.data.bones)

    def test_mirror_weapon_and_twist_parents(self):
        armature = self._armature(
            (
                "weapon_bone",
                "Bip01 R Forearm",
                "Bip01 R ForeTwist",
            )
        )
        edit = armature.data.edit_bones
        bpy.ops.object.select_all(action="DESELECT")
        armature.select_set(True)
        bpy.context.view_layer.objects.active = armature
        bpy.ops.object.mode_set(mode="EDIT")
        edit["Bip01 R ForeTwist"].parent = edit["weapon_bone"]
        bpy.ops.object.mode_set(mode="OBJECT")

        result = bpy.ops.bcry.mirror_weapon_bone(
            "EXEC_DEFAULT", new_name="alt_weapon_bone01"
        )
        self.assertIn("FINISHED", result)
        self.assertIn("alt_weapon_bone01", armature.data.bones)

        result = bpy.ops.bcry.reparent_twist_bones("EXEC_DEFAULT")
        self.assertIn("FINISHED", result)
        self.assertEqual(
            armature.data.bones["Bip01 R ForeTwist"].parent.name,
            "Bip01 R Forearm",
        )

    def test_batch_export(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            output = root / "output"
            source.mkdir()
            export_collection = bpy.data.collections.new("cry_export_nodes")
            bpy.context.scene.collection.children.link(export_collection)
            group = bpy.data.collections.new("X.cgf")
            export_collection.children.link(group)
            obj = self._mesh("X")
            group.objects.link(obj)
            for collection in list(obj.users_collection):
                if collection != group:
                    collection.objects.unlink(obj)
            bpy.ops.wm.save_as_mainfile(filepath=str(source / "scene.blend"))

            result = bpy.ops.bcry.batch_export(
                "EXEC_DEFAULT",
                source_dir=str(source),
                output_dir=str(output),
                check_only=True,
                restore_original=False,
            )
            self.assertIn("FINISHED", result)

            result = bpy.ops.bcry.batch_export(
                "EXEC_DEFAULT",
                source_dir=str(source),
                output_dir=str(output),
                check_only=False,
                run_rc=False,
                restore_original=False,
            )
            self.assertIn("FINISHED", result)
            self.assertTrue((output / "scene.dae").is_file())


def main():
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(CryToolsTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        sys.exit(1)


if __name__ == "__main__":
    main()
