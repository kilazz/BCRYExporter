"""Blender 5.2 + CryEngine RC round-trip regression test.

Run:
    blender -b --factory-startup --python tests/blender_cryengine_rc.py
"""

from __future__ import annotations

import os
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[1]
RC_CANDIDATES = [
    Path(r"E:\_BlackBox\CE_Test\C3_37_Edit\Bin64\rc\rc.exe"),
    Path(
        r"F:\Applications\CRYENGINE Launcher\Engines\crytek\cryengine-57-lts\5.7.1\Tools\rc\rc.exe"
    ),
]
RC_PATH = Path(os.environ.get("BCRY_RC_PATH") or "")
if not RC_PATH.is_file():
    RC_PATH = next(
        (path for path in RC_CANDIDATES if path.is_file()), RC_CANDIDATES[-1]
    )
C3_ASSET = Path(
    os.environ.get(
        "BCRY_C3_ASSET",
        r"E:\_BlackBox\CE_Test\C3_37_Edit\C3\Objects\characters\human\us\cell\attachments\back_proxy.cgf",
    )
)
C3_CGA = Path(
    os.environ.get(
        "BCRY_C3_CGA",
        r"E:\_BlackBox\CE_Test\C3_37_Edit\C3\Objects\props\interactiveobjects\doors\door_a_wood_lod1.cga",
    )
)
C3_SKIN = Path(
    os.environ.get(
        "BCRY_C3_SKIN",
        r"E:\_BlackBox\CE_Test\C3_37_Edit\C3\Objects\weapons\us\bow\arrows_explosive_tp_LOD1.skin",
    )
)
C3_CDF = Path(
    os.environ.get(
        "BCRY_C3_CDF",
        r"E:\_BlackBox\CE_Test\C3_37_Edit\C3\Objects\characters\human\us\nanosuit_v2\nanosuit_v2.cdf",
    )
)
C3_SKELETON = Path(
    os.environ.get(
        "BCRY_C3_SKELETON",
        r"E:\_BlackBox\CE_Test\C3_37_Edit\C3\Objects\characters\human\generic\skeleton_player_generic.chr",
    )
)
sys.path.insert(0, str(REPO_ROOT))

import bpy

import io_bcry_exporter

io_bcry_exporter.register()

from io_bcry_exporter.exporter.dae_animation import save as save_animation
from io_bcry_exporter.exporter.dae_geometry import save
from io_bcry_exporter.exporter.rc_inspect import inspect_rc_output
from io_bcry_exporter.importer.chunk_reader import parse_chunks
from io_bcry_exporter.importer.cryengine_import import import_cgf


def _mesh_tangent_bases(cgf_path):
    """Return decoded (tangent, bitangent, normal) bases from a CGF.

    The exporter writes no TANGENT/BINORMAL semantics into the DAE; the
    RC builds the tangent space itself (MeshCompiler
    ``CTangentSpaceCalculation``) and stores ``SMeshTangents`` records:
    two ``Vec4sf`` (4 x int16) per vertex -- tangent and bitangent packed
    as signed normals (value / 32767), the w component carrying the
    handedness sign (+1 / -1). The normal stream (type 1, float3) gives
    the matching normal. The basis must be orthonormal.
    """
    chunk_file = parse_chunks(str(cgf_path))
    for entry in chunk_file.entries(0x1000):
        if entry.version not in (0x0800, 0x0801):
            continue
        values = struct.unpack_from(entry.endian + "7i16i", entry.data)
        vertex_count = values[2]
        stream_ids = values[7:23]
        tangent_chunk_id = stream_ids[6]  # CGF_STREAM_TANGENTS
        normals_chunk_id = stream_ids[1]
        if tangent_chunk_id <= 0 or normals_chunk_id <= 0:
            continue
        streams_ = {item.chunk_id: item for item in chunk_file.entries(0x1016)}

        def read_stream(chunk_id, streams_by_id=streams_):
            stream_entry = streams_by_id[chunk_id]
            payload, endian = stream_entry.data, stream_entry.endian
            _kind, _type, count, element_size, _a, _b = struct.unpack_from(
                endian + "6i", payload
            )
            return (
                payload[24:],
                endian,
                count,
                element_size,
            )

        tangent_data, tangent_endian, tangent_count, tangent_size = read_stream(
            tangent_chunk_id
        )
        normals_data, normals_endian, normals_count, normals_size = read_stream(
            normals_chunk_id
        )
        if (
            tangent_count != vertex_count
            or tangent_size != 16
            or normals_count != vertex_count
            or normals_size != 12
        ):
            raise AssertionError(
                f"tangent stream mismatch: {tangent_count}x{tangent_size}, "
                f"normals {normals_count}x{normals_size}, vertices {vertex_count}"
            )
        bases = []
        for index in range(vertex_count):
            packed = struct.unpack_from(
                tangent_endian + "8h", tangent_data, index * tangent_size
            )
            tangent = tuple(value / 32767.0 for value in packed[:3])
            bitangent = tuple(value / 32767.0 for value in packed[4:7])
            handedness = packed[3]
            normal = struct.unpack_from(
                normals_endian + "3f", normals_data, index * normals_size
            )
            bases.append((tangent, bitangent, normal, handedness))
        return bases
    raise AssertionError(f"No tangent stream found in {cgf_path}")


