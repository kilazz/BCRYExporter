# ------------------------------------------------------------------------------
# Name:        utils/armature.py
# Purpose:     Armature transformations, fakebones, animation baking, and bone helpers
# ------------------------------------------------------------------------------

import json
import sys

import bpy

from ..core.logger import bcPrint
from .math import transform_animation_matrix, transform_bone_matrix
from .scene_state import (
    _attach_restoration_errors,
    _error_message,
    _restore_step,
)


def set_active(object_):
    """Helper to set an object as active in the current viewport context."""
    bpy.context.view_layer.objects.active = object_


def deselect_all():
    """Helper to deselect all objects in the scene."""
    for obj in bpy.data.objects:
        obj.select_set(False)


def get_joint_name(object_, index=1):
    """Generates a unique joint helper name ($joint01, $joint02, etc.) for the object's children."""
    joint_name = f"$joint{index:02d}"

    for child in object_.children:
        if child.name == joint_name:
            return get_joint_name(object_, index + 1)

    return joint_name


def get_fakebone(bone_name):
    """Retrieves the fakebone (transform helper cube) associated with a bone name."""
    for state in reversed(_FAKEBONES_STATE_STACK):
        created_by_bone_name = state.get("created_by_bone_name", {})
        created = created_by_bone_name.get(bone_name)
        if _object_is_present(created, bpy.data.objects):
            return created

    for obj in bpy.data.objects:
        if is_fakebone(obj) and obj.name == bone_name:
            return obj
    return None


def is_fakebone(object_):
    """Identifies if a Blender object is a registered fakebone export helper."""
    return object_.get("fakebone") is not None


_FAKEBONES_STATE_STACK = []


def _same_object(left, right):
    if left is right:
        return True
    if left is None or right is None:
        return False
    try:
        if left == right:
            return True
    except BaseException:  # noqa: BLE001,S110 - removed references are invalid
        pass
    try:
        return left.as_pointer() == right.as_pointer()
    except BaseException:  # noqa: BLE001 - removed references are invalid
        return False


def _object_is_present(object_, collection):
    if object_ is None:
        return False

    try:
        if object_ in collection:
            return True
    except BaseException:  # noqa: BLE001,S110 - collection `contains` differs
        pass

    try:
        for item in collection:
            if _same_object(item, object_):
                return True
    except BaseException:  # noqa: BLE001,S110 - removed references are invalid
        pass

    try:
        name = object_.name
        get = getattr(collection, "get", None)
        if get is not None and _same_object(get(name), object_):
            return True
    except BaseException:  # noqa: BLE001,S110 - removed references are invalid
        pass

    return False


def _snapshot_fakebones_state(armature):
    scene = bpy.context.scene
    view_layer = bpy.context.view_layer
    original_active = view_layer.objects.active
    original_mode = original_active.mode if original_active is not None else "OBJECT"
    original_active_bone_name = None
    original_edit_bone_selection = []
    if original_mode == "EDIT" and _same_object(original_active, armature):
        if armature.data.edit_bones.active is not None:
            original_active_bone_name = armature.data.edit_bones.active.name
        original_edit_bone_selection = [
            (bone.name, bone.select, bone.select_head, bone.select_tail)
            for bone in armature.data.edit_bones
        ]
    elif armature.data.bones.active is not None:
        original_active_bone_name = armature.data.bones.active.name

    pose_states = [
        (
            pose_bone,
            pose_bone.matrix_basis.copy(),
            pose_bone.rotation_mode,
            pose_bone.select,
        )
        for pose_bone in armature.pose.bones
    ]
    return {
        "scene": scene,
        "view_layer": view_layer,
        "armature": armature,
        "original_active": original_active,
        "original_selected": tuple(bpy.context.selected_objects),
        "original_mode": original_mode,
        "original_active_layer_collection": view_layer.active_layer_collection,
        "original_active_bone_name": original_active_bone_name,
        "original_edit_bone_selection": original_edit_bone_selection,
        "original_frame": scene.frame_current,
        "original_subframe": scene.frame_subframe,
        "original_frame_start": scene.frame_start,
        "original_frame_end": scene.frame_end,
        "original_pose_position": armature.data.pose_position,
        "pose_states": pose_states,
        "bone_collections": [
            (collection, collection.is_visible)
            for collection in armature.data.collections_all
        ],
        "created": [],
        "created_by_bone_name": {},
    }


def _set_edit_bone_selection(edit_bones, name, selected, select_head, select_tail):
    bone = edit_bones.get(name)
    if bone is None:
        return
    bone.select = selected
    bone.select_head = select_head
    bone.select_tail = select_tail


