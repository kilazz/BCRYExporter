from typing import ClassVar

# ------------------------------------------------------------------------------
# Name:        operators/material_ops.py
# Purpose:     All operator classes related to material setup and physical properties
# ------------------------------------------------------------------------------
import bpy
from bpy.props import BoolProperty, EnumProperty, StringProperty
from bpy_extras.io_utils import ExportHelper

from .. import utils

# Modular package imports
from ..core.config import VERSION, Configuration
from ..core.logger import bcPrint
from ..engine import constants

# Import our compiled material utility functions from the exporter module
from ..exporter import materials as material_utils
from ..utils.scene_state import _attach_restoration_errors, _restore_step
from .export_ops import _report_operator_cancelled


class BCRY_OT_add_material(bpy.types.Operator):
    """Add material to node"""

    bl_label = "Add Material to Node"
    bl_idname = "bcry.add_cry_material"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    material_name: StringProperty(name="Material")

    physics_type: EnumProperty(
        name="Physics",
        items=(
            ("physDefault", "Default", constants.DESCRIPTIONS["physDefault"]),
            ("physProxyNoDraw", "Proxy", constants.DESCRIPTIONS["physProxyNoDraw"]),
            ("physNoCollide", "Collide", constants.DESCRIPTIONS["physNoCollide"]),
            ("physObstruct", "Obstruct", constants.DESCRIPTIONS["physObstruct"]),
            ("physNone", "None", constants.DESCRIPTIONS["physNone"]),
        ),
        default="physNone",
    )

    errorReport = None
    exportNode = None

    def execute(self, context):
        created_material = None
        original_materials = []

        def restore_material_state():
            restoration_errors = []
            for mesh_index, (mesh, original_slots) in enumerate(original_materials):

                def restore_slots(mesh=mesh, original_slots=original_slots):
                    slots = mesh.materials
                    if slots is None:
                        return
                    slots.clear()
                    for original_material in original_slots:
                        slots.append(original_material)

                _restore_step(
                    f"restore material slots on mesh {mesh_index}",
                    restore_slots,
                    restoration_errors,
                )

            if created_material is not None:
                _restore_step(
                    "remove created material",
                    lambda: bpy.data.materials.remove(created_material),
                    restoration_errors,
                )
            return restoration_errors

        def cancelled(message):
            restoration_errors = restore_material_state()
            cancellation = RuntimeError(str(message))
            _attach_restoration_errors(cancellation, restoration_errors)
            restoration_notes = list(getattr(cancellation, "__notes__", []))
            rendered_message = "\n".join([str(message), *restoration_notes])
            return _report_operator_cancelled(self, rendered_message)

        try:
            selected_objects = list(context.selected_objects) if context else []
            if not selected_objects:
                return cancelled("No Objects Selected")
            if (
                not isinstance(self.material_name, str)
                or not self.material_name.strip()
            ):
                return cancelled("Material name cannot be empty.")
            if self.exportNode is None:
                return cancelled("No Cry Export Node selected.")
            if not hasattr(self.exportNode, "name") or not hasattr(
                self.exportNode, "objects"
            ):
                return cancelled("No Cry Export Node selected.")
            if not isinstance(self.physics_type, str) or not self.physics_type:
                return cancelled("Material physics type cannot be empty.")

            node_objects = list(getattr(self.exportNode, "objects", []) or [])
            selected_meshes = [
                obj
                for obj in selected_objects
                if obj is not None
                and obj.type == "MESH"
                and obj.data is not None
                and any(obj == node_obj for node_obj in node_objects)
            ]
            if not selected_meshes:
                return cancelled("No selected mesh belongs to the export node.")

            unique_meshes = []
            seen_mesh_data = set()
            for obj in selected_meshes:
                mesh_key = id(obj.data)
                if mesh_key in seen_mesh_data:
                    continue
                seen_mesh_data.add(mesh_key)
                unique_meshes.append(obj)

            for _object in unique_meshes:
                materials = _object.data.materials
                original_materials.append(
                    (_object.data, list(materials) if materials is not None else [])
                )

            # Get new index for material in this group (export node).
            # CryEngine material slot starts with 01 instead of 00.
            existing_materials = material_utils.get_materials_per_group(
                self.exportNode.name
            )
            if existing_materials is None:
                existing_materials = []
            index = len(existing_materials) + 1

            # Generate new material with standard physical naming structure.
            created_material = bpy.data.materials.new(
                f"{utils.get_node_name(self.exportNode)}__{index:02d}__{self.material_name.strip()}__{self.physics_type}"
            )
            if created_material is None:
                return cancelled("Could not create material.")

            for _object in unique_meshes:
                if _object.data.materials is None:
                    return cancelled(f"No material slots on object {_object.name!r}.")
                _object.data.materials.append(created_material)
                message = (
                    f"Assigned material: {created_material.name} to {_object.name}"
                )
                bcPrint(message)

            self.report({"INFO"}, "Assigned material successfully.")
        except BaseException as exception:  # noqa: BLE001 - preserve original
            restoration_errors = restore_material_state()
            _attach_restoration_errors(exception, restoration_errors)
            restoration_notes = list(getattr(exception, "__notes__", []))
            rendered_message = "\n".join([str(exception), *restoration_notes])
            return _report_operator_cancelled(self, rendered_message)

        return {"FINISHED"}

    def invoke(self, context, event):
        cry_node_report = "Please select at least one object inside a Cry Export node"
        if not bpy.context.selected_objects:
            self.errorReport = cry_node_report
        else:
            self.exportNode = None
            for _object in bpy.context.selected_objects:
                if self.errorReport is not None:
                    break
                # Find the export node the object is in, and verify singular parent node bounds
                for collection in _object.users_collection:
                    if utils.is_export_node(collection):
                        if self.exportNode is None:
                            self.exportNode = collection
                        elif self.exportNode != collection:
                            self.errorReport = "Objects are in multiple Cry Export nodes. Operation cancelled to avoid corruption."
                            break
            if self.exportNode is None:
                self.errorReport = cry_node_report
            else:
                if self.errorReport is None:
                    return context.window_manager.invoke_props_dialog(self)

        self.report({"ERROR"}, self.errorReport)
        return {"CANCELLED"}


