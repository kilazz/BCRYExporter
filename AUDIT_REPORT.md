# BCRYExporter project audit

Blender target: **5.2 LTS**. Baseline checks: `ruff check`, `ruff format --check`, `compileall`, `git diff --check`, all Blender headless tests, real CryEngine C3 scan.

Status legend: `[x]` fixed and regression-tested, `[ ]` pending, `[~]` partially fixed, `[!]` blocked / needs external validation, `[-]` documented limitation.

---

## A. Scene safety

- [x] **A01** Every export `add_fakebones()` removes unrelated orphan meshes via global `remove_unused_meshes()`; not restored. `apply_animation_scale()` repeats it.
- [~] **A02** Failed/successful exports aren't transactional; restore selection/mode but not names, mesh data, material/image names, modifiers, collection membership, transforms, visibility, hidden state, pose, or originally absent generated data. *(collection/object/mesh/armature names restored; full snapshot pending)*
- [x] **A03** `CrytekMaterialExporter` construction sanitizes material/image names before validation; material generation can rename materials/images on failure. *(material scan is read-only)*
- [ ] **A04** `_prepare_for_export()` `clean_file()` renames collection/object/mesh/bone names; `.001`, case, reserved-name, accented-name, `^`, `$`, `.`, `_`, space collisions need safe generated-name mapping/rollback.
- [x] **A05** `_export_library_geometries()` only calls `clear_bmesh()` on success; exception leaks BMesh, temp mesh, `_export_meshes`, `BCRY_EDGE_SPLIT`, removed modifier. Other `get_bmesh()` callers need audit.
- [x] **A06** `Smooth by Angle` replacement loses original name/index/order/enabled/sockets/settings; restoration calls `modifier_add_node_group`, doesn't check `CANCELLED`; `apply_modifiers` doesn't prevent mutation. Prefer temporary evaluated mesh.
- [x] **A07** `restore_scene_state` restoration errors can replace original exception; restoration incomplete; no per-item rollback. *(original exception preserved; every snapshotted item + scene step restored independently; restoration errors attached to original or raised when no original; broader snapshot coverage remains **A02**)*
- [x] **A08** `add_fakebones()` changes pose position/frame/selection/active/collection; `remove_fakebones()` can use global delete; full restore needed. *(per-call snapshot/restore scene + `EDIT`/`POSE` selection + active + mode + frame/subframe/range + active collection + pose `matrix_basis` + `matrix` + `rotation_mode` + `pose_position` + bone-collection visibility; created-only object + mesh cleanup; no pre-existing `fakebone` deletion/mutation; `.001` name collision routed to created helper; `add_fakebones` exception cleanup; per-item restoration + original-exception preservation; broader **A02** remains separate)*
- [ ] **A09** `apply_animation_scale()` incomplete rollback + global action deletion + original selection/mode/frame/pose/constraints/action/NLA restoration.
- [x] **A10** `get_bmesh()` active-object changes + nested cache + exception restoration. *(original active restored on success + `BaseException`; per-object cache stacks; nested same-object + separate `get_export_mesh`; inner clear preserves outer; inner failure removes only inner; generated BMesh + temporary mesh + cache + active restoration independently attempted with `_restore_step`; original-exception `add_note`; verified Blender 5.2 regressions; `clear_bmesh` last-level `to_mesh_clear` + original-exception preservation)*
- [ ] **A11** Generated scene data can remain on importer failure; source CHR/CGF/CDF/SKIN partial outputs + mode/selection + material/image cache.
- [x] **A12** `Clear Skeleton Physics` uses `bpy.ops.object.delete()` on current selection, can remove unrelated selected objects; active check; no restoration.
- [x] **A13** Batch opens other `.blend` files with unsaved work; restore only saved disk original, not in-memory; no `is_dirty` protection. *(unsaved scene blocked; saved original restored)*
- [x] **A14** Batch restoration isn't `try/finally`; `open_mainfile` result not checked; original `None`, removed original, exceptions skip restore; per-file `mkdir`, validation, `relative_to` exceptions. *(whole batch `try/finally`; per-file error isolation; original requirement explicit)*

---

## B. Export correctness

