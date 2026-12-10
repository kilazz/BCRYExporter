# ------------------------------------------------------------------------------
# Name:        operators/batch_ops.py
# Purpose:     CryTools Batch Export port
# ------------------------------------------------------------------------------

from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import bpy
from bpy.props import BoolProperty, StringProperty

from ..core.config import Configuration
from ..core.logger import bcPrint
from ..exporter import dae_geometry as export
from ..exporter.validation import blocking_issues, validate_scene


def _detect_bone(filename, bone_names):
    stem = Path(filename).stem.casefold()
    for bone in bone_names:
        token = bone.strip().casefold()
        if token and token in stem:
            return bone.strip()
    return None


def _export_config(filepath, output_dir, run_rc):
    return SimpleNamespace(
        filepath=str(filepath),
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
        disable_rc=not run_rc,
        save_tiffs=False,
        run_in_profiler=False,
        is_animation_process=False,
        bcry_version="batch",
        rc_path=Configuration.rc_path,
        texture_rc_path=Configuration.texture_rc_path,
        game_dir=str(output_dir),
    )


class BCRY_OT_batch_export(bpy.types.Operator):
    """Batch validate/export CryEngine assets from .blend files."""

    bl_label = "Batch Export"
    bl_idname = "bcry.batch_export"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    source_dir: StringProperty(name="Source Folder", default="", subtype="DIR_PATH")
    output_dir: StringProperty(name="Output Folder", default="", subtype="DIR_PATH")
    file_pattern: StringProperty(name="Pattern", default="*.blend")
    keep_subfolders: BoolProperty(name="Keep Subfolders", default=True)
    check_only: BoolProperty(name="Check Only", default=False)
    run_rc: BoolProperty(name="Run Resource Compiler", default=False)
    use_bone_detection: BoolProperty(name="Detect Bone From Filename", default=False)
    bone_names: StringProperty(
        name="Bone Names",
        description="Comma-separated bone tokens detected in filenames",
        default="",
    )
    restore_original: BoolProperty(name="Restore Original File", default=True)

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        source = Path(self.source_dir).expanduser().resolve()
        output = Path(self.output_dir).expanduser().resolve()
        if not source.is_dir():
            self.report({"ERROR"}, "Source folder does not exist.")
            return {"CANCELLED"}
        if not self.check_only and not output.is_dir():
            output.mkdir(parents=True, exist_ok=True)

        original = Path(bpy.data.filepath).resolve() if bpy.data.filepath else None
        bone_tokens = [
            name.strip() for name in self.bone_names.split(",") if name.strip()
        ]
        files = sorted(
            path for path in source.rglob(self.file_pattern) if path.is_file()
        )
        if not files:
            self.report({"WARNING"}, "No files matched the pattern.")
            return {"FINISHED"}

        exported = 0
        skipped = 0
        for path in files:
            try:
                bpy.ops.wm.open_mainfile(filepath=str(path))
            except (OSError, RuntimeError, ValueError) as exception:
                bcPrint(f"Batch: cannot open '{path}': {exception}", "warning")
                skipped += 1
                continue

            detected = None
            if self.use_bone_detection:
                detected = _detect_bone(path.name, bone_tokens)
                if detected:
                    bpy.context.scene["bcry_batch_detected_bone"] = detected
                elif "bcry_batch_detected_bone" in bpy.context.scene:
                    del bpy.context.scene["bcry_batch_detected_bone"]

            issues = validate_scene(selected_only=False)
            blocking = blocking_issues(issues)
            for issue in issues:
                bcPrint(
                    f"Batch '{path.name}': {issue.format()}",
                    "error" if issue.blocking else "warning",
                )
            if self.check_only:
                if blocking:
                    skipped += 1
                continue
            if blocking:
                skipped += 1
                continue

            relative = path.relative_to(source)
            if self.keep_subfolders:
                target = output / relative.parent / (path.stem + ".dae")
            else:
                target = output / (path.stem + ".dae")
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                export.save(_export_config(target, output, self.run_rc))
            except (OSError, RuntimeError, ValueError) as exception:
                bcPrint(f"Batch: export failed '{path}': {exception}", "warning")
                skipped += 1
                continue
            exported += 1

        if self.restore_original and original is not None and original.is_file():
            try:
                bpy.ops.wm.open_mainfile(filepath=str(original))
            except (OSError, RuntimeError, ValueError) as exception:
                bcPrint(f"Batch: cannot restore '{original}': {exception}", "warning")

        self.report(
            {"INFO"},
            f"Batch finished: {exported} exported, {skipped} skipped of {len(files)}.",
        )
        return {"FINISHED"}


classes = (BCRY_OT_batch_export,)
