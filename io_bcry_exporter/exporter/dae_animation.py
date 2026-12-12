# ------------------------------------------------------------------------------
# Name:        exporter/dae_animation.py
# Purpose:     COLLADA skeletal animation tracks and timeline range compiler
# ------------------------------------------------------------------------------

import math
import os

import bpy
from mathutils import Quaternion, Vector

_COLLADA_INTERPOLATION = {
    "CONSTANT": "STEP",
    "LINEAR": "LINEAR",
    "BEZIER": "LINEAR",
}


def _collada_interpolation(value):
    """Map Blender interpolation names to the COLLADA set RC understands."""
    return _COLLADA_INTERPOLATION.get(str(value).upper(), "LINEAR")


from .. import utils
from ..core import exceptions

# Modular package imports
from ..core.logger import bcPrint
from ..engine.compiler import RCInstance
from .dae_geometry import (
    CrytekDaeExporter,
    _batch_detected_bone_filter,
    _filter_bone_subtree,
    _restore_export_names,
    _snapshot_export_names,
)

# Mappings of axes indexes used by F-Curves
AXES = {
    "X": 0,
    "Y": 1,
    "Z": 2,
}


def _action_fcurves(action, object_=None):
    """Return FCurves from legacy or Blender 5.2 slotted Actions."""
    if action is None:
        return []

    legacy_curves = getattr(action, "fcurves", None)
    if legacy_curves is not None:
        return list(legacy_curves)

    animation_data = getattr(object_, "animation_data", None)
    active_slot = getattr(animation_data, "action_slot", None)
    curves = []
    for layer in getattr(action, "layers", ()):
        for strip in getattr(layer, "strips", ()):
            if getattr(strip, "type", "KEYFRAME") != "KEYFRAME":
                continue
            for channelbag in getattr(strip, "channelbags", ()):
                if (
                    active_slot is not None
                    and getattr(channelbag, "slot", None) != active_slot
                ):
                    continue
                curves.extend(channelbag.fcurves)
    return curves


_EULER_ORDERS = {"XYZ", "XZY", "YXZ", "YZX", "ZXY", "ZYX"}


def _rotation_euler_order(object_):
    """Return the Euler order implied by a pose bone/object rotation mode."""
    mode = str(getattr(object_, "rotation_mode", "XYZ") or "XYZ").upper()
    return mode if mode in _EULER_ORDERS else "XYZ"


def _sampled_rotation_animation(
    curves_by_index, object_, axis, anim_id, bone_name, kind
):
    """Sample rotation curves and write one Euler axis in degrees.

    Quaternion and axis-angle curves are evaluated per frame, converted
    through a quaternion, then split into the Euler order of the target
    bone/object (`rotation_mode`); plain XYZ is the fallback.
    """
    frames = sorted(
        {
            point.co[0]
            for curve in curves_by_index.values()
            for point in curve.keyframe_points
        }
    )
    if not frames:
        return None

    axis_index = AXES[axis]
    order = _rotation_euler_order(object_)
    sources = {
        "input": [],
        "output": [],
        "interpolation": [],
        "intangent": [],
        "outangent": [],
    }
    for frame in frames:
        if kind == "quaternion":
            quaternion = Quaternion(
                (
                    curves_by_index[0].evaluate(frame) if 0 in curves_by_index else 1.0,
                    curves_by_index[1].evaluate(frame) if 1 in curves_by_index else 0.0,
                    curves_by_index[2].evaluate(frame) if 2 in curves_by_index else 0.0,
                    curves_by_index[3].evaluate(frame) if 3 in curves_by_index else 0.0,
                )
            )
        else:
            angle = curves_by_index[0].evaluate(frame) if 0 in curves_by_index else 0.0
            axis_vec = Vector(
                (
                    curves_by_index[1].evaluate(frame) if 1 in curves_by_index else 0.0,
                    curves_by_index[2].evaluate(frame) if 2 in curves_by_index else 0.0,
                    curves_by_index[3].evaluate(frame) if 3 in curves_by_index else 1.0,
                )
            )
            quaternion = Quaternion(axis_vec, angle)
        value = math.degrees(quaternion.to_euler(order)[axis_index])
        time = utils.frame_to_time(frame)
        sources["input"].append(time)
        sources["output"].append(value)
        sources["interpolation"].append("LINEAR")
        sources["intangent"].extend([time, value])
        sources["outangent"].extend([time, value])

    id_prefix = f"{anim_id!s}-{object_.name!s}_rotation_{kind!s}_{axis!s}"
    target = f"{bone_name!s}/rotation_{axis!s}.ANGLE"
    return id_prefix, sources, target