- [x] **B01** `BCRY_OT_quick_export` `filepath=bpy.path.abspath("//")`, output `.dae`, not `scene.dae`; collision policy; unsaved handling.
- [~] **B02** `BCRY_OT_export`, `BCRY_OT_export_animations`, `BCRY_OT_quick_export`, `BCRY_OT_generate_materials`: `BCryException` -> `FINISHED`; invalid preconditions `FINISHED`; errors need `CANCELLED` + `report(ERROR)`; success only after outputs verified. *(all named classes now `CANCELLED` + `report(ERROR)` + no `FINISHED` for injected `BCryException`, invalid preconditions + `_report_operator_cancelled`; direct `execute` checks; `get_export_nodes`, `get_animation_export_nodes`, Resource Compiler + animation-node checks; `_run_export_check` `ERROR`; `Configuration.save` inside `try` for `BCRY_OT_export` + `BCRY_OT_quick_export`; generated `.mtl` exists + nonempty + CryEngine `Material` / `SubMaterials`; `.anm` + `.anm.cryasset` transactional rename + output verification **G08 `[x]`**; full per-node `.cgf` / `.cga` / `.chr` / `.skin`, generated sidecars + RC output inventory remains **G07**; CryEngine validation **G11**)*
- [x] **B03** `disable_rc` invoke checks `Configuration.configured()` anyway; `GENERATE_MATERIALS` checks RC when `convert_textures=false`; no-RC UI cannot use Disable RC.
- [~] **B04** `BCRY_OT_export_check`, material ops, mesh ops, proxy ops, morph ops, rigging ops: inconsistent `FINISHED` on error, invalid `None`, exception safety, no active checks, no `report`. *(`BCRY_OT_export_check`: `CANCELLED` + `report(ERROR)` + no `FINISHED` for blocking findings + injected `BCryException`, `RuntimeError`, `ValueError`, `OSError`, `TypeError`, `KeyError`, `AttributeError`, `IndexError`, `OverflowError` + `_report_operator_cancelled`; `FINISHED` + `report(WARNING)` nonblocking findings / `report(INFO)` clean verified; **material ops verified subset:** generated `.mtl` + `BCRY_OT_generate_materials` + `BCRY_OT_set_material_phys_default` + `BCRY_OT_set_material_phys_proxy_no_draw` + `BCRY_OT_set_material_phys_none` + `BCRY_OT_set_material_phys_obstruct` + `BCRY_OT_set_material_phys_no_collide` shared `_apply_material_physic`, invalid `context` / active `None`, material `None`, blank name, `set_material_physic` injected + invalid `None`, `CANCELLED`, missing `FINISHED`, all shared exceptions + `report(ERROR)`, `CANCELLED`, no `FINISHED`, `report(INFO)` only after `FINISHED`, actual physic rename; **`BCRY_OT_add_material`** invalid `material_name` `None` / blank, `exportNode` `None` / invalid, `physics_type` `None`, `context`, no selection + no mesh, `get_materials_per_group None`, `materials.new None`, append injected + shared exceptions, actual append + `CANCELLED` + `report(ERROR)`, no `FINISHED`; **`BCRY_OT_add_material_properties`** invalid `errorReport`, `exportNode`, `material_name`, `material_phys`, `material_slots`, `slot`, `material`, `material.name`, `remove_bcry_properties` invalid + injected + `None` / `""`, `material_counter`, `physics_properties`, injected + shared exceptions, actual BCry rename + `material_counter`, `report(ERROR)`, `CANCELLED`, no `FINISHED`; **`BCRY_OT_discard_material_properties`** invalid `context`, active `None`, material `None`, blank name, invalid + injected `remove_bcry_properties`, `None`, `""`, wrong type, injected + shared exceptions, actual BCry strip + `report(ERROR)`, `CANCELLED`, no `FINISHED`, original no-props `report(WARNING)` + `CANCELLED`; **mesh verified subset:** `BCRY_OT_find_degenerate_faces`, `BCRY_OT_find_multiface_lines`, invalid `context`, active `None`, non-mesh, `mesh.data None`, invalid `FINISHED` replaced + `CANCELLED`, `report(ERROR)`, no `FINISHED`, `_report_operator_cancelled`, injected + shared exceptions, original mesh + object selection + active + `mesh_select_mode` restoration on exception, read-only scanning + no accidental `FINISHED`, output vertex selection + `report(WARNING)`, clean `report(INFO)`, real degenerate + 3-face shared-edge output; `BCRY_OT_find_no_uvs`, `BCRY_OT_add_uv_texture`, `BCRY_OT_remove_unused_vertex_groups`, invalid + injected + shared exceptions + `CANCELLED` + `report(ERROR)`, no accidental `FINISHED`, output + scene + active + selection + mode restoration, `.uv_layers`, UV already present + no UV + scene restoration, created UV rollback on exception, used + `abs(weight)>1e-12`, zero + negative + NaN + inf + unknown + invalid group indices + unused, actual UV + remove verified; `BCRY_OT_find_weightless`, invalid `None`, non-mesh, `mesh.data`, armature `None`, injected + shared exceptions + `OverflowError`, safe unknown + invalid `group.group`, NaN + inf + zero + negative + positive influence + >1e-12, `_report_operator_cancelled`, `CANCELLED`, no `FINISHED`, `_restore_step`, original `mode`, `active`, `selected`, per-vertex restoration + `mesh.update`, output + recheck; `BCRY_OT_feet_on_floor`, invalid `context`, no selection + non-OBJECT + injected + shared exceptions + `BCryException` + `OverflowError`, `_require_blender_success` `None`, `CANCELLED`, missing `FINISHED`, `origin_set`, `snap_cursor_to_selected`, `snap_selected_to_cursor`, `CANCELLED`, `report(ERROR)`, `CANCELLED`, no `FINISHED`, `_restore_step`, original `matrix_local`, `matrix_basis`, `matrix_world`, `matrix_parent_inverse`, `location`, `rotation_mode`, `rotation`, `scale`, per-vertex restoration + `matrix_local`, `matrix_basis`, `matrix_world`, `matrix_parent_inverse`, mesh restoration + original `matrix`, `cursor` `location` + `rotation` + `matrix`, `active`, `selection`, `mode`, `cursor` restoration + actual floor; `BCRY_OT_create_decal`, invalid `context`, projector `None`, non-mesh projector, no target + `target.data`, non-mesh target + mixed selected targets + injected + shared exceptions + `BCryException`, `OverflowError`, `_check_wrapper_result`, `report(ERROR)`, `CANCELLED`, no `FINISHED`, no accidental `FINISHED`, output `Decal_{target}`, `material_index`, `projection_anglecutoff`, `push_offset`, `mesh_push`, `mesh_matid`, `projection_anglecutoff`, `uv_reproject=false`, `node_pool_from_selection=false`, `use_projection_size=false`, target-first + projector order + output name; `BCRY_OT_flow_paint`, `BCRY_OT_bake_abnormals`, invalid `context`, active `None`, non-mesh + injected + shared exceptions + `BCryException`, `OverflowError`, `_check_wrapper_result`, `None`, `CANCELLED`, missing `FINISHED`, wrong type + extra `CANCELLED`, `CANCELLED` + `report(ERROR)`, no `FINISHED`, `_report_operator_cancelled`, preserve IDs + params + `invoke`, output verified; `BCRY_OT_generate_lods`, injected + shared exceptions + `BCryException`, `OverflowError`, `_report_operator_cancelled`, `CANCELLED` + `report(ERROR)`, no `FINISHED`, `_restore_step`, per created-LOD rollback + original location + scene restoration + original-exception `add_note`, `FINISHED` only after created outputs + scene restoration; `BCRY_OT_apply_transforms`, `BCRY_OT_remove_all_weight`, invalid `None`, non-mesh, invalid mode + no selection + injected + shared exceptions + `CANCELLED` + `report(ERROR)`, no `FINISHED`, `transform_apply` invalid + `None`, `CANCELLED`, missing `FINISHED`, extra `FINISHED`, wrong type, `BCryException`, actual transforms, selected-only BMesh clearing + preserved unselected + `deform_layer` absent + original per-vertex weights + `_restore_step` rollback + original-exception `add_note`, output + scene verified; **proxy verified subset:** `BCRY_OT_add_mesh_proxy`, `BCRY_OT_add_proxy`, per-object result propagation `CANCELLED`, no `FINISHED` on error, invalid `context`, no selection + non-mesh + injected + shared exceptions + `BCryException`, `OverflowError`, `_report_operator_cancelled`, original `CANCELLED` propagated; `BCRY_OT_add_mesh_proxy` invalid `FINISHED`, `context`, active `None`, non-mesh + invalid mode + no selection + `report(ERROR)`, `CANCELLED`, no `FINISHED`, `_report_operator_cancelled`; remaining mesh + proxy + morph + rigging + invalid-`None` + no-active + scene restoration + per-operator output checks pending)*
- [x] **B05** `_prepare_for_export()` only checks referenced polygon materials; no-slots/no-face, empty slots, unreferenced empty slots; invalid `material_index`; `_m_exporter` filters silently. *(renderable meshes require all valid slots; no-polygon handled separately)*
- [~] **B06** Empty/no-polygon mesh handling; empty CGF `mesh_objects[0]`; empty export node; no matching export nodes; validate `save()` contract. *(empty mesh + no-polygon + empty node + no-matching output + XML counts verified; `_write_triangle_list` guards empty; importer `mesh_objects[0] if mesh_objects else None` + empty-collection cleanup + no renderable chunks source verified; actual empty CGF + `save()` contract + empty-output policy pending)*
- [x] **B07** `CrytekDaeExporter.export()` catches `RuntimeError` in controllers/animations/visual-scene; still runs RC; incomplete output called success; no re-raise + cleanup. *(re-raise; RC not reached; `remove_fakebones` restored; names restored)*
- [x] **B08** `get_material_slots_for_object()` silently drops empty + unknown material slots; material slots can silently disappear from output. *(empty + unknown + non-exportable slots rejected with `BCryException` instead of silently filtered; valid original material-index mapping preserved; `_check_materials` + exporter checks; verified Blender 5.2 regression)*
- [~] **B09** `replace_invalid_rc_characters` regex incorrectly permits `^`; output names contain `.`, `$`, `_`, `^`, accents, repeated `.`, `.001`, reserved names; leading invalid characters; collision handling.
- [x] **B10** `add_cry_export_node` moves object out of existing collections; existing collection can be outside `cry_export_nodes`; empty name; no active; non-mesh; no rollback; `obj.name in collection.objects` check.
- [x] **B11** `selected_to_cry_export_nodes` unlinks object from all collections; `X.cgf.001`; occupied/empty `X.cgf`; `X.cgf` membership; no rollback; output can disappear.
- [x] **B12** `get_export_nodes()` filters empty nodes; `is_export_node()` accesses missing `cry_export_nodes`, name collision, `.001`, extension matching; `get_animation_export_nodes(just_selected=True)` unfiltered.
- [~] **B13** LOD discovery not numeric-strict; `X_LODA`, `X_LOD10`, `X_LOD01`, `X_LOD1_EXTRA`, `X_LOD1.001`, `X_LOD0`; `startswith` false positives; no sort; duplicate output; `_LODx`; chained `_lod1` + `_lod2` hierarchy vs siblings; transforms. *(strict numeric match + numeric sort + sibling hierarchy; target CryEngine transform verification pending)*
- [~] **B14** `generate_lods` doesn't validate export node; existing LODs; source selection restoration; duplicates previous LOD not base; cloned `DECIMATE` reused; ratio formula; `modifiers[-1]`; per-LOD face counts; data preservation; exception rollback. *(validate; collision; base source; fresh `DECIMATE`; `ratio ** LODn`; rollback; selection restore; face-count target checks pending)*
- [~] **B15** `_check_object_transform` checks `matrix_basis` rotation/scale + rejects NaN + inf + -inf injected components in `matrix_basis`, `matrix_local`, `matrix_parent_inverse`, `matrix_world`; inherited shear; armature; rest scale; shape-key state. *(non-finite `matrix_basis` + `matrix_local` + `matrix_parent_inverse` + `matrix_world` + invalid `None` + inherited-shear blocking findings verified; remaining transform coverage pending; armature rest + keyed + object scale **B18 `[x]`**)*
- [~] **B16** `_check_materials` checks slots not actual material index/name/textures/face use; validation vs exporter mismatch; `Nodraw`. *(material slots + material name; per-face material index type + range + empty/unknown slot + exporter rejection alignment; verified Blender 5.2 regressions; evaluated triangulation + textures + `Nodraw` + unused-slot policy pending)*
- [x] **B17** `_check_shape_keys` **Basis detection by name**; shape-key rest + evaluated + keyed influence + nonzero morph not checked.
- [x] **B18** `_check_bones` checks current pose scale only; not rest scale + keyed scale + armature object scale; rest/pose preservation. *(current-pose + rest + keyed + armature-object scale; identity + non-identity + negative + NaN + inf; Blender 5.2 slotted-action FCurves; read-only rest/pose preservation; verified regressions; rest scale injected verification where Blender cannot construct non-identity rest scale)*
- [x] **B19** `_check_bones` misses armature modifier-only rigs; direct `_armatures_for_export` misses modifier + nested meshes. *(recursive collection scan; Armature-modifier-only + modifier + object-parent rigs; nested meshes; `_check_bones` receives discovered armatures; verified Blender 5.2 regressions; full recursive exporter output remains separate scope)*
- [~] **B20** `_check_close_vertices` checks original local vertices; not evaluated/modified; not triangulated/degenerate/UV/non-finite; `max_pairs`; validation name. *(rejects NaN + inf + -inf world coordinates before KDTree + non-finite thresholds; verified; evaluated/modified + triangulated + degenerate + UV + `max_pairs` + validation name pending; original local scan retained)*
- [~] **B21** `_check_bones unlink_weapon_children` checks `Bone.children`, fixes object-parented attachments; need separate child-bone + object-attachment modes; report/trigger mismatch; `weapon_bone` aliases; rest/pose. *(`unlink_weapon_children` object-parented attachments + separate `unlink_weapon_bone_children` + report/recheck + `_`/space/case `weapon_bone` aliases + rest + Blender-representable pose + scene restoration verified; inherited shear cannot preserve both evaluated `matrix` + numeric `matrix_basis`, local-pose fallback applied; remaining CryEngine-side verification pending)*
- [x] **B22** `_check_bones fix_twist_parents` known-name map incomplete; rename `__`; extra twist variants; child transforms; no revalidate; scene restore. *(verified `ForeTwist1`, `ForeTwist2`, `UpperTwist`, `UpperTwist1`, shipped `Uppertwist1`, base `ForeTwist` / `ForeTwist1` / `ForeTwist2` / `UpperTwist` + `L/R`; canonical `UpperArm`, `R/L Up arm`, `R/L Upper arm`, case + `_` + `__`, repeated whitespace + `.001`; preserve rest `matrix_local` + `head/tail/roll` + evaluated pose `matrix` + `rotation_mode`; scene active + selection + mode + active bone + `EDIT` / `POSE`; original skeleton + pose + scene rollback; `_find_twist_parent_issues` recheck; real shipped `Player_SDK.chr`, shipped + C3 skeleton scans; Blender-representable pose; inherited-shear limitation **B21**)*
- [~] **B23** `_check_shape_keys` only warning; not match BCRY Morph Tools output requirements; nonzero basis. *(non-zero non-basis influence; actual renamed + keyed Basis identification; verified Basis key data vs rest-mesh divergence + nonzero Basis warning; original BCRY Morph Tools output requirements + remaining basis policy pending; Blender 5.2 verified)*
- [ ] **B24** `_check_object_transform` uses `matrix_basis`, not reset Xform; original vs applied mesh; scale + rotation + translation policy unclear.
- [ ] **B25** `_check_materials` validation doesn't run material exporter checks; generated `__` physical names; empty textures.
- [ ] **B26** Export `_write_normals` `Smooth by Angle`, custom normals + sharp + per-corner UV + color + sharp + n-gons + quads + triangulation + modifiers + shape keys need COLLADA schema + independent importer + CryEngine checks.
- [ ] **B27** COLLADA metadata invalid `<modified>`, `created`, `xsd:dateTime`; `scene_frame_rate`; source counts; `p`, `vcount`, `count`, stride; empty meshes; `triangle_list`; `vertex_colors`.
- [ ] **B28** `_write_vertex_colors` active color only; extra UV + color layers; `POINT` + `CORNER`; `BYTE_COLOR` + `FLOAT_COLOR`; color space; BCRY `Alpha` + `VertexIllumination` conventions; output active selection restore.
- [ ] **B29** CGA/CGA + CHR + SKIN + animation outputs need generated output + target CryEngine verification.
- [x] **B30** `BCRY_OT_discard_material_properties` `remove_bcry_properties` returns original name; invalid `None`/non-string/empty rejected; unchanged name returns `CANCELLED`, not `FINISHED`; `is not None` replaced with type + non-empty + equality checks; strict full-string BCRY full/numbered/physical parsing preserves malformed partial names + accepts Blender numeric `.001` collision suffixes on valid names; active object/material + output + injected/shared exception checks; verified Blender 5.2 regressions.
- [~] **B31** `BCRY_OT_add_material` mixed/non-mesh selected; no data; material name; slots full; assignment; per-node policy; exception. *(mixed + non-mesh + invalid `None` + no-data selection; shared mesh appended once; material name + physics validation; original per-mesh slots restored + only created material removed + restoration errors attached + independent restoration on exception + early return; shared-mesh regression; slots full + assignment + per-node policy pending; Blender 5.2 verified)*
- [~] **B32** `BCRY_OT_add_material_properties`, `BCRY_OT_generate_materials`, `BCRY_OT_set...`, `BCRY_OT_apply`, `BCRY_OT_feet_on_floor`, `BCRY_OT_apply_transforms`, `BCRY_OT_find_*`, `BCRY_OT_remove_*`, proxy + joint + rigging operators: check all return paths/no active/exception. *(verified `BCRY_OT_find_weightless`, material + mesh + proxy + rigging subsets; **`BCRY_OT_edit_render_mesh`**: invalid `None` / invalid context + type, no active, injected + shared exceptions, `CANCELLED` + `report(ERROR)`, no `FINISHED`, independent original + created UDP key restoration + original-exception notes; remaining operators pending)*
- [~] **B33** `F-36` `fix_wheel_transforms` bound-box components/corners + local/world/parent transforms + origin shifting; empty mesh. *(all three local bounding-box components + corners incl asymmetric; origin moved to bounding-box center; mesh vertices recentered; original world-space geometry + rotation + scale preserved; `matrix_world.translation` handles local/world/parent transforms; origin shifting verified; empty mesh rejected; verified regression; all shape-key blocks recentered + evaluated keyed influences preserved; `SUBSURF` modifier preservation verified; exception rollback restores mesh + shape keys + `matrix_world` + independent restoration errors + original-exception `add_note`; full-scene restoration + actual original Max resetXform parity pending)*
- [x] **B34** `F-37` UDP `consrtaint_maxang` typo; `constraint_maxang` dropped; `other_rendermesh` dropped; bool `player_can_break`, `gameplay_critical`, `no_explosion_occlusion`, `colltype_player`, `entity`, `dynamic`, `no_hit_refinement`, `notaprim`; `pieces` float; key/value syntax + allowed key validation + raw preservation; `prop_list`. *(alias + output + boolean normalization + `FloatProperty` + filtered + raw `key=value` verified; `pieces=2.5`; unknown rejected; shipped `prop_list` reviewed; CR/LF injection rejected; `=` + spaces preserved)*
- [ ] **B35** `add_breakable_joint`, `edit_joint_node`, `edit_deformable`, `edit_physic_proxy`, `edit_render_mesh`, `add_root`, etc. no full restore / collision / validation.
- [ ] **B36** Proxy `add_proxy`, `add_mesh_proxy`, `add_branch`, `add_branch_joint`, `add_primitive_mesh`: transforms, parenting, origin, scale/rotation, matrix, collections, selection, mode, UV, sharp, seam, materials, collision names, `CANCELLED`, partial output; `invoke` type checks; `EDIT` vs `EDIT_MESH`.
- [ ] **B37** Proxy creation uses `bound_box` local not world; `dimensions`; `rotation_euler` not original quaternion/axis-angle; `matrix_parent_inverse`; output collection; generated proxy type/material/UDP + CryEngine verification.
- [ ] **B38** `material` conversion doesn't preserve full CryEngine material; Principled conversion incomplete; `shininess`, `specular`, `emissive`, `opacity`, normal map, diffuse map, generated/embedded/packed images.
- [ ] **B39** `_find_image_texture` scans image/node names, not links; `_load...`; packed/generated `filepath`; `.tif/.dds` conversion; normal-map `_ddn`, `_ddna`, `Bumpmap`, `NormalMap`, `Normal Map`; `image.name` sanitization reversibility.
- [ ] **B40** `_DAEConverter` generated `.chrparams`, `.cdf`, `.lyr`, `.mtl`, `.cgf`, `.chr`, `.skin`, `.cga`, animation outputs don't uniformly use `overwrite=True`; stale output can remain while `FINISHED`.
- [ ] **B41** Failed export can leave partial `.dae`, `.rcdone`, `.lyr`, `.caf`, `.anm`, `.cryasset`, `.animsettings`, `.$animsettings`, `.tif`, `.dds`, `.mtl`, logs; no output directory policy.

