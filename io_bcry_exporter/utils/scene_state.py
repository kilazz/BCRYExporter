# ------------------------------------------------------------------------------
# Name:        utils/scene_state.py
# Purpose:     Decorator restoring Blender's scene state after exports
# ------------------------------------------------------------------------------

from __future__ import annotations

from collections.abc import Callable
from functools import wraps

import bpy


def _error_message(label: str, error: BaseException) -> str:
    try:
        detail = str(error)
    except BaseException:  # noqa: BLE001 - diagnostics must not mask original
        detail = "<error message unavailable>"
    return f"Restoration failed for {label}: {type(error).__name__}: {detail}"


def _safe_print(message: str) -> None:
    try:
        print(message)
    except BaseException:  # noqa: BLE001,S110 - diagnostics must not mask original
        pass


def _object_alive(target) -> bool:
    try:
        return bool(target.name) or target.name == ""
    except BaseException:  # noqa: BLE001 - removed objects raise ReferenceError
        return False


def _object_is_present(objects, target) -> bool:
    if target is None:
        return False
    try:
        return target in objects
    except BaseException:  # noqa: BLE001 - removed objects are no longer present
        try:
            return any(object_ == target for object_ in objects)
        except BaseException:  # noqa: BLE001 - diagnostics must not mask original
            return False


def _restore_step(
    label: str,
    restoration: Callable[[], object],
    errors: list[tuple[str, BaseException]],
) -> bool:
    """Run one restoration step without preventing independent restoration."""
    try:
        restoration()
    except BaseException as error:  # noqa: BLE001 - preserve original exception
        errors.append((label, error))
        return False
    return True


def _attach_restoration_errors(
    original_exception: BaseException,
    restoration_errors: list[tuple[str, BaseException]],
) -> None:
    """Attach restoration diagnostics without replacing the original exception."""
    for label, error in restoration_errors:
        message = _error_message(label, error)
        try:
            add_note = getattr(original_exception, "add_note", None)
        except BaseException:  # noqa: BLE001 - diagnostics must not mask original
            add_note = None
        if add_note is None:
            _safe_print(message)
            continue
        try:
            add_note(message)
        except BaseException:  # noqa: BLE001 - diagnostics must not mask original
            _safe_print(message)


