"""Blender 5.2 + CryEngine RC round-trip regression test.

Run:
    blender -b --factory-startup --python tests/blender_cryengine_rc.py
"""

from __future__ import annotations

import os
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
sys.path.insert(0, str(REPO_ROOT))

import bpy

from io_bcry_exporter.exporter.dae_geometry import save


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


def main():
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(CryEngineRCTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        sys.exit(1)


if __name__ == "__main__":
    main()