---

## C. Morph tools

- [x] **C01** `_transfer_coords(nearest=False)` must transfer source morph **delta**, not return absolute source shape coordinates. *(regression test added)*
- [x] **C02** `_check_shape_keys` Basis **actual key vs name**; morph_ops `_basis_key`; renamed Basis; keyed `Basis` + `Smile`; `.value`; `relative_key` references/identity over name; `_key_blocks` + validation output; verified Blender 5.2 regressions.
- [ ] **C03** Nearest transfer coordinate-space correctness; source/target world + local + rest; scale + rotation + translation + origin; local vs world modes; no UV/projection matching; generated LOD; rest alignment.
- [x] **C04** `nearest` `mode`; `same count + nearest=false` index mode; shorter target output length + correspondence; source ordering; per-source deltas; renamed Basis; output count + truncation safety; verified Blender 5.2 regressions.
- [ ] **C05** Existing output key `skip` vs `overwrite` vs `merge`; counts; names; `existing` snapshot; Blender `.001`; name collisions; `morph_filter`.
- [ ] **C06** `mirror_morphs(create_new=false)` `replace` / `augment` / `swap`; reset Basis; source + target pre-populated; uncovered target; create_new name; repeated mirror; morph_filter; shape-key `relative_key`.
- [ ] **C07** `mirror_morphs` source/target matching; asymmetric base; axis; direction; local scale/rotation; KD tree query; centerline; no matching counterpart.
- [ ] **C08** `bake_morphs` output object reuse; collection; name sanitize; existing output; `Dummy_` helper name; transforms; source object + key value; key frames; source rest; output `_LOD`; original shape key influence.
- [ ] **C09** `_copy_mesh_data` preserve custom normals, sharp, seam, UV layers, color layers, material slots, vertex groups, attributes, shape keys; UV + color domain `POINT` + `CORNER`; BYTE/FLOAT; material index; smooth; short arrays; output counts.
- [ ] **C10** `extract_morph` source rest matching; source evaluated vs Basis; source/target transforms; zero scale; existing keys; collision; `remove_source`; partial outputs; source type; source key data.
- [ ] **C11** `pose_morph_shape` evaluated pose vs existing shape keys + armature + other modifiers; snapshot + restore influence; name collision; frame; output `relative_key`; armature modifier enabled; current pose; rest.
- [ ] **C12** Original `CryMorphTools` unimplemented: `Delete Faces From Targets`, `Mirror Eye Animation`, `Morph Transfer addSuffix`, `moveAside`, `compile`, `compile2`, original dirty/layer/organize; full `FacialTools`.
- [ ] **C13** Original `Pose Driven Morphs`: head `Look_*`, `Tilt_*`, shoulder + eye shapes; `CreateBindPoseMorph`, keyframes, pose save/restore, extraction, morpher insertion.
- [ ] **C14** Original `Bake Deformation to Morphs`: timeline range + interval + `bakeName`; `#` sanitization; sequence output.
- [ ] **C15** `_make_target_object`, morph tools no `cry_export_nodes` output registration; user cannot immediately export morphs.
- [ ] **C16** `_check_shape_keys`, Morph Tools `_check` warning says non-zero keys aren't exported; clarify separate Morph Tools path.

