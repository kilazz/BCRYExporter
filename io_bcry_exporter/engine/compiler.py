# ------------------------------------------------------------------------------
# Name:        engine/compiler.py
# Purpose:     Resource compiler transactions and background thread invocations
# ------------------------------------------------------------------------------

import fnmatch
import multiprocessing
import os
import shutil
import subprocess
import tempfile
import uuid
from xml.dom.minidom import Document

import bpy

from .. import utils

# Import modular package dependencies
from ..core import exceptions
from ..core.logger import bcPrint
from ..utils.scene_state import _attach_restoration_errors, _restore_step


def _is_normal_map_image(image):
    """Detect normal-map images by their Blender name or source path."""
    candidates = (
        str(getattr(image, "name", "") or ""),
        str(getattr(image, "filepath", "") or ""),
    )
    for candidate in candidates:
        lowered = candidate.casefold()
        if any(
            token in lowered
            for token in ("_ddn", "_ddna", "normalmap", "normal_map", "bumpmap")
        ):
            return True
    return False


def _chr_needs_u16_recompile(path):
    """True when a .chr/.skin needs the second RC pass.

    The DAE pass writes an uncompiled .chr (bones live in the old
    uncompiled chunks, so the engine refuses it). The second pass
    (CharacterCompiler) writes the compiled bone chunks. A second
    pass also fails for a multi-mesh .chr, whose vertex links span
    meshes; those files must keep the DAE-pass output rather than
    be destroyed by a failing recompile. So: recompile when the
    compiled bone chunk is missing and there is exactly one mesh,
    or when the vertex count exceeds the u16 index range.
    """
    try:
        from ..exporter.rc_inspect import inspect_rc_output

        summary = inspect_rc_output(path)
        if int(summary.get("vertices", 0)) > 0xFFFF:
            return True
        if int(summary.get("bones", 0)) > 0:
            return False
        return int(summary.get("meshes", 0)) == 1
    except (OSError, ValueError, TypeError, KeyError) as error:
        bcPrint(f"u16 recompile check skipped for {path!r}: {error}", "debug")
        return False


class RCInstance:
    """Manages background threads for compiling TIF textures and DAE geometries."""

    def __init__(self, config):
        self.__config = config

    def convert_tif(self, source_images):
        """Prepares images and runs the Resource Compiler synchronously."""

        # 1. MAIN THREAD: Prepare images (save, invert) BEFORE starting the background thread
        # This completely avoids context/thread violations with the Blender API.
        tmp_dir = tempfile.mkdtemp(prefix="CryBlend", dir=tempfile.gettempdir())
        prepared_files = {}

        for image in source_images:
            if not image:
                continue

            try:
                # Determine paths
                original_path = image.filepath
                image_extension = utils.get_extension_from_path(original_path)

                # If it's already a TIF, just add it to the processing queue directly
                if image_extension.lower() == ".tif":
                    prepared_files[original_path] = original_path
                    continue

                tiff_image_path = utils.get_path_with_new_extension(
                    original_path, "tif"
                )
                temp_tiff_path = os.path.join(
                    tmp_dir, os.path.basename(tiff_image_path)
                )
                tiff_image_absolute_path = utils.get_absolute_path(tiff_image_path)

                # Check if green channel inversion is required (Normal maps)
                is_normal_map = _is_normal_map_image(image)
                temporary_image = image.copy()
                try:
                    if is_normal_map:
                        self._invert_green_channel_safe(temporary_image)
                    # A FILE-source copy loses its pixels (and reverts to the
                    # default TARGA format) when `filepath_raw` is assigned
                    # before saving in Blender 5. Rebuild the pixels on a
                    # GENERATED copy instead, which keeps them.
                    if not temporary_image.pixels:
                        width, height = temporary_image.size
                        rebuilt = bpy.data.images.new(
                            f"{image.name}_bcry_tif",
                            width,
                            height,
                            alpha=True,
                            float_buffer=True,
                        )
                        rebuilt.pixels.foreach_set(image.pixels.foreach_get())
                        bpy.data.images.remove(temporary_image)
                        temporary_image = rebuilt
                    temporary_image.file_format = "TIFF"
                    temporary_image.filepath_raw = temp_tiff_path
                    temporary_image.save()
                finally:
                    bpy.data.images.remove(temporary_image)

                # Map temporary path to the final destination path
                prepared_files[temp_tiff_path] = tiff_image_absolute_path

            except (OSError, RuntimeError, ValueError, TypeError, AttributeError) as e:
                bcPrint(f"Failed to prepare image {image.name} for RC: {e}", "warning")
                shutil.rmtree(tmp_dir, ignore_errors=True)
                raise exceptions.BCryException(
                    f"Failed to prepare image {image.name!r} for RC: {e}"
                ) from e

        # 2. Run the Resource Compiler synchronously so failures reach the caller.
        if prepared_files:
            converter = _TIFConverter(self.__config, prepared_files, tmp_dir)
            converter()
        else:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def _invert_green_channel_safe(self, image):
        """Fast G-channel inversion without using bpy.ops (Safe for all contexts)."""
        if not image.pixels:
            return

        import numpy as np

        # Load pixels into numpy array (format: R, G, B, A, R, G, B, A...)
        pixels = np.empty(len(image.pixels), dtype=np.float32)
        image.pixels.foreach_get(pixels)

        # Invert every second element (G channel), starting from index 1, step 4
        pixels[1::4] = 1.0 - pixels[1::4]

        # Push pixels back to the image
        image.pixels.foreach_set(pixels)
        image.update()

    def convert_dae(self, source):
        """Compiles the DAE synchronously so RC failures can be reported."""
        filepath = bpy.path.ensure_ext(self.__config.filepath, ".dae")
        filepath = os.path.abspath(bpy.path.abspath(os.path.expanduser(filepath)))
        dae_path = utils.get_absolute_path_for_rc(filepath)

        converter = _DAEConverter(self.__config, source, filepath, dae_path)
        converter()


