# BCRY Exporter for Blender

Blender **5.2 LTS** add-on for exporting CryEngine assets, importing CryEngine assets, and mesh utilities. Fork of [brickengineer/BCRYExporter](https://github.com/brickengineer/BCRYExporter).

## Features

- **Export:** CGF, CGA, CHR, SKIN; timeline/value/marker animation ranges; `_LODx`; CryEngine export nodes.
- **Materials:** `.mtl`, preserved material slots, optional embedded textures, optional TIFF→DDS; export fails on missing/empty materials; RC errors cancel export.
- **Import:** `.cdf`, `.cga`, `.cgf`, `.chr`, `.skin`; compiled chunks, bones, skins, UVs, MTL, DDS/BC5; `.cdf` can resolve `.chr` + SKIN attachments. Materials are read from plain XML, **CryXmlB** and **pbxml** `.mtl` files (truncated plain XML still recovers the first material).
- **Mesh tools:** degenerate/multi-face diagnostics, weightless vertices, UV checks, proxies, decals, LODs. `Fix Bone Orientations` restores CryEngine bone axes from stored metadata or a source `.chr` (auto-found or supplied via **Source CHR**). By default it preserves current bone length; disable **Preserve Bone Length** only to restore source lengths. Without `.chr`, it uses a conservative child-bone fallback that preserves length and skips IK/look/helper bones.
- **Export Check:** CryTools-style pre-export validation: object transforms, materials, close vertices, non-zero shape keys, bone scale, twist-bone parents and weapon-bone children. Runs automatically before export or from **Export → Export Check**. The **Target Game** profile adds per-game rules: skin influence limits (5 for Crysis 1/CE2 and Crysis 2/CE3, 8 for Crysis 3/CryEngine) and XSI-style material IDs `_<ID>_<Name>` (0–31, no duplicates or gaps within an export node; IDs are only checked when already present).
- **Inspect RC Output:** **Export → Inspect RC Output** reads a compiled `.cgf`/`.cga`/`.chr`/`.skin` back without importing it and reports meshes, vertices, indices, bones, nodes and materials.
- **Restore Last Export Settings:** each export stamps the dialog settings on its export-node collections; **Export → Restore Last Export Settings** reads them back into the configuration.
- **Morph Tools:** bake shape keys to CryEngine morph meshes, extract/transfer morphs, nearest-vertex LOD morphs, index-preserving X/Y/Z mirror, pose-shape baking.
- **Batch Export:** folder batch over `.blend` files with subfolder preservation, check-only mode, optional RC and filename bone detection.
- **Rigging helpers:** helper-bone select/hide, nub-bone comment/remove, weapon-bone mirror, twist-bone reparent, animated vertex deformation bake.
- **MaxPluginTools ports** in **Mesh Utilities → MaxPluginTools**:

| Tool | Operator | Coverage |
|---|---|---|
| Abnormals | `bcry.abnormals` | Groups 1–4 (`0.1`, `0.2`, `0.3`, `1.0` clear); color / illumination / alpha / UV; load + save; legacy; clear smoothing; hard/selected chamfer (Standard/Quad, radius, segments); normals; group view; opacity; hotkeys 1–4. **Select Abnormal Group:** `bcry.select_abnormal_group`. |
| FlowPaint | `bcry.flow_paint_full` | `Col`; size/strength; Constant / Linear / Smooth / Sharp / Root; display length; mirror XYZ; cancel stroke; **PaintOptions:** `bcry.flow_paint_options`. Esc exits; right-click cancels stroke or exits. |
| GeomDecal | `bcry.geom_decal` | Boolean projection; angle; projection size; multi-target; push; material ID; UV reproject + tiling + offset. |
| SuperArray | `bcry.super_array` | Count/distance; XYZ; pivot/bound spacing; mesh pool; random pool; base + incremental rotation; seeded random offset/rotation/scale/flip + min/max/distribution/positive/negative; master + per-stream seeds; UVs/color/materials; cap 100. |

Older simple `bcry.assign_abnormal_group`, `bcry.flow_paint`, `bcry.create_decal` remain for compatibility.

### Known differences

Blender uses named `Abnormals`, `VertexIllumination`, `Alpha`, `Col`, `UV*` layers, not 3ds Max map-channel numbers. Chamfer uses BMesh, not bit-exact Max chamfer. SuperArray uses Blender random streams, not bit-exact Max streams. Custom Max falloff curves need a built-in replacement. SuperArray pool = selected meshes. BCRY DAE currently exports **active UV + active color only**; extra layers need CryEngine-side mapping.

### Not implemented or limited

- No bit-exact parity with 3ds Max results: chamfer, SuperArray random streams and FlowPaint falloff only approximate the original Max plugin.
- FlowPaint paints the active corner color layer; it has no UV-seam-aware projection painting and no smooth-subdivision stroke interpolation.
- GeomDecal uses Blender's EXACT Boolean and a temporary projector cube; it does not copy Max sub-object conversion details.
- SuperArray creates real geometry and stops at 100 copies; it does not create instances or particle-like arrays. Pool copies are packed in the first selected object's space, so other pool objects' locations and rotations are not kept.
- CDF import does not simulate physics or cloth, and does not animate `CA_FACE` projections.
- Export always writes the active UV map and active color attribute; other layers are not exported.
- Mirror Morphs only creates a new `<name>_R_TO_L` target. It has no replace, augment or swap modes, it matches the nearest mirrored vertex without a distance limit, and it leaves centerline vertices unchanged. Repeated runs skip an existing target instead of overwriting it.
- These Max tools are not ported: Delete Faces From Targets, Mirror Eye Animation, Morph Transfer with suffixes, Move Aside, Compile, Pose Driven Morphs (head and eye shapes), Bake Deformation to Morphs, and the full FacialTools set.
- These CryRiggingTools helpers are not ported: bone navigator and hierarchy diagnostics, Match Pivot, Zero Out, Clamp Timeline, Copy/Paste Controller, Reduce Keys, Biped figure mode and conversions, Wire FP Hands Twist, Select Weapon, LocoMan, CDF Data, Smart Objects, CGF Metadata and Blend All Bones.
- Morph tools do not register their output in `cry_export_nodes`; add the output to an export node before export.
- Transform policy: the exporter writes object transforms as node transforms and does not reset them. **Export Check** treats non-zero rotation or scale on an export node as a blocking issue and asks for **Apply → Rotation & Scale**. Meshes with already applied transforms pass.

## Installation

The package is a Blender **Extension** (`blender_manifest.toml`, id `io_bcry_exporter`). All metadata lives in the manifest; there is no `bl_info` dict. A legacy add-on install is not supported.

Build the extension ZIP (plain Python, no Blender needed):

```sh
python scripts/build_extension.py --clean --validate
```

This writes `dist/io_bcry_exporter-<version>.zip` with the manifest at the zip root. `--validate` also runs `blender --command extension validate` on the built zip when Blender is on PATH (use `--blender <path>` otherwise). Validate the source folder with `cd io_bcry_exporter && blender --command extension validate`, or a built package with `blender --command extension validate dist/io_bcry_exporter-<version>.zip`.

1. Download the repository ZIP or the built extension ZIP.
2. Blender: **Edit → Preferences → Extensions → Install from Disk…**, select the extension ZIP, enable **BCRY Exporter**.
3. Or copy `io_bcry_exporter/` into the user extensions folder `<CONFIG>/extensions/user_default/` (example: `C:\Users\<USER>\AppData\Roaming\Blender Foundation\Blender\5.2\extensions\user_default`). Do not use `scripts/addons/`; that is the legacy path.

Panel: **View3D → Sidebar → BCry Exporter**.

## CryEngine RC

1. **Find RC:** locate `rc.exe`.
2. **Select Game Directory:** asset root for relative texture paths.
3. Export from an export node; generated `.mtl`, `.chr`, `.skin`, `.cgf`, `.cga`, animation outputs are written by RC.

## LODs

Character/SKIN LODs are **independent `_LODx` export nodes**, `x` numeric: `X`, `X_LOD1`, `X_LOD2`, … (`X.skin`, `X_LOD1.skin`, …). Static CGF LODs are `X_LOD1`, `X_LOD2`, … inside `X`’s CGF node.

## Export node types + generated outputs

- **`X.cgf`:** static mesh; output `.cgf` + `.cryasset`; generated `.mtl` when requested; generated `.lyr`, `.rcdone`, `.log`, `.tif`, `.dds`, `.anm`, `.caf`, `.cryasset` stem-matching files created by a failed run are rolled back when possible.
- **`X.cga`:** animated mesh / CGA; output `.cga` + `.cryasset`; verified with actual CryEngine RC. Use animated mesh content inside an `X.cga` export node; skeletal animation uses `.anm`, `.i_caf`, `.chr`, `.skin`, `.cdf`, `.chrparams`, or `.caf` as appropriate for the target CryEngine project.
- **`X.chr`:** character skeleton + mesh; output `.chr` + `.cryasset`; generated `.mtl`, `.chrparams`, `.cdf`, `.lyr`, `.rcdone`, `.log`, `.tif`, `.dds`, `.anm`, `.caf`, `.animsettings`, `.$animsettings`, `.i_caf`, `.morph`, `.morphs` where applicable; verify final skeleton + materials in CryEngine.
- **`X.skin`:** skinned mesh; output `.skin` + `.cryasset`; sibling `X.chr`; generated `.mtl`, `.chrparams`, `.cdf`, `.lyr`, `.rcdone`, `.log`, `.tif`, `.dds`, `.anm`, `.caf`, `.animsettings`, `.$animsettings`, `.i_caf` where applicable; verify weighted bones + skeleton names in CryEngine.
- **`X.cdf`:** character definition + attachments; output `.cdf`, `.cryasset`, `.mtl`, `.chr`, `.skin`, `.cga`, `.cgf`, `.lyr`, `.rcdone`, `.log`, `.tif`, `.dds`, `.anm`, `.caf`, `.animsettings`, `.$animsettings`, `.chrparams`, `.i_caf` where applicable; test final asset in CryEngine.
- **Animation:** `X.anm`, `X.i_caf`, `X.caf`, `X.animsettings`, `X.$animsettings`, `X.cryasset`, `X.lyr`, `X.rcdone`, `X.log`, `X.tif`, `X.dds`, `X.morph`, `X.morphs` outputs depend on RC + CryEngine `.chrparams` / `.cdf` references; verify playback in CryEngine. `.anm` nodes require generated `.anm` + `.anm.cryasset`; `.i_caf` uses Fakebone processing.

Generated outputs + logs are **not source assets**; do not commit `.blend1`, `.rcdone`, `.lyr`, `.cryasset`, `.anm`, `.caf`, `.i_caf`, `.cga`, `.cgf`, `.chr`, `.skin`, `.cdf`, `.mtl`, `.chrparams`, `.animsettings`, `.$animsettings`, `.tif`, `.dds`, `.dae`, `.morph`, `.morphs`, `.log`, `.import.log`, caches or backups. Keep rendered screenshots, real-asset scans + external verification outputs outside repository source.

## Morph + Batch + Rigging usage

### Morph

1. Select mesh; **Bake Morphs**: `morph_filter`, `collection_name`, `align_to_helpers`; output `<mesh>_<morph>` meshes in `<Morphs_X>` or chosen collection. Morph outputs are **not** automatically registered in `cry_export_nodes`.
2. **Extract Morph:** select base first, then morph meshes with matching vertex count; `remove_source`.
3. **Transfer Morphs:** select source first, then targets; `nearest`, `overwrite_existing`. Without `overwrite_existing`, existing keys are skipped. Empty-source / no matching keys are skipped safely.
4. **Mirror Morphs:** `morph_filter`, `axis`, `direction`, `create_new`. `create_new=false` modifies in place; `create_new=true` adds `<name>_R_TO_L` / `<name>_L_TO_R`. No replace/augment/swap modes.
5. **Create Pose Shape:** armature-modified mesh; `name`; evaluates armature with other shape-key influences temporarily zeroed + restores influences.
6. Failed Morph operations restore original shape keys + created outputs where implemented; full scene rollback + output replacement + original CryMorphTools policy remains pending. Invalid context, invalid type, invalid property, no matching keys + no active checks return `CANCELLED`, not `FINISHED`.

### Batch

- **Source Folder** + **Output Folder**; `file_pattern` (relative; no absolute, `..`, empty; `**` allowed); `keep_subfolders`; `check_only`; `detect_only` + `detect_inverse`; `bone_names`; `file_list_path`; `pre_export_script`; `run_rc`; `restore_original`.
- Source `.blend1`, generated output, output-inside-source + `.blend1` are skipped; output collision + case + sidecar policy is not complete. Empty / no-mesh / no-export-node policy is not complete.
- Per-file `Exception` failures do not stop remaining files; `KeyboardInterrupt` + `SystemExit` propagate. Original scene restoration + per-file restoration + output atomicity are not complete. Batch logs `batch_report.txt`, BCRY logs + `.import.log` + RC logs are generated output, not commits.
- Protected user scenes: require clean saved scene; inspect what `restore_original` can restore; keep outputs outside source; backup user work; never use Batch on protected `.blend` without explicit permission. The protected `examples/Player SDK/Player_SDK_Test.blend` is not read/modified/committed by BCRY tests.

### Rigging

- **Add Root Bone**, **Add Locator Locomotion**, **Fix Bone Orientations** (`source_chr`, preserve length, `SkeletonList`, `DBATable`, metadata + conservative child fallback), helper/nub cleanup, `reparent_twist`, `mirror_weapon_bone`, weapon children, `add_breakable`, `add_branch`, `add_branch_joint`, `edit_joint_node`, `edit_deformable`, `edit_physic_proxy`, `edit_render_mesh`, `edit_inverse_kinematics`, physicalization + **Apply Animation Scale**.
- Validate rest/pose + scale + identity, no inherited shear, no invalid transforms, no influenced `_` + intentional helper bones, BCRY `Bip01` vs `Bip01__`, source matching + case + `.001`, `Smooth by Angle`, material + mesh + collection + pose + transform + visibility preservation.
- Only verified per-operator rollback subsets are safe; **A09** + **B35** + **B36** full scene rollback + collision + validation + rename + children rest/pose policy remains pending. Backup `.blend`, inspect console + `.import.log`, verify original vs generated names + output in CryEngine.

## Installation + reload + scene safety

Install extension ZIP or source extension; **restart Blender or reload extension**; verify registered `bcry.*` operators; set `rc.exe`, `Texture RC`, `Game Directory`, **Target Game**, `Legacy RC`, `Save DAE`, `Save TIFFs`, `Generate Materials`, `Convert Textures`, `Make CHRPARAMS`, `Make CDF`, `Make Layer`, `VCloth`, `eight_weights`, `use_f32`, `merge`, `fix_weights`, `apply_modifiers`, `custom_normals`, `export_check`, `export_selected_nodes`, `filepath`, `output`, `source`, `output`, `file_pattern`, `source` + `output` separation, `restore_original`.
Backup scenes + assets; keep user work untracked; inspect `git status`; don't overwrite `.blend`, `.blend1`, `.cga`, `.cgf`, `.chr`, `.skin`, `.cdf`, `.mtl`, `.cryasset`, `.chrparams`, `.anm`, `.caf`, `.i_caf`, `.animsettings`, `.$animsettings`, `.lyr`, `.rcdone`, `.tif`, `.dds`, `.dae`, `.morph`, `.morphs`, `.log`, `.import.log`; clean generated outputs only after confirming they are not user work.

## Wine (non-Windows) + path containment

**External Wine/CryEngine validation pending.** On Linux/macOS + Wine, run Windows `rc.exe` + CryEngine `Sandbox`, map `z:` or another drive to the correct root, keep `cwd`, `source_root`, `target_root`, `output`, `asset_root`, `game_dir`, `rc_dir`, `env`, `source`, `output`, `sourceroot`, `targetroot`, `source` + `target` consistent. Use actual supported RC keys (`/p=<platform>`, `/sourceroot`, `/targetroot`, `/refresh`, `/verbose`, `/threads`, `/vertexindexformat`, `/forceVCloth`, `/wait`); this Windows RC `/help` does not list `/source` or `/platform`, and `/p=<platform>` is used for platform. Verify generated `.dae`, `.rcdone`, `.lyr`, `.anm`, `.anm.cryasset`, `.cryasset`, `.caf`, `.animsettings`, `.$animsettings`, `.mtl`, `.tif`, `.dds`, `.cga`, `.cgf`, `.chr`, `.skin`, `.chrparams`, `.cdf`, `.i_caf`, `.morph`, `.morphs`, `.log`, `.import.log`, output scanning + `os.remove` + `os.rename`, local `z:` paths + case-sensitive FS + symlink + collision + output cleanup + rollback. No Wine + rendered + CryEngine + shader + material + physics + animation + shipped-asset test has passed in this Windows environment.

## Importing

Use **Import CryEngine Asset** in N-panel or file browser. Optional **Asset Root** resolves game-relative paths. Sample: `examples/Player SDK/`. `.skin` can find sibling `X.chr`; `X_LODn.skin` can reuse `X.chr`.

CDF imports all attachment types as objects or metadata sockets: `CA_BONE`, `CA_FACE`, `CA_SKIN`, `CA_PROX`, `CA_PROW`, `CA_VCLOTH`. Rest-pose `Position`, `Rotation` (`w,x,y,z`), `RelPosition`, `RelRotation`, `BoneName`, `Flags` and XML attributes are applied/preserved. `CA_BONE` is bone-parented; `CA_SKIN` keeps armature skinning; `Material` overrides are resolved. Physics/cloth simulation and animated `CA_FACE` projection are not simulated.

## Compatibility

**Blender 5.2 LTS only.** Older Blender APIs were removed. Blender-version compatibility is separate from CryEngine **Legacy RC** support. Blender COLLADA operator availability is not required; BCRY writes DAE itself.

Tested headless on Blender **5.2.2 LTS**. Full upstream history: `BCry_Exporter_Document.docx/.pdf`.

## Tests

```sh
blender -b --factory-startup --python tests/blender_audit_fixes.py
blender -b --factory-startup --python tests/blender_crytools.py
blender -b --factory-startup --python tests/blender_export_check.py
blender -b --factory-startup --python tests/blender_max_plugin_tools.py
blender -b --factory-startup --python tests/blender_cryengine_import.py
blender -b --factory-startup --python tests/blender_cryengine_rc.py
python -m pytest tests/test_build_extension.py tests/test_pure_python_modules.py -q
python -m ruff check .
python -m ruff format --check .
python -m compileall io_bcry_exporter tests scripts
git diff
git diff --check
git diff --cached --check
cd io_bcry_exporter && blender --command extension validate
```

The audit suite covers the fixed findings. Real CryEngine resource compilation, importing production CGF/SKIN/CDF assets and visual 3ds Max parity are not part of automated tests and need manual checks with game files.

## License

GPLv3+. Full license text: see [LICENSE](LICENSE). Importer provenance needs review before redistribution.