def _restore_fakebones_state(state):
    """Restore independently saved fakebones scene state; return restoration errors."""
    errors = []
    scene = state["scene"]
    view_layer = state["view_layer"]
    objects = view_layer.objects
    original_active = state["original_active"]
    original_mode = state["original_mode"]
    armature = state["armature"]
    original_selected = state["original_selected"]

    try:
        current_active = objects.active
        needs_object_mode = (
            current_active is not None and current_active.mode != "OBJECT"
        )
    except BaseException as error:  # noqa: BLE001 - preserve original exception
        current_active = None
        needs_object_mode = True
        errors.append(("fakebones restoration object mode probe", error))

    if needs_object_mode:
        _restore_step(
            "fakebones restoration object mode",
            lambda: bpy.ops.object.mode_set(mode="OBJECT"),
            errors,
        )

    # Remove only helpers created by this call; pre-existing `fakebone` data is untouched.
    for index, (created_object, created_mesh) in enumerate(state["created"]):
        _restore_step(
            f"remove created fakebone object {index}",
            lambda created_object=created_object: (
                bpy.data.objects.remove(created_object, do_unlink=True)
                if _object_is_present(created_object, bpy.data.objects)
                else None
            ),
            errors,
        )

        def remove_created_mesh(created_mesh=created_mesh):
            if created_mesh is None or created_mesh.users != 0:
                return
            if _object_is_present(created_mesh, bpy.data.meshes):
                bpy.data.meshes.remove(created_mesh)

        _restore_step(
            f"remove created fakebone mesh {index}",
            remove_created_mesh,
            errors,
        )

    if _object_is_present(armature, objects):
        _restore_step(
            "armature pose_position",
            lambda: setattr(
                armature.data, "pose_position", state["original_pose_position"]
            ),
            errors,
        )
        for index, (pose_bone, matrix_basis, rotation_mode, selected) in enumerate(
            state["pose_states"]
        ):
            _restore_step(
                f"pose bone {index} rotation_mode",
                lambda pose_bone=pose_bone, rotation_mode=rotation_mode: setattr(
                    pose_bone, "rotation_mode", rotation_mode
                ),
                errors,
            )
            _restore_step(
                f"pose bone {index} matrix_basis",
                lambda pose_bone=pose_bone, matrix_basis=matrix_basis: setattr(
                    pose_bone, "matrix_basis", matrix_basis
                ),
                errors,
            )
            _restore_step(
                f"pose bone {index} selection",
                lambda pose_bone=pose_bone, selected=selected: setattr(
                    pose_bone, "select", selected
                ),
                errors,
            )

    for index, (collection, visible) in enumerate(state["bone_collections"]):
        _restore_step(
            f"bone collection {index} visibility",
            lambda collection=collection, visible=visible: setattr(
                collection, "is_visible", visible
            ),
            errors,
        )

    _restore_step(
        "scene frame_start",
        lambda: setattr(scene, "frame_start", state["original_frame_start"]),
        errors,
    )
    _restore_step(
        "scene frame_end",
        lambda: setattr(scene, "frame_end", state["original_frame_end"]),
        errors,
    )
    _restore_step(
        "scene frame and subframe",
        lambda: scene.frame_set(
            state["original_frame"], subframe=state["original_subframe"]
        ),
        errors,
    )
    _restore_step(
        "active layer collection",
        lambda: setattr(
            view_layer,
            "active_layer_collection",
            state["original_active_layer_collection"],
        ),
        errors,
    )

    for object_index, object_ in enumerate(objects):
        _restore_step(
            f"object {object_index} selection",
            lambda object_=object_: object_.select_set(object_ in original_selected),
            errors,
        )

    original_active_is_present = _object_is_present(original_active, objects)
    if original_active_is_present:
        _restore_step(
            "active object",
            lambda: setattr(objects, "active", original_active),
            errors,
        )
        if original_mode != "OBJECT":
            _restore_step(
                "object mode",
                lambda: bpy.ops.object.mode_set(mode=original_mode),
                errors,
            )
        if original_mode == "POSE" and _object_is_present(armature, objects):
            original_active_bone_name = state["original_active_bone_name"]
            _restore_step(
                "active bone",
                lambda: setattr(
                    armature.data.bones,
                    "active",
                    armature.data.bones.get(original_active_bone_name)
                    if original_active_bone_name is not None
                    else None,
                ),
                errors,
            )
        elif original_mode == "EDIT" and _same_object(original_active, armature):
            original_active_bone_name = state["original_active_bone_name"]
            edit_bones = armature.data.edit_bones
            for index, (name, selected, select_head, select_tail) in enumerate(
                state["original_edit_bone_selection"]
            ):
                _restore_step(
                    f"edit bone {index} selection",
                    lambda name=name, selected=selected, select_head=select_head, select_tail=select_tail: (
                        _set_edit_bone_selection(
                            edit_bones, name, selected, select_head, select_tail
                        )
                    ),
                    errors,
                )
            _restore_step(
                "active edit bone",
                lambda: setattr(
                    edit_bones,
                    "active",
                    edit_bones.get(original_active_bone_name)
                    if original_active_bone_name is not None
                    else None,
                ),
                errors,
            )
    else:
        _restore_step(
            "active object",
            lambda: setattr(objects, "active", None),
            errors,
        )

    return errors


def _report_restoration_errors(original_exception, restoration_errors):
    if not restoration_errors:
        return
    if original_exception is not None:
        _attach_restoration_errors(original_exception, restoration_errors)
        return

    details = "\n".join(
        _error_message(label, error) for label, error in restoration_errors
    )
    raise RuntimeError(
        f"Fakebones restoration failed with {len(restoration_errors)} error(s):\n{details}"
    ) from restoration_errors[0][1]


