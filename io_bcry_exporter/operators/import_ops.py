# ------------------------------------------------------------------------------
# Name:        operators/import_ops.py
# Purpose:     Import CryEngine CDF/CGA/CGF/CHR/SKIN assets into Blender
# ------------------------------------------------------------------------------
import struct
from pathlib import Path
from typing import ClassVar

import bpy
from bpy.props import StringProperty
from bpy_extras.io_utils import ImportHelper

from .. import importer
from ..core.logger import bcPrint


class BCRY_OT_import_cryengine_asset(bpy.types.Operator, ImportHelper):
    """Import CryEngine character, geometry or skinned mesh assets."""

    bl_label = "Import CryEngine Asset"
    bl_idname = "bcry.import_cryengine_asset"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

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
                raise ValueError(f"Unsupported CryEngine asset type: {extension}")
        except (
            OSError,
            RuntimeError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            IndexError,
            OverflowError,
            struct.error,
        ) as exception:
            message = f"CryEngine import failed: {exception}"
            bcPrint(message, "error")
            self.report({"ERROR"}, message)
            return {"CANCELLED"}

        bcPrint(f"Imported CryEngine asset: {path.name}")
        self.report({"INFO"}, f"Imported {path.name}")
        return {"FINISHED"}


classes = (BCRY_OT_import_cryengine_asset,)