---

## D. Rigging

- [x] **D01** `remove_weight` no-op in EDIT; implement BMesh clearing or safe mode switching; selected subset; membership removal; zero vs negative; preserve selection + mode; return cancelled when no selection.
- [x] **D02** `remove_unused_vertex_groups` check `weight != 0`; positive + negative + NaN + locked + armature + non-armature groups; no active; restore.
- [x] **D03** `find_weightless` parent + **Armature modifier**; unknown/non-armature groups; positive influence sum; weightless vs weighted; negative + NaN + inf + >1 + invalid group indices; original mode + object selection + active + mesh-select-mode restoration; output weightless-vertex selection; original mesh restoration on failure; invalid + no-Armature + operator result; verified Blender 5.2 regressions.
- [~] **D04** `remove_unwanted_bones` don't silently drop influence; `drop`, `transfer`, `normalize`, or reject policy; `_` + `nub`; `toehelper`; comments; preserve intentional `_`; children rest/pose; rename/collision. *(conservative `reject` policy cancels influenced removals before scene changes; unrelated groups + no-influence removal verified; safe `reject` selected, `drop` / `transfer` / `normalize` not implemented; full matching + intentional `_` + children rest/pose + rename/collision pending)*
- [~] **D05** `comment_out_nub_bones` matching source names `nub`, `toehelper`, `heel`, BCRY `__`, `.001`, case; `_`; vertex group rename + armature modifier; groups; original `Bip01` vs `Bip01__`; preserve object parent. *(numeric `.001` suffix stripping for matching + `heel`; matching + output + malformed/plain/already-commented checks; vertex-group renames now include Armature-modifier meshes; object-parent preservation; children rest/pose + rename/collision policy pending per D04; original `.001` output form not verified in CryEngine)*
- [~] **D06** `remove_unwanted_bones` object iteration check `obj.parent` only; check `ARMATURE` modifier + object `parent`; `matrix`; disabled bones; groups; children. *(group removal uses `_object_uses_armature` for object-parented + Armature-modifier meshes; unrelated groups preserved; verified Blender 5.2 regression; matching policy + disabled bones + matrix/rest/pose + children + influence preservation pending; group removal currently discards influence pending D04)*
- [ ] **D07** `_enter_edit`, all rigging mutations: preserve/restore selection + active + mode + scene frame; per-exception; no global selection loss; armature name; state.
- [ ] **D08** `reparent_twist_bones` hardcoded map + alias + `ForeTwist1/2`, `UpperTwist`, `R Up arm`, CryEngine `__`, `.001`, L/R case; preserve child + pose rest transforms; no-op; collisions; no parent.
- [ ] **D09** `mirror_weapon_bone` original X-mirror verified; source `weapon_bone`, `Weapon Bone`, `weapon bone`, `_`; alt name; mirrored parent; `.001`; custom properties; bone collections; constraints; keyframes; attachments; local/world + armature transforms; pose/rest.
- [ ] **D10** `bake_deformation_to_bones`: original output kind; selected vertices; armature + shape + modifier eval; evaluated vertex count equal source; output rest location; output names; collision; collection; frame start/end/restore; evaluated object matrix; exception; created outputs; timeline output keyframes.
- [ ] **D11** `apply_animation_scale`: no `animation_data`, no action; `original_action`; slotted actions; name `_scaled`; output replaces active + original not clearly restored; NLA; constraints; no existing `+bcry`; returned references; action `fake_user`; remove only created + `+bcry`; scene restore; correct scale + output check.
- [ ] **D12** `add_root_bone`: active checks; root exists; root at origin; bone collections; root bone rest; `.001`; mesh re-parent preserving `matrix_world`, `matrix_parent_inverse`, `matrix_basis`; pose restoration.
- [ ] **D13** `add_locator_locomotion`: root child; created `COPY_LOCATION` / `COPY_ROTATION` returned refs; `movement_bone`; CryEngine axis/sign; `subtarget`; `target`; constraint name; frame; no active; collision.
- [ ] **D14** `physicalize_skeleton` + `clear_skeleton_physics`: armature checks; collection; child mesh vs CHR membership; `_boneGeometry`, `_Phys`, `X_Phys`, `X_Phys.001`, `.001`; name uniqueness; selection policy; `pose_position`; physic proxy transforms in armature/bone local + `matrix_world`, `matrix_parent_inverse`; material reuse; proxy type + render + physics test; original scene + failed stage.
- [ ] **D15** `prepare_biped_skeleton`: Blender `Bip01 ` names; `__`; renaming iteration `.001`; hierarchy + parents; mesh re-parent preserving transforms; aliases; original CryEngine names.
- [ ] **D16** `fix_bone_orientations`: currently added; verify actual `.chr`, stored `.chr` axes + preserve length, scale + renames + `.001`, custom shapes, armature transforms; no source conservative fallback correctness.
- [ ] **D17** `fix_bone_orientations` source + `Topology Fallback`, `Preserve Bone Length`, `Source CHR`, explicit path; `.chr` skeleton matching + case + renames.
- [ ] **D18** Original CryRiggingTools unimplemented list: bone navigator + hierarchy diagnostic + root/child + `numChildren` + weight diagnostic + weapon/root info; `matchPivot`; `zeroOut`; `clampTimeline*`; `Copy/Paste Controller`; `reduceKeys`; Biped `Figure Mode`, `Hide Biped`, `Bip Motion`, `Convert Biped`, `In Place`, `Convert Hierarchy`, `Rotate Selected Meshes`; `Wire FP Hands Twist`; `Select Weapon`; `LocoMan`; `CDF Data`; physics parent frame; Smart Objects; CGF Metadata; `Blend All Bones`.
- [ ] **D19** BCRY physicalize / proxy `UDP`, `phys_proxy`, `CryEngine_*` metadata roundtrip + output verification.
- [ ] **D20** Rest vs pose + parent + nonuniform + negative scale + shear + armature object scale + shared mesh tests for all rigging.