def add_fakebones(group=None):
    """Constructs proxy cubic meshes (fakebones) to bake and track skeletal bone transforms."""
    scene = bpy.context.scene

    armature = None
    if group:
        for object_ in group.objects:
            if object_.type == "ARMATURE":
                armature = object_
    else:
        armature = get_armature()

    if armature is None:
        return

    state = _snapshot_fakebones_state(armature)
    _FAKEBONES_STATE_STACK.append(state)

    try:
        # Ensure the active layer collection is visible to prevent instantiation failures.
        view_layer = bpy.context.view_layer
        view_layer.active_layer_collection = view_layer.layer_collection

        if bpy.context.object is not None and bpy.context.object.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")

        skeleton = armature.data
        skeleton.pose_position = "REST"
        bpy.context.view_layer.update()

        scene.frame_set(scene.frame_start)
        for pose_bone in armature.pose.bones:
            bone_matrix = transform_bone_matrix(pose_bone)

            bpy.ops.mesh.primitive_cube_add(size=0.01)
            fakebone = bpy.context.active_object
            created_mesh = fakebone.data
            state["created"].append((fakebone, created_mesh))
            state["created_by_bone_name"][pose_bone.name] = fakebone
            fakebone.matrix_world = bone_matrix
            fakebone.scale = (1, 1, 1)
            fakebone.name = pose_bone.name
            fakebone["fakebone"] = "fakebone"

            # Parent the proxy helper to the bone.
            fakebone.parent = armature
            fakebone.parent_type = "BONE"
            fakebone.parent_bone = pose_bone.name

            for collection in list(fakebone.users_collection):
                collection.objects.unlink(fakebone)

            target_collection = group
            if target_collection is None:
                target_collection = (
                    armature.users_collection[0]
                    if armature.users_collection
                    else scene.collection
                )
            target_collection.objects.link(fakebone)

        if group and group.name.split(".")[-1] == "i_caf":
            process_animation(
                armature, skeleton, forward_bones=_forward_bones_for_group(group)
            )
    except BaseException as original_exception:
        if _FAKEBONES_STATE_STACK and _FAKEBONES_STATE_STACK[-1] is state:
            _FAKEBONES_STATE_STACK.pop()
        restoration_errors = _restore_fakebones_state(state)
        _report_restoration_errors(original_exception, restoration_errors)
        raise


def remove_fakebones():
    """Remove only temporary fakebones created by matching `add_fakebones()` calls."""
    if not _FAKEBONES_STATE_STACK:
        return

    original_exception = sys.exc_info()[1]
    state = _FAKEBONES_STATE_STACK.pop()
    restoration_errors = _restore_fakebones_state(state)
    _report_restoration_errors(original_exception, restoration_errors)


def _forward_bones_for_group(group=None):
    """Bone names whose travelling translation is removed for this bake.

    Reads the pending forward-motion setting stored on the export
    group collection by the animation exporter (`bcry_forward_bones`,
    JSON list). Without it, no bones are pinned and the bake is
    unchanged.
    """
    if group is None:
        return []
    try:
        raw = group.get("bcry_forward_bones")
    except (AttributeError, TypeError, RuntimeError, ValueError) as error:
        bcPrint(
            f"Could not read bcry_forward_bones from {group!r}: {error}",
            "warning",
        )
        return []
    if not raw:
        return []
    try:
        names = json.loads(str(raw))
    except (TypeError, ValueError) as error:
        bcPrint(
            f"Ignoring broken bcry_forward_bones on {group!r}: {error}",
            "warning",
        )
        return []
    return [str(name) for name in names if str(name).strip()]


def process_animation(armature, skeleton, forward_bones=()):
    """Processes skeletal pose parameters and triggers keyframe generation."""
    skeleton.pose_position = "POSE"
    bpy.context.view_layer.update()

    location_list, rotation_list = get_keyframes(armature)
    if forward_bones:
        _remove_forward_motion_from_locations(location_list, forward_bones)
    set_keyframes(armature, location_list, rotation_list)


def _remove_forward_motion_from_locations(locations, bone_names):
    """Zero the travelling part of chosen bones in baked locations.

    `locations` is the per-frame list of {bone: Vector} dicts from
    `get_keyframes`. For every name in `bone_names` that any frame
    has, the translation becomes the first frame value, so the bone
    keeps its start offset and stops travelling. Rotations are
    untouched. Names no frame has are reported and skipped.
    """
    if not locations:
        return
    for bone_name in bone_names or ():
        present = [frame.get(bone_name) for frame in locations]
        if all(value is None for value in present):
            bcPrint(
                f"Forward-motion removal: bone {bone_name!r} not in baked keyframes; skipped",
                "warning",
            )
            continue
        base = present[0]
        if base is None:
            continue
        for frame in locations:
            if frame.get(bone_name) is not None:
                frame[bone_name] = base.copy()
    return locations