def _assert_orthonormal_tangent_basis(test_case, bases):
    def length(vector):
        return sum(component * component for component in vector) ** 0.5

    def dot(left, right):
        return sum(a * b for a, b in zip(left, right))

    def cross(left, right):
        return (
            left[1] * right[2] - left[2] * right[1],
            left[2] * right[0] - left[0] * right[2],
            left[0] * right[1] - left[1] * right[0],
        )

    test_case.assertTrue(bases, "no tangent bases decoded")
    for tangent, bitangent, normal, handedness in bases:
        test_case.assertAlmostEqual(length(tangent), 1.0, delta=0.01)
        test_case.assertAlmostEqual(length(bitangent), 1.0, delta=0.01)
        test_case.assertAlmostEqual(length(normal), 1.0, delta=0.01)
        test_case.assertAlmostEqual(dot(tangent, bitangent), 0.0, delta=0.01)
        test_case.assertAlmostEqual(dot(tangent, normal), 0.0, delta=0.01)
        test_case.assertAlmostEqual(dot(bitangent, normal), 0.0, delta=0.01)
        test_case.assertIn(handedness, (32767, -32767))
        sign = 1.0 if handedness > 0 else -1.0
        expected = tuple(sign * value for value in cross(tangent, bitangent))
        for actual, wanted in zip(normal, expected):
            test_case.assertAlmostEqual(actual, wanted, delta=0.01)