def _resolve_forward_bones(config, armature):
    """Resolve forward-motion bone names against a real armature.

    Config token names (root/pelvis/hips/hip plus explicit
    `forward_motion_bones` lines) match armature bones
    case-insensitively by token; unmatched tokens log a warning
    and are skipped. Returns [] when the setting is off.
    """
    tokens = utils.remove_forward_motion_bones(config)
    if not tokens:
        return []
    bone_names = [bone.name for bone in armature.data.bones]
    resolved = []
    for token in tokens:
        needle = token.casefold()
        match = next((name for name in bone_names if needle in name.casefold()), None)
        if match is None:
            bcPrint(
                f"Forward-motion removal: no bone matches {token!r} in "
                f"{armature.name!r}; skipped",
                "warning",
            )
            continue
        if match not in resolved:
            resolved.append(match)
    return resolved


def _stamp_forward_bones_for_group(group, config):
    """Store the resolved forward-motion bones on the export group.

    `add_fakebones` reads the JSON list back (`bcry_forward_bones`)
    so the bake pins those bones; the stamp is cleared after the
    bake to leave the scene as it was.
    """
    import json as _json

    tokens = utils.remove_forward_motion_bones(config)
    if not tokens:
        if "bcry_forward_bones" in group:
            del group["bcry_forward_bones"]
        return
    try:
        armature = utils.get_armature_from_node(group)
    except RuntimeError as error:
        bcPrint(
            f"Forward-motion removal skipped for {group.name!r}: {error}",
            "warning",
        )
        return
    resolved = _resolve_forward_bones(config, armature)
    group["bcry_forward_bones"] = _json.dumps(resolved)