def remove_forward_motion_bones(config=None):
    """Return bone names whose travelling translation is removed on export.

    Honors the `remove_forward_motion` export setting plus explicit
    bone names in `forward_motion_bones` (multiline string). Without
    the setting the list is empty and animation exports unchanged.
    """
    names = []
    if config is not None and getattr(config, "remove_forward_motion", False):
        names.extend(["root", "pelvis", "hips", "hip"])
    extra = ""
    if config is not None:
        extra = str(getattr(config, "forward_motion_bones", "") or "")
    names.extend(line.strip() for line in extra.splitlines() if line.strip())
    seen = []
    for name in names:
        if name not in seen:
            seen.append(name)
    return seen


def get_keyframes(armature):
    """Extracts raw decompiled bone coordinates (translation and rotation) frame-by-frame."""
    location_list = []
    rotation_list = []

    for frame in range(bpy.context.scene.frame_start, bpy.context.scene.frame_end + 1):
        bpy.context.scene.frame_set(frame)

        locations = {}
        rotations = {}

        for bone in armature.pose.bones:
            bone_matrix = transform_animation_matrix(bone.matrix)

            # Parent adjustment checks
            if bone.parent:
                parent_matrix = transform_animation_matrix(bone.parent.matrix)
                bone_matrix = parent_matrix.inverted() @ bone_matrix

            locations[bone.name] = bone_matrix.to_translation()
            rotations[bone.name] = bone_matrix.to_euler()

        location_list.append(locations)
        rotation_list.append(rotations)

    bcPrint("Keyframes parsed successfully.")
    return location_list, rotation_list


def set_keyframes(armature, location_list, rotation_list):
    """Applies coordinates from the parsed keyframe list back to the skeletal controllers."""
    bpy.context.scene.frame_set(bpy.context.scene.frame_start)

    for frame in range(bpy.context.scene.frame_start, bpy.context.scene.frame_end + 1):
        set_keyframe(armature, frame, location_list, rotation_list)

    bpy.context.scene.frame_set(bpy.context.scene.frame_start)
    bcPrint("Baked keyframe data back to armature helpers.")


def set_keyframe(armature, frame, location_list, rotation_list):
    """Applies translation and rotation matrices on a single frame step."""
    bpy.context.scene.frame_set(frame)
    idx = frame - bpy.context.scene.frame_start
    locations = location_list[idx]
    rotations = rotation_list[idx]

    for bone_name, loc in locations.items():
        fakebone = get_fakebone(bone_name)
        if fakebone:
            fakebone.location = loc
            fakebone.rotation_euler = rotations[bone_name]
            fakebone.keyframe_insert("location", index=-1, frame=frame)
            fakebone.keyframe_insert("rotation_euler", index=-1, frame=frame)


def _copy_animation_value(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, bpy.types.ID):
        return value
    if isinstance(value, (list, tuple)):
        return [_copy_animation_value(item) for item in value]
    try:
        return value.copy()
    except (AttributeError, TypeError, RuntimeError):
        return value


def _snapshot_nla_strip(strip):
    saved_properties = {}
    property_names = {
        "extrapolation",
        "blend_type",
        "frame_start",
        "frame_end",
        "blend_in",
        "blend_out",
        "use_auto_blend",
        "action",
        "action_slot_handle",
        "action_slot",
        "action_frame_start",
        "action_frame_end",
        "repeat",
        "scale",
        "influence",
        "use_animated_influence",
        "use_animated_time",
        "use_animated_time_cyclic",
        "mute",
        "use_reverse",
        "use_sync_length",
        "select",
    }
    for property_name in property_names:
        try:
            if not hasattr(strip, property_name):
                continue
        except (AttributeError, RuntimeError, TypeError, ValueError) as error:
            bcPrint(
                "Could not snapshot NLA strip property "
                f"{property_name!r} of strip {getattr(strip, 'name', strip)!r}: "
                f"{error}; skipping it",
                "debug",
            )
            continue
        try:
            saved_properties[property_name] = _copy_animation_value(
                getattr(strip, property_name)
            )
        except (AttributeError, RuntimeError, TypeError, ValueError) as error:
            bcPrint(
                "Could not snapshot NLA strip property "
                f"{property_name!r} of strip {getattr(strip, 'name', strip)!r}: "
                f"{error}; skipping it",
                "debug",
            )
            continue
    return {"name": strip.name, "properties": saved_properties}


def _snapshot_nla(animation_data):
    if animation_data is None or not hasattr(animation_data, "nla_tracks"):
        return []
    snapshot = []
    for track in animation_data.nla_tracks:
        snapshot.append(
            {
                "name": track.name,
                "is_solo": track.is_solo,
                "muted": track.mute,
                "locked": track.lock,
                "selected": track.select,
                "strips": [_snapshot_nla_strip(strip) for strip in track.strips],
            }
        )
    return snapshot