def _remove_file(path):
    if os.path.lexists(path):
        os.remove(path)


def _backup_path(path):
    directory = os.path.dirname(path)
    basename = os.path.basename(path)
    return os.path.join(directory, f".{basename}.bcry_backup_{uuid.uuid4().hex}")


def _rollback_renamed_pair(moves, backups):
    """Best-effort transactional rollback; return independently collected errors."""
    restoration_errors = []

    def attempt(label, restoration):
        try:
            restoration()
        except BaseException as error:  # noqa: BLE001 - preserve original
            restoration_errors.append((label, error))

    for source, destination in reversed(moves):
        if os.path.lexists(destination):
            if os.path.lexists(source):
                attempt(
                    f"remove created {destination!r}",
                    lambda destination=destination: _remove_file(destination),
                )
            else:
                attempt(
                    f"restore source {source!r}",
                    lambda source=source, destination=destination: os.rename(
                        destination, source
                    ),
                )

    for backup, original in reversed(backups):
        if not os.path.lexists(backup):
            continue
        if os.path.lexists(original):
            attempt(
                f"remove created {original!r}",
                lambda original=original: _remove_file(original),
            )
        attempt(
            f"restore original {original!r}",
            lambda backup=backup, original=original: os.rename(backup, original),
        )

    return restoration_errors


def _rename_pair_with_rollback(
    source_anm, destination_anm, source_cryasset, destination_cryasset
):
    """Rename `.anm` + `.anm.cryasset`, preserving originals on any failure."""
    for source in (source_anm, source_cryasset):
        if not os.path.isfile(source):
            raise exceptions.BCryException(
                f"Resource Compiler produced no source output for {source!r}."
            )

    moves = []
    backups = []
    try:
        for destination in (destination_anm, destination_cryasset):
            if not os.path.lexists(destination):
                continue
            if not os.path.isfile(destination):
                raise exceptions.BCryException(
                    f"Animation output destination is not a file: {destination!r}."
                )
            backup = _backup_path(destination)
            backups.append((backup, destination))
            os.rename(destination, backup)

        moves.append((source_anm, destination_anm))
        os.rename(source_anm, destination_anm)
        moves.append((source_cryasset, destination_cryasset))
        os.rename(source_cryasset, destination_cryasset)

        for created in (destination_anm, destination_cryasset):
            if not os.path.isfile(created):
                raise exceptions.BCryException(
                    f"Resource Compiler produced no created output for {created!r}."
                )
            if os.path.getsize(created) == 0:
                raise exceptions.BCryException(
                    f"Resource Compiler produced empty output for {created!r}."
                )
    except BaseException as original_exception:
        restoration_errors = _rollback_renamed_pair(moves, backups)
        for label, restoration_error in restoration_errors:
            message = (
                f"Restoration failed for {label}: "
                f"{type(restoration_error).__name__}: {restoration_error}"
            )
            add_note = getattr(original_exception, "add_note", None)
            if add_note is None:
                bcPrint(message, "warning")
            else:
                try:
                    add_note(message)
                except BaseException:  # noqa: BLE001 - preserve original
                    bcPrint(message, "warning")
        raise

    for backup, _original in backups:
        _remove_file(backup)


