# ------------------------------------------------------------------------------
# Name:        utils/scene_state.py
# Purpose:     Decorator restoring Blender's scene state after exports
# ------------------------------------------------------------------------------

from functools import wraps

import bpy


def restore_scene_state(function):
    """Save and restore scene, view layer, armature and selection state."""

    @wraps(function)
    def wrapped(*args, **kwargs):
        scene = bpy.context.scene
        view_layer = bpy.context.view_layer
        active = view_layer.objects.active
        selected = tuple(bpy.context.selected_objects)
        mode = active.mode if active is not None else "OBJECT"
        active_collection = view_layer.active_layer_collection
        frame = scene.frame_current
        subframe = scene.frame_subframe
        frame_range = scene.frame_start, scene.frame_end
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

        try:
            if active is not None and mode != "OBJECT":
                bpy.ops.object.mode_set(mode="OBJECT")
            return function(*args, **kwargs)
        finally:
            for data, pose_position, collections in armatures:
                data.pose_position = pose_position
                for collection, visible in collections:
                    collection.is_visible = visible
            scene.frame_start, scene.frame_end = frame_range
            scene.frame_set(frame, subframe=subframe)
            view_layer.active_layer_collection = active_collection
            for object_ in view_layer.objects:
                object_.select_set(object_ in selected)
            if active is not None and active.name in [
                object_.name for object_ in view_layer.objects
            ]:
                view_layer.objects.active = active
                bpy.ops.object.mode_set(mode=mode)
            else:
                view_layer.objects.active = None

    return wrapped