def _snapshot_constraint(constraint):
    saved_properties = []
    for prop in constraint.bl_rna.properties:
        if prop.is_readonly or prop.identifier in {"name", "type", "rna_type"}:
            continue
        try:
            value = getattr(constraint, prop.identifier)
        except (AttributeError, RuntimeError, TypeError, ValueError) as error:
            bcPrint(
                "Could not snapshot constraint property "
                f"{prop.identifier!r} of constraint "
                f"{getattr(constraint, 'name', constraint)!r}: {error}; "
                "skipping it",
                "debug",
            )
            continue
        if prop.type in {
            "BOOLEAN",
            "INT",
            "FLOAT",
            "STRING",
            "ENUM",
            "POINTER",
            "BOOLEAN_ARRAY",
            "INT_ARRAY",
            "FLOAT_ARRAY",
            "STRING_ARRAY",
            "ENUM_SET",
            "FLOAT_MATRIX",
        }:
            if prop.type in {"BOOLEAN_ARRAY", "INT_ARRAY", "FLOAT_ARRAY"}:
                value = list(value)
            saved_properties.append((prop.identifier, _copy_animation_value(value)))
    return {
        "name": constraint.name,
        "type": constraint.type,
        "properties": saved_properties,
    }


def apply_animation_scale(armature):
    """Apply animation scaling while restoring scene context and created-only cleanup."""
    scene = bpy.context.scene
    view_layer = bpy.context.view_layer
    original_selected = list(bpy.context.selected_objects)
    original_active = view_layer.objects.active
    original_mode = original_active.mode if original_active is not None else "OBJECT"
    original_frame = scene.frame_current
    original_subframe = scene.frame_subframe
    original_active_layer_collection = view_layer.active_layer_collection
    original_objects = list(bpy.data.objects)
    original_actions = list(bpy.data.actions)
    original_action = None
    original_nla = []
    original_object_transform = None
    original_rest_bones = []
    original_pose_bones = []
    original_constraints = []
    original_pose_position = None
    original_bone_selection = []
    original_active_bone_name = None
    original_action_name = original_action.name if original_action is not None else None
    if armature is not None and armature.type == "ARMATURE":
        original_pose_position = armature.data.pose_position
        original_bone_selection = [
            (pose_bone.name, pose_bone.select) for pose_bone in armature.pose.bones
        ]
        original_active_bone = armature.data.bones.active
        original_active_bone_name = (
            original_active_bone.name if original_active_bone is not None else None
        )
        animation_data = armature.animation_data
        if animation_data is not None:
            original_action = animation_data.action
            original_action_name = (
                original_action.name if original_action is not None else None
            )
            original_nla = _snapshot_nla(animation_data)
        original_object_transform = {
            "matrix_world": armature.matrix_world.copy(),
            "matrix_basis": armature.matrix_basis.copy(),
            "matrix_parent_inverse": armature.matrix_parent_inverse.copy(),
            "location": armature.location.copy(),
            "rotation_mode": armature.rotation_mode,
            "rotation_euler": armature.rotation_euler.copy(),
            "rotation_quaternion": armature.rotation_quaternion.copy(),
            "rotation_axis_angle": list(armature.rotation_axis_angle),
            "scale": armature.scale.copy(),
        }
        for bone in armature.data.bones:
            original_rest_bones.append((bone.name, bone.matrix_local.copy()))
        for pose_bone in armature.pose.bones:
            original_pose_bones.append(
                (
                    pose_bone.name,
                    pose_bone.matrix.copy(),
                    pose_bone.matrix_basis.copy(),
                    pose_bone.location.copy(),
                    pose_bone.rotation_mode,
                    pose_bone.rotation_euler.copy(),
                    pose_bone.rotation_quaternion.copy(),
                    list(pose_bone.rotation_axis_angle),
                    pose_bone.scale.copy(),
                )
            )
            original_constraints.append(
                (
                    pose_bone.name,
                    [
                        _snapshot_constraint(constraint)
                        for constraint in pose_bone.constraints
                    ],
                    pose_bone.constraints.active.name
                    if pose_bone.constraints.active is not None
                    else None,
                )
            )
    original_exception = None

    try:
        return _apply_animation_scale(armature)
    except BaseException as exception:
        original_exception = exception
        raise
    finally:
        restoration_errors = []

        def remove_created_objects():
            if original_exception is None:
                return
            for obj in list(bpy.data.objects):
                if obj in original_objects:
                    continue
                bpy.data.objects.remove(obj, do_unlink=True)

        _restore_step(
            "remove created objects on failure",
            remove_created_objects,
            restoration_errors,
        )

        def restore_original_action_name():
            if original_exception is None:
                return
            if original_action is not None and original_action_name is not None:
                original_action.name = original_action_name

        def restore_original_active_action():
            if original_exception is None:
                return
            if armature is not None and armature.animation_data is not None:
                armature.animation_data.action = original_action

        def remove_created_actions():
            if original_exception is None:
                return
            for action in list(bpy.data.actions):
                if action in original_actions or action == original_action:
                    continue
                bpy.data.actions.remove(action)

        _restore_step(
            "restore original action name",
            restore_original_action_name,
            restoration_errors,
        )
        _restore_step(
            "restore original active action",
            restore_original_active_action,
            restoration_errors,
        )

        def restore_original_nla():
            if original_exception is None or armature is None:
                return
            if armature.animation_data is None:
                return
            nla_tracks = armature.animation_data.nla_tracks
            for track in list(nla_tracks):
                nla_tracks.remove(track)
            for saved_track in original_nla:
                track = nla_tracks.new()
                track.name = saved_track["name"]
                track.is_solo = saved_track["is_solo"]
                track.mute = saved_track["muted"]
                track.lock = saved_track["locked"]
                track.select = saved_track["selected"]
                for saved_strip in saved_track["strips"]:
                    saved_properties = saved_strip["properties"]
                    strip = track.strips.new(
                        saved_strip["name"],
                        int(saved_properties.get("frame_start", scene.frame_start)),
                        saved_properties.get("action", original_action),
                    )
                    for property_name, value in saved_properties.items():
                        if property_name in {
                            "action",
                            "frame_start",
                            "frame_end",
                            "name",
                        }:
                            continue
                        _restore_step(
                            f"restore NLA strip {saved_strip['name']!r} property {property_name!r}",
                            lambda property_name=property_name, value=value, strip=strip: (
                                setattr(strip, property_name, value)
                            ),
                            restoration_errors,
                        )
                    if "frame_start" in saved_properties:
                        _restore_step(
                            f"restore NLA strip {saved_strip['name']!r} frame_start",
                            lambda value=saved_properties["frame_start"], strip=strip: (
                                setattr(strip, "frame_start", value)
                            ),
                            restoration_errors,
                        )
                    if "frame_end" in saved_properties:
                        _restore_step(
                            f"restore NLA strip {saved_strip['name']!r} frame_end",
                            lambda value=saved_properties["frame_end"], strip=strip: (
                                setattr(strip, "frame_end", value)
                            ),
                            restoration_errors,
                        )
                    if "blend_in" in saved_properties:
                        _restore_step(
                            f"restore NLA strip {saved_strip['name']!r} blend_in",
                            lambda value=saved_properties["blend_in"], strip=strip: (
                                setattr(strip, "blend_in", value)
                            ),
                            restoration_errors,
                        )
                    if "blend_out" in saved_properties:
                        _restore_step(
                            f"restore NLA strip {saved_strip['name']!r} blend_out",
                            lambda value=saved_properties["blend_out"], strip=strip: (
                                setattr(strip, "blend_out", value)
                            ),
                            restoration_errors,
                        )

        _restore_step(
            "restore original NLA tracks", restore_original_nla, restoration_errors
        )
        _restore_step(
            "remove created actions", remove_created_actions, restoration_errors
        )

        def restore_original_armature_transform():
            if original_exception is None or original_object_transform is None:
                return
            if armature is None or armature.type != "ARMATURE":
                return
            saved = original_object_transform
            armature.rotation_mode = saved["rotation_mode"]
            armature.location = saved["location"]
            armature.rotation_euler = saved["rotation_euler"]
            armature.rotation_quaternion = saved["rotation_quaternion"]
            armature.rotation_axis_angle = saved["rotation_axis_angle"]
            armature.scale = saved["scale"]
            armature.matrix_parent_inverse = saved["matrix_parent_inverse"]
            armature.matrix_basis = saved["matrix_basis"]
            armature.matrix_world = saved["matrix_world"]

        def restore_original_rest_bones():
            if original_exception is None or armature is None:
                return
            original_mode = armature.mode
            original_active = bpy.context.view_layer.objects.active
            if original_mode != "EDIT":
                bpy.context.view_layer.objects.active = armature
                armature.select_set(True)
                bpy.ops.object.mode_set(mode="EDIT")
            for name, matrix_local in original_rest_bones:
                bone = armature.data.edit_bones.get(name)
                if bone is None:
                    continue
                bone.matrix = matrix_local
            if original_mode != "EDIT":
                bpy.ops.object.mode_set(mode=original_mode)
                bpy.context.view_layer.objects.active = original_active

        _restore_step(
            "restore original rest bones",
            restore_original_rest_bones,
            restoration_errors,
        )

        def restore_original_constraints(
            pose_bone_name, saved_constraints, active_name
        ):
            if armature is None or armature.pose.bones.get(pose_bone_name) is None:
                return
            constraints = armature.pose.bones[pose_bone_name].constraints

            def clear_constraints():
                for constraint in list(constraints):
                    constraints.remove(constraint)

            _restore_step(
                f"clear original constraints {pose_bone_name!r}",
                clear_constraints,
                restoration_errors,
            )
            for saved in saved_constraints:
                created = []

                def create_constraint(saved=saved, created=created):
                    constraint = constraints.new(type=saved["type"])
                    created.append(constraint)
                    constraint.name = saved["name"]

                _restore_step(
                    f"create original constraint {saved['name']!r}",
                    create_constraint,
                    restoration_errors,
                )
                if not created:
                    continue
                constraint = created[0]
                for property_name, value in saved["properties"]:
                    if property_name == "active":
                        continue
                    _restore_step(
                        f"restore constraint {saved['name']!r} property {property_name!r}",
                        lambda constraint=constraint, property_name=property_name, value=value: (
                            setattr(constraint, property_name, value)
                        ),
                        restoration_errors,
                    )
            if active_name is not None:

                def restore_active_constraint():
                    active_constraint = constraints.get(active_name)
                    if active_constraint is not None:
                        constraints.active = active_constraint

                _restore_step(
                    f"restore active constraint {active_name!r}",
                    restore_active_constraint,
                    restoration_errors,
                )

        def restore_original_pose_bone(saved_pose_bone):
            if armature is None:
                return
            (
                name,
                matrix,
                matrix_basis,
                location,
                rotation_mode,
                rotation_euler,
                rotation_quaternion,
                rotation_axis_angle,
                scale,
            ) = saved_pose_bone
            pose_bone = armature.pose.bones.get(name)
            if pose_bone is None:
                return
            pose_bone.rotation_mode = rotation_mode
            pose_bone.location = location
            pose_bone.rotation_euler = rotation_euler
            pose_bone.rotation_quaternion = rotation_quaternion
            pose_bone.rotation_axis_angle = rotation_axis_angle
            pose_bone.scale = scale
            pose_bone.matrix_basis = matrix_basis
            pose_bone.matrix = matrix

        def restore_original_pose_position():
            if original_exception is None or original_pose_position is None:
                return
            if armature is not None and armature.type == "ARMATURE":
                armature.data.pose_position = original_pose_position

        def restore_original_bone_selection():
            if original_exception is None or armature is None:
                return
            for name, selected in original_bone_selection:
                pose_bone = armature.pose.bones.get(name)
                if pose_bone is not None:
                    pose_bone.select = selected
            if original_active_bone_name is not None:
                active_bone = armature.data.bones.get(original_active_bone_name)
                if active_bone is not None:
                    armature.data.bones.active = active_bone
            else:
                armature.data.bones.active = None

        def restore_frame():
            scene.frame_set(original_frame, subframe=original_subframe)

        if original_exception is not None:
            for saved_pose_bone in original_pose_bones:
                name = saved_pose_bone[0]
                _restore_step(
                    f"restore original pose bone {name!r}",
                    lambda saved_pose_bone=saved_pose_bone: restore_original_pose_bone(
                        saved_pose_bone
                    ),
                    restoration_errors,
                )
            for name, saved_constraints, active_name in original_constraints:
                restore_original_constraints(name, saved_constraints, active_name)
            for saved_pose_bone in original_pose_bones:
                name = saved_pose_bone[0]
                _restore_step(
                    f"restore original evaluated pose {name!r}",
                    lambda saved_pose_bone=saved_pose_bone: restore_original_pose_bone(
                        saved_pose_bone
                    ),
                    restoration_errors,
                )

        _restore_step(
            "restore original armature transform",
            restore_original_armature_transform,
            restoration_errors,
        )
        _restore_step("restore original frame", restore_frame, restoration_errors)
        if original_exception is not None:
            for saved_pose_bone in original_pose_bones:
                name = saved_pose_bone[0]
                _restore_step(
                    f"restore original pose {name!r} after frame",
                    lambda saved_pose_bone=saved_pose_bone: restore_original_pose_bone(
                        saved_pose_bone
                    ),
                    restoration_errors,
                )
        _restore_step(
            "restore original pose position",
            restore_original_pose_position,
            restoration_errors,
        )

        def restore_active_layer_collection():
            view_layer.active_layer_collection = original_active_layer_collection

        def restore_active_and_mode():
            view_layer.objects.active = original_active
            if original_active is not None and original_active.mode != original_mode:
                bpy.ops.object.mode_set(mode=original_mode)

        def restore_selection():
            for obj in bpy.data.objects:
                obj.select_set(False)
            for obj in original_selected:
                if obj is not None and obj.name in bpy.data.objects:
                    obj.select_set(True)

        _restore_step(
            "restore original active layer collection",
            restore_active_layer_collection,
            restoration_errors,
        )
        _restore_step(
            "restore original active + mode",
            restore_active_and_mode,
            restoration_errors,
        )
        _restore_step(
            "restore original bone selection + active",
            restore_original_bone_selection,
            restoration_errors,
        )
        _restore_step(
            "restore original selection", restore_selection, restoration_errors
        )
        if original_exception is not None:
            _attach_restoration_errors(original_exception, restoration_errors)
        elif restoration_errors:
            restoration_exception = RuntimeError("Scene restoration failed.")
            _attach_restoration_errors(restoration_exception, restoration_errors)
            raise restoration_exception


