# ------------------------------------------------------------------------------
# Name:        operators/batch_ops.py
# Purpose:     CryTools Batch Export port
# ------------------------------------------------------------------------------

import traceback
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from typing import ClassVar

import bpy
from bpy.props import BoolProperty, StringProperty

from .. import utils
from ..core.config import Configuration
from ..core.logger import bcPrint
from ..exporter import dae_geometry as export
from ..exporter.validation import blocking_issues, validate_scene


def _resolve_path(value):
    """Resolve ordinary, user-home, and Blender-relative (`//`) paths."""
    value = value.strip()
    if value.startswith("//"):
        value = bpy.path.abspath(value)
    return Path(value).expanduser().resolve()


def _detect_bone(filename, bone_names):
    stem = Path(filename).stem.casefold()
    for bone in bone_names:
        token = bone.strip().casefold()
        if token and token in stem:
            return bone.strip()
    return None


def _read_file_list(list_path, source_dir=None, pattern="*.blend"):
    """Read one .blend path per line; return found and missing paths."""
    list_path = Path(list_path)
    base_dir = Path(source_dir) if source_dir else list_path.parent
    selected = []
    missing = []
    for raw_line in list_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        for comment_marker in (" #", " ;"):
            if comment_marker in line:
                line = line.split(comment_marker, 1)[0].rstrip()
        if not line:
            continue
        candidate = Path(line).expanduser()
        if not candidate.is_absolute():
            candidate = base_dir / candidate
        candidate = candidate.resolve()
        if candidate.is_file() and candidate.suffix.casefold() == ".blend":
            selected.append(candidate)
        else:
            missing.append(str(candidate))
    return sorted(set(selected)), sorted(set(missing))


def _write_batch_report(output, lines):
    """Write the per-file batch log next to the exported assets."""
    if output is None:
        return None
    report_path = Path(output) / "batch_report.txt"
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report_path


def _run_pre_export_script(script_path, *, path, check_only, phase="First"):
    """Run an explicitly selected local Python pre-export hook."""
    script = _resolve_path(script_path)
    if not script.is_file():
        raise FileNotFoundError(f"Pre-export script not found: {script}")
    namespace = {
        "bpy": bpy,
        "Path": Path,
        "path": path,
        "check_only": check_only,
        "phase": phase,
        "ready2export": True,
    }
    code = compile(script.read_text(encoding="utf-8"), str(script), "exec")
    exec(code, namespace, namespace)  # noqa: S102 - explicitly user-selected local script
    return namespace