---

## E. Batch export

- [~] **E01** `_detect_bone`, `use_bone_detection`, `bone_names`, `detected`, `bcry_batch_detected_bone`, `_detect_bone` output no consumer; implement original `Detect`, `+`, `-`, bone selection / output rigging or remove misleading UI + docs. *(original `+` / `-` filters; scene key + detection; output bone selection not yet wired)*
- [~] **E02** No export node + empty + non-mesh + no mesh accepted + counted `exported`; check-only no issue; explicit empty policy. *(no-export-node rejected; no-polygon/no-mesh policy not verified)*
- [~] **E03** `keep_subfolders=false` output collision + sidecar collision; `X` vs `X.001`; case; duplicate stems; output preexisting; output inside source; symlink; atomic no-overwrite. *(claimed-output + case collision checks; sidecars + preexisting + atomic pending)*
- [~] **E04** `check_only` no per-file `checked/pass`, `failed`, `exported`, `skipped`, `missing`; no log report file; check-only exception policy; restore output. *(checked/passed/skipped/failed; `missing`, report file pending)*
- [x] **E05** No file-list input; only recursive folder + pattern; no pre-export script; no `Check` + `Batch` separation parity; no `Plus` / `Minus`. *(file list + pre-export + `check_only` + `+`/`-`; per-file listed `.blend`; not full Max UI parity)*
- [ ] **E06** Per-file exception type coverage; malformed blend + permissions + corrupt + invalid name + invalid mesh + material + RC + output `mkdir` + restore; don't catch `KeyboardInterrupt`; per-file vs stop policy; preserve traceback; restore per file; `check_only` injection.
- [ ] **E07** `file_pattern` validation; `**`, absolute, `..`, empty, `.`; recursive scan includes generated + output + `.blend1`; `Path.rglob` errors.
- [ ] **E08** Blender `//`, `~`, `.`, `..`, empty `source` + `output`; `output=Path.cwd`; `bpy.path.abspath`; source==output; output nested source; `relative_to` case; source root.
- [ ] **E09** Batch `_export_config` incomplete/mismatched fields; `game_dir`; `rc_path`, `texture_rc_path`, `save_dae`, `disable_rc`, `make_layer`, `make_chrparams`, `make_cdf`, `convert_textures`, `generate_materials`, `include_material_textures`, `save_tiffs`, `run_in_profiler`, `is_animation_process`, `vcloth`, `fix_weights`, `custom_normals`, `use_f32`, `8weights`, `merge`, `selected`, `apply`; output `.dae`, RC target `.cgf/.chr/.skin`, `.cga`, `.anm`, `.i_caf`; material generation.
- [ ] **E10** Batch `check_only` doesn't run `validate_scene` after original scene restore? per-file validation enough; `check_only` no output; `check_only` no pre-export script.
- [ ] **E11** Batch output naming `.dae` vs requested CryEngine type; `_LODx`; `.chr`, `.skin`, `.cga`, `.anm`, `.i_caf`, `.morph`, `.morphs`; group node scanning.
- [ ] **E12** `restore_original` output generated in source `.import.log`, `.blend1`, `.dae`, `.rcdone`; only original scene restored not scene source directory artifacts; output cleanup.
- [ ] **E13** Batch `bl_options UNDO` can't undo `bpy.ops.wm.open_mainfile` + disk side effects; safety.

---

## F. Animation

- [~] **F01** **BLOCKER** `BCRY_OT_export_animations.Config` missing `export_selected_nodes`, plus inherited required attrs (`apply_modifiers`, `custom_normals`, `include_material_textures`, `fix_weights`, `save_tiffs`, `legacy_rc`, `make_chrparams`, `make_cdf`, `make_layer`, `save_dae`, `convert_textures`, `generate_materials`, `is_animation_process`, `vcloth`, `use_f32`, `eight_weights`, `merge`, `export_check`, `game_dir`, `rc_path`, `texture_rc_path`, `run_in_profiler`, `save_dae`); check actual error sequence.
- [x] **F02** **BLOCKER** Blender 5.2 `Action.fcurves` removed; slotted `Action.slots`, `layers`, channel bags; `_get_animation_attribute`, `_create_animation_node`, `_create_sampler`, `_export...` must read correct slot/channel. Both `.i_caf`, `.anm`, pose + object + armature + root + child.
- [ ] **F03** `_get_animation_rotation` raw `rotation_euler`; `rotation_mode`, quaternion + axis-angle + euler order; visual keying; sampled evaluation; `Fix Bone Orientations`; parent-space + armature-space + world-space + pivot + scale + rest conversion.
- [ ] **F04** `_get_animation_location`, `_get_animation_scale`, transforms; output axis remapping + units; fakebones + process_animation + CryEngine expectations.
- [ ] **F05** Sampling only existing keyframes per axis; output every frame where required; `step`; tangent conversion; interpolation `CONSTANT`, `LINEAR`, `BEZIER`; in/out slopes + infinities; `extrapolation`; keyframe `handle`, `handle_type`; time vs value; FPS.
- [ ] **F06** `_export_library_animation_clips_and_animations`, clips + `Node_Start`, `Node_End`, `Node_Motion`, markers; custom range + scene range; `.anm`, `.i_caf`, `.caf`, `.cryasset`; `Motion` + `CAF` + `ANM`.
- [ ] **F07** `_export_library_animation_clips_and_animations` + `_export_instance_animation_parameters`, `_export_instance_parameter`, `scene_frame_rate`, `use_custom_fps`, FPS; `scene.frame_start`, `scene.frame_end`, `frame_step`; restore `frame_current`, `frame_subframe`, `frame_start`, `frame_end`, `frame_current`; `scene.frame_set`; event + marker restoration.
- [ ] **F08** Animation scene restoration incomplete; no `try/finally` inside animation `export`, `add_fakebones`, `process_animation`, `apply_animation_scale`; `remove_fakebones`; generated helpers; action keys; selection + mode + active; pose + armature scale + constraints; name + shape changes.
- [ ] **F09** Animation `_prepare_for_export`, `clean_file`, `add_fakebones`, `remove_fakebones`, `remove_unused_actions`, `remove_unused_meshes`, `fakebone`; `get_animation_export_nodes`, `get_export_nodes`, `just_selected`; no `export_selected_nodes` in animation operator.
- [ ] **F10** Animation output test `.i_caf`, `.anm`, `.caf`, `.cryasset`, `.chrparams`, `.cdf`, CryEngine RC + actual animation playback + reimport + curve duration + keys.
- [ ] **F11** `get_keyframes`, `set_keyframes`, `process_animation`, `apply_animation_scale`, `fakebones`, `set_keyframe`, `get_fakebone`, `remove_unused_actions` correctness + slotted Action support + collisions + output name + root + child + frame order.
- [ ] **F12** Animation operator `BCRY_OT_export_animations` `invoke`, `execute`, `BCryException`, `CANCELLED`, `FINISHED`, export checks, output path `.dae`, `save_dae`, disable RC + no RC + `Path` + output name + `.anm`, `.i_caf`.
- [ ] **F13** `CrytekDaeAnimationExporter`, `dae_base`, `materials` construction missing fields as F01.
- [ ] **F14** Full CryMorph pose-driven keyframes + MaxPluginTools not animation-export parity.

