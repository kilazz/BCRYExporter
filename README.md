# BCRY Exporter for Blender (fork)

This is a fork of [brickengineer/BCRYExporter](https://github.com/brickengineer/BCRYExporter)
with a modular add-on layout and an additional CryEngine asset importer.

## Key Features

* **Geometry Export**: CGF (static) and CGA (animated) mesh compilation through COLLADA (DAE) and the Resource Compiler.
* **Skeletal Rigging**: CHR (character) and SKIN (skinned render mesh) export.
* **Animations**: Timeline, value and marker-based ranges mapped to I_CAF and ANM tracks.
* **Material & Texture Pipeline**: `.mtl` generation, optional texture inclusion, optional TIFF → DDS conversion via RC. Resource Compiler exit codes are checked and failures are reported as cancelled exports.
* **CryEngine Asset Import** (fork addition): `.cdf`, `.cga`, `.cgf`, `.chr` and `.skin` assets are read directly — compiled chunks, bones, skins, UVs, MTL materials and DDS/BC5 textures. Available under **N-panel → BCry Exporter → Import Utilities** as `Import CryEngine Asset`.
* **Diagnostics**: Helpers for degenerate faces, multi-face lines, unassigned/weightless vertices, missing UVs, physics proxies and decals.
* **MaxPluginTools parity**: Blender `Abnormals`, `FlowPaint`, `GeomDecal`, `SuperArray` tools in **Mesh Utilities → MaxPluginTools**.

## MaxPluginTools for Blender

The add-on includes Blender ports of the four user-facing CryEngine `MaxPluginTools`
modifiers, keeping the original simple operators for compatibility. In **Mesh
Utilities → MaxPluginTools** choose:

* **Abnormals** (`bcry.abnormals`) — Groups 1–4 (`0.1`, `0.2`, `0.3`, `1.0`
  clear); vertex color, vertex illumination, vertex alpha and UV channels; load
  existing groups; save/load automatic channel; legacy colors; clear smoothing;
  automatic hard-edge or selected-edge chamfer (Standard/Quad, radius, segments);
  normals, group visualization, opacity, colors; **Select Abnormal Group**;
  hotkeys **1 / 2 / 3 / 4** in Mesh Edit mode where Blender permits them.
* **FlowPaint** (`bcry.flow_paint_full`) — tangent-space flow painting into
  `Col`; brush size/strength; Constant, Linear, Smooth, Sharp, Root falloff
  (or a Max custom falloff curve replaced by a chosen built-in shape);
  display-length vector overlay; X/Y/Z mirror; per-stroke cancel; **PaintOptions**
  (`bcry.flow_paint_options`); Escape exits; right click cancels an active
  stroke or exits when no stroke is active.
* **GeomDecal** (`bcry.geom_decal`) — target + projector Boolean intersection;
  angle cutoff; optional explicit projection size; one or all selected targets;
  mesh push; material ID; UV reprojection; UV tiling and offset.
* **SuperArray** (`bcry.super_array`) — count or total-distance copies; X/Y/Z;
  pivot or bounding spacing; selected mesh pool; random pool; base and
  incremental XYZ rotation; seeded random offset, rotation, scale, flip X/Y/Z
  with min/max, distribution, positive/negative; master and per-stream seeds;
  output preserves available UVs, vertex colors, materials; safety cap 100.

Several Blender/Max scene-model differences remain explicit: Blender has no
native 3ds Max channel numbers for vertex illumination/alpha, so BCRY uses named
`VertexIllumination` / `Alpha` layers; SuperArray pool membership is currently
all selected meshes rather than a persistent pick-list; chamfer mapping uses
Blender BMesh (`STANDARD` / `QUAD`) rather than bit-exact Max `ChamferEdges` /
`QuadChamfer`. BCRY DAE export itself emits only active UV + active color unless
another exporter feature adds multi-channel output; illumination/alpha/Abnormals
layers require CryEngine-side handling or separate mapping.

## Installation

1. Download the repository folder as a `.zip` archive.
2. In Blender, go to `Edit > Preferences > Add-ons > Install...`.
3. Select the archive and enable **Import-Export: BCRY Exporter**.

Alternatively copy the `io_bcry_exporter` folder into
`<BLENDER PATH>\scripts\addons` (for example
`C:\Users\<USER>\AppData\Roaming\Blender Foundation\Blender\4.5\scripts\addons`).

## Configuration

Before exporting, configure the paths in the Sidebar panel (**BCry Exporter** tab):

1. **Find RC**: Locate your CryEngine Resource Compiler (`rc.exe`).
2. **Select Game Directory**: Define the target project's asset root (used to build relative texture paths).

## Importing assets

Use **Import CryEngine Asset** in the N-panel or `File` file browser. Supported inputs:

* `.cdf` — character definition (resolves the referenced `.chr` and skin attachments);
* `.chr` — skeleton only (creates an armature);
* `.skin` — skinned mesh with its compiled skeleton;
* `.cga` / `.cgf` — animated and static geometry with MTL materials.

The optional **Asset Root** field lets you point at the game's asset directory when
the file references game-relative paths. `examples/Player SDK/` contains a sample
CDF/CHR/MTL set for testing.

## Character & SKIN LODs

Character and skin LODs are exported as **independent export nodes**. Follow the
naming convention `_LODx`, where `x` is a number: base node `X`, extra LODs
`X_LOD1`, `X_LOD2`, ... (for example `X.skin`, `X_LOD1.skin`, `X_LOD2.skin`).
No separate checkbox is needed. Static mesh LODs inside a CGF use `_LODx`
objects added to the same export node.

## Compatibility

Blender 4.5 LTS is the target version (Blender 5 removed COLLADA support needed by
the Resource Compiler). Add-on loading, registration and the importer were verified
in Blender 5.2 in headless mode; DAE export requires a Blender build with COLLADA
support.

## Upstream version history (highlights)

* **1.4** — RC exit-code checks, selected-only skin export fix, preserved material slot indices and rejection of faces with missing materials, new `Include Material Textures` option (off by default), synchronous DAE/texture conversion, scene-state restoration, removal of the obsolete `Rebuild Armature` tool.
* **1.3.1** — primitive mesh utility fixes, locomotion locator fixes, LOD generation fix.
* **1.3.0** — skin mesh LOD export via separate export nodes with `_LODx` suffix, F32 vertex format, 8 weights per vertex, animation frame-rate metadata.
* **1.2.0** — Blender 4.5 API fixes and material utility improvements.
* **1.1.0** — Blender 4.5 LTS support.
* **0.9.0** — Blender 4.4 support.

The full upstream history and documentation are in `BCry_Exporter_Document.docx/.pdf`.

## License

GPLv2+. The importer module was derived from a standalone script that had no license
header; review that provenance before redistributing the add-on.