def restore_scene_state(function):
    """Save and restore scene, view layer, armature and selection state."""

    @wraps(function)
    def wrapped(*args, **kwargs):
        scene = bpy.context.scene
        view_layer = bpy.context.view_layer
        objects = view_layer.objects
        active = objects.active
        selected = tuple(bpy.context.selected_objects)
        mode = active.mode if active is not None else "OBJECT"
        active_collection = view_layer.active_layer_collection
        frame = scene.frame_current
        subframe = scene.frame_subframe
        frame_start = scene.frame_start
        frame_end = scene.frame_end

        def _capture_object_state(object_):
            try:
                return (
                    object_,
                    tuple(object_.location),
                    tuple(object_.rotation_euler),
                    tuple(object_.rotation_quaternion),
                    tuple(object_.rotation_axis_angle),
                    object_.rotation_mode,
                    tuple(object_.scale),
                    object_.hide_viewport,
                    object_.hide_render,
                    object_.hide_get(),
                    tuple(object_.users_collection),
                )
            except AttributeError:
                # Test doubles and unusual RNA objects may lack these fields.
                return None

        object_states = [
            state
            for state in (_capture_object_state(object_) for object_ in objects)
            if state is not None
        ]
        armatures = [
            (
                data,
                data.pose_position,
                [
                    (collection, collection.is_visible)
                    for collection in data.collections_all
                ],
            )
            for data in bpy.data.armatures
        ]

        original_exception: BaseException | None = None
        try:
            if active is not None and mode != "OBJECT":
                bpy.ops.object.mode_set(mode="OBJECT")
            return function(*args, **kwargs)
        except BaseException as exception:
            original_exception = exception
            raise
        finally:
            restoration_errors: list[tuple[str, BaseException]] = []

            for armature_index, (data, pose_position, collections) in enumerate(
                armatures
            ):
                _restore_step(
                    f"armature {armature_index} pose_position",
                    lambda data=data, pose_position=pose_position: setattr(
                        data, "pose_position", pose_position
                    ),
                    restoration_errors,
                )
                for collection_index, (collection, visible) in enumerate(collections):
                    _restore_step(
                        f"armature {armature_index} collection {collection_index} visibility",
                        lambda collection=collection, visible=visible: setattr(
                            collection, "is_visible", visible
                        ),
                        restoration_errors,
                    )

            _restore_step(
                "scene frame_start",
                lambda: setattr(scene, "frame_start", frame_start),
                restoration_errors,
            )
            _restore_step(
                "scene frame_end",
                lambda: setattr(scene, "frame_end", frame_end),
                restoration_errors,
            )
            _restore_step(
                "scene frame and subframe",
                lambda: scene.frame_set(frame, subframe=subframe),
                restoration_errors,
            )
            for object_index, state in enumerate(object_states):
                if not _object_alive(state[0]):
                    # The export removed the object; nothing is left to restore.
                    continue
                (
                    object_,
                    location,
                    rotation_euler,
                    rotation_quaternion,
                    rotation_axis_angle,
                    rotation_mode,
                    scale,
                    hide_viewport,
                    hide_render,
                    hide_get,
                    collections,
                ) = state

                def restore_transform(
                    object_=object_,
                    location=location,
                    rotation_euler=rotation_euler,
                    rotation_quaternion=rotation_quaternion,
                    rotation_axis_angle=rotation_axis_angle,
                    rotation_mode=rotation_mode,
                    scale=scale,
                ):
                    object_.location = location
                    object_.rotation_mode = rotation_mode
                    object_.rotation_euler = rotation_euler
                    object_.rotation_quaternion = rotation_quaternion
                    object_.rotation_axis_angle = rotation_axis_angle
                    object_.scale = scale

                def restore_visibility(
                    object_=object_,
                    hide_viewport=hide_viewport,
                    hide_render=hide_render,
                    hide_get=hide_get,
                ):
                    object_.hide_viewport = hide_viewport
                    object_.hide_render = hide_render
                    object_.hide_set(hide_get)

                def restore_collections(object_=object_, collections=collections):
                    current = set(object_.users_collection)
                    wanted = set(collections)
                    for collection in current - wanted:
                        collection.objects.unlink(object_)
                    for collection in wanted - current:
                        collection.objects.link(object_)

                _restore_step(
                    f"object {object_index} collections",
                    restore_collections,
                    restoration_errors,
                )
                _restore_step(
                    f"object {object_index} transform",
                    restore_transform,
                    restoration_errors,
                )
                _restore_step(
                    f"object {object_index} visibility",
                    restore_visibility,
                    restoration_errors,
                )

            _restore_step(
                "active layer collection",
                lambda: setattr(
                    view_layer, "active_layer_collection", active_collection
                ),
                restoration_errors,
            )

            for object_index, object_ in enumerate(objects):
                _restore_step(
                    f"object {object_index} selection",
                    lambda object_=object_: object_.select_set(object_ in selected),
                    restoration_errors,
                )

            active_is_present = _object_is_present(objects, active)

            if active_is_present:
                _restore_step(
                    "active object",
                    lambda: setattr(objects, "active", active),
                    restoration_errors,
                )
                _restore_step(
                    "object mode",
                    lambda: bpy.ops.object.mode_set(mode=mode),
                    restoration_errors,
                )
            else:
                _restore_step(
                    "active object",
                    lambda: setattr(objects, "active", None),
                    restoration_errors,
                )

            if restoration_errors:
                if original_exception is not None:
                    try:
                        _attach_restoration_errors(
                            original_exception, restoration_errors
                        )
                    except BaseException as reporting_error:  # noqa: BLE001
                        _safe_print(
                            "Could not attach scene restoration diagnostics: "
                            f"{type(reporting_error).__name__}"
                        )
                else:
                    details = "\n".join(
                        _error_message(label, error)
                        for label, error in restoration_errors
                    )
                    restoration_exception = RuntimeError(
                        f"Scene restoration failed with {len(restoration_errors)} error(s):\n{details}"
                    )
                    raise restoration_exception from restoration_errors[0][1]

    return wrapped