---

## G. Resource Compiler

- [x] **G01** `RCInstance.__recompile` `.chr`,`.skin` uses `subprocess.Popen`, doesn't wait/check return code + outputs; `.cgf/.cga` first-pass verified only; `.chr/.skin` second-pass failure can't cancel. `RC errors cancel export`.
- [ ] **G02** `RCInstance.__recompile` `.i_caf` temporary `.caf`, `.animsettings`, `.$animsettings` can remove pre-existing + unrelated; called in wrong export mode; name matching + restore.
- [x] **G03** `run_rc(params=None)` `.extend(None)`; empty params; list vs string; command list construction; file list.
- [x] **G04** `vcloth_pre_process` `"/wait=0 /forceVCloth"` single argv; needs two.
- [ ] **G05** `_wait_for_rc` no timeout/kill; no output capture; no return-code details + output validation; `process.wait` failure; `Popen` close; `NoRcSelectedException` chain; `FileNotFoundError` + `OSError`.
- [ ] **G06** `RCInstance.convert_tif`, `_TIFConverter`: `save_tiffs` ignored; currently `texture_rc_path`; original image `file_format`, `filepath`, `filepath_raw`, `name`, pixels; temp `mkdtemp`; `save`; `_invert_green_channel_safe`; `_ddn`, `_ddna`, `_ddna` alpha; temp cleanup success/failure; `os.removedirs` vs `os.rmdir`; per-image exception swallowed; generated DDS verification; source TIF preservation.
- [ ] **G07** `_DAEConverter` generated `.chrparams`, `.cdf`, `.lyr`, `.rcdone`, `.dae`, `.rcdone`, `.anm`, `.cryasset`, `.caf`, `.animsettings`, `.$animsettings`, `.mtl`; `overwrite`; no atomic; no `try/finally`; no created-file tracking; output collision; no output verification; output `save_dae=false`.
- [x] **G08** `_DAEConverter.__rename_anm_files` source + dest `.anm`, `.cryasset` checks + order + rollback + `os.remove` + `os.rename`; output name + `.cryasset` extension; existing dest `.anm` + missing `.cryasset`; no created checks. *(source `.anm` + source `.anm.cryasset`; source pair complete + file checks; source `.anm` renamed first + source `.anm.cryasset`; dest `.anm` + dest `.anm.cryasset`; `.anm.cryasset`, not bare `.cryasset`; `get_geometry_animation_file_name` + `get_cryasset_animation_file_name`; existing dest `.anm` / `.anm.cryasset`, `.anm` only, `.cryasset` only, both + neither; backup originals + restore; rollback source + created + original + backups; independently collected restoration errors + original-exception preservation + `add_note`; created output nonempty checks; injected `os.rename`; real `.anm` source naming verified; actual CryEngine `.anm` rendering remains **G11**)*
- [ ] **G09** Path handling `RCInstance.convert_dae`, `filepath`, `dae_path`, `output_path`, `__filepath`, `__dae_path`, `__doc`, `make_layer`, `.lyr`, `.rcdone`, `.anm`; relative + absolute; Blender `//`; `bpy.path.abspath`; `get_absolute_path`, `get_absolute_path_for_rc`, `normalize_path`, `build_path`; `.`, `..`, `~`, UNC, POSIX, drive, case; output `.DAE`.
- [ ] **G10** Non-Windows `z:` + Wine output `.dae`, `.rcdone`, `.lyr`, `.anm`, `.cryasset`, `.caf`, `.animsettings`, `.$animsettings`, output scanning + local `os.remove/os.rename` vs `z:`; `source_root`, `target_root`, `cwd`. **[!] external Wine/CryEngine required.**
- [ ] **G11** RC invocation `/source`, `/sourceroot`, `/targetroot`, `/platform`, `/refresh`, `/verbose`, `/threads`, `/vertexindexformat`, `/forceVCloth`, `/wait`, `rc_dir`, `cwd`, `env`, output root; run actual BCRY output inside CryEngine project; generated `.mtl`, `.cryasset`, `.chr`, `.skin`, `.cga`, `.cgf`, `.anm`, `.caf`. **[!] CryEngine validation.**
- [ ] **G12** RC `.tif`, `.dds`, `_ddn`, `_ddna`, `_spec`, `_diff`, `_blender_normal`, green inversion; `is_normal_map` only `_ddn`, `_ddna`; source `.tif`, `.png`, `.jpg`, `.tga`, `.tiff`; packed + generated + relative + Unicode + collision; `convert_image_to_dds`.
- [ ] **G13** `RCInstance._invert_green_channel_safe`, `pixels`, `numpy`, byte/float; `_ddn`, `_ddna`, `_blender_normal`; exporter re-export; source pixels; image `.copy`; preview pixels; source original not modify.
- [ ] **G14** `generate_mtl_files`, `.mtl`, `PublicParams`, `Specular`, `Emissive`, `Shininess`, `Opacity`, `Diffuse`, `Shader`, `SurfaceType`, `GenMask`, `StringGenMask`, `MtlFlags`, `MatTemplate`, `MaterialLOD`, `Normal`, `Bumpmap`, `Specular`, `Detail`, `TexMod`, `Filter`, `Name`, `physProxyNoDraw`, `Nodraw`; CryEngine shader output; full matching.
- [ ] **G15** `RCInstance` errors + `bcPrint` + `logger`; secrets not printed; output verbosity; temporary logs; `.rcdone`; `.cryasset`.

---

## H. Importer