class BCRY_OT_add_material_properties(bpy.types.Operator):
    """Add BCRY Exporter material properties to all materials in the selected export node.
    Will not replace phys type if already exists, but will update the index.
    """

    bl_label = "Add BCRY Exporter material properties to materials"
    bl_idname = "bcry.add_material_properties"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    material_phys: EnumProperty(
        name="Physical Proxy",
        items=(
            ("physDefault", "Default", constants.DESCRIPTIONS["physDefault"]),
            (
                "physProxyNoDraw",
                "Physical Proxy",
                constants.DESCRIPTIONS["physProxyNoDraw"],
            ),
            ("physNoCollide", "No Collide", constants.DESCRIPTIONS["physNoCollide"]),
            ("physObstruct", "Obstruct", constants.DESCRIPTIONS["physObstruct"]),
            ("physNone", "None", constants.DESCRIPTIONS["physNone"]),
        ),
        default="physNone",
    )

    object_ = None
    errorReport = None
    exportNode = None
    material_name = None

    def execute(self, context):
        material_name_snapshot = []

        def restore_material_names():
            restoration_errors = []
            for material_index, (material, _name) in enumerate(material_name_snapshot):
                _restore_step(
                    f"temporary rename material {material_index}",
                    lambda material=material: setattr(
                        material,
                        "name",
                        f"__bcry_restore_material_{id(material):x}",
                    ),
                    restoration_errors,
                )
            for material_index, (material, original_name) in enumerate(
                material_name_snapshot
            ):
                _restore_step(
                    f"restore material name {material_index}",
                    lambda material=material, original_name=original_name: setattr(
                        material, "name", original_name
                    ),
                    restoration_errors,
                )
            return restoration_errors

        def cancelled(message):
            restoration_errors = restore_material_names()
            cancellation = RuntimeError(str(message))
            _attach_restoration_errors(cancellation, restoration_errors)
            rendered_message = "\n".join(
                [str(message), *getattr(cancellation, "__notes__", [])]
            )
            return _report_operator_cancelled(self, rendered_message)

        try:
            if self.errorReport is not None:
                return cancelled(self.errorReport)
            if self.exportNode is None:
                return cancelled("No Cry Export node selected.")
            if not hasattr(self.exportNode, "objects") or not hasattr(
                self.exportNode, "name"
            ):
                return cancelled("No Cry Export node selected.")
            if (
                not isinstance(self.material_name, str)
                or not self.material_name.strip()
            ):
                return cancelled("Material name cannot be empty.")
            if not isinstance(self.material_phys, str) or not self.material_phys:
                return cancelled("Physical proxy cannot be empty.")

            # Fetch active physical parameters across all registry settings.
            physics_properties = material_utils.get_material_physics() or {}
            material_counter = material_utils.get_material_counter() or {}
            export_node_name = self.exportNode.name
            material_counter[export_node_name] = material_counter.get(
                export_node_name, 0
            )

            material_name_snapshot.extend(
                (material, material.name) for material in bpy.data.materials
            )

            handled_sub_mat_names = {}
            for obj in self.exportNode.objects:
                if obj is None:
                    continue
                for slot in obj.material_slots:
                    if not slot or not slot.material:
                        continue
                    material_old_name = slot.material.name
                    if not isinstance(material_old_name, str) or not material_old_name:
                        return cancelled("Active material has no name.")
                    material_old_name_no_props = material_utils.remove_bcry_properties(
                        material_old_name
                    )
                    if (
                        not isinstance(material_old_name_no_props, str)
                        or not material_old_name_no_props
                    ):
                        return cancelled("Could not remove BCry material properties.")

                    if handled_sub_mat_names.get(material_old_name_no_props) is None:
                        material_counter[export_node_name] += 1
                        handled_sub_mat_names[material_old_name_no_props] = 1

                        # Load physical descriptors or fallback to active choice.
                        if physics_properties.get(material_old_name_no_props):
                            physics = physics_properties[material_old_name_no_props]
                        else:
                            physics = self.material_phys
                            message = f"Assigned physics '{physics}' to material '{material_old_name}'"
                            self.report({"INFO"}, message)
                            bcPrint(message)

                        safe_material_old_name = utils.replace_invalid_rc_characters(
                            material_old_name_no_props
                        )
                        slot.material.name = f"{self.material_name.strip()}__{material_counter[export_node_name]:02d}__{safe_material_old_name}__{physics}"
                        message = f"Renamed {material_old_name} -> {slot.material.name}"
                        bcPrint(message)
                    else:
                        handled_sub_mat_names[material_old_name_no_props] += 1
        except (
            OSError,
            RuntimeError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            IndexError,
            OverflowError,
        ) as exception:
            restoration_errors = restore_material_names()
            _attach_restoration_errors(exception, restoration_errors)
            rendered_message = "\n".join(
                [str(exception), *getattr(exception, "__notes__", [])]
            )
            return _report_operator_cancelled(self, rendered_message)

        return {"FINISHED"}

    def invoke(self, context, event):
        cry_node_report = (
            "Please select an object in a Cry Export node. "
            "If you have not created one yet, please create it via 'Add Export Node'."
        )

        self.object_ = bpy.context.active_object
        if self.object_ is None:
            self.errorReport = cry_node_report
        else:
            self.exportNode = None
            for collection in self.object_.users_collection:
                if utils.is_export_node(collection):
                    if self.exportNode is None:
                        self.exportNode = collection
                        self.material_name = utils.get_node_name(collection)
                    else:
                        self.errorReport = "Object is in multiple Cry Export nodes. Operation cancelled to avoid corruption."
                        break
            if self.exportNode is None:
                self.errorReport = cry_node_report
            else:
                if self.errorReport is None:
                    return context.window_manager.invoke_props_dialog(self)

        self.report({"ERROR"}, self.errorReport)
        return {"CANCELLED"}


