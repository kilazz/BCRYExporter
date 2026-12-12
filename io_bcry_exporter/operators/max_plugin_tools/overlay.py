# ------------------------------------------------------------------------------
# Name:        operators/max_plugin_tools/overlay.py
# Purpose:     Shared Blender viewport overlay lifecycle
# ------------------------------------------------------------------------------

import bpy

from ...core.logger import bcPrint


class ViewportOverlay:
    """Manage one View3D POST_VIEW draw handler."""

    def __init__(self, draw_callback):
        self.draw_callback = draw_callback
        self.handle = None

    @property
    def active(self):
        return self.handle is not None

    def show(self):
        if self.handle is None:
            self.handle = bpy.types.SpaceView3D.draw_handler_add(
                self.draw_callback, (), "WINDOW", "POST_VIEW"
            )

    def hide(self):
        if self.handle is not None:
            try:
                bpy.types.SpaceView3D.draw_handler_remove(self.handle, "WINDOW")
            except (RuntimeError, ValueError) as remove_error:
                bcPrint(
                    f"Could not remove viewport draw handler: {remove_error}",
                    "warning",
                )
            finally:
                self.handle = None

    def shutdown(self):
        self.hide()

    @staticmethod
    def tag_redraw():
        if bpy.context.screen is None:
            return
        for area in bpy.context.screen.areas:
            if area.type == "VIEW_3D":
                area.tag_redraw()