class CryEngineRCTests(unittest.TestCase):
    @unittest.skipUnless(RC_PATH.is_file(), "CryEngine RC not available")
    def test_dae_to_rc_cgf(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            output = root / "output"
            source.mkdir()
            output.mkdir()
            for obj in list(bpy.data.objects):
                bpy.data.objects.remove(obj, do_unlink=True)

            export_collection = bpy.data.collections.new("cry_export_nodes")
            bpy.context.scene.collection.children.link(export_collection)
            group = bpy.data.collections.new("X.cgf")
            export_collection.children.link(group)
            bpy.ops.mesh.primitive_cube_add(size=1.0)
            mesh_object = bpy.context.active_object
            mesh_object.name = "X"
            group.objects.link(mesh_object)
            for collection in list(mesh_object.users_collection):
                if collection != group:
                    collection.objects.unlink(mesh_object)
            mesh_object.data.materials.append(bpy.data.materials.new("X"))

            bpy.ops.mesh.primitive_cube_add(size=0.5)
            lod_object = bpy.context.active_object
            lod_object.name = "X_LOD1"
            group.objects.link(lod_object)
            for collection in list(lod_object.users_collection):
                if collection != group:
                    collection.objects.unlink(lod_object)
            lod_object.data.materials.append(bpy.data.materials.new("X"))

            dae = source / "X.dae"
            config = SimpleNamespace(
                filepath=str(dae),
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
                rc_path=str(RC_PATH),
                texture_rc_path="",
                game_dir=str(output),
            )
            save(config)
            self.assertTrue(dae.is_file())

            result = subprocess.run(
                [
                    str(RC_PATH),
                    "X.dae",
                    f"/targetroot={output}",
                    f"/sourceroot={source}",
                    "/platform=pc",
                    "/refresh",
                ],
                cwd=source,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue((output / "X.cgf").is_file())

            # CryEngine only reads a LOD from a `$lod` node name.
            nodes = inspect_rc_output(str(output / "X.cgf"))["nodes"]
            self.assertIn("X", nodes)
            self.assertIn("$lod1_X", nodes)

            # The exporter writes no tangent semantics; RC recomputes the
            # tangent basis (MeshCompiler) and stores it as a TANGENTS
            # stream (type 6). Bases must be orthonormal (B26).
            _assert_orthonormal_tangent_basis(
                self, _mesh_tangent_bases(output / "X.cgf")
            )

            # Import keeps the LOD as an editable `X_LOD1` object.
            imported = import_cgf(str(output / "X.cgf"))
            imported_names = {obj.name.split(".")[0] for obj in imported}
            self.assertIn("X_LOD1", imported_names)
            for obj in list(imported):
                bpy.data.objects.remove(obj, do_unlink=True)

            bpy.data.objects.remove(lod_object, do_unlink=True)
            bpy.data.collections.remove(group)
            bpy.data.collections.remove(export_collection)
            bpy.data.objects.remove(mesh_object, do_unlink=True)

    @unittest.skipUnless(RC_PATH.is_file(), "CryEngine RC not available")
    def test_generated_mtl_compiles_with_rc(self):
        # The generated .mtl (Illum shader, GenMask/StringGenMask,
        # PublicParams) must compile with a real RC run together with
        # the DAE (G14). RC only reads the material when the file sits
        # next to the DAE; the compiled output is the proof.
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            output = root / "output"
            source.mkdir()
            output.mkdir()
            for obj in list(bpy.data.objects):
                bpy.data.objects.remove(obj, do_unlink=True)

            export_collection = bpy.data.collections.new("cry_export_nodes")
            bpy.context.scene.collection.children.link(export_collection)
            group = bpy.data.collections.new("Y.cgf")
            export_collection.children.link(group)
            bpy.ops.mesh.primitive_cube_add(size=1.0)
            mesh_object = bpy.context.active_object
            mesh_object.name = "Y"
            group.objects.link(mesh_object)
            for collection in list(mesh_object.users_collection):
                if collection != group:
                    collection.objects.unlink(mesh_object)

            material = bpy.data.materials.new("Y__1__Body__physDefault")
            material.use_nodes = True
            bsdf = next(
                node
                for node in material.node_tree.nodes
                if node.type == "BSDF_PRINCIPLED"
            )
            bsdf.inputs["Base Color"].default_value = (1.0, 0.0, 0.0, 1.0)
            bsdf.inputs["Roughness"].default_value = 0.25
            mesh_object.data.materials.append(material)

            dae = source / "Y.dae"
            config = SimpleNamespace(
                filepath=str(dae),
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
                rc_path=str(RC_PATH),
                texture_rc_path="",
                game_dir=str(output),
            )
            save(config)
            self.assertTrue((source / "Y.mtl").is_file())
            self.assertTrue(dae.is_file())

            result = subprocess.run(
                [
                    str(RC_PATH),
                    "Y.dae",
                    f"/targetroot={output}",
                    f"/sourceroot={source}",
                    "/platform=pc",
                    "/refresh",
                ],
                cwd=source,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue((output / "Y.cgf").is_file())

            bpy.data.objects.remove(mesh_object, do_unlink=True)
            bpy.data.collections.remove(group)
            bpy.data.collections.remove(export_collection)

    @unittest.skipUnless(RC_PATH.is_file(), "CryEngine RC not available")
    def test_anm_node_compiles_to_animation_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            for obj in list(bpy.data.objects):
                bpy.data.objects.remove(obj, do_unlink=True)
            for collection in list(bpy.data.collections):
                bpy.data.collections.remove(collection)

            export_collection = bpy.data.collections.new("cry_export_nodes")
            bpy.context.scene.collection.children.link(export_collection)
            cga_group = bpy.data.collections.new("Props.cga")
            anm_group = bpy.data.collections.new("Props_Walk.anm")
            export_collection.children.link(cga_group)
            export_collection.children.link(anm_group)

            bpy.ops.mesh.primitive_cube_add(size=1.0)
            mesh_object = bpy.context.active_object
            mesh_object.name = "Blade"
            cga_group.objects.link(mesh_object)
            anm_group.objects.link(mesh_object)
            for collection in list(mesh_object.users_collection):
                if collection not in (cga_group, anm_group):
                    collection.objects.unlink(mesh_object)
            mesh_object.data.materials.append(bpy.data.materials.new("Blade"))

            scene = bpy.context.scene
            scene.frame_start = 1
            scene.frame_end = 13
            mesh_object.location = (0.0, 0.0, 0.0)
            mesh_object.keyframe_insert("location", frame=1)
            mesh_object.location = (1.0, 0.0, 0.5)
            mesh_object.keyframe_insert("location", frame=13)
            scene.frame_set(1)

            dae = root / "Props.dae"
            config = SimpleNamespace(
                filepath=str(dae),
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
                disable_rc=False,
                save_tiffs=False,
                run_in_profiler=False,
                is_animation_process=False,
                bcry_version="test",
                rc_path=str(RC_PATH),
                texture_rc_path="",
                game_dir=str(root),
            )
            save(config)

            produced = {path.name.casefold() for path in root.iterdir()}
            self.assertIn("props.cga", produced)
            self.assertIn("props_props_walk.anm", produced)
            self.assertGreater((root / "Props_Props_Walk.anm").stat().st_size, 0)

            # Leave the scene clean for the tests that follow.
            for group in (anm_group, cga_group, export_collection):
                bpy.data.collections.remove(group)
            bpy.ops.object.select_all(action="DESELECT")
            bpy.data.objects.remove(mesh_object, do_unlink=True)

    @unittest.skipUnless(RC_PATH.is_file(), "CryEngine RC not available")
    def test_animated_cga_keeps_its_clip(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            for obj in list(bpy.data.objects):
                bpy.data.objects.remove(obj, do_unlink=True)
            for collection in list(bpy.data.collections):
                bpy.data.collections.remove(collection)

            export_collection = bpy.data.collections.new("cry_export_nodes")
            bpy.context.scene.collection.children.link(export_collection)
            group = bpy.data.collections.new("Fan.cga")
            export_collection.children.link(group)

            bpy.ops.mesh.primitive_cube_add(size=1.0)
            mesh_object = bpy.context.active_object
            mesh_object.name = "FanBlade"
            group.objects.link(mesh_object)
            for collection in list(mesh_object.users_collection):
                if collection != group:
                    collection.objects.unlink(mesh_object)
            mesh_object.data.materials.append(bpy.data.materials.new("FanBlade"))

            scene = bpy.context.scene
            scene.render.fps = 24
            scene.render.fps_base = 1.0
            scene.frame_start = 1
            scene.frame_end = 13
            mesh_object.rotation_euler = (0.0, 0.0, 0.0)
            mesh_object.keyframe_insert("rotation_euler", frame=1)
            mesh_object.rotation_euler = (0.0, 0.0, 1.5)
            mesh_object.keyframe_insert("rotation_euler", frame=13)
            scene.frame_set(1)

            config = SimpleNamespace(
                filepath=str(root / "Fan.dae"),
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
                generate_materials=False,
                include_material_textures=False,
                save_dae=True,
                disable_rc=False,
                save_tiffs=False,
                run_in_profiler=False,
                is_animation_process=False,
                bcry_version="test",
                rc_path=str(RC_PATH),
                texture_rc_path="",
                game_dir=str(root),
            )
            save(config)

            from io_bcry_exporter.exporter.rc_inspect import inspect_rc_output

            chunks = inspect_rc_output(str(root / "fan.cga"))["chunks"]
            self.assertIn("Controller", chunks)
            self.assertIn("Timing", chunks)

            # RC samples at a fixed 30 fps, so frames 1..13 stay 13 samples
            # even when the scene runs at 24 fps.
            import struct

            from io_bcry_exporter.importer import chunk_reader

            parsed = chunk_reader.parse_chunks(root / "fan.cga")
            timing = next(
                entries[0].data
                for chunk_type, entries in parsed.chunks.items()
                if chunk_reader.chunk_type_name(chunk_type) == "Timing"
            )
            samples = struct.unpack_from("<i", timing, 0)[0]
            samples_per_second = struct.unpack_from("<f", timing, 4)[0]
            self.assertEqual(samples, 13)
            self.assertAlmostEqual(samples_per_second, 30.0, places=4)

            for group_to_remove in (group, export_collection):
                bpy.data.collections.remove(group_to_remove)
            bpy.data.objects.remove(mesh_object, do_unlink=True)

    @unittest.skipUnless(RC_PATH.is_file(), "CryEngine RC not available")
    def test_chr_node_compiles_a_skeleton(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            for obj in list(bpy.data.objects):
                bpy.data.objects.remove(obj, do_unlink=True)
            for collection in list(bpy.data.collections):
                bpy.data.collections.remove(collection)

            export_collection = bpy.data.collections.new("cry_export_nodes")
            bpy.context.scene.collection.children.link(export_collection)
            group = bpy.data.collections.new("Hero.chr")
            export_collection.children.link(group)

            armature_data = bpy.data.armatures.new("HeroRig")
            armature = bpy.data.objects.new("HeroRig", armature_data)
            bpy.context.scene.collection.objects.link(armature)
            group.objects.link(armature)
            bpy.context.view_layer.objects.active = armature
            bpy.ops.object.mode_set(mode="EDIT")
            pelvis = armature_data.edit_bones.new("Bip01 Pelvis")
            pelvis.head = (0.0, 0.0, 0.0)
            pelvis.tail = (0.0, 0.0, 0.3)
            spine = armature_data.edit_bones.new("Bip01 Spine")
            spine.head = (0.0, 0.0, 0.3)
            spine.tail = (0.0, 0.0, 0.6)
            spine.parent = pelvis
            bpy.ops.object.mode_set(mode="OBJECT")

            bpy.ops.mesh.primitive_cube_add(size=0.5, location=(0.0, 0.0, 0.3))
            mesh_object = bpy.context.active_object
            mesh_object.name = "HeroBody"
            group.objects.link(mesh_object)
            for collection in list(mesh_object.users_collection):
                if collection != group:
                    collection.objects.unlink(mesh_object)
            mesh_object.data.materials.append(bpy.data.materials.new("HeroBody"))
            mesh_object.vertex_groups.new(name="Bip01 Pelvis")
            mesh_object.vertex_groups["Bip01 Pelvis"].add(
                list(range(len(mesh_object.data.vertices))), 1.0, "REPLACE"
            )
            mesh_object.parent = armature
            modifier = mesh_object.modifiers.new(name="Armature", type="ARMATURE")
            modifier.object = armature

            config = SimpleNamespace(
                filepath=str(root / "Hero.dae"),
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
                disable_rc=False,
                save_tiffs=False,
                run_in_profiler=False,
                is_animation_process=False,
                bcry_version="test",
                rc_path=str(RC_PATH),
                texture_rc_path="",
                game_dir=str(root),
            )
            save(config)

            compiled = next(
                path
                for path in root.iterdir()
                if path.suffix.casefold() == ".chr" and path.is_file()
            )
            summary = inspect_rc_output(str(compiled))
            # A real .chr carries the compiled bone chunk: 2 bones here.
            self.assertGreaterEqual(summary["bones"], 2)
            self.assertTrue(compiled.is_file())

            for group_to_remove in (group, export_collection):
                bpy.data.collections.remove(group_to_remove)
            bpy.data.objects.remove(mesh_object, do_unlink=True)
            bpy.data.objects.remove(armature, do_unlink=True)

    @unittest.skipUnless(RC_PATH.is_file(), "CryEngine RC not available")
    def test_chr_shape_keys_compile_to_morph_targets(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            for obj in list(bpy.data.objects):
                bpy.data.objects.remove(obj, do_unlink=True)
            for collection in list(bpy.data.collections):
                bpy.data.collections.remove(collection)

            export_collection = bpy.data.collections.new("cry_export_nodes")
            bpy.context.scene.collection.children.link(export_collection)
            group = bpy.data.collections.new("Hero.chr")
            export_collection.children.link(group)

            armature_data = bpy.data.armatures.new("HeroRig")
            armature = bpy.data.objects.new("HeroRig", armature_data)
            bpy.context.scene.collection.objects.link(armature)
            group.objects.link(armature)
            bpy.context.view_layer.objects.active = armature
            bpy.ops.object.mode_set(mode="EDIT")
            pelvis = armature_data.edit_bones.new("Bip01 Pelvis")
            pelvis.head = (0.0, 0.0, 0.0)
            pelvis.tail = (0.0, 0.0, 0.3)
            spine = armature_data.edit_bones.new("Bip01 Spine")
            spine.head = (0.0, 0.0, 0.3)
            spine.tail = (0.0, 0.0, 0.6)
            spine.parent = pelvis
            bpy.ops.object.mode_set(mode="OBJECT")

            bpy.ops.mesh.primitive_cube_add(size=0.5, location=(0.0, 0.0, 0.3))
            mesh_object = bpy.context.active_object
            mesh_object.name = "HeroBody"
            group.objects.link(mesh_object)
            for collection in list(mesh_object.users_collection):
                if collection != group:
                    collection.objects.unlink(mesh_object)
            mesh_object.data.materials.append(bpy.data.materials.new("HeroBody"))
            mesh_object.vertex_groups.new(name="Bip01 Pelvis")
            mesh_object.vertex_groups["Bip01 Pelvis"].add(
                list(range(len(mesh_object.data.vertices))), 1.0, "REPLACE"
            )
            mesh_object.parent = armature
            modifier = mesh_object.modifiers.new(name="Armature", type="ARMATURE")
            modifier.object = armature

            # One moved vertex is enough: RC diffs target positions
            # against the base and keeps only the changed vertices.
            mesh_object.shape_key_add(name="Basis", from_mix=False)
            smile = mesh_object.shape_key_add(name="Smile", from_mix=False)
            smile.data[0].co.x += 0.25
            smile.value = 1.0

            config = SimpleNamespace(
                filepath=str(root / "Hero.dae"),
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
                disable_rc=False,
                save_tiffs=False,
                run_in_profiler=False,
                is_animation_process=False,
                bcry_version="test",
                rc_path=str(RC_PATH),
                texture_rc_path="",
                game_dir=str(root),
            )
            save(config)

            compiled = next(
                path
                for path in root.iterdir()
                if path.suffix.casefold() == ".chr" and path.is_file()
            )
            summary = inspect_rc_output(str(compiled))
            self.assertGreaterEqual(summary["bones"], 2)
            self.assertTrue(compiled.is_file())
            self.assertIn("CompiledMorphTargets", summary["chunks"])

            for group_to_remove in (group, export_collection):
                bpy.data.collections.remove(group_to_remove)
            bpy.data.objects.remove(mesh_object, do_unlink=True)
            bpy.data.objects.remove(armature, do_unlink=True)

    @unittest.skipUnless(RC_PATH.is_file(), "CryEngine RC not available")
    def test_object_udp_properties_reach_the_cgf_node(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            output = root / "output"
            source.mkdir()
            output.mkdir()
            for obj in list(bpy.data.objects):
                bpy.data.objects.remove(obj, do_unlink=True)
            for collection in list(bpy.data.collections):
                bpy.data.collections.remove(collection)

            export_collection = bpy.data.collections.new("cry_export_nodes")
            bpy.context.scene.collection.children.link(export_collection)
            group = bpy.data.collections.new("Props.cgf")
            export_collection.children.link(group)

            bpy.ops.mesh.primitive_cube_add(size=1.0)
            mesh_object = bpy.context.active_object
            mesh_object.name = "Props"
            group.objects.link(mesh_object)
            for collection in list(mesh_object.users_collection):
                if collection != group:
                    collection.objects.unlink(mesh_object)
            mesh_object.data.materials.append(bpy.data.materials.new("Props"))
            # Registered UDP keys: a boolean flag, a number and the
            # physics-proxy marker the engine reads for static objects.
            mesh_object["entity"] = True
            mesh_object["mass"] = 12.5
            mesh_object["notaprim"] = True
            mesh_object["consrtaint_maxang"] = 45.0

            dae = source / "Props.dae"
            config = SimpleNamespace(
                filepath=str(dae),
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
                rc_path=str(RC_PATH),
                texture_rc_path="",
                game_dir=str(output),
            )
            save(config)
            self.assertTrue(dae.is_file())
            dae_text = dae.read_text(encoding="utf-8")
            self.assertIn("entity=1", dae_text)
            self.assertIn("notaprim=1", dae_text)
            self.assertIn("constraint_maxang", dae_text)

            result = subprocess.run(
                [
                    str(RC_PATH),
                    "Props.dae",
                    f"/targetroot={output}",
                    f"/sourceroot={source}",
                    "/platform=pc",
                    "/refresh",
                ],
                cwd=source,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue((output / "Props.cgf").is_file())

            # RC stores the node user properties in the CGF node chunk
            # (a length-prefixed string after the fixed header).
            import struct

            from io_bcry_exporter.importer import chunk_reader

            parsed = chunk_reader.parse_chunks(output / "Props.cgf")
            node_texts = []
            for chunk_type, entries in parsed.chunks.items():
                if chunk_reader.chunk_type_name(chunk_type) != "Node":
                    continue
                for entry in entries:
                    if len(entry.data) < 204:
                        continue
                    length = struct.unpack_from(entry.endian + "i", entry.data, 200)[0]
                    if length <= 0 or 204 + length > len(entry.data):
                        continue
                    node_texts.append(
                        entry.data[204 : 204 + length].decode("utf-8", errors="replace")
                    )
            joined = "\n".join(node_texts)
            self.assertIn("entity=1", joined)
            self.assertIn("notaprim=1", joined)
            self.assertIn("mass=12.5", joined)

            for group_to_remove in (group, export_collection):
                bpy.data.collections.remove(group_to_remove)
            bpy.data.objects.remove(mesh_object, do_unlink=True)

    @unittest.skipUnless(RC_PATH.is_file(), "CryEngine RC not available")
    def test_convert_tif_produces_dds_with_real_rc(self):
        from io_bcry_exporter.engine.compiler import RCInstance

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)

            # A generated image with real pixels: it carries its pixels
            # (a bare load() copy may be dataless until reloaded) and a
            # PNG path, so convert_tif saves a temp TIFF for the RC.
            png_path = root / "albedo.png"
            image = bpy.data.images.new("rc_tif_test_albedo.png", 4, 4, alpha=True)
            image.pixels[:] = [0.8, 0.4, 0.2, 1.0] * 16
            image.filepath_raw = str(png_path)
            image.file_format = "PNG"
            try:
                image.save()
                self.assertTrue(png_path.is_file())
                config = SimpleNamespace(texture_rc_path=str(RC_PATH), save_tiffs=False)
                RCInstance(config).convert_tif([image])
                dds_path = root / "albedo.dds"
                self.assertTrue(dds_path.is_file())
                dds_bytes = dds_path.read_bytes()
                self.assertGreater(len(dds_bytes), 0)
                self.assertEqual(dds_bytes[:4], b"DDS ")

                # A ready-made TIF goes to the RC directly (passthrough).
                tif_path = root / "direct.tif"
                direct_source = bpy.data.images.new("direct.tif", 4, 4, alpha=True)
                direct_source.pixels[:] = [0.2, 0.4, 0.8, 1.0] * 16
                direct_source.filepath_raw = str(tif_path)
                direct_source.file_format = "TIFF"
                try:
                    direct_source.save()
                    self.assertTrue(tif_path.is_file())
                    direct = bpy.data.images.load(str(tif_path))
                    try:
                        RCInstance(config).convert_tif([direct])
                    finally:
                        bpy.data.images.remove(direct)
                    direct_dds = root / "direct.dds"
                    self.assertTrue(direct_dds.is_file())
                    self.assertGreater(direct_dds.stat().st_size, 0)
                finally:
                    bpy.data.images.remove(direct_source)
            finally:
                bpy.data.images.remove(image)

    @unittest.skipUnless(RC_PATH.is_file(), "CryEngine RC not available")
    def test_icaf_node_compiles_to_intermediate_caf(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            for obj in list(bpy.data.objects):
                bpy.data.objects.remove(obj, do_unlink=True)
            for collection in list(bpy.data.collections):
                bpy.data.collections.remove(collection)

            export_collection = bpy.data.collections.new("cry_export_nodes")
            bpy.context.scene.collection.children.link(export_collection)
            group = bpy.data.collections.new("Walk.i_caf")
            export_collection.children.link(group)

            armature_data = bpy.data.armatures.new("WalkBip01")
            armature = bpy.data.objects.new("WalkBip01", armature_data)
            bpy.context.scene.collection.objects.link(armature)
            group.objects.link(armature)
            bpy.context.view_layer.objects.active = armature
            bpy.ops.object.mode_set(mode="EDIT")
            pelvis = armature_data.edit_bones.new("Bip01 Pelvis")
            pelvis.head = (0.0, 0.0, 0.0)
            pelvis.tail = (0.0, 0.0, 0.2)
            spine = armature_data.edit_bones.new("Bip01 Spine")
            spine.head = (0.0, 0.0, 0.2)
            spine.tail = (0.0, 0.0, 0.4)
            spine.parent = pelvis
            bpy.ops.object.mode_set(mode="OBJECT")

            scene = bpy.context.scene
            scene.frame_start = 1
            scene.frame_end = 11
            pose_bone = armature.pose.bones["Bip01 Spine"]
            pose_bone.rotation_mode = "XYZ"
            for frame, angle in ((1, 0.0), (11, 0.5)):
                scene.frame_set(frame)
                pose_bone.rotation_euler = (angle, 0.0, 0.0)
                pose_bone.keyframe_insert("rotation_euler", frame=frame)
            scene.frame_set(1)

            config = SimpleNamespace(
                filepath=str(root / "Walk.dae"),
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
                generate_materials=False,
                include_material_textures=False,
                save_dae=True,
                disable_rc=False,
                save_tiffs=False,
                run_in_profiler=False,
                is_animation_process=True,
                bcry_version="test",
                rc_path=str(RC_PATH),
                texture_rc_path="",
                game_dir=str(root),
            )
            save_animation(config)

            icaf = root / "Walk.i_caf"
            self.assertTrue(icaf.is_file())
            self.assertGreater(icaf.stat().st_size, 0)

            # Frames 1..11 stay 11 samples at the RC rate of 30 fps.
            import struct

            from io_bcry_exporter.importer import chunk_reader

            parsed = chunk_reader.parse_chunks(icaf)
            timing = next(
                entries[0].data
                for chunk_type, entries in parsed.chunks.items()
                if chunk_reader.chunk_type_name(chunk_type) == "Timing"
            )
            samples = struct.unpack_from("<i", timing, 0)[0]
            samples_per_second = struct.unpack_from("<f", timing, 4)[0]
            self.assertEqual(samples, 11)
            self.assertAlmostEqual(samples_per_second, 30.0, places=4)

            # Leave the scene clean for the tests that follow.
            for group_to_remove in (group, export_collection):
                bpy.data.collections.remove(group_to_remove)
            bpy.data.objects.remove(armature, do_unlink=True)


class CryEngineRCRoundTripTests(unittest.TestCase):
    @unittest.skipUnless(
        RC_PATH.is_file() and C3_ASSET.is_file(),
        "CryEngine RC or the C3 asset is not available",
    )
    def test_imported_c3_cgf_compiles_back(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            output = root / "output"
            source.mkdir()
            output.mkdir()
            for obj in list(bpy.data.objects):
                bpy.data.objects.remove(obj, do_unlink=True)
            for collection in list(bpy.data.collections):
                bpy.data.collections.remove(collection)

            imported = bpy.ops.bcry.import_cryengine_asset(
                "EXEC_DEFAULT", filepath=str(C3_ASSET)
            )
            self.assertEqual(imported, {"FINISHED"})
            meshes = [obj for obj in bpy.data.objects if obj.type == "MESH"]
            self.assertTrue(meshes)

            export_collection = bpy.data.collections.new("cry_export_nodes")
            bpy.context.scene.collection.children.link(export_collection)
            group = bpy.data.collections.new("BackProxy.cgf")
            export_collection.children.link(group)
            for obj in meshes:
                for collection in list(obj.users_collection):
                    collection.objects.unlink(obj)
                group.objects.link(obj)

            dae = source / "BackProxy.dae"
            config = SimpleNamespace(
                filepath=str(dae),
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
                generate_materials=False,
                include_material_textures=False,
                save_dae=True,
                disable_rc=True,
                save_tiffs=False,
                run_in_profiler=False,
                is_animation_process=False,
                bcry_version="test",
                rc_path=str(RC_PATH),
                texture_rc_path="",
                game_dir=str(output),
            )
            save(config)
            self.assertTrue(dae.is_file())

            result = subprocess.run(
                [
                    str(RC_PATH),
                    "BackProxy.dae",
                    f"/targetroot={output}",
                    f"/sourceroot={source}",
                    "/platform=pc",
                    "/refresh",
                ],
                cwd=source,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            compiled = output / "BackProxy.cgf"
            self.assertTrue(compiled.is_file())
            self.assertGreater(compiled.stat().st_size, 0)


class CryEngineRCCgaRoundTripTests(unittest.TestCase):
    @unittest.skipUnless(
        RC_PATH.is_file() and C3_CGA.is_file(),
        "CryEngine RC or the C3 .cga asset is not available",
    )
    def test_imported_c3_cga_compiles_back(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            output = root / "output"
            source.mkdir()
            output.mkdir()
            for obj in list(bpy.data.objects):
                bpy.data.objects.remove(obj, do_unlink=True)
            for collection in list(bpy.data.collections):
                bpy.data.collections.remove(collection)

            imported = bpy.ops.bcry.import_cryengine_asset(
                "EXEC_DEFAULT", filepath=str(C3_CGA)
            )
            self.assertEqual(imported, {"FINISHED"})
            meshes = [obj for obj in bpy.data.objects if obj.type == "MESH"]
            self.assertTrue(meshes)

            export_collection = bpy.data.collections.new("cry_export_nodes")
            bpy.context.scene.collection.children.link(export_collection)
            group = bpy.data.collections.new("Door.cga")
            export_collection.children.link(group)
            for obj in meshes:
                for collection in list(obj.users_collection):
                    collection.objects.unlink(obj)
                group.objects.link(obj)

            dae = source / "Door.dae"
            config = SimpleNamespace(
                filepath=str(dae),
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
                generate_materials=False,
                include_material_textures=False,
                save_dae=True,
                disable_rc=True,
                save_tiffs=False,
                run_in_profiler=False,
                is_animation_process=False,
                bcry_version="test",
                rc_path=str(RC_PATH),
                texture_rc_path="",
                game_dir=str(output),
            )
            save(config)
            self.assertTrue(dae.is_file())

            result = subprocess.run(
                [
                    str(RC_PATH),
                    "Door.dae",
                    f"/targetroot={output}",
                    f"/sourceroot={source}",
                    "/platform=pc",
                    "/refresh",
                ],
                cwd=source,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            compiled = output / "door.cga"
            self.assertTrue(compiled.is_file())
            self.assertGreater(compiled.stat().st_size, 0)
            self.assertTrue((output / "door.cga.cryasset").is_file())


class CryEngineRCSkinRoundTripTests(unittest.TestCase):
    @unittest.skipUnless(
        RC_PATH.is_file() and C3_SKIN.is_file(),
        "CryEngine RC or the C3 .skin asset is not available",
    )
    def test_imported_c3_skin_compiles_back(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            output = root / "output"
            source.mkdir()
            output.mkdir()
            for obj in list(bpy.data.objects):
                bpy.data.objects.remove(obj, do_unlink=True)
            for collection in list(bpy.data.collections):
                bpy.data.collections.remove(collection)

            imported = bpy.ops.bcry.import_cryengine_asset(
                "EXEC_DEFAULT", filepath=str(C3_SKIN)
            )
            self.assertEqual(imported, {"FINISHED"})
            armatures = [obj for obj in bpy.data.objects if obj.type == "ARMATURE"]
            meshes = [obj for obj in bpy.data.objects if obj.type == "MESH"]
            self.assertTrue(armatures)
            self.assertTrue(meshes)
            self.assertGreater(sum(len(obj.data.vertices) for obj in meshes), 0)

            # importer registered the .chr/.skin groups; export them all
            self.assertTrue(
                [c for c in bpy.data.collections if c.name.endswith((".chr", ".skin"))]
            )

            dae = source / "Arrows.dae"
            config = SimpleNamespace(
                filepath=str(dae),
                apply_modifiers=True,
                merge_all_nodes=False,
                export_selected_nodes=False,
                custom_normals=True,
                use_f32_vertex_format=False,
                eight_weights_per_vertex=True,
                vcloth_pre_process=False,
                fix_weights=False,
                export_for_lumberyard=False,
                legacy_rc=False,
                make_layer=False,
                make_chrparams=False,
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
                rc_path=str(RC_PATH),
                texture_rc_path="",
                game_dir=str(output),
            )
            save(config)
            # Multi-node export writes one DAE per node (chr + skin).
            dae = next(source.glob("Arrows__*.dae"), dae)
            self.assertTrue(dae.is_file(), sorted(f.name for f in source.iterdir()))

            # RC needs two passes on a .chr/.skin: DAE -> uncompiled,
            # then /refresh on the compiled file adds the bone chunk.
            for dae_file in sorted(source.glob("Arrows__*.dae")):
                result = subprocess.run(
                    [
                        str(RC_PATH),
                        dae_file.name,
                        f"/targetroot={output}",
                        f"/sourceroot={source}",
                        "/refresh",
                    ],
                    cwd=source,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            for compiled in sorted(output.glob("*arrows*")):
                if compiled.suffix not in (".skin", ".chr"):
                    continue
                result = subprocess.run(
                    [str(RC_PATH), "/refresh", str(compiled)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            compiled = next(output.glob("*arrows*.skin"))
            self.assertGreater(compiled.stat().st_size, 0)
            summary = inspect_rc_output(str(compiled))
            self.assertGreaterEqual(summary["bones"], 1)
            chr_compiled = next(output.glob("*arrows*.chr"))
            chr_summary = inspect_rc_output(str(chr_compiled))
            self.assertGreaterEqual(chr_summary["bones"], 1)


class CryEngineCDFRoundTripTests(unittest.TestCase):
    @unittest.skipUnless(
        RC_PATH.is_file() and C3_CDF.is_file() and C3_SKELETON.is_file(),
        "CryEngine RC or the C3 nanosuit CDF is not available",
    )
    def test_cdf_import_export_compiles_bones(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            for obj in list(bpy.data.objects):
                bpy.data.objects.remove(obj, do_unlink=True)
            for collection in list(bpy.data.collections):
                bpy.data.collections.remove(collection)

            from io_bcry_exporter.core.config import Configuration as _Cfg

            _Cfg.game_dir = str(C3_CDF.parent.parent.parent.parent)
            _Cfg.rc_path = str(RC_PATH)

            from io_bcry_exporter.importer.cryengine_import import import_cdf

            import_cdf(str(C3_CDF), ())

            groups = [
                c for c in bpy.data.collections if c.name.endswith((".chr", ".skin"))
            ]
            self.assertGreaterEqual(len(groups), 2)

            result = bpy.ops.bcry.export_to_game(
                "EXEC_DEFAULT",
                filepath=str(root / "nanosuit_v2.dae"),
                export_check=False,
            )
            self.assertEqual(result, {"FINISHED"})

            chr_files = sorted(root.glob("*.chr"))
            skin_files = sorted(root.glob("*.skin"))
            self.assertTrue(chr_files, sorted(p.name for p in root.iterdir()))
            self.assertTrue(skin_files, sorted(p.name for p in root.iterdir()))

            for compiled in chr_files + skin_files:
                summary = inspect_rc_output(str(compiled))
                self.assertGreaterEqual(
                    summary["bones"],
                    1,
                    f"{compiled.name} has no compiled-bone chunk",
                )

            reference = inspect_rc_output(str(C3_SKELETON))
            self.assertGreaterEqual(reference["bones"], 1)


def main():
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(CryEngineRCTests)
    suite.addTests(
        unittest.defaultTestLoader.loadTestsFromTestCase(CryEngineRCRoundTripTests)
    )
    suite.addTests(
        unittest.defaultTestLoader.loadTestsFromTestCase(CryEngineRCCgaRoundTripTests)
    )
    suite.addTests(
        unittest.defaultTestLoader.loadTestsFromTestCase(CryEngineRCSkinRoundTripTests)
    )
    suite.addTests(
        unittest.defaultTestLoader.loadTestsFromTestCase(CryEngineCDFRoundTripTests)
    )
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        sys.exit(1)


if __name__ == "__main__":
    main()