class BCRY_OT_discard_material_properties(bpy.types.Operator):
    """Removes BCRY Exporter properties from active material on active object in export node."""

    bl_label = "Remove BCRY Exporter properties from material names"
    bl_idname = "bcry.discard_material_properties"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    def execute(self, context):
        active_mat = None
        original_name = None
        try:
            active_object = context.active_object if context is not None else None
            if active_object is None:
                return _report_operator_cancelled(self, "No active object selected.")
            active_mat = active_object.active_material
            if active_mat is None:
                return _report_operator_cancelled(
                    self, "No active material slot found on object."
                )
            if not isinstance(active_mat.name, str) or not active_mat.name:
                return _report_operator_cancelled(self, "Active material has no name.")

            original_name = active_mat.name
            new_name = material_utils.remove_bcry_properties(original_name)
            if not isinstance(new_name, str) or not new_name:
                return _report_operator_cancelled(
                    self, "Could not remove BCry material properties."
                )
            if new_name == original_name:
                message = "No BCry Exporter properties found in material name"
                self.report({"WARNING"}, message)
                bcPrint(message, "warning")
                return {"CANCELLED"}

            active_mat.name = new_name
            message = "Removed BCry Exporter properties from material names"
            self.report({"INFO"}, message)
            bcPrint(message)
        except BaseException as exception:  # noqa: BLE001 - preserve original
            restoration_errors = []
            if active_mat is not None and original_name is not None:
                _restore_step(
                    "restore active material name",
                    lambda: setattr(active_mat, "name", original_name),
                    restoration_errors,
                )
            _attach_restoration_errors(exception, restoration_errors)
            rendered_message = "\n".join(
                [str(exception), *getattr(exception, "__notes__", [])]
            )
            return _report_operator_cancelled(self, rendered_message)

        return {"FINISHED"}