def _apply_animation_scale(armature):
    """Bakes skeletal scaling operations across a NLA track pipeline."""
    scene = bpy.context.scene

    if armature is None or armature.type != "ARMATURE":
        return
    if armature.animation_data is None:
        raise RuntimeError("Armature has no animation data.")
    if armature.animation_data.action is None:
        raise RuntimeError("Armature has no action.")

    x = bpy.context.view_layer.layer_collection
    bpy.context.view_layer.active_layer_collection = x
    original_action = armature.animation_data.action
    original_actions = list(bpy.data.actions)
    output_action_name = original_action.name + "_scaled"
    if any(
        action != original_action and action.name.lower() == output_action_name.lower()
        for action in original_actions
    ):
        raise RuntimeError(f"Animation output name collision: {output_action_name!r}.")
    empties = []

    deselect_all()
    scene.frame_set(scene.frame_start)

    # Instantiate plain axes helpers to track unscaled positional markers
    for pose_bone in armature.pose.bones:
        bpy.ops.object.empty_add(type="PLAIN_AXES", radius=0.1, location=(0, 0, 0))
        empty = bpy.context.active_object
        empty.name = pose_bone.name

        bpy.ops.object.constraint_add(type="CHILD_OF")
        empty.constraints["Child Of"].use_scale_x = False
        empty.constraints["Child Of"].use_scale_y = False
        empty.constraints["Child Of"].use_scale_z = False
        empty.constraints["Child Of"].target = armature
        empty.constraints["Child Of"].subtarget = pose_bone.name

        bcPrint(f"Baking transform trajectory for helper: {empty.name}...")
        bpy.ops.nla.bake(
            frame_start=scene.frame_start,
            frame_end=scene.frame_end,
            step=1,
            only_selected=True,
            visual_keying=True,
            clear_constraints=True,
            clear_parents=False,
            use_current_action=False,
            bake_types={"OBJECT"},
        )

        empty.animation_data.action.name += "+bcry"
        empties.append(empty)

    bcPrint("Positional markers successfully baked.")
    deselect_all()

    set_active(armature)
    armature.select_set(True)

    bpy.ops.object.transform_apply(rotation=True, scale=True)
    bpy.ops.object.mode_set(mode="POSE")
    bpy.ops.pose.user_transforms_clear()

    # Re-constrain skeleton bones to track scale-corrected helpers
    for pose_bone in armature.pose.bones:
        pose_bone.constraints.new(type="COPY_LOCATION")
        pose_bone.constraints.new(type="COPY_ROTATION")

        for empty in empties:
            if empty.name == pose_bone.name:
                pose_bone.constraints["Copy Location"].target = empty
                pose_bone.constraints["Copy Rotation"].target = empty
                break

        pose_bone.select = True

    bcPrint("Baking corrected scale animation back to skeleton...")
    bpy.ops.nla.bake(
        frame_start=scene.frame_start,
        frame_end=scene.frame_end,
        step=1,
        only_selected=True,
        visual_keying=True,
        clear_constraints=True,
        clear_parents=False,
        use_current_action=False,
        bake_types={"POSE"},
    )

    bpy.ops.object.mode_set(mode="OBJECT")

    armature.animation_data.action.name = output_action_name
    armature.animation_data.action.use_fake_user = True

    deselect_all()

    bcPrint("Cleaning up plain axes animation trackers...")
    for empty in empties:
        bpy.data.objects.remove(empty, do_unlink=True)

    for action in list(bpy.data.actions):
        if action in original_actions or "+bcry" not in action.name:
            continue
        bpy.data.actions.remove(action)

    bcPrint("Animation scale application completed successfully.")


