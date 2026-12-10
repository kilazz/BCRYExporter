# ------------------------------------------------------------------------------
# Name:        operators/import_ops.py
# Purpose:     Import CryEngine CDF/CGA/CGF/CHR/SKIN assets into Blender
# ------------------------------------------------------------------------------

import struct
from pathlib import Path

import bpy
from bpy.props import StringProperty
from bpy_extras.io_utils import ImportHelper

from .. import importer
from ..core.logger import bcPrint


class BCRY_OT_import_cryengine_asset(bpy.types.Operator, ImportHelper):
    """Import CryEngine character, geometry or skinned mesh assets."""

    bl_label = "Import CryEngine Asset"
    bl_idname = "bcry.import_cryengine_asset"
    bl_options = {"REGISTER", "UNDO"}

    filename_ext = ".cdf"
    filter_glob: StringProperty(
        default="*.cdf;*.cga;*.cgf;*.chr;*.skin",
        options={"HIDDEN"},
    )
    asset_root: StringProperty(
        name="Asset Root",
        description="Optional game asset root used to resolve relative paths",
        default="",
    )

    def execute(self, context):
        path = Path(self.filepath).expanduser().resolve()
        extension = path.suffix.casefold()
        asset_root = self.asset_root.strip() or None

        try:
            if extension == ".cdf":
                importer.cryengine_import.import_cdf(str(path), asset_root)
            elif extension in (".cga", ".cgf"):
                importer.cryengine_import.import_cgf(str(path), asset_root)
            elif extension == ".chr":
                bones = importer.cryengine_import._read_bones(path)
                collection = importer.cryengine_import._create_collection(path.stem)
                importer.cryengine_import._create_armature(path, bones, collection)
            elif extension == ".skin":
                importer.cryengine_import.import_skin(str(path), asset_root)
            else:
                raise ValueError(
                    "Unsupported CryEngine asset type: {}".format(extension)
                )
        except (OSError, RuntimeError, ValueError, struct.error) as exception:
            message = "CryEngine import failed: {}".format(exception)
            bcPrint(message, "error")
            self.report({"ERROR"}, message)
            return {"CANCELLED"}

        bcPrint("Imported CryEngine asset: {}".format(path.name))
        self.report({"INFO"}, "Imported {}".format(path.name))
        return {"FINISHED"}


classes = (BCRY_OT_import_cryengine_asset,)