class BCRY_OT_generate_materials(bpy.types.Operator, ExportHelper):
    """Generate material files for CryEngine."""

    bl_label = "Generate Materials"
    bl_idname = "bcry.generate_materials"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}
    filename_ext = ".mtl"
    filter_glob: StringProperty(default="*.mtl", options={"HIDDEN"})

    export_selected_nodes: BoolProperty(
        name="Just Selected Nodes",
        description="Generate material files just for selected nodes.",
        default=False,
    )
    include_material_textures: BoolProperty(
        name="Include Material Textures",
        description="Include texture references in generated .mtl files.",
        default=False,
    )
    convert_textures: BoolProperty(
        name="Convert Textures",
        description="Converts source textures to DDS while generating materials.",
        default=False,
    )

    merge_all_nodes = True
    make_layer = False

    class Config:
        def __init__(self, config):
            attributes = (
                "filepath",
                "export_selected_nodes",
                "include_material_textures",
                "convert_textures",
            )
            for attribute in attributes:
                setattr(self, attribute, getattr(config, attribute))

            self.bcry_version = VERSION
            self.rc_path = Configuration.rc_path
            self.texture_rc_path = Configuration.texture_rc_path
            self.game_dir = Configuration.game_dir

    def execute(self, context):
        try:
            if context is None:
                return _report_operator_cancelled(self, "No context.")
            bcPrint(Configuration.rc_path, "debug")
            if self.convert_textures and not Configuration.configured():
                return _report_operator_cancelled(
                    self, "Resource Compiler path not set."
                )
            if not utils.get_export_nodes(self.export_selected_nodes):
                return _report_operator_cancelled(
                    self, "No active CryExportNode groups found in scene."
                )

            config = BCRY_OT_generate_materials.Config(config=self)
            material_utils.generate_mtl_files(config)
        except (
            OSError,
            RuntimeError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            IndexError,
            OverflowError,
        ) as exception:
            return _report_operator_cancelled(self, exception)

        return {"FINISHED"}

    def invoke(self, context, event):
        try:
            if context is None:
                return _report_operator_cancelled(self, "No context.")
            if self.convert_textures and not Configuration.configured():
                return _report_operator_cancelled(
                    self, "Resource Compiler path not set."
                )
            if not utils.get_export_nodes(self.export_selected_nodes):
                return _report_operator_cancelled(
                    self, "No active CryExportNode groups found in scene."
                )

            return ExportHelper.invoke(self, context, event)
        except (
            OSError,
            RuntimeError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            IndexError,
            OverflowError,
        ) as exception:
            return _report_operator_cancelled(self, exception)

    def draw(self, context):
        layout = self.layout
        col = layout.column()
        box = col.box()
        box.label(text="Generate Materials", icon="MATERIAL")
        box.prop(self, "export_selected_nodes")
        box.prop(self, "include_material_textures")
        box.prop(self, "convert_textures")