class CrytekDaeAnimationExporter(CrytekDaeExporter):
    """COLLADA Exporter class specializing in skeletal joint keyframe animation tracks."""

    def __init__(self, config):
        super().__init__(config)

    def export(self):
        """Prepares and compiles skeletal keyframe ranges into external animation tracks."""
        self._prepare_for_export()

        root_element = self._doc.createElement("collada")
        root_element.setAttribute(
            "xmlns", "http://www.collada.org/2005/11/COLLADASchema"
        )
        root_element.setAttribute("version", "1.4.1")
        self._doc.appendChild(root_element)
        self._create_file_header(root_element)

        libanmcl = self._doc.createElement("library_animation_clips")
        libanm = self._doc.createElement("library_animations")
        root_element.appendChild(libanmcl)
        root_element.appendChild(libanm)

        # Back up active workspace timeline frames (incl. subframe)
        initial_frame_active = bpy.context.scene.frame_current
        initial_frame_subframe = bpy.context.scene.frame_subframe
        initial_frame_start = bpy.context.scene.frame_start
        initial_frame_end = bpy.context.scene.frame_end

        # `.anm` nodes are written by the geometry pass together with their
        # meshes; RC cannot build an `.anm` from animation tracks alone.
        ALLOWED_NODE_TYPES = ("i_caf",)
        for group in utils.get_animation_export_nodes(
            just_selected=getattr(self._config, "export_selected_nodes", False)
        ):
            node_type = utils.get_node_type(group)
            node_name = utils.get_node_name(group)

            if node_type in ALLOWED_NODE_TYPES:
                object_ = None
                layers = None

                if node_type == "i_caf":
                    object_ = utils.get_armature_from_node(group)
                    layers = utils.activate_all_bone_layers(object_)

                # Extract animation frame bounds (either custom props, markers, or timeline)
                frame_start, frame_end = utils.get_animation_node_range(
                    object_, node_name, initial_frame_start, initial_frame_end
                )
                try:
                    bpy.context.scene.frame_start = frame_start
                    bpy.context.scene.frame_end = frame_end

                    bcPrint(f"Processing animation node: {group.name}")
                    bcPrint(f"Export frame range: [{frame_start} - {frame_end}]")

                    if node_type == "i_caf":
                        _stamp_forward_bones_for_group(group, self._config)
                        utils.add_fakebones(group)
                    try:
                        self._export_library_animation_clips_and_animations(
                            libanmcl, libanm, group
                        )
                    except RuntimeError:
                        bcPrint("Skeletal animation compilation failed.", "error")
                        raise
                    finally:
                        if node_type == "i_caf":
                            utils.remove_fakebones()
                            utils.recover_bone_layers(object_, layers)

                        bcPrint("Animation track generated.")
                finally:
                    # A failed track must not leave the timeline changed.
                    bpy.context.scene.frame_set(
                        initial_frame_active, subframe=initial_frame_subframe
                    )
                    bpy.context.scene.frame_start = initial_frame_start
                    bpy.context.scene.frame_end = initial_frame_end

        self._export_library_visual_scenes(root_element)
        self._export_scene(root_element)

        # Trigger RC compiler background thread
        converter = RCInstance(self._config)
        converter.convert_dae(self._doc)

    def _prepare_for_export(self):
        """Sanitizes names prior to animation tracks evaluation."""
        utils.clean_file(getattr(self._config, "export_selected_nodes", False))

    def _export_library_visual_scenes(self, parent_element):
        """Write the skeleton into the visual scene.

        RC resolves every `<channel target>` by node id inside the visual
        scene. A document without those nodes drops every track, so the
        animation DAE carries the same bone nodes that the `.chr` export
        writes.
        """
        current_element = self._doc.createElement("library_visual_scenes")
        visual_scene = self._doc.createElement("visual_scene")
        visual_scene.setAttribute("id", "scene")
        visual_scene.setAttribute("name", "scene")
        current_element.appendChild(visual_scene)
        parent_element.appendChild(current_element)

        utils.add_fakebones()
        try:
            for group in utils.get_animation_export_nodes(
                getattr(self._config, "export_selected_nodes", False)
            ):
                node = self._doc.createElement("node")
                node.setAttribute("id", f"CryExportNode_{utils.get_node_name(group)}")
                node.setIdAttribute("id")

                armature = utils.get_armature_from_node(group)
                if armature is not None:
                    self._write_transforms(armature, node)
                    detected = _batch_detected_bone_filter(bpy)
                    self._write_bone_list(
                        _filter_bone_subtree(utils.get_root_bones(armature), detected),
                        armature,
                        node,
                        group,
                    )

                node.appendChild(self._create_cryengine_extra(group))
                visual_scene.appendChild(node)
        finally:
            utils.remove_fakebones()

    # ------------------------------------------------------------------------------
    # Library Animations & Clips
    # ------------------------------------------------------------------------------

    def _export_library_animation_clips_and_animations(self, libanmcl, libanm, group):
        """Assembles animation clips linking target bone animation samplers."""
        scene = bpy.context.scene
        anim_id = utils.get_animation_id(group)

        animation_clip = self._doc.createElement("animation_clip")
        animation_clip.setAttribute("id", anim_id)
        animation_clip.setAttribute(
            "start", f"{utils.frame_to_time(scene.frame_start):f}"
        )
        animation_clip.setAttribute("end", f"{utils.frame_to_time(scene.frame_end):f}")
        is_animation = False

        for object_ in group.objects:
            if (
                object_.type != "ARMATURE"
                and object_.animation_data
                and object_.animation_data.action
            ):
                is_animation = True
                bone_name = self._animation_target_name(object_, group)

                for axis in iter(AXES):
                    animation = self._get_animation_location(
                        object_, bone_name, axis, anim_id
                    )
                    if animation is not None:
                        libanm.appendChild(animation)

                for axis in iter(AXES):
                    animation = self._get_animation_rotation(
                        object_, bone_name, axis, anim_id
                    )
                    if animation is not None:
                        libanm.appendChild(animation)

                for axis in iter(AXES):
                    animation = self._get_animation_scale(
                        object_, bone_name, axis, anim_id
                    )
                    if animation is not None:
                        libanm.appendChild(animation)

                self._export_instance_animation_parameters(
                    object_, animation_clip, anim_id
                )

        if is_animation:
            libanmcl.appendChild(animation_clip)
        return is_animation

    def _animation_target_name(self, object_, group):
        """Return the node id that the visual scene writes for `object_`.

        The visual scene names `.cgf`, `.cga` and `.anm` nodes with the plain
        object name, but adds the BCRY property suffix for `.chr` and `.skin`.
        A channel target with a different id makes RC drop the animation.
        """
        for export_node in utils.get_scene_export_nodes(
            getattr(self._config, "export_selected_nodes", False)
        ):
            if not utils.is_object_in_group(object_, export_node):
                continue
            if utils.get_node_type(export_node) in ("chr", "skin"):
                return f"{object_.name}{self._create_properties_name(object_, export_node)}"
            return object_.name
        return self._get_dae_bone_name(object_, group)

    def _export_instance_animation_parameters(self, object_, animation_clip, anim_id):
        """Binds location, rotation and scale parameters inside the clip node."""
        location_exists = rotation_exists = scale_exists = False
        for curve in _action_fcurves(object_.animation_data.action, object_):
            for axis in iter(AXES):
                if curve.array_index == AXES[axis]:
                    if curve.data_path == "location":
                        location_exists = True
                    if curve.data_path == "rotation_euler":
                        rotation_exists = True
                    if curve.data_path == "scale":
                        scale_exists = True
                    if location_exists and rotation_exists and scale_exists:
                        break

        if location_exists:
            self._export_instance_parameter(
                object_, animation_clip, "location", anim_id
            )
        if rotation_exists:
            self._export_instance_parameter(
                object_, animation_clip, "rotation_euler", anim_id
            )
        if scale_exists:
            self._export_instance_parameter(object_, animation_clip, "scale", anim_id)

    def _export_instance_parameter(self, object_, animation_clip, parameter, anim_id):
        """Constructs <instance_animation> bindings linking f-curve parameters."""
        for axis in iter(AXES):
            inst = self._doc.createElement("instance_animation")
            inst.setAttribute(
                "url",
                f"#{anim_id!s}-{object_.name!s}_{parameter!s}_{axis!s}",
            )
            animation_clip.appendChild(inst)

    def _get_animation_location(self, object_, bone_name, axis, anim_id):
        """Extracts location keys for a single coordinates axis."""
        attribute_type = "location"
        multiplier = 1
        target = "{!s}{!s}{!s}".format(bone_name, "/translation.", axis)

        animation_element = self._get_animation_attribute(
            object_, axis, attribute_type, multiplier, target, anim_id
        )
        return animation_element

    def _get_animation_scale(self, object_, bone_name, axis, anim_id):
        """Extracts scale keys for a single coordinates axis."""
        attribute_type = "scale"
        multiplier = 1
        target = "{!s}{!s}{!s}".format(bone_name, "/scale.", axis)

        animation_element = self._get_animation_attribute(
            object_, axis, attribute_type, multiplier, target, anim_id
        )
        return animation_element

    def _get_animation_rotation(self, object_, bone_name, axis, anim_id):
        """Extracts rotation keys, converting quaternions to Euler degrees."""
        attribute_type = "rotation_euler"
        multiplier = utils.to_degrees
        target = "{!s}{!s}{!s}{!s}".format(bone_name, "/rotation_", axis, ".ANGLE")

        animation_element = self._get_animation_attribute(
            object_, axis, attribute_type, multiplier, target, anim_id
        )
        if animation_element is None:
            animation_element = self._get_quaternion_animation_rotation(
                object_, bone_name, axis, anim_id
            )
        if animation_element is None:
            animation_element = self._get_axis_angle_animation_rotation(
                object_, bone_name, axis, anim_id
            )
        return animation_element

    def _get_animation_attribute(
        self, object_, axis, attribute_type, multiplier, target, anim_id
    ):
        """Iterates through F-Curve keyframes, building interpolator nodes and source lists."""
        id_prefix = f"{anim_id!s}-{object_.name!s}_{attribute_type!s}_{axis!s}"
        source_prefix = f"#{id_prefix!s}"

        for curve in _action_fcurves(object_.animation_data.action, object_):
            if curve.data_path == attribute_type and curve.array_index == AXES[axis]:
                keyframe_points = curve.keyframe_points
                sources = {
                    "input": [],
                    "output": [],
                    "interpolation": [],
                    "intangent": [],
                    "outangent": [],
                }
                for keyframe_point in keyframe_points:
                    khlx = keyframe_point.handle_left[0]
                    khly = keyframe_point.handle_left[1]
                    khrx = keyframe_point.handle_right[0]
                    khry = keyframe_point.handle_right[1]
                    frame, value = keyframe_point.co

                    sources["input"].append(utils.frame_to_time(frame))
                    sources["output"].append(value * multiplier)
                    sources["interpolation"].append(
                        _collada_interpolation(keyframe_point.interpolation)
                    )
                    sources["intangent"].extend([utils.frame_to_time(khlx), khly])
                    sources["outangent"].extend([utils.frame_to_time(khrx), khry])

                return self._build_animation_element(
                    id_prefix, source_prefix, target, sources
                )

    def _build_animation_element(self, id_prefix, source_prefix, target, sources):
        """Create one COLLADA animation with its sources, sampler and channel."""
        animation_element = self._doc.createElement("animation")
        animation_element.setAttribute("id", id_prefix)

        for type_, data in sources.items():
            anim_node = self._create_animation_node(type_, data, id_prefix)
            animation_element.appendChild(anim_node)

        sampler = self._create_sampler(id_prefix, source_prefix)
        channel = self._doc.createElement("channel")
        channel.setAttribute("source", f"{source_prefix!s}-sampler")
        channel.setAttribute("target", target)

        animation_element.appendChild(sampler)
        animation_element.appendChild(channel)
        return animation_element

    def _get_quaternion_animation_rotation(self, object_, bone_name, axis, anim_id):
        """Sample quaternion curves and write the requested Euler axis."""
        curves = {
            curve.array_index: curve
            for curve in _action_fcurves(object_.animation_data.action, object_)
            if curve.data_path == "rotation_quaternion"
        }
        if not curves:
            return None
        sampled = _sampled_rotation_animation(
            curves, object_, axis, anim_id, bone_name, "quaternion"
        )
        if sampled is None:
            return None
        id_prefix, sources, target = sampled
        return self._build_animation_element(
            id_prefix, f"#{id_prefix}", target, sources
        )

    def _get_axis_angle_animation_rotation(self, object_, bone_name, axis, anim_id):
        """Sample axis-angle curves and write the requested Euler axis."""
        curves = {
            curve.array_index: curve
            for curve in _action_fcurves(object_.animation_data.action, object_)
            if curve.data_path == "rotation_axis_angle"
        }
        if not curves:
            return None
        sampled = _sampled_rotation_animation(
            curves, object_, axis, anim_id, bone_name, "axis_angle"
        )
        if sampled is None:
            return None
        id_prefix, sources, target = sampled
        return self._build_animation_element(
            id_prefix, f"#{id_prefix}", target, sources
        )

    def _create_animation_node(self, type_, data, id_prefix):
        """Assembles standard COLLADA sources representing animation curves."""
        id_ = f"{id_prefix!s}-{type_!s}"
        type_map = {
            "input": ["float", ["TIME"]],
            "output": ["float", ["VALUE"]],
            "intangent": ["float", "XY"],
            "outangent": ["float", "XY"],
            "interpolation": ["name", ["INTERPOLATION"]],
        }

        # Optimized XML write source helper
        source = utils.write_source(id_, type_map[type_][0], data, type_map[type_][1])
        return source

    def _create_sampler(self, id_prefix, source_prefix):
        """Generates standard curve samplers linking tangents and interpolation types."""
        sampler = self._doc.createElement("sampler")
        sampler.setAttribute("id", f"{id_prefix!s}-sampler")

        input_node = self._doc.createElement("input")
        input_node.setAttribute("semantic", "INPUT")
        input_node.setAttribute("source", f"{source_prefix!s}-input")

        output_node = self._doc.createElement("input")
        output_node.setAttribute("semantic", "OUTPUT")
        output_node.setAttribute("source", f"{source_prefix!s}-output")

        interpolation = self._doc.createElement("input")
        interpolation.setAttribute("semantic", "INTERPOLATION")
        interpolation.setAttribute("source", f"{source_prefix!s}-interpolation")

        intangent = self._doc.createElement("input")
        intangent.setAttribute("semantic", "IN_TANGENT")
        intangent.setAttribute("source", f"{source_prefix!s}-intangent")

        outangent = self._doc.createElement("input")
        outangent.setAttribute("semantic", "OUT_TANGENT")
        outangent.setAttribute("source", f"{source_prefix!s}-outangent")

        sampler.appendChild(input_node)
        sampler.appendChild(output_node)
        sampler.appendChild(interpolation)
        sampler.appendChild(intangent)
        sampler.appendChild(outangent)

        return sampler

    def _create_cryengine_extra(self, node):
        """Overridden CryEngine Extra block specific to skeletal tracks compiler."""
        extra = self._doc.createElement("extra")
        technique = self._doc.createElement("technique")
        technique.setAttribute("profile", "CryEngine")
        properties = self._doc.createElement("properties")

        node_type = utils.get_node_type(node)
        properties.appendChild(
            self._doc.createTextNode(f"fileType={node_type}\nCustomExportPath=\n")
        )

        technique.appendChild(properties)
        extra.appendChild(technique)
        extra.appendChild(self._create_xsi_profile(node))

        return extra


@utils.restore_scene_state
def save(config):
    """Skeletal animations compiler transaction wrapper."""
    if getattr(config, "filepath", None):
        utils.check_output_directory(config.filepath)
    if not config.disable_rc and not os.path.isfile(config.rc_path):
        raise exceptions.NoRcSelectedException()

    name_snapshot = _snapshot_export_names(
        getattr(config, "export_selected_nodes", False)
    )
    try:
        exporter = CrytekDaeAnimationExporter(config)
        exporter.export()
    finally:
        _restore_export_names(name_snapshot)