- [ ] **H01** `.cdf`, `.cga`, `.cgf`, `.chr`, `.skin` importer robustness; real C3 scan results; `.cga` sample needed; hard/custom normals + smooth + UV + custom normals verified; no rendering pixel diff.
- [ ] **H02** **Real scan failures** classify + test missing target + skeleton mismatch; `_read_skin` strict weighted bones policy `reject` / `drop + renormalize` / `remap` / `partial`; actual `skeleton_*_generic` choices.
- [ ] **H03** `_read_skin` missing bone raises; `used_skin_bones`, `skin_to_rig`, `rig_group_by_name`; bone matching `.001`, `_`, `__`, case; FCL + L_Pectoralis; parent + rest + influence transforms; armature skeleton matching.
- [ ] **H04** `_resolve_asset` huge checked list; truncate + debug; `FileNotFoundError` message + contextual root; reference `""`, `.`, `..`, `~`, `/`, `\`, case, Unicode; CryEngine `objects`, `Objects`, `civilians`, `civillians`; source root.
- [ ] **H05** `_resolve_mtl_path`, `_resolve_material_texture`, `_find...`, `TEXTURE_EXTENSIONS`; `.tif`, `.tiff`, `.dds`, `.png`, `.jpg`, `.jpeg`, `.tga`; `_ddn`, `_ddna`; generated `.tif`, `.dds`; `File` extension substitution; `.mtl` recover + truncated XML.
- [ ] **H06** `_read_mtl` `Shininess`, `Opacity`, `Diffuse`, `Specular`, `Emissive`, numeric finite + type + clamp + contextual per-material error; `_parse_mtl_color`; `_parse_cdf_vector`, `_parse_cdf_int`.
- [ ] **H07** `_read_mtl` `MtlFlags`, `Shader`, `SurfaceType`, `GenMask`, `StringGenMask`, `MatTemplate`, `PublicParams`, `MaterialLayers`, `Textures`, `TexMod`, `Filter`, `Map`, alias `Bumpmap`, `NormalMap`, `Emittance`, `SubSurface`, `Detail`, `Height`, `Opacity`, `Alpha`, `Specular`, `Diffuse`.
- [ ] **H08** `_create_blender_material` full Principled conversion; roughness/shininess correctness; specular + emissive + opacity + diffuse + normal + `_ddn`,`_ddna`; `_load_normal_map_image`; packed + generated + original source; `_MATERIAL_IMAGE_CACHE` key; DDS + BC5 + streamed mips + format + alpha; `_decode_bc4_block`.
- [ ] **H09** CGF + SKIN + legacy C3 format tests; `MESH_CHUNK_DESC_0745`, `0800`, `0801`, `P3S_C4B_T2S`, position + normals + UV + indices + subset + material; invalid/truncated counts + offsets + scale + winding + custom normals + UV per-corner + per-vertex; `.cga` + `.cdf`.
- [ ] **H10** CGF `mesh_objects[0]`, empty `MESH_IS_EMPTY`, all empty; no mesh output; material reference; `mesh_objects` cleanup; `bpy.context.view_layer.objects.active`.
- [ ] **H11** `_read_cdf_attachment_records`; `Model`, `AttachmentList`, `AName`, `Type`, `Binding`, `BoneName`, `Position`, `Rotation`, `RelPosition`, `RelRotation`, `Rel...`, `Flags`, `Material`, `MaterialLOD*`, `simBinding`, `ProxyParams`, `ProxyPurpose`, unknown raw attrs; `CA_BONE`, `CA_FACE`, `CA_SKIN`, `CA_PROX`, `CA_PROW`, `CA_VCLOTH`, `CA_INVALID`; binding type dispatch + empty + unresolved + metadata socket + transform matrix; `_cdf_attachment_matrix`; attachment object transforms + `_apply_cdf_attachment`.
- [ ] **H12** `_create_skin_mesh` + `_create_cgf_attachment` + `_create_cdf_attachment_empty`; `matrix_world`, `matrix_parent_inverse`, `parent`, `parent_type`, `parent_bone`; `_apply_cdf_attachment`, rest pose + inverse transforms; object + armature scale.
- [ ] **H13** `_create_armature`; CryEngine bones + rest + pose + length + axis + roll + parent + `.chr` + `.skin`, `.cdf`; `_read_bones`; `_apply_orientations`; `_source_chr`; `_normalize_bone_name`; hidden + collections + custom; `Player_SDK`.
- [ ] **H14** `_read_cgf`, `_read_skin`, `_read_cgf_0745`, `_read_cgf_0745_from_chunks`, `_read_cgf_0745_mesh`; malformed + truncated + integer + endian + UTF-8 + float + NaN + finite; `struct.error`; error wrapping + cause.
- [ ] **H15** `_configure_file_logging`; remove/replace source-side `.import.log`, `mode="w"`, truncate, create for failed; user log dir; `mode="a"`; unique; `try/finally`; `LOGGER` handlers + `propagate`.
- [ ] **H16** `.chr`, `.skin`, `.cgf`, `.cdf`, `.cga`, `.skin` importer operator exception type; `CANCELLED`; `report`; state; `FileNotFoundError`; `ValueError`; `TypeError`; `KeyError`; `IndexError`; `AttributeError`; `OverflowError`.
- [ ] **H17** `_read_cdf`, `_read_cdf_attachment_records`, `_read_cdf_skin_attachments`, `_read_cdf_skin_attachments`; CryEngine-specific CDF versions; root `.chr` reference matching `chr_path_override`; `.chr` source selection; attachment names + `.001`.
- [ ] **H18** Importer output generated `.import.log`, no unrelated modifications; `.blend` user file safety; output collection `.001`; name collisions; cleanup.

---

## I. Core / utilities

- [x] **I01** `BCryException` call `super().__init__(message)`, `.args`, `what`, `__str__`, `__repr__`, pickle + copy + chaining + Blender report + logger `!r`; message type.
- [~] **I02** `bcPrint`, `OutPipe`, `logger`: print plain message, multiline, quotes, Unicode, non-string, `repr`, level validation, original error preservation, output + `report`; remove noisy prints.
- [ ] **I03** `restore_scene_state`: full restore + no failure mask; property + mode + `EDIT_MESH`, active + selected + collection + frame + hidden + name; generated outputs.
- [ ] **I04** `scene_state`, `_snapshot_origin_transforms`, `_write_transforms`, `_prepare_for_export`, `add_fakebones`, `remove_fakebones`, `clean_file`, `_export_meshes`, `_MATERIAL_IMAGE_CACHE`, generated + temporary + original name maps.
- [~] **I05** Legacy `.cfg` **unrestricted `pickle.load`**, `os.remove`, `.cfg`, `bcry.json`; `RestrictedUnpickler` or drop; schema; malicious pickle; atomic; backup; legacy only on validated success; type + allowed key; read-only + save errors.
- [ ] **I06** `Configuration`, `_CONFIG_PATH`, `_CONFIG_FILEPATH`, `RC_PATH`, `GAME_DIR`, `TEXTURE_RC_PATH`, `texture_rc_path`, `rc_path`, `configured`, `save`, `__load`, `__getattr__`, `__setattr__`, `VERSION`, type checks; `bpy.utils.user_resource(create=True)` at import.
- [ ] **I07** `replace_invalid_rc_characters`, `replace_phys_material`, `get_material_parts`, `extract_bcry_properties`, `remove_bcry_properties`, `is_bcry_material`, `is_bcry_material_with_numbers`, `is_bcry_material_with_phys`, `get_material_name`, `get_material_physic`, `set_material_physic`; regex syntax `[^.^_^$...]`; accents; mapping; `__`; `.001`; `Phys...`.
- [ ] **I08** `normalize_path`, `build_path`, `get_absolute_path`, `get_absolute_path_for_rc`, `make_relative_path`, `trim_path_to`, `get_path_with_new_extension`, `trim_path_to`, `safe_path`, `os.path`, `pathlib`, `bpy.path`, `os.removedirs`, `os.remove`, `os.rename`; `.replace("/.",".")`, leading `/`, UNC, `z:`, `.`, `..`, `//`, `~`, Windows + POSIX + Blender paths; path containment + case + symlinks + reserved + collision.
- [ ] **I09** `get_custom_normals`, `get_normal_array`, `check_sharp_edges`, `get_tessfaces`, `bcry_split_modifier`, `remove_bcry_split_modifier`, `get_export_mesh`, `get_bmesh`, `clear_bmesh`, `remove_unused_meshes`, `remove_unused_actions`, `get_armature`, `get_armature_for_object`, `override`, `deselect_all`, `set_active`, `recover_bone_layers`, `activate_all_bone_layers`; correctness + tests.
- [ ] **I10** `get_material_groups`, `sort_materials_by_names`, `get_materials`, `material_counter`, `include_textures`, `include_material_textures`, `convert_textures`, `save_tiffs`, `get_textures`, `is_valid_image`, `get_image_path_for_game`, `color_to_xml_string`, `get_material_color`, `get_material_attribute`, `_set_node_input`, `_create_attribute_node`, `_create_color_node`, `_create_texture_node`, `_write_surface_and_sampler`, `_write_phong_node`, `export_library_images`, `_write_texture_nodes`, `generate_mtl_files`, `_create_double_sided_extra`, `set_public_params`.
- [ ] **I11** `Morph Tools`, `Batch`, `Rigging`, `MaxPluginTools`, `Export Check`, `Bone Ops`, `Mesh Ops`, `Proxy`, `Material`, `Validation`, `Export` operator class registration + reload + no active + no selection + mode + UNDO + `report` + `RETURN_OPERATOR` + UI labels + menus + properties; generated output; error handling.
- [ ] **I12** `morph_ops`, `rigging_ops`, `batch_ops`, `validation`, `bone_ops`, `mesh_ops`, `material_ops`, `proxy_ops`, `export_ops`, `import_ops`, `max_plugin_tools.*`, `engine`, `importer`, `exporter`, `core`, `ui`; full project `pass`, `print`, `NotImplemented`, TODO/FIXME scan; hidden tests.
- [ ] **I13** `SuperArray`, `GeomDecal`, `FlowPaint`, `Abnormals`, `MaxPluginTools` verified findings + unverified conventions.