# ------------------------------------------------------------------------------
# Direct Native Context Menu Physical Assignment Actions
# ------------------------------------------------------------------------------


def _apply_material_physic(operator, context, phys_name, display_name):
    """Apply + verify active-material physic tag with explicit invalid/error reporting."""
    active_mat = None
    original_name = None

    def restore_original_name():
        restoration_errors = []
        if active_mat is not None and original_name is not None:
            _restore_step(
                "restore active material name",
                lambda: setattr(active_mat, "name", original_name),
                restoration_errors,
            )
        return restoration_errors

    def cancelled(message):
        restoration_errors = restore_original_name()
        cancellation = RuntimeError(str(message))
        _attach_restoration_errors(cancellation, restoration_errors)
        rendered_message = "\n".join(
            [str(message), *getattr(cancellation, "__notes__", [])]
        )
        return _report_operator_cancelled(operator, rendered_message)

    try:
        active_object = context.active_object if context is not None else None
        if active_object is None:
            return cancelled("No active object selected.")
        active_mat = active_object.active_material
        if active_mat is None:
            return cancelled("No active material slot found on object.")
        if not isinstance(active_mat.name, str) or not active_mat.name:
            return cancelled("Active material has no name.")

        original_name = active_mat.name
        material_name = original_name
        message = f"{material_name} material physic has been set to {display_name}"
        result = material_utils.set_material_physic(operator, context, phys_name)

        if result != {"FINISHED"}:
            return cancelled("Material physic update did not report success.")

        operator.report({"INFO"}, message)
        bcPrint(message)
    except BaseException as exception:  # noqa: BLE001 - preserve original
        restoration_errors = restore_original_name()
        _attach_restoration_errors(exception, restoration_errors)
        rendered_message = "\n".join(
            [str(exception), *getattr(exception, "__notes__", [])]
        )
        return _report_operator_cancelled(operator, rendered_message)

    return {"FINISHED"}


class BCRY_OT_set_material_phys_default(bpy.types.Operator):
    """The render geometry is used as physics proxy. This\
    is expensive for complex objects, so use this only for simple objects\
    like cubes or if you really need to fully physicalize an object."""

    bl_label = "__physDefault"
    bl_idname = "bcry.set_phys_default"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    def execute(self, context):
        return _apply_material_physic(self, context, self.bl_label, "physDefault")


class BCRY_OT_set_material_phys_proxy_no_draw(bpy.types.Operator):
    """Mesh is used exclusively for collision detection and is not rendered."""

    bl_label = "__physProxyNoDraw"
    bl_idname = "bcry.set_phys_proxy_no_draw"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    def execute(self, context):
        return _apply_material_physic(self, context, self.bl_label, "physProxyNoDraw")


class BCRY_OT_set_material_phys_none(bpy.types.Operator):
    """The render geometry have no physic just render it."""

    bl_label = "__physNone"
    bl_idname = "bcry.set_phys_none"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    def execute(self, context):
        return _apply_material_physic(self, context, self.bl_label, "physNone")


class BCRY_OT_set_material_phys_obstruct(bpy.types.Operator):
    """Used for Soft Cover to block AI view (i.e. on dense foliage)."""

    bl_label = "__physObstruct"
    bl_idname = "bcry.set_phys_obstruct"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    def execute(self, context):
        return _apply_material_physic(self, context, self.bl_label, "physObstruct")


class BCRY_OT_set_material_phys_no_collide(bpy.types.Operator):
    """Special purpose proxy which is used by the engine\
    to detect player interaction (e.g. for vegetation touch bending)."""

    bl_label = "__physNoCollide"
    bl_idname = "bcry.set_phys_no_collide"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}

    def execute(self, context):
        return _apply_material_physic(self, context, self.bl_label, "physNoCollide")


# Expose classes to operators/__init__.py dynamically
classes = (
    BCRY_OT_add_material,
    BCRY_OT_add_material_properties,
    BCRY_OT_discard_material_properties,
    BCRY_OT_generate_materials,
    BCRY_OT_set_material_phys_default,
    BCRY_OT_set_material_phys_proxy_no_draw,
    BCRY_OT_set_material_phys_none,
    BCRY_OT_set_material_phys_obstruct,
    BCRY_OT_set_material_phys_no_collide,
)