def _export_config(filepath, output_dir, run_rc):
    return SimpleNamespace(
        filepath=str(filepath),
        apply_modifiers=Configuration.apply_modifiers,
        export_check=Configuration.export_check,
        merge_all_nodes=False,
        export_selected_nodes=False,
        custom_normals=Configuration.custom_normals,
        use_f32_vertex_format=Configuration.use_f32_vertex_format,
        eight_weights_per_vertex=Configuration.eight_weights_per_vertex,
        vcloth_pre_process=Configuration.vcloth_pre_process,
        fix_weights=Configuration.fix_weights,
        export_for_lumberyard=Configuration.export_for_lumberyard,
        legacy_rc=Configuration.legacy_rc,
        make_layer=Configuration.make_layer,
        make_chrparams=Configuration.make_chrparams,
        chrparams_include=getattr(Configuration, "chrparams_include", ""),
        chrparams_anim_events=getattr(Configuration, "chrparams_anim_events", ""),
        chrparams_tracks_databases=getattr(
            Configuration, "chrparams_tracks_databases", ""
        ),
        remove_forward_motion=getattr(Configuration, "remove_forward_motion", False),
        make_cdf=Configuration.make_cdf,
        convert_textures=Configuration.convert_textures,
        generate_materials=Configuration.generate_materials,
        include_material_textures=Configuration.include_material_textures,
        save_dae=True,
        disable_rc=not run_rc,
        save_tiffs=Configuration.save_tiffs,
        run_in_profiler=Configuration.run_in_profiler,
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
    # No UNDO: batch opens other .blend files and writes to disk, which
    # Blender's undo stack cannot reverse.
    bl_options: ClassVar[set[str]] = {"REGISTER"}

    source_dir: StringProperty(name="Source Folder", default="", subtype="DIR_PATH")
    output_dir: StringProperty(name="Output Folder", default="", subtype="DIR_PATH")
    file_list_path: StringProperty(
        name="File List",
        description="Optional text file with one .blend path per line",
        default="",
        subtype="FILE_PATH",
    )
    pre_export_script: StringProperty(
        name="Pre-Export Script",
        description="Optional local Python script run before checking/exporting each file",
        default="",
        subtype="FILE_PATH",
    )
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
    detect_only: BoolProperty(name="Only Detected Files", default=False)
    detect_inverse: BoolProperty(name="Only Non-Detected Files", default=False)
    restore_original: BoolProperty(name="Restore Original File", default=True)

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        has_file_list = bool(self.file_list_path.strip())
        if not self.source_dir.strip() and not has_file_list:
            self.report({"ERROR"}, "Source folder or file list is required.")
            return {"CANCELLED"}
        if not self.check_only and not self.output_dir.strip():
            self.report({"ERROR"}, "Output folder is required.")
            return {"CANCELLED"}

        list_path = _resolve_path(self.file_list_path) if has_file_list else None
        if list_path is not None and not list_path.is_file():
            self.report({"ERROR"}, "File list does not exist.")
            return {"CANCELLED"}

        if self.source_dir.strip():
            source = _resolve_path(self.source_dir)
        elif list_path is not None:
            source = list_path.parent
        else:
            source = Path.cwd()
        output = _resolve_path(self.output_dir) if self.output_dir.strip() else None
        if not has_file_list and not source.is_dir():
            self.report({"ERROR"}, "Source folder does not exist.")
            return {"CANCELLED"}
        if (
            output is not None
            and not self.check_only
            and (output == source or output.is_relative_to(source))
        ):
            self.report(
                {"ERROR"},
                "Output folder must differ from and not be inside the source folder.",
            )
            return {"CANCELLED"}

        pattern = self.file_pattern.strip()
        if not pattern and not has_file_list:
            self.report({"ERROR"}, "File pattern cannot be empty.")
            return {"CANCELLED"}
        if not has_file_list:
            if (
                Path(pattern).is_absolute()
                or PureWindowsPath(pattern).is_absolute()
                or pattern.startswith(("/", "\\", ".."))
            ):
                self.report({"ERROR"}, "File pattern must be relative and contained.")
                return {"CANCELLED"}
            if pattern.rstrip("/\\") == ".":
                self.report({"ERROR"}, "File pattern cannot be '.'.")
                return {"CANCELLED"}
            if ".." in Path(pattern).parts:
                self.report({"ERROR"}, "File pattern cannot contain '..'.")
                return {"CANCELLED"}

        original_path = bpy.data.filepath
        original = _resolve_path(original_path) if original_path else None
        restore_original = self.restore_original
        if bpy.data.is_dirty:
            self.report(
                {"ERROR"},
                "Current scene has unsaved changes; save or discard them before batch.",
            )
            return {"CANCELLED"}
        if restore_original and (original is None or not original.is_file()):
            self.report(
                {"ERROR"},
                "Save current scene or disable restore original before batch.",
            )
            return {"CANCELLED"}

        bone_tokens = [
            name.strip() for name in self.bone_names.split(",") if name.strip()
        ]
        checked = 0
        exported = 0
        skipped = 0
        failed = 0
        missing = []
        results = []
        claimed_targets = {}

        try:
            if not self.check_only and output is not None:
                output.mkdir(parents=True, exist_ok=True)

            if list_path is not None:
                files, missing = _read_file_list(
                    list_path,
                    source_dir=source if self.source_dir.strip() else None,
                )
            else:
                files = sorted(
                    path
                    for path in source.rglob(pattern)
                    if path.is_file()
                    and path.suffix.casefold() == ".blend"
                    and path.suffix.casefold() != ".blend1"
                    and (output is None or not path.resolve().is_relative_to(output))
                )
            total = len(files)
            if missing:
                for missing_path in missing:
                    results.append(f"MISSING: {missing_path}")
            if not files:
                message = "No files matched the pattern."
                if missing:
                    message += f" Missing files: {len(missing)}."
                self.report({"WARNING"}, message)
                _write_batch_report(output, [message, *results])
                return {"FINISHED"}

            for path in files:
                checked += 1
                try:
                    opened = bpy.ops.wm.open_mainfile(filepath=str(path))
                    if "CANCELLED" in opened:
                        raise RuntimeError("Blender refused to open source file")
                # Per-file errors must not stop the batch.
                except Exception as exception:  # noqa: BLE001 - one file must not stop the batch
                    bcPrint(f"Batch: cannot open '{path}': {exception}", "warning")
                    bcPrint(traceback.format_exc(), "debug")
                    results.append(f"FAILED open: {path} ({exception})")
                    failed += 1
                    skipped += 1
                    continue

                if self.use_bone_detection:
                    detected = _detect_bone(path.name, bone_tokens)
                    if detected:
                        bpy.context.scene["bcry_batch_detected_bone"] = detected
                    elif "bcry_batch_detected_bone" in bpy.context.scene:
                        del bpy.context.scene["bcry_batch_detected_bone"]
                    if self.detect_only and not detected:
                        results.append(f"SKIPPED detect: {path}")
                        skipped += 1
                        continue
                    if self.detect_inverse and detected:
                        results.append(f"SKIPPED detect inverse: {path}")
                        skipped += 1
                        continue
                elif "bcry_batch_detected_bone" in bpy.context.scene:
                    del bpy.context.scene["bcry_batch_detected_bone"]

                if self.pre_export_script.strip():
                    try:
                        pre_export = _run_pre_export_script(
                            self.pre_export_script,
                            path=path,
                            check_only=self.check_only,
                        )
                        if pre_export.get("ready2export", True) is False:
                            bcPrint(
                                f"Batch '{path.name}': pre-export check rejected",
                                "warning",
                            )
                            results.append(f"SKIPPED pre-export: {path}")
                            skipped += 1
                            continue
                    except Exception as exception:  # noqa: BLE001 - one file must not stop the batch
                        bcPrint(
                            f"Batch '{path.name}': pre-export failed: {exception}",
                            "error",
                        )
                        bcPrint(traceback.format_exc(), "debug")
                        results.append(f"FAILED pre-export: {path} ({exception})")
                        failed += 1
                        skipped += 1
                        continue

                if not utils.get_export_nodes():
                    bcPrint(
                        f"Batch '{path.name}': no CryExportNode groups found",
                        "error",
                    )
                    results.append(f"SKIPPED no export nodes: {path}")
                    skipped += 1
                    continue

                try:
                    issues = validate_scene(selected_only=False)
                except Exception as exception:  # noqa: BLE001 - one file must not stop the batch
                    bcPrint(
                        f"Batch '{path.name}': validation failed: {exception}", "error"
                    )
                    bcPrint(traceback.format_exc(), "debug")
                    results.append(f"FAILED validation: {path} ({exception})")
                    failed += 1
                    skipped += 1
                    continue

                blocking = blocking_issues(issues)
                for issue in issues:
                    bcPrint(
                        f"Batch '{path.name}': {issue.format()}",
                        "error" if issue.blocking else "warning",
                    )
                if blocking:
                    results.append(f"SKIPPED blocking issues: {path}")
                    skipped += 1
                    continue
                if self.check_only:
                    results.append(f"PASSED check: {path}")
                    continue

                if output is None:
                    results.append(f"FAILED no output folder: {path}")
                    skipped += 1
                    failed += 1
                    continue
                try:
                    relative = path.relative_to(source)
                except ValueError:
                    relative = Path(path.stem + ".blend")
                if self.keep_subfolders:
                    target = output / relative.parent / (path.stem + ".dae")
                else:
                    target = output / (path.stem + ".dae")

                target_key = str(target.resolve()).casefold()
                if target_key in claimed_targets:
                    previous = claimed_targets[target_key]
                    bcPrint(
                        f"Batch '{path}': output collision with '{previous}' -> '{target}'",
                        "error",
                    )
                    results.append(f"FAILED output collision: {path} -> {target}")
                    skipped += 1
                    failed += 1
                    continue
                claimed_targets[target_key] = str(path)

                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    export.save(_export_config(target, output, self.run_rc))
                except Exception as exception:  # noqa: BLE001 - one file must not stop the batch
                    bcPrint(f"Batch: export failed '{path}': {exception}", "warning")
                    bcPrint(traceback.format_exc(), "debug")
                    results.append(f"FAILED export: {path} ({exception})")
                    failed += 1
                    skipped += 1
                    continue
                results.append(f"EXPORTED: {path} -> {target}")
                exported += 1

            if self.check_only:
                passed = checked - skipped
                summary = (
                    f"Batch checked: {passed} passed, {skipped} skipped of {total}; "
                    f"{len(missing)} missing."
                )
                self.report({"INFO"}, summary)
            else:
                summary = (
                    f"Batch finished: {exported} exported, {skipped} skipped "
                    f"of {total}; {failed} failed; {len(missing)} missing."
                )
                self.report({"INFO"}, summary)
            try:
                _write_batch_report(output, [summary, *results])
            except OSError as exception:
                self.report({"WARNING"}, f"Cannot write batch report: {exception}")
            return {"FINISHED"}
        except Exception as exception:  # noqa: BLE001 - one file must not stop the batch
            bcPrint(f"Batch aborted: {exception}", "error")
            bcPrint(traceback.format_exc(), "debug")
            self.report({"ERROR"}, f"Batch aborted: {exception}")
            return {"CANCELLED"}
        finally:
            if restore_original and original is not None and original.is_file():
                try:
                    restored = bpy.ops.wm.open_mainfile(filepath=str(original))
                    if "CANCELLED" in restored:
                        raise RuntimeError("Blender refused to reopen original scene")
                except (OSError, RuntimeError, ValueError, TypeError) as exception:
                    bcPrint(
                        f"Batch: cannot restore '{original}': {exception}", "warning"
                    )
                    self.report(
                        {"ERROR"}, f"Cannot restore original scene: {exception}"
                    )


classes = (BCRY_OT_batch_export,)
