# BCRY Exporter

Blender **5.3 LTS** extension for CryEngine asset export, import and mesh/rigging tools. Fork of [brickengineer/BCRYExporter](https://github.com/brickengineer/BCRYExporter).

## Requirements

- Blender **5.3.1 LTS** only.
- CryEngine Resource Compiler (`rc.exe`) for compiled outputs.
- Windows RC is the validated path; Wine/non-Windows output verification is still external.

## Install

Build and install the extension ZIP:

```sh
python scripts/build_extension.py --clean --validate
```

In Blender: **Edit → Preferences → Extensions → Install from Disk…** and select `dist/io_bcry_exporter-<version>.zip`.

For development, copy `io_bcry_exporter/` into `.../extensions/user_default/` and restart Blender. Do not use the legacy `scripts/addons/` path.

Panel: **View3D → Sidebar → BCry Exporter**.

## Quick start

1. Create a collection under `cry_export_nodes`.
2. Name it by output type: `X.cgf`, `X.cga`, `X.chr`, `X.skin`, `X.cdf` or `X.anm`.
3. Put mesh/armature objects inside it.
4. Set RC path and game directory in the panel.
5. Run **Export** or **Export Animations**.

LOD nodes use numeric suffixes: `X_LOD1`, `X_LOD2`, …; `.skin` LODs are sibling export nodes.

## Features

- Export `.cgf`, `.cga`, `.chr`, `.skin`, animation tracks and generated `.mtl` / `.cryasset`.
- Import `.cdf`, `.cga`, `.cgf`, `.chr`, `.skin`; plain XML, CryXmlB and pbxml MTL.
- Export Check: transforms, materials, close vertices, shape keys, bones, twist parents, weapon children and target-game profiles.
- Inspect RC Output: read compiled assets without importing them.
- Restore Last Export Settings from stamping on export nodes.
- Morph tools: bake, extract, transfer, LOD transfer, mirror, pose shape. Bake links its outputs into the export node of the base object, so they export right away.
- Batch export with check-only, subfolders, file lists, hooks and bone detection filters.
- Rigging helpers: root/locator bones, bone orientation restore, helper/nub cleanup, twist reparent, weapon mirror, proxies and physicalization.
- MaxPluginTools ports: Abnormals, FlowPaint, GeomDecal, SuperArray.

## Checks

Local Blender path:

```sh
BLENDER="C:/Program Files/Blender Foundation/Blender 5.3/blender.exe"
"$BLENDER" -b --factory-startup --python tests/blender_crytools.py
"$BLENDER" -b --factory-startup --python tests/blender_cryengine_import.py
"$BLENDER" -b --factory-startup --python tests/blender_export_check.py
"$BLENDER" -b --factory-startup --python tests/blender_max_plugin_tools.py
"$BLENDER" -b --factory-startup --python tests/blender_cryengine_rc.py
"$BLENDER" -b --factory-startup --python tests/blender_audit_fixes.py
```

Python checks:

```sh
python -m pytest tests/test_build_extension.py tests/test_pure_python_modules.py -q
python -m ruff check .
python -m ruff format --check .
python -m compileall -q io_bcry_exporter tests scripts
git diff --check
git diff --cached --check
```

CI uses Blender **5.3.1 LTS** (embedded Python **3.13**) from the official release archive; tooling Python is **3.13** to match it. CI runs the same suites plus extension validation.

## Safety

- Generated outputs and logs are not source: `.blend1`, `.dae`, `.cgf`, `.cga`, `.chr`, `.skin`, `.cdf`, `.mtl`, `.cryasset`, `.chrparams`, `.anm`, `.caf`, `.i_caf`, `.animsettings`, `.$animsettings`, `.lyr`, `.rcdone`, `.tif`, `.dds`, `.morph`, `.morphs`, `.log`, `.import.log`, caches and backups.
- Keep outputs out of source folders and do not commit generated files.
- Back up `.blend` files before batch/rigging operations.
- `examples/Player SDK/Player_SDK_Test.blend` is user work: do not read as scene, modify or commit it.
- Current verified findings and external blockers are tracked in [AUDIT_REPORT.md](AUDIT_REPORT.md); full CryEngine/render/3ds Max parity is not claimed.

## License

GPLv3+. See [LICENSE](LICENSE).