class _DAEConverter:
    """Handles the writing of DAE files and calls rc.exe to compile assets."""

    def __init__(self, config, source, filepath, dae_path):
        self.__config = config
        self.__doc = source
        self.__filepath = filepath
        self.__dae_path = dae_path

    def __call__(self):
        output_paths = [os.path.abspath(self.__filepath)]
        output_paths.append(os.path.abspath(self.__filepath) + ".rcdone")
        if self.__config.make_layer:
            output_paths.append(
                os.path.splitext(os.path.abspath(self.__filepath))[0] + ".lyr"
            )

        original_outputs = {}
        for filepath in output_paths:
            if not os.path.lexists(filepath):
                original_outputs[filepath] = None
                continue
            if os.path.islink(filepath) or not os.path.isfile(filepath):
                raise exceptions.BCryException(
                    f"Export output is not a regular file: {filepath!r}."
                )
            with open(filepath, "rb") as output_file:
                original_outputs[filepath] = output_file.read()

        output_directory = os.path.dirname(os.path.abspath(self.__filepath))
        output_stem = os.path.splitext(os.path.basename(self.__filepath))[0]
        try:
            original_entries = set(os.listdir(output_directory))
        except OSError:
            original_entries = set()

        try:
            return self._run()
        except BaseException as original_exception:
            restoration_errors = []
            for output_index, filepath in enumerate(output_paths):
                original_output = original_outputs[filepath]

                def remove_created(filepath=filepath):
                    if os.path.isfile(filepath) or os.path.islink(filepath):
                        os.remove(filepath)

                def restore_original(
                    filepath=filepath, original_output=original_output
                ):
                    with open(filepath, "wb") as output_file:
                        output_file.write(original_output)

                _restore_step(
                    f"restore export output {output_index}",
                    remove_created if original_output is None else restore_original,
                    restoration_errors,
                )
            generated_extensions = {
                ".dae",
                ".rcdone",
                ".lyr",
                ".caf",
                ".anm",
                ".cryasset",
                ".cdf",
                ".chrparams",
                ".chr",
                ".skin",
                ".cgf",
                ".cga",
                ".mtl",
                ".animsettings",
                ".$animsettings",
                ".tif",
                ".dds",
                ".log",
            }
            try:
                created_entries = set(os.listdir(output_directory)) - original_entries
            except OSError:
                created_entries = set()
            for entry_index, entry in enumerate(sorted(created_entries)):
                entry_stem, extension = os.path.splitext(entry)
                if extension.casefold() not in generated_extensions:
                    continue
                entry_stem_folded = entry_stem.casefold()
                output_stem_folded = output_stem.casefold()
                if (
                    entry_stem_folded != output_stem_folded
                    and not entry.casefold().startswith(output_stem_folded + ".")
                ):
                    continue
                entry_path = os.path.join(output_directory, entry)

                def remove_generated_output(entry_path=entry_path):
                    if os.path.isfile(entry_path) and not os.path.islink(entry_path):
                        os.remove(entry_path)

                _restore_step(
                    f"remove generated output {entry_index} {entry}",
                    remove_generated_output,
                    restoration_errors,
                )

            _attach_restoration_errors(original_exception, restoration_errors)
            raise

    def _run(self):
        # Write the collada document to disk
        utils.generate_xml(self.__filepath, self.__doc, overwrite=True)

        if not self.__config.disable_rc:
            rc_params = [
                "/verbose",
                f"/threads={multiprocessing.cpu_count()}",
                "/refresh",
            ]
            if self.__config.vcloth_pre_process:
                rc_params.extend(("/wait=0", "/forceVCloth"))

            rc_process = run_rc(self.__config.rc_path, self.__dae_path, rc_params)

            if rc_process is not None:
                _wait_for_rc(rc_process, self.__dae_path)

                if not self.__config.is_animation_process:
                    self.__recompile(os.path.abspath(self.__filepath))
                    anm_outputs = ()
                    if getattr(self.__config, "is_anm_pass", False):
                        anm_outputs = self.__rename_anm_files(
                            os.path.abspath(self.__filepath)
                        )
                    self.__verify_outputs(anm_outputs)

        if self.__config.make_layer:
            lyr_contents = self.__make_layer()
            lyr_path = os.path.splitext(os.path.abspath(self.__filepath))[0] + ".lyr"
            utils.generate_file(lyr_path, lyr_contents, overwrite=True)

        if not self.__config.save_dae:
            rcdone_path = os.path.abspath(self.__filepath) + ".rcdone"
            utils.remove_file(os.path.abspath(self.__filepath))
            utils.remove_file(rcdone_path)

    def __verify_outputs(self, anm_outputs=()):
        """Ensure RC produced an asset file for every geometry export node."""
        output_path = os.path.dirname(os.path.abspath(self.__filepath))
        missing = []
        groups = utils.get_export_nodes()
        only_node = getattr(self.__config, "only_node_name", None)
        if only_node:
            groups = [group for group in groups if group.name == only_node]
        for group in groups:
            if utils.get_node_type(group) not in ("cgf", "cga", "chr", "skin"):
                continue
            output_path_for_node = os.path.join(output_path, group.name)
            if not os.path.isfile(output_path_for_node):
                missing.append(output_path_for_node)
        missing.extend(path for path in anm_outputs if not os.path.isfile(path))
        if missing:
            raise exceptions.BCryException(
                "Resource Compiler produced no output for: " + ", ".join(missing)
            )

    def __recompile(self, dae_path):
        # Skip the second pass for older Resource Compilers (Crysis 2 / CE3)
        if getattr(self.__config, "legacy_rc", False):
            return
        # The u16 recompile is a no-op for small meshes and breaks .chr
        # files whose vertex count exceeds the u16 split (RC then reports
        # "Different number of vertices and vertex links"). Only run it
        # when the compiled file actually needs the 16-bit index format:
        # files under the u16 vertex limit keep the DAE-pass output as-is.

        output_path = os.path.dirname(dae_path)
        ALLOWED_NODE_TYPES = ("chr", "skin")
        groups = utils.get_export_nodes()
        only_node = getattr(self.__config, "only_node_name", None)
        if only_node:
            groups = [group for group in groups if group.name == only_node]
        for group in groups:
            node_type = utils.get_node_type(group)
            if node_type in ALLOWED_NODE_TYPES:
                out_file = os.path.join(output_path, group.name)
                if not _chr_needs_u16_recompile(out_file):
                    continue
                args = [
                    self.__config.rc_path,
                    "/refresh",
                    "/vertexindexformat=u16",
                    utils.get_absolute_path_for_rc(out_file),
                ]
                process = subprocess.Popen(
                    args,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    errors="replace",
                )
                _wait_for_rc(process, out_file)
                if not os.path.isfile(out_file):
                    raise exceptions.BCryException(
                        f"Resource Compiler produced no output for {out_file!r}."
                    )
            # `.i_caf` nodes are compiled through the animation path; do not
            # delete `.caf` / `.animsettings` here because those names are
            # shared with unrelated files in the output folder.

    def __rename_anm_files(self, dae_path):
        """Rename the RC `.anm` outputs and return the paths that must exist."""
        output_path = os.path.dirname(dae_path)
        produced = []

        for collection in utils.get_export_nodes():
            if utils.get_node_type(collection) != "anm":
                continue

            node_name = utils.get_node_name(collection)
            # RC names an `.anm` as `<export node>_<clip id>`, and the clip id
            # is `<node>-<node>`, so both halves repeat the node name.
            rc_stem = f"{node_name}_{node_name}"
            expected_anm = os.path.join(output_path, f"{rc_stem}.anm")
            expected_cryasset = os.path.join(output_path, f"{rc_stem}.anm.cryasset")
            src_name = self.__find_output_file(output_path, f"{rc_stem}.anm")
            src_cryasset_name = self.__find_output_file(
                output_path, f"{rc_stem}.anm.cryasset"
            )
            dest_name = os.path.join(
                output_path, utils.get_geometry_animation_file_name(collection)
            )
            dest_cryasset_name = os.path.join(
                output_path, utils.get_cryasset_animation_file_name(collection)
            )

            if src_name is None:
                if os.path.isfile(dest_name) and src_cryasset_name is None:
                    # A previous pass already renamed this pair.
                    produced.append(dest_name)
                    continue
                if src_cryasset_name is not None:
                    raise exceptions.BCryException(
                        f"Orphan animation `.cryasset` output for {expected_anm!r}."
                    )
                raise exceptions.BCryException(
                    f"Animation output is missing for {expected_anm!r}."
                )
            if src_cryasset_name is None:
                raise exceptions.BCryException(
                    f"Animation `.cryasset` output is missing for "
                    f"{expected_cryasset!r}."
                )
            # RC (under Wine) may write through the 'z:' spelling; the
            # local rename below uses the plain paths, so normalize any
            # prefixed result back before comparing/renaming.
            if os.path.normcase(src_name) == os.path.normcase(dest_name):
                # RC already used the wanted name; a rename would move the
                # source onto itself and fail.
                produced.append(src_name)
                continue
            _rename_pair_with_rollback(
                src_name,
                dest_name,
                src_cryasset_name,
                dest_cryasset_name,
            )
            produced.append(dest_name)

        return produced

    def __find_output_file(self, output_path, expected_name):
        """Return the real path of an RC output, matching the name without case.

        RC writes the `.anm` with the node case but records the lower-case
        path inside the `.cryasset`, so the lookup must ignore case.
        """
        expected_folded = expected_name.casefold()
        try:
            entries = os.listdir(output_path)
        except OSError as list_error:
            bcPrint(
                f"Could not list RC output directory {output_path!r}: {list_error}",
                "debug",
            )
            return None
        for entry in entries:
            if entry.casefold() == expected_folded:
                return os.path.join(output_path, entry)
        return None

    def __get_mtl_files_in_directory(self, directory):
        MTL_MATCH_STRING = "*.{!s}".format("mtl")

        mtl_files = []
        for file in os.listdir(directory):
            if fnmatch.fnmatch(file, MTL_MATCH_STRING):
                filepath = f"{directory!s}/{file!s}"
                mtl_files.append(filepath)

        return mtl_files

    def _create_attributes(self, node_name, attributes):
        doc = Document()
        node = doc.createElement(node_name)
        for name, value in attributes.items():
            node.setAttribute(name, value)

        return node

    def __make_layer(self):
        layer_doc = Document()
        object_layer = layer_doc.createElement("ObjectLayer")
        layer_name = "ExportedLayer"
        layer = self._create_attributes(
            "Layer",
            {
                "name": layer_name,
                "GUID": utils.get_guid(),
                "FullName": layer_name,
                "External": "0",
                "Exportable": "1",
                "ExportLayerPak": "1",
                "DefaultLoaded": "0",
                "HavePhysics": "1",
                "Expanded": "0",
                "IsDefaultColor": "1",
            },
        )

        layer_objects = layer_doc.createElement("LayerObjects")
        for group in utils.get_export_nodes():
            if len(group.objects) > 1:
                origin = 0, 0, 0
                rotation = 1, 0, 0, 0
            else:
                origin = group.objects[0].location
                rotation = group.objects[0].delta_rotation_quaternion

            object_node = self._create_attributes(
                "Object",
                {
                    "name": group.name[14:],
                    "Type": "Entity",
                    "Id": utils.get_guid(),
                    "LayerGUID": layer.getAttribute("GUID"),
                    "Layer": layer_name,
                    "Pos": "{}, {}, {}".format(*origin[:]),
                    "Rotate": "{}, {}, {}, {}".format(*rotation[:]),
                    "EntityClass": "BasicEntity",
                    "FloorNumber": "-1",
                    "RenderNearest": "0",
                    "NoStaticDecals": "0",
                    "CreatedThroughPool": "0",
                    "MatLayersMask": "0",
                    "OutdoorOnly": "0",
                    "CastShadow": "1",
                    "MotionBlurMultiplier": "1",
                    "LodRatio": "100",
                    "ViewDistRatio": "100",
                    "HiddenInGame": "0",
                },
            )
            properties = self._create_attributes(
                "Properties",
                {
                    "object_Model": f"/Objects/{group.name[14:]}.cgf",
                    "bCanTriggerAreas": "0",
                    "bExcludeCover": "0",
                    "DmgFactorWhenCollidingAI": "1",
                    "esFaction": "",
                    "bHeavyObject": "0",
                    "bInteractLargeObject": "0",
                    "bMissionCritical": "0",
                    "bPickable": "0",
                    "soclasses_SmartObjectClass": "",
                    "bUsable": "0",
                    "UseMessage": "0",
                },
            )
            health = self._create_attributes(
                "Health",
                {
                    "bInvulnerable": "1",
                    "MaxHealth": "500",
                    "bOnlyEnemyFire": "1",
                },
            )
            interest = self._create_attributes(
                "Interest",
                {
                    "soaction_Action": "",
                    "bInteresting": "0",
                    "InterestLevel": "1",
                    "Pause": "15",
                    "Radius": "20",
                    "bShared": "0",
                },
            )
            vOffset = self._create_attributes(
                "vOffset",
                {
                    "x": "0",
                    "y": "0",
                    "z": "0",
                },
            )

            interest.appendChild(vOffset)
            properties.appendChild(health)
            properties.appendChild(interest)
            object_node.appendChild(properties)
            layer_objects.appendChild(object_node)

        layer.appendChild(layer_objects)
        object_layer.appendChild(layer)
        layer_doc.appendChild(object_layer)

        return layer_doc.toprettyxml(indent="    ")


