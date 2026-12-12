"""Blender 5.2 headless regression tests.

Run:
    blender -b --factory-startup --python tests/blender_max_plugin_tools.py
"""

from __future__ import annotations

import math
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import bpy
from mathutils import Euler, Matrix, Vector

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import io_bcry_exporter
from io_bcry_exporter.operators.max_plugin_tools.flow_paint import (
    BCRY_OT_flow_paint_full,
    _get_flow_layer,
)


def clear_scene():
    if bpy.context.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")
    bpy.ops.object.select_all(action="DESELECT")
    for obj in list(bpy.data.objects):
        bpy.data.objects.remove(obj, do_unlink=True)
    for mesh in list(bpy.data.meshes):
        if mesh.users == 0:
            bpy.data.meshes.remove(mesh)
    for material in list(bpy.data.materials):
        if material.users == 0:
            bpy.data.materials.remove(material)


def make_mesh(name, kind="plane"):
    if kind == "cube":
        bpy.ops.mesh.primitive_cube_add(size=1.0)
    else:
        bpy.ops.mesh.primitive_plane_add(size=1.0)
    obj = bpy.context.active_object
    obj.name = name
    if not obj.data.uv_layers:
        obj.data.uv_layers.new(name="UVMap")
    return obj


class MaxPluginToolsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        io_bcry_exporter.register()

    @classmethod
    def tearDownClass(cls):
        io_bcry_exporter.unregister()

    def setUp(self):
        clear_scene()

    def test_blender_53_api_and_registration(self):
        self.assertEqual(bpy.app.version[:2], (5, 3))
        for operator in (
            "bcry.abnormals",
            "bcry.assign_abnormal_group",
            "bcry.select_abnormal_group",
            "bcry.flow_paint",
            "bcry.flow_paint_full",
            "bcry.flow_paint_options",
            "bcry.create_decal",
            "bcry.geom_decal",
            "bcry.super_array",
        ):
            namespace, name = operator.split(".")
            self.assertTrue(hasattr(getattr(bpy.ops, namespace), name), operator)

    def test_abnormals_channels_legacy_and_overlay_properties(self):
        obj = make_mesh("Abnormals")
        obj.data.polygons[0].select = True
        for channel in ("VERTEX_COLOR", "VERTEX_ILLUMINATION", "VERTEX_ALPHA", "UV"):
            with self.subTest(channel=channel):
                bpy.ops.bcry.abnormals(
                    group_type="1",
                    save_to=channel,
                    load_from="NONE",
                    save_auto=False,
                    load_auto=False,
                    save_uv_channel=4,
                )
        attr = obj.data.color_attributes.get("Abnormals")
        self.assertIsNotNone(attr)
        self.assertEqual(attr.domain, "CORNER")
        self.assertEqual(attr.data_type, "BYTE_COLOR")
        self.assertIn("VertexIllumination", obj.data.color_attributes)
        self.assertIn("Alpha", obj.data.color_attributes)
        self.assertGreaterEqual(len(obj.data.uv_layers), 4)

        bpy.ops.bcry.assign_abnormal_group(group_type="1")
        self.assertTrue(obj.data.color_attributes.active_color.name == "Abnormals")

    def test_flow_paint_layer_lookup_reuses_layers(self):
        fresh = make_mesh("FlowLayerNew")
        created = _get_flow_layer(fresh.data)
        self.assertEqual(created.name, "Col")
        self.assertEqual(created.domain, "CORNER")
        self.assertEqual(created.data_type, "BYTE_COLOR")
        self.assertEqual(fresh.data.color_attributes.active_color.name, created.name)

        float_mesh = make_mesh("FlowLayerFloat").data
        float_layer = float_mesh.color_attributes.new(
            name="Col", type="FLOAT_COLOR", domain="CORNER"
        )
        reused = _get_flow_layer(float_mesh)
        self.assertEqual(reused.name, float_layer.name)
        self.assertEqual(reused.data_type, "FLOAT_COLOR")
        self.assertEqual([item.name for item in float_mesh.color_attributes], ["Col"])

        point_mesh = make_mesh("FlowLayerPoint").data
        point_layer = point_mesh.color_attributes.new(
            name="Col", type="BYTE_COLOR", domain="POINT"
        )
        first = _get_flow_layer(point_mesh)
        second = _get_flow_layer(point_mesh)
        self.assertEqual(first.name, "Col_CORNER")
        self.assertEqual(first.domain, "CORNER")
        self.assertEqual(first.name, second.name)
        self.assertEqual(
            [item.name for item in point_mesh.color_attributes],
            ["Col", "Col_CORNER"],
        )
        self.assertEqual(point_mesh.color_attributes["Col"].domain, "POINT")
        self.assertEqual(
            point_mesh.color_attributes["Col"].data_type, point_layer.data_type
        )

    def test_flow_paint_legacy_output_and_full_painting(self):
        obj = make_mesh("FlowPaint")
        mesh = obj.data
        mesh.calc_tangents()
        attr = mesh.color_attributes.new(name="Col", type="BYTE_COLOR", domain="CORNER")
        mesh.calc_tangents()
        painter = SimpleNamespace(
            obj=obj,
            color_layer_name="Col",
            brush_size=5.0,
            brush_strength=1.0,
            falloff="CONSTANT",
            legacy_mode=True,
            tangents_ready=True,
        )
        hit = mesh.vertices[0].co.copy()
        direction = mesh.vertices[1].co - mesh.vertices[0].co
        BCRY_OT_flow_paint_full._paint_direction(painter, None, hit, direction)
        painted = [tuple(item.color) for item in attr.data]
        self.assertTrue(any(color[0] != 1.0 or color[1] != 1.0 for color in painted))
        self.assertTrue(
            all(
                math_isclose(color[2], 0.5)
                for color in painted
                if color[0] != 1.0 or color[1] != 1.0
            )
        )
        self.assertTrue(all(math_isclose(color[3], 1.0) for color in painted))
        mesh.free_tangents()

    def test_geom_decal_uv_and_legacy_wrapper(self):
        target = make_mesh("Target")
        target.data.materials.append(bpy.data.materials.new("DecalMaterial"))
        projector = make_mesh("Projector", kind="cube")
        projector.location = (0.0, 0.0, 0.0)
        target.select_set(True)
        projector.select_set(True)
        bpy.context.view_layer.objects.active = projector

        bpy.ops.bcry.geom_decal(
            projection_anglecutoff=90.0,
            mesh_push=0.0,
            mesh_matid=1,
            uv_reproject=True,
            uv_tiling=(2.0, 3.0),
            uv_offset=(0.25, 0.5),
            output_name="GeomDecalTest",
        )
        output = bpy.context.active_object
        self.assertIsNotNone(output)
        self.assertGreater(len(output.data.vertices), 0)
        self.assertGreater(len(output.data.uv_layers.active.data), 0)

    def test_geom_decal_uv_rotation_asymmetric_tiling_offset(self):
        bpy.ops.mesh.primitive_plane_add(size=4.0)
        target = bpy.context.active_object
        target.name = "Target"
        target.data.uv_layers.new(name="UVMap")
        projector = make_mesh("Projector", kind="cube")
        angle = math.radians(90.0)
        projector.rotation_euler = (0.0, 0.0, angle)
        projector.location = (0.0, 0.0, 0.0)
        projection_size = (2.0, 4.0, 1.0)
        target.select_set(True)
        projector.select_set(True)
        bpy.context.view_layer.objects.active = projector

        bpy.ops.bcry.geom_decal(
            projection_anglecutoff=90.0,
            mesh_push=0.0,
            mesh_matid=1,
            uv_reproject=True,
            uv_tiling=(2.0, 3.0),
            uv_offset=(0.25, 0.5),
            use_projection_size=True,
            projection_size=projection_size,
            output_name="RotatedDecal",
        )
        output = bpy.context.active_object
        mesh = output.data
        self.assertGreater(len(mesh.polygons), 0)

        # The temporary projector is a unit cube placed with the operator size.
        projector_matrix = Matrix.LocRotScale(
            Vector((0.0, 0.0, 0.0)),
            Euler((0.0, 0.0, angle)),
            Vector(projection_size),
        )
        projector_inv = projector_matrix.inverted()
        uv_layer = mesh.uv_layers.active
        us = []
        vs = []
        for poly in mesh.polygons:
            for loop_index in poly.loop_indices:
                vertex = mesh.vertices[mesh.loops[loop_index].vertex_index]
                local = projector_inv @ (output.matrix_world @ vertex.co)
                self.assertAlmostEqual(
                    uv_layer.data[loop_index].uv[0],
                    (local.x + 0.5) * 2.0 + 0.25,
                    places=4,
                )
                self.assertAlmostEqual(
                    uv_layer.data[loop_index].uv[1],
                    (local.y + 0.5) * 3.0 + 0.5,
                    places=4,
                )
                us.append(uv_layer.data[loop_index].uv[0])
                vs.append(uv_layer.data[loop_index].uv[1])
        # Rotation swaps the axes, so U spans the Y size and V spans the X size.
        self.assertAlmostEqual(max(us) - min(us), 2.0, places=3)
        self.assertAlmostEqual(max(vs) - min(vs), 3.0, places=3)
        self.assertAlmostEqual(min(us), 0.25, places=3)
        self.assertAlmostEqual(min(vs), 0.5, places=3)

    def test_cryengine_player_sdk_import(self):
        root = REPO_ROOT / "examples" / "Player SDK"
        cdf = root / "player_sdk.cdf"
        if not cdf.is_file():
            self.skipTest("Player SDK sample not found")
        clear_scene()
        result = bpy.ops.bcry.import_cryengine_asset(
            filepath=str(cdf),
            asset_root=str(root),
        )
        self.assertEqual(result, {"FINISHED"})

    def test_bcry_export_dae_and_mtl(self):
        from io_bcry_exporter.exporter.dae_geometry import save

        clear_scene()
        root_collection = bpy.data.collections.new("cry_export_nodes")
        bpy.context.scene.collection.children.link(root_collection)
        group = bpy.data.collections.new("X.cgf")
        root_collection.children.link(group)
        obj = make_mesh("X")
        group.objects.link(obj)
        for collection in list(obj.users_collection):
            if collection != group:
                collection.objects.unlink(obj)
        obj.data.materials.append(bpy.data.materials.new("X"))

        with tempfile.TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "X.dae"
            config = SimpleNamespace(
                filepath=str(target),
                apply_modifiers=True,
                merge_all_nodes=False,
                export_selected_nodes=False,
                custom_normals=True,
                use_f32_vertex_format=False,
                eight_weights_per_vertex=False,
                vcloth_pre_process=False,
                fix_weights=False,
                export_for_lumberyard=False,
                legacy_rc=False,
                make_layer=False,
                make_chrparams=False,
                make_cdf=False,
                convert_textures=False,
                generate_materials=True,
                include_material_textures=False,
                save_dae=True,
                disable_rc=True,
                save_tiffs=False,
                run_in_profiler=False,
                is_animation_process=False,
                bcry_version="test",
                rc_path="",
                texture_rc_path="",
                game_dir=temp_dir,
            )
            save(config)
            self.assertTrue(target.is_file())
            self.assertGreater(target.stat().st_size, 0)
            self.assertTrue((Path(temp_dir) / "X.mtl").is_file())

    def test_super_array_random_multi_pool_reproducible(self):
        source_a = make_mesh("PoolA", kind="cube")
        source_a.scale = (0.5, 0.5, 0.5)
        source_a.data.materials.append(bpy.data.materials.new("A"))
        source_b = make_mesh("PoolB", kind="cube")
        source_b.location = (3.0, 0.0, 0.0)
        source_b.data.materials.append(bpy.data.materials.new("B"))
        source_a.select_set(True)
        source_b.select_set(True)
        bpy.context.view_layer.objects.active = source_a
        kwargs = {
            "copy_type": "COUNT",
            "copy_count": 12,
            "spacing_type": "PIVOT",
            "spacing_pivot": 1.0,
            "master_seed": 7,
            "pool_seed": 9,
            "random_rotation_min": (0.0, 0.0, 0.0),
            "random_rotation_max": (45.0, 45.0, 45.0),
            "random_rotation_seed": 42,
            "random_scale_min": (0.8, 0.8, 0.8),
            "random_scale_max": (1.2, 1.2, 1.2),
            "random_scale_seed": 42,
            "random_offset_min": (0.0, 0.0, 0.0),
            "random_offset_max": (0.2, 0.2, 0.2),
            "random_offset_seed": 42,
            "random_flip_x": True,
            "random_flip_seed": 42,
        }
        bpy.ops.bcry.super_array(output_name="Random1", **kwargs)
        output1 = bpy.context.active_object
        vertices1 = [tuple(vertex.co) for vertex in output1.data.vertices]
        self.assertTrue(vertices1)
        self.assertTrue(output1.data.uv_layers.active)
        self.assertEqual(len(output1.data.materials), 2)

        clear_scene()
        source_a = make_mesh("PoolA", kind="cube")
        source_a.scale = (0.5, 0.5, 0.5)
        source_a.data.materials.append(bpy.data.materials.new("A"))
        source_b = make_mesh("PoolB", kind="cube")
        source_b.location = (3.0, 0.0, 0.0)
        source_b.data.materials.append(bpy.data.materials.new("B"))
        source_a.select_set(True)
        source_b.select_set(True)
        bpy.context.view_layer.objects.active = source_a
        bpy.ops.bcry.super_array(output_name="Random2", **kwargs)
        output2 = bpy.context.active_object
        vertices2 = [tuple(vertex.co) for vertex in output2.data.vertices]
        self.assertEqual(vertices1, vertices2)


def math_isclose(a, b, tolerance=0.03):
    return abs(a - b) <= tolerance


def main():
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(MaxPluginToolsTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        sys.exit(1)


if __name__ == "__main__":
    main()