def get_root_bone(armature):
    """Retrieves the root-most bone of the given armature structure."""
    for bone in get_bones(armature):
        if bone.parent is None:
            return bone
    return None


def get_root_bones(armature):
    """Return every root bone (no parent) of the armature, in bone order."""
    return [bone for bone in get_bones(armature) if bone.parent is None]


def count_root_bones(armature):
    """Counts the number of independent root hierarchies in the armature."""
    count = 0
    for bone in get_bones(armature):
        if bone.parent is None:
            count += 1
    return count


def get_armature_for_object(object_):
    """Identifies the armature parent controller associated with the mesh (supports modifier fallback)."""
    if object_.parent is not None and object_.parent.type == "ARMATURE":
        return object_.parent
    # Restored bypass for meshes not directly steamed in the outliner
    for mod in object_.modifiers:
        if mod.type == "ARMATURE" and mod.object:
            return mod.object
    return None


def get_armature():
    """Identifies the target export armature in the current scene context."""
    for obj in bpy.data.objects:
        if obj.type == "ARMATURE" and obj.users_collection:
            for col in obj.users_collection:
                if col.name.endswith(".chr") or col.name.endswith(".skin"):
                    return obj

    # Fallback to any active or scene-bound armature
    for obj in bpy.data.objects:
        if obj.type == "ARMATURE":
            return obj
    return None


def get_bones(armature):
    """Utility to quickly grab list of bone references from armature object data."""
    return [bone for bone in armature.data.bones]


def get_armature_from_node(group):
    """Returns the single armature reference from a target export node group."""
    armatures = [obj for obj in group.objects if obj.type == "ARMATURE"]
    armature_count = len(armatures)

    if armature_count == 1:
        return armatures[0]
    elif armature_count == 0:
        raise RuntimeError("Exporter Error: Export group has no parent armature!")
    else:
        raise RuntimeError("Exporter Error: Export group has more than one armature!")


def activate_all_bone_layers(armature):
    """Ensures all Blender bone collections are visible to ensure reliable bone transforms access."""
    layers = []
    for index in range(len(armature.data.collections_all)):
        layers.append(armature.data.collections_all[index].is_visible)
        armature.data.collections_all[index].is_visible = True

    return layers


def recover_bone_layers(armature, layers):
    """Restores pre-export visibility states of Blender bone collections."""
    for index in range(len(armature.data.collections_all)):
        armature.data.collections_all[index].is_visible = layers[index]