class _TIFConverter:
    """Triggers RC in a background thread to produce DDS files using pre-processed TIF paths."""

    def __init__(self, config, prepared_files, tmp_dir):
        self.__config = config
        self.__prepared_files = prepared_files
        self.__tmp_dir = tmp_dir

    def __call__(self):
        # WARNING: No bpy.* calls here! Fully safe for background threading.
        try:
            for tmp_image_path, dest_image_path in self.__prepared_files.items():
                rc_params = self.__get_rc_params(dest_image_path)
                tiff_image_for_rc = utils.get_absolute_path_for_rc(tmp_image_path)

                bcPrint(tiff_image_for_rc)

                # Trigger external compiler
                rc_process = run_rc(
                    self.__config.texture_rc_path, tiff_image_for_rc, rc_params
                )

                _wait_for_rc(rc_process, tiff_image_for_rc)

                dds_path = utils.get_path_with_new_extension(dest_image_path, "dds")
                if not os.path.isfile(dds_path) or os.path.getsize(dds_path) == 0:
                    raise exceptions.BCryException(
                        f"Resource Compiler produced no DDS output for "
                        f"{dest_image_path!r}."
                    )

            if getattr(self.__config, "save_tiffs", False):
                self.__save_tiffs()
        finally:
            self.__remove_tmp_files()

    def __get_rc_params(self, destination_path):
        rc_params = [
            "/verbose",
            f"/threads={multiprocessing.cpu_count()}",
            "/refresh",
        ]

        image_directory = os.path.dirname(
            utils.get_absolute_path_for_rc(destination_path)
        )
        rc_params.append(f"/targetroot={image_directory!s}")

        return rc_params

    def __save_tiffs(self):
        for tmp_image, dest_image in self.__prepared_files.items():
            # Skip if paths match (image was already a TIF)
            if tmp_image == dest_image:
                continue
            if os.path.exists(dest_image):
                bcPrint(f"Keeping existing TIF output {dest_image!r}.", "warning")
                continue
            bcPrint(f"Copying tmp image: {tmp_image!r} to {dest_image!r}", "debug")
            try:
                shutil.copy2(tmp_image, dest_image)
            except OSError as e:
                bcPrint(f"Failed to copy TIF: {e}", "error")
                raise exceptions.BCryException(
                    f"Failed to copy converted TIF to {dest_image!r}: {e}"
                ) from e

    def __remove_tmp_files(self):
        for tmp_image in self.__prepared_files:
            try:
                if os.path.exists(tmp_image) and self.__tmp_dir in tmp_image:
                    bcPrint(f"Removing tmp image: {tmp_image!r}", "debug")
                    os.remove(tmp_image)
            except OSError as remove_error:
                bcPrint(
                    f"Could not remove tmp image {tmp_image!r}: {remove_error}",
                    "warning",
                )

        # The converter owns this directory, so remove leftovers too.
        shutil.rmtree(self.__tmp_dir, ignore_errors=True)
        self.__prepared_files.clear()