---

## J. MaxPluginTools verified findings

### GeomDecal

- [ ] **J01** Original projector `hide_viewport`, `hide_render`, selection + active not restored; original projector remains hidden; partial outputs on exception.
- [ ] **J02** `_reproject_uvs` local bbox vs `matrix_world`, scale, `projection_size`, `use_projection_size`, `_create_temp_projector`, `proj_min`, `proj_max`, `size_x`, `size_y`, tiling + offset + rotation + asymmetric + translated + nonuniform.
- [ ] **J03** `_filter_by_angle` normal inverse-transpose + reflection + projector scaling + `proj_z_world` + side + order; `_apply_modifier` return `CANCELLED` + empty output; `mesh_push`, `mesh_matid` `1` vs `0`, material assignment; output normals + UV.
- [ ] **J04** `_get...`, temporary projector + mesh + modifier cleanup + output on failure; original Boolean + attributes + custom normals.

### FlowPaint

- [ ] **J05** Brush radius local vs world; `matrix_world.to_scale().x`, negative + nonuniform + object scale + rotation + translation + parent; `_paint_direction`, `_falloff_value`, `strength`, `size`, `mirror`, `mode`.
- [ ] **J06** Normals `matrix @ normal`, bitangent, tangent frame + sign + inverse-transpose + shear + `calc_tangents`, UV-less; world-space `hit`, `direction`, `mirror_x/y/z`, `_paint_direction`, `mirror`; match original MaxPluginTools.
- [ ] **J07** `Col` + `FLOAT_COLOR`, `BYTE_COLOR`, CORNER + POINT conflict `Col_CORNER`, `VertexIllumination`, `Alpha`; `_get_flow_layer`, `_read_color`, `_write_color`, backup + cancel; `_cancel_stroke`, `_finish`, `_start_modal`, `_finish_stroke`, original active color + mode + selection + overlay; exception.
- [ ] **J08** `_falloff_value`, `_falloff`, `_apply`, `_stroke`, `_modal`, ESC + right-click + cancel + mouse outside + repeated stroke; output exporter active color.

### Abnormals

- [ ] **J09** `_convert_legacy_colors` UV packing `rgb=(u,v,v)`; verify original MaxPluginTools packing + `_match_legacy_color`, legacy `LEGACY_GROUP_COLORS`, `LEGACY`, `UV`, `Color`, `Illumination`, `Alpha`, `VertexIllumination`, `Col`.
- [ ] **J10** `_read_group_value`, `_write_group_value`, `_read_color_value`, `_write_color_value`, CORNER + POINT, BYTE + FLOAT; `Alpha` alpha channel vs average RGB; output `BCRY` convention; exporter reads active color only; externally created layers.
- [ ] **J11** `_apply_auto_chamfer`, `mesh_ops`, BMesh color layer + `float_color`, created faces, sharp + smoothing + material + custom normals + selection restore; `mesh.shade_smooth`, `mark_sharp`, `material_index`.
- [ ] **J12** `_get_uv_layer` `UV_LAYERS_MAX`, `uv_layers.new()` `None`, infinite loop; invalid `recorded_channel`, `recorded_uv`, saved ID properties `load_uv`, `save_uv`, `clear`, `hotkey`, name collisions `UV*`, safe `int`, `max=99`.
- [ ] **J13** `_abnormals_set_overlay`, `show_normals`, `show_normals_size`, `viewport`, `_abnormals_draw`, overlay + GPU restore + mode + exception; original active; keymap conflicts + register/unregister + hotkeys + group + color; `select_abnormal_group`.
- [ ] **J14** `_apply`, `_clear`, `_save`, `_load`, `_chamfer`, `_hard_chamfer`, `_select`, `_set_group`, `_toggle`, group `1-4`, clear groups, legacy aliases `assign_abnormal_group`, `flow_paint`, `create_decal`, etc.

### SuperArray

- [ ] **J15** `_random_axis_value`, `min`, `max`, `positive`, `negative`, `distribution`, `nan`, inf, `min > max`, `0`, `count`, `seed`, per-stream seeds; generated random scale + rotation + offset + flip.
- [ ] **J16** Pool mesh transforms `matrix_world`, pivot, origin + scale + rotation + translation + local rest; output `matrix_world=source0`; pool output space; source color + UV + material + per-corner + point + `BYTE_COLOR`; output name collisions + output collection + exception.
- [ ] **J17** `copy_type`, `copy_distance`, `copy_distance_exact`, `copy_distance`, `spacing_bounds`, `spacing_pivot`, `spacing`, `count`, output span; original SuperArray semantic verification.
- [ ] **J18** `_apply_rotation`, `base_rotation`, `incremental_rotation`, random rotation XYZ + order + `flip_x`, `flip_y`, `flip_z`, negative determinant + face reversal + `flip`, random `scale_min`, `scale_max`, `scale`, output mesh `update`, custom data; max cap.
- [ ] **J19** `_source...`, source mesh rest + evaluated + shape + generated + output; original MaxPluginTools parity + CryEngine output tests + reproducible screenshot tests.

---

## K. Documentation + packaging

- [ ] **K01** Document actual implemented vs original unimplemented features; don't claim “all” while partial.
- [ ] **K02** README tests, Blender 5.2, `ruff check`, `ruff format`, `compileall`, `git diff`, install + reload + CryEngine + Wine + `.cga`, `.anm`, `.i_caf`, `.chr`, `.skin`, `.cdf`, `.cgf`, morph + batch + rigging usage + safety + logs.
- [ ] **K03** `bl_info`, version, license header `Mikołaj`, `Özkan`, source license, importer provenance `README` license warning; package name; CryEngine target + Blender target.
- [ ] **K04** `.gitignore`, generated `.import.log`, `.blend1`, `.dae`, `.rcdone`, `.lyr`, `.tif`, `.caf`, `.anm`, `.cryasset`, `__pycache__`, ruff cache, temp; don't commit test artifacts; don't touch `Player_SDK_Test.blend`.
- [ ] **K05** `AUDIT_REPORT.md` maintain accurate statuses + verified vs suspected + external blockers + test evidence + no false completion.

---

## Real-data scan baseline

```text
790 checked / 790 chunk-level OK
773 checked / 17 full-import failures
```

```text
CGF   250
SKIN  410
CHR    22
CDF   108
CGA     0 in requested human directory
```

Full scan `790`:

```text
CGF 250/250   SKIN 410/410   CHR 22/22   CDF 94/108
```

17 failures, all CDF:

- **13** referenced targets verified absent in supplied C3 root
- **4** skeleton / weighted-bone incompatibilities:
  - `cell_flanker_pockets.cdf`: `FCL_Brow_L`, `skeleton_male_generic`
  - `nanosuit_v2_barnes_nohelmet.cdf`: `L_Pectoralis`, `skeleton_male_generic`
  - `nanosuit_v2_CharEdit.cdf`: `L_Pectoralis`, `skeleton_male_generic`
  - `nanosuit_v2_prophetHead.cdf`: `L_Pectoralis`, `skeleton_male_generic`

Root scanned:

```text
E:\_BlackBox\CE_Test\C3_37_Edit\C3\Objects\characters\human
```