RC_TIMEOUT_SECONDS = 600


_RC_OUTPUT_TAIL_LINES = 20
_RC_OUTPUT_TAIL_CHARS = 2000


def _rc_output_tail(value):
    """Return the last lines of captured Resource Compiler output, if any."""
    if isinstance(value, bytes):
        text = value.decode("utf-8", errors="replace")
    elif isinstance(value, str):
        text = value
    else:
        return ""
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    if not lines:
        return ""
    return "\n".join(lines[-_RC_OUTPUT_TAIL_LINES:])[-_RC_OUTPUT_TAIL_CHARS:]


def _read_stream_tail(stream):
    if stream is None:
        return ""
    try:
        return _rc_output_tail(stream.read())
    except (OSError, ValueError) as read_error:
        bcPrint(f"Could not read Resource Compiler output: {read_error}", "debug")
        return ""


def _wait_for_rc(process, filepath, timeout=None):
    """Wait for RC, kill it on timeout and report a non-zero exit status.

    Captured RC output is appended to the failure message so the reason
    printed by RC is not lost.
    """
    if process is None:
        raise exceptions.BCryException(
            f"Resource Compiler did not start for {filepath!r}."
        )
    timeout = RC_TIMEOUT_SECONDS if timeout is None else timeout
    output_tail = ""
    communicate = getattr(process, "communicate", None)
    if callable(communicate):
        try:
            captured, captured_err = communicate(timeout=timeout)
        except subprocess.TimeoutExpired as error:
            process.kill()
            try:
                captured, captured_err = communicate()
            except (OSError, subprocess.TimeoutExpired, ValueError):
                captured = captured_err = None
            output_tail = "\n".join(
                part
                for part in (_rc_output_tail(captured), _rc_output_tail(captured_err))
                if part
            )
            message = f"Resource Compiler timed out after {timeout}s for {filepath!r}."
            if output_tail:
                message += f"\nRC output (tail):\n{output_tail}"
            raise exceptions.BCryException(message) from error
        except OSError as error:
            raise exceptions.BCryException(
                f"Cannot wait for Resource Compiler for {filepath!r}: {error}"
            ) from error
        output_tail = "\n".join(
            part
            for part in (_rc_output_tail(captured), _rc_output_tail(captured_err))
            if part
        )
        return_code = process.returncode
    else:
        try:
            return_code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired as error:
            process.kill()
            try:
                process.wait()
            except (OSError, subprocess.TimeoutExpired) as wait_error:
                bcPrint(
                    f"Could not confirm Resource Compiler exit after kill: "
                    f"{wait_error}",
                    "warning",
                )
            raise exceptions.BCryException(
                f"Resource Compiler timed out after {timeout}s for {filepath!r}."
            ) from error
        except OSError as error:
            raise exceptions.BCryException(
                f"Cannot wait for Resource Compiler for {filepath!r}: {error}"
            ) from error
        finally:
            tails = []
            for stream in (
                getattr(process, "stdout", None),
                getattr(process, "stderr", None),
            ):
                tail = _read_stream_tail(stream)
                if tail:
                    tails.append(tail)
                try:
                    if stream is not None:
                        stream.close()
                except OSError as close_error:
                    bcPrint(
                        f"Could not close Resource Compiler output stream: "
                        f"{close_error}",
                        "debug",
                    )
            output_tail = "\n".join(tails)

    if return_code != 0:
        message = (
            f"Resource Compiler failed with exit code {return_code} for {filepath!r}."
        )
        if output_tail:
            message += f"\nRC output (tail):\n{output_tail}"
        raise exceptions.BCryException(message)


def run_rc(rc_path, files_to_process, params=None):
    """Executes the external CryEngine Resource Compiler subprocess."""
    bcPrint(f"RC Path: {os.path.abspath(rc_path)}", newline=True)
    process_params = [rc_path]

    if isinstance(files_to_process, list):
        process_params.extend(files_to_process)
    else:
        process_params.append(files_to_process)

    params = list(params or ())
    process_params.extend(params)

    bcPrint(f"RC Parameters: {params}")
    bcPrint(f"Processing File: {files_to_process}")

    rc_dir = os.path.dirname(os.path.abspath(rc_path))

    try:
        run_object = subprocess.Popen(
            process_params,
            cwd=rc_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        )
    except (FileNotFoundError, OSError) as e:
        bcPrint(f"Failed to execute Resource Compiler: {e}", "error")
        raise exceptions.NoRcSelectedException() from e

    return run_object
