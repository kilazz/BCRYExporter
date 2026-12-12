# ------------------------------------------------------------------------------
# Name:        exporter/validation.py
# Purpose:     CryTools Export Check port for BCRYExporter
# ------------------------------------------------------------------------------

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass

import bpy
from mathutils import kdtree

from .. import utils
from ..core.logger import bcPrint
from ..utils.scene_state import _restore_step
from .dae_animation import _action_fcurves
from .game_profiles import (
    check_material_ids,
    check_skin_influences,
    get_profile,
    parse_material_id,
)
from .materials import get_diffuse_texture, get_material_physic


@dataclass(frozen=True)
class ValidationIssue:
    """One Export Check finding."""

    category: str
    object_name: str
    message: str
    blocking: bool = False

    def format(self):
        level = "ERROR" if self.blocking else "WARNING"
        return f"{level} [{self.category}] {self.object_name}: {self.message}"


EXPECTED_TWIST_PARENTS = {
    "bip01 r foretwist": "bip01 r forearm",
    "bip01 l foretwist": "bip01 l forearm",
    "bip01 r foretwist1": "bip01 r foretwist",
    "bip01 l foretwist1": "bip01 l foretwist",
    "bip01 r foretwist2": "bip01 r foretwist1",
    "bip01 l foretwist2": "bip01 l foretwist1",
    "bip01 luparmtwist": "bip01 l upperarm",
    "bip01 ruparmtwist": "bip01 r upperarm",
    "bip01 r uppertwist": "bip01 r upperarm",
    "bip01 l uppertwist": "bip01 l upperarm",
    "bip01 r uppertwist1": "bip01 r uppertwist",
    "bip01 l uppertwist1": "bip01 l uppertwist",
}


_TWIST_NAME_ALIASES = {
    "bip01 r up arm": "bip01 r upperarm",
    "bip01 l up arm": "bip01 l upperarm",
    "bip01 r upper arm": "bip01 r upperarm",
    "bip01 l upper arm": "bip01 l upperarm",
}


def _normalize_bone_name(name):
    return " ".join(name.replace("_", " ").lower().split())


def _is_weapon_bone_name(name):
    """Matches `weapon_bone` and rigs that prefix it, such as `Bip01 weapon_bone`."""
    normalized = _normalize_bone_name(name)
    return normalized == "weapon bone" or normalized.endswith(" weapon bone")


def _canonical_twist_bone_name(name):
    normalized = _normalize_bone_name(name).removesuffix(".001")
    return _TWIST_NAME_ALIASES.get(normalized, normalized)


def _armatures_for_export(selected_only=False):
    armatures = set()

    def visit_collection(collection):
        for obj in collection.objects:
            if obj.type == "ARMATURE":
                armatures.add(obj)
            elif obj.type == "MESH":
                if obj.parent and obj.parent.type == "ARMATURE":
                    armatures.add(obj.parent)
                for modifier in obj.modifiers or []:
                    if (
                        modifier.type == "ARMATURE"
                        and modifier.object
                        and modifier.object.type == "ARMATURE"
                    ):
                        armatures.add(modifier.object)
        for child in collection.children or []:
            visit_collection(child)

    for group in utils.get_mesh_export_nodes(selected_only):
        visit_collection(group)
    return sorted(armatures, key=lambda item: item.name)


def _value_is_finite(value):
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


def _matrix_has_only_finite_values(transform):
    if transform is None:
        return False
    try:
        return all(math.isfinite(component) for row in transform for component in row)
    except (TypeError, ValueError, OverflowError):
        return False


def _matrix_has_shear(transform):
    if transform is None:
        return False
    try:
        columns = [
            [float(transform[row][column]) for row in range(3)] for column in range(3)
        ]
    except (TypeError, ValueError, OverflowError, IndexError):
        return False

    lengths = [
        math.sqrt(sum(component * component for component in column))
        for column in columns
    ]
    if any(not math.isfinite(length) for length in lengths):
        return False

    for first in range(3):
        for second in range(first + 1, 3):
            if lengths[first] < 1e-12 or lengths[second] < 1e-12:
                continue
            dot = sum(
                columns[first][index] * columns[second][index] for index in range(3)
            )
            cosine = dot / (lengths[first] * lengths[second])
            if math.isfinite(cosine) and abs(cosine) > 1e-4:
                return True
    return False


def _check_object_transform(obj, issues):
    matrix = obj.matrix_basis
    nonfinite_transforms = []
    for attribute in (
        "matrix_basis",
        "matrix_local",
        "matrix_parent_inverse",
        "matrix_world",
    ):
        if not hasattr(obj, attribute):
            continue
        if not _matrix_has_only_finite_values(getattr(obj, attribute)):
            nonfinite_transforms.append(attribute)

    if nonfinite_transforms:
        issues.append(
            ValidationIssue(
                "Transform",
                obj.name,
                "object transform contains NaN or infinite values; reset Xform before export",
                blocking=True,
            )
        )
        return

    quaternion = matrix.to_quaternion()
    angle = quaternion.angle
    if angle > 1e-4:
        issues.append(
            ValidationIssue(
                "Transform",
                obj.name,
                f"object has rotation applied ({quaternion.angle:.4f} rad); reset Xform before export",
                blocking=True,
            )
        )

    scale = matrix.to_scale()
    if any(abs(component - 1.0) > 1e-4 for component in scale):
        issues.append(
            ValidationIssue(
                "Transform",
                obj.name,
                f"object has non-identity scale {tuple(round(v, 5) for v in scale)}; reset Xform before export",
                blocking=True,
            )
        )

    matrix_world = getattr(obj, "matrix_world", None)
    if _matrix_has_shear(matrix) or _matrix_has_shear(matrix_world):
        issues.append(
            ValidationIssue(
                "Transform",
                obj.name,
                "object has inherited shear in transform; reset Xform / clear inherited shear before export",
                blocking=True,
            )
        )


# Physics tags the material exporter accepts; anything else is silently
# coerced to physNone by get_material_parts, so the check must catch it.
_VALID_MATERIAL_PHYSICS = (
    "physDefault",
    "physProxyNoDraw",
    "physNoCollide",
    "physObstruct",
    "physNone",
)


def _check_game_profile_materials(obj, issues, target_profile, group_name=None):
    """XSI-style material ID check (_<ID>_<Name>) for the target game.

    Duplicate IDs are only meaningful across a whole export node, so
    callers pass all material names of the group at once; the
    per-object form still checks the range of a single object's IDs.
    """
    names = []
    for slot in obj.material_slots or []:
        material = getattr(slot, "material", None)
        name = getattr(material, "name", None)
        if isinstance(name, str) and name.strip():
            names.append(name)
    _check_game_profile_names(names, issues, target_profile, group_name or obj.name)


def _check_game_profile_names(names, issues, target_profile, object_name):
    """Append blocking issues for invalid XSI material IDs in ``names``."""
    for problem in check_material_ids(list(names), target_profile):
        issues.append(ValidationIssue("Material", object_name, problem, blocking=True))


def _check_game_profile_node(group, issues, target_profile):
    """Collect material ID names over a whole export node for duplicates."""
    seen: dict[str, str] = {}
    profile = get_profile(target_profile)
    for obj in group.objects:
        if obj.type != "MESH" or not obj.data:
            continue
        for slot in obj.material_slots or []:
            material = getattr(slot, "material", None)
            name = getattr(material, "name", None)
            if not isinstance(name, str) or not name.strip():
                continue
            parsed = parse_material_id(name)
            if parsed is None:
                continue
            material_id, _rest = parsed
            if material_id in seen and seen[material_id] != name:
                issues.append(
                    ValidationIssue(
                        "Material",
                        group.name,
                        f"duplicate material ID _{material_id}_: "
                        f"{seen[material_id]!r} and {name!r}",
                        blocking=True,
                    )
                )
            else:
                seen[material_id] = name
            if not (0 <= material_id <= profile.material_id_max):
                issues.append(
                    ValidationIssue(
                        "Material",
                        group.name,
                        f"material ID _{material_id}_ from {name!r} is outside "
                        f"the '{target_profile}' range 0-{profile.material_id_max}",
                        blocking=True,
                    )
                )
    ids = sorted(seen)
    if ids:
        missing = [i for i in range(ids[0], ids[-1] + 1) if i not in seen]
        if missing:
            issues.append(
                ValidationIssue(
                    "Material",
                    group.name,
                    f"material ID gap(s) in export node: {missing}",
                    blocking=True,
                )
            )


def _check_skin_influences(obj, issues, target_profile):
    """Warn when a skinned mesh exceeds the game's influence limit."""
    vertex_groups = getattr(obj, "vertex_groups", None)
    if not vertex_groups:
        return
    mesh_data = getattr(obj, "data", None)
    vertices = getattr(mesh_data, "vertices", None)
    if not vertices:
        return
    weights_by_vertex = []
    for vertex in vertices:
        weights = [
            group_element.weight
            for group_element in getattr(vertex, "groups", ()) or ()
        ]
        weights_by_vertex.append(weights)
    worst, over = check_skin_influences(weights_by_vertex, target_profile)
    limit = get_profile(target_profile).skin_influence_limit
    if over:
        shown = ", ".join(str(index) for index in over[:8])
        issues.append(
            ValidationIssue(
                "Skin",
                obj.name,
                f"{len(over)} vertex(es) exceed the '{target_profile}' limit of "
                f"{limit} influences (worst {worst}; vertices {shown})",
            )
        )


def _check_material_name(obj, material, material_name, index, issues):
    """Check a BCry `__` material name and give texture feedback.

    Plain names are fine. `__` names are expected to follow the BCry
    layout (group / index / subname / physics, or their short forms);
    empty parts, a non-numeric index in full form, and unknown physics
    tags are blocking because the exporter would silently mangle or
    drop them. A material without a diffuse texture is a warning
    (NoDraw proxy materials are exempt).
    """
    if "__" in material_name:
        parts = material_name.split("__")
        if len(parts) >= 4:
            group, number, subname, physics = parts[0], parts[1], parts[2], parts[3]
            problems = []
            if not group.strip():
                problems.append("empty export-node part")
            if not number.isdigit():
                problems.append(f"non-numeric material index {number!r}")
            if not subname.strip():
                problems.append("empty sub-material name")
            if physics not in _VALID_MATERIAL_PHYSICS:
                problems.append(f"unknown physics tag {physics!r}")
            for problem in problems:
                issues.append(
                    ValidationIssue(
                        "Material",
                        obj.name,
                        f"material slot {index} ({material_name!r}) has {problem}; "
                        "expected '<node>__<index>__<name>__<phys*>'",
                        blocking=True,
                    )
                )
        elif len(parts) == 3:
            # Short '<node>__<name>__<phys>' or '<node>__<index>__<name>'.
            if parts[2] in _VALID_MATERIAL_PHYSICS:
                if not parts[0].strip() or not parts[1].strip():
                    issues.append(
                        ValidationIssue(
                            "Material",
                            obj.name,
                            f"material slot {index} ({material_name!r}) has an empty "
                            "name part; expected '<node>__<name>__<phys*>'",
                            blocking=True,
                        )
                    )
            elif parts[1].isdigit():
                if not parts[2].strip():
                    issues.append(
                        ValidationIssue(
                            "Material",
                            obj.name,
                            f"material slot {index} ({material_name!r}) has an empty "
                            "sub-material name part",
                            blocking=True,
                        )
                    )
            else:
                issues.append(
                    ValidationIssue(
                        "Material",
                        obj.name,
                        f"material slot {index} ({material_name!r}) matches no BCry "
                        "material name layout",
                        blocking=True,
                    )
                )
        elif len(parts) == 2:
            # Numbered '<index>__<name>' or '<name>__<phys>' short forms.
            first, second = parts
            if second in _VALID_MATERIAL_PHYSICS:
                if not first.strip():
                    issues.append(
                        ValidationIssue(
                            "Material",
                            obj.name,
                            f"material slot {index} ({material_name!r}) has an empty "
                            "material name part",
                            blocking=True,
                        )
                    )
            elif not first.isdigit():
                issues.append(
                    ValidationIssue(
                        "Material",
                        obj.name,
                        f"material slot {index} ({material_name!r}) matches no BCry "
                        "material name layout",
                        blocking=True,
                    )
                )
            elif not second.strip():
                issues.append(
                    ValidationIssue(
                        "Material",
                        obj.name,
                        f"material slot {index} ({material_name!r}) has an empty "
                        "sub-material name part",
                        blocking=True,
                    )
                )

    # Texture feedback: NoDraw proxies legitimately have no diffuse map.
    # Objects without a node_tree attribute (test doubles) are skipped.
    if (
        hasattr(material, "node_tree")
        and get_material_physic(material_name) != "physProxyNoDraw"
    ):
        try:
            diffuse = get_diffuse_texture(material)
        except Exception as error:  # noqa: BLE001 - validation must never raise
            bcPrint(
                f"Could not check diffuse texture for material {material_name!r} "
                f"on {obj.name!r}: {type(error).__name__}: {error}",
                "debug",
            )
            diffuse = None
        if diffuse is None:
            issues.append(
                ValidationIssue(
                    "Material",
                    obj.name,
                    f"material slot {index} ({material_name!r}) has no diffuse texture; "
                    "the exporter will substitute the white engine texture",
                )
            )


def _check_materials(obj, issues):
    material_slots = list(obj.material_slots or [])
    if not material_slots:
        issues.append(
            ValidationIssue(
                "Material",
                obj.name,
                "mesh has no material slot",
                blocking=True,
            )
        )
        return
    for index, slot in enumerate(material_slots):
        if slot.material is None:
            issues.append(
                ValidationIssue(
                    "Material",
                    obj.name,
                    f"material slot {index} is empty",
                    blocking=True,
                )
            )
            continue

        material_name = getattr(slot.material, "name", None)
        if not isinstance(material_name, str) or not material_name.strip():
            issues.append(
                ValidationIssue(
                    "Material",
                    obj.name,
                    f"material slot {index} has an invalid material name",
                    blocking=True,
                )
            )
            continue

        _check_material_name(obj, slot.material, material_name, index, issues)

    mesh_data = getattr(obj, "data", None)
    polygons = getattr(mesh_data, "polygons", None) or []
    slot_count = len(material_slots)
    for face_index, face in enumerate(polygons):
        material_index = getattr(face, "material_index", None)
        if isinstance(material_index, bool) or not isinstance(material_index, int):
            issues.append(
                ValidationIssue(
                    "Material",
                    obj.name,
                    f"face {face_index} has invalid material index {material_index!r}",
                    blocking=True,
                )
            )
            continue
        if material_index < 0 or material_index >= slot_count:
            issues.append(
                ValidationIssue(
                    "Material",
                    obj.name,
                    f"face {face_index} material index {material_index} is out of range",
                    blocking=True,
                )
            )
        elif material_slots[material_index].material is None:
            issues.append(
                ValidationIssue(
                    "Material",
                    obj.name,
                    f"face {face_index} uses empty material slot {material_index}",
                    blocking=True,
                )
            )


def _check_shape_keys(obj, issues, group=None):
    """Check shape keys against what the geometry exporter writes.

    `.chr`/`.skin` meshes export every non-basis key as a morph target,
    so the nonzero-influence warning only applies to static geometry,
    whose shape keys never reach the COLLADA document.
    """
    if not obj.data.shape_keys:
        return
    is_character = group is not None and utils.get_node_type(group) in ("chr", "skin")
    blocks = list(obj.data.shape_keys.key_blocks)
    basis = None
    for block in blocks:
        if any(other != block and other.relative_key == block for other in blocks):
            basis = block
            break
    if basis is None:
        for block in blocks:
            if block.relative_key == block:
                basis = block
                break
    if basis is None and blocks and blocks[0].name == "Basis":
        basis = blocks[0]
    nonfinite_influences = []
    nonfinite_coordinates = []
    nonzero = []
    for block in blocks:
        influence = getattr(block, "value", None)
        finite_influence = _value_is_finite(influence)
        if not finite_influence:
            nonfinite_influences.append(block.name)
        elif block != basis and abs(influence) > 1e-6:
            nonzero.append(block.name)

        for key_vertex in getattr(block, "data", None) or []:
            coordinates = getattr(key_vertex, "co", None)
            if coordinates is None or not all(
                _value_is_finite(component) for component in coordinates
            ):
                nonfinite_coordinates.append(block.name)
                break

    if nonfinite_influences:
        issues.append(
            ValidationIssue(
                "Morph",
                obj.name,
                "shape key influence is NaN or infinite: "
                + ", ".join(nonfinite_influences[:10]),
                blocking=True,
            )
        )
    if nonfinite_coordinates:
        issues.append(
            ValidationIssue(
                "Morph",
                obj.name,
                "shape key coordinates contain NaN or infinite values: "
                + ", ".join(nonfinite_coordinates[:10]),
                blocking=True,
            )
        )
    if nonzero and not is_character:
        issues.append(
            ValidationIssue(
                "Morph",
                obj.name,
                "non-zero shape keys are not exported for static geometry; "
                "export as .chr/.skin or bake them with Morph Tools first: "
                + ", ".join(nonzero[:10]),
            )
        )

    basis_differs = False
    if basis is not None:
        mesh_data = getattr(obj, "data", None)
        rest_vertices = list(getattr(mesh_data, "vertices", None) or [])
        basis_vertices = list(getattr(basis, "data", None) or [])
        if len(rest_vertices) != len(basis_vertices):
            basis_differs = True
        else:
            basis_differs = any(
                (basis_vertex.co - rest_vertex.co).length > 1e-6
                for rest_vertex, basis_vertex in zip(rest_vertices, basis_vertices)
            )
    if basis_differs:
        issues.append(
            ValidationIssue(
                "Morph",
                obj.name,
                "non-zero basis shape key data differs from rest mesh",
            )
        )


def _check_color_layers(obj, issues):
    mesh = getattr(obj, "data", None)
    color_attributes = list(getattr(mesh, "color_attributes", None) or [])
    if len(color_attributes) > 1:
        issues.append(
            ValidationIssue(
                "VertexColor",
                obj.name,
                f"mesh has {len(color_attributes)} color attributes; only the active layer is exported",
                blocking=True,
            )
        )

    active_color = getattr(mesh, "color_attributes", None)
    active_color = getattr(active_color, "active_color", None)
    if (
        active_color is not None
        and str(getattr(active_color, "name", "")).lower() == "alpha"
    ):
        issues.append(
            ValidationIssue(
                "VertexColor",
                obj.name,
                "alpha color attribute is exported as COLLADA RGBA "
                "with alpha derived from RGB",
                blocking=False,
            )
        )

    uv_layers = list(getattr(mesh, "uv_layers", None) or [])
    if len(uv_layers) > 1:
        issues.append(
            ValidationIssue(
                "UV",
                obj.name,
                f"mesh has {len(uv_layers)} UV layers; only the active layer is exported",
                blocking=False,
            )
        )


def _close_vertex_finding(obj, coords, threshold, max_pairs, label):
    if not coords:
        return None
    if any(not math.isfinite(component) for co in coords for component in co):
        return ValidationIssue(
            "Geometry",
            obj.name,
            f"{label} contains NaN or infinite vertex coordinates",
            blocking=True,
        )
    if threshold <= 0.0 or len(coords) < 2:
        return None

    tree = kdtree.KDTree(len(coords))
    for index, co in enumerate(coords):
        tree.insert(co, index)
    tree.balance()

    pairs = []
    for index, co in enumerate(coords):
        for _found_co, other_index, distance in tree.find_range(co, threshold):
            if other_index <= index:
                continue
            pairs.append((index, other_index, distance))
            if len(pairs) >= max_pairs:
                break
        if len(pairs) >= max_pairs:
            break
    if not pairs:
        return None

    sample = ", ".join(f"{a}/{b}" for a, b, _distance in pairs[:8])
    return ValidationIssue(
        "Geometry",
        obj.name,
        f"{label}: {len(pairs)} vertex pair(s) closer than {threshold:.6f}: {sample}",
    )


def _evaluated_mesh_findings(obj, threshold, max_pairs):
    if not hasattr(obj, "evaluated_get"):
        return []
    try:
        depsgraph = bpy.context.evaluated_depsgraph_get()
        evaluated = obj.evaluated_get(depsgraph)
        evaluated_mesh = None
        try:
            evaluated_mesh = evaluated.to_mesh()
            matrix = (
                evaluated.matrix_world
                if hasattr(evaluated, "matrix_world")
                else obj.matrix_world
            )
            coords = [(matrix @ vertex.co).copy() for vertex in evaluated_mesh.vertices]
            findings = []
            finding = _close_vertex_finding(
                obj, coords, threshold, max_pairs, "evaluated mesh"
            )
            if finding is not None:
                findings.append(finding)

            degenerate_faces = [
                polygon.index
                for polygon in evaluated_mesh.polygons
                if polygon.area <= 1e-12
            ]
            if degenerate_faces:
                findings.append(
                    ValidationIssue(
                        "Geometry",
                        obj.name,
                        "evaluated mesh has degenerate faces: "
                        + ", ".join(str(index) for index in degenerate_faces[:8]),
                    )
                )

            evaluated_mesh.calc_loop_triangles()
            collapsed_triangles = [
                triangle.index
                for triangle in evaluated_mesh.loop_triangles
                if triangle.area <= 1e-12
            ]
            if collapsed_triangles:
                findings.append(
                    ValidationIssue(
                        "Geometry",
                        obj.name,
                        "evaluated mesh has collapsed triangulated faces: "
                        + ", ".join(str(index) for index in collapsed_triangles[:8]),
                    )
                )

            uv_layer = evaluated_mesh.uv_layers.active
            if uv_layer is not None:
                nonfinite_uvs = []
                collapsed_uvs = []
                for polygon in evaluated_mesh.polygons:
                    uv_coords = [
                        uv_layer.data[index].uv for index in polygon.loop_indices
                    ]
                    if any(
                        not math.isfinite(component)
                        for uv in uv_coords
                        for component in uv
                    ):
                        nonfinite_uvs.append(polygon.index)
                        continue
                    if len(uv_coords) >= 3:
                        doubled_area = sum(
                            uv_coords[index][0]
                            * uv_coords[(index + 1) % len(uv_coords)][1]
                            - uv_coords[(index + 1) % len(uv_coords)][0]
                            * uv_coords[index][1]
                            for index in range(len(uv_coords))
                        )
                        if abs(doubled_area) <= 1e-12:
                            collapsed_uvs.append(polygon.index)
                if nonfinite_uvs:
                    findings.append(
                        ValidationIssue(
                            "UV",
                            obj.name,
                            "evaluated mesh has non-finite UV coordinates on faces: "
                            + ", ".join(str(index) for index in nonfinite_uvs[:8]),
                            blocking=True,
                        )
                    )
                if collapsed_uvs:
                    findings.append(
                        ValidationIssue(
                            "UV",
                            obj.name,
                            "evaluated mesh has collapsed UV faces: "
                            + ", ".join(str(index) for index in collapsed_uvs[:8]),
                        )
                    )
            return findings
        finally:
            if evaluated_mesh is not None:
                evaluated.to_mesh_clear()
    except (AttributeError, RuntimeError, ValueError, TypeError) as error:
        return [
            ValidationIssue(
                "Geometry",
                obj.name,
                f"evaluated mesh could not be checked: {type(error).__name__}: {error}",
                blocking=True,
            )
        ]


def _check_close_vertices(obj, threshold, max_pairs, issues):
    if (
        isinstance(threshold, bool)
        or not isinstance(threshold, (int, float))
        or not math.isfinite(threshold)
    ):
        issues.append(
            ValidationIssue(
                "Geometry",
                obj.name,
                "close-vertex threshold is NaN or infinite",
                blocking=True,
            )
        )
        return
    if isinstance(max_pairs, bool) or not isinstance(max_pairs, int) or max_pairs < 1:
        issues.append(
            ValidationIssue(
                "Geometry",
                obj.name,
                f"max close-vertex pairs must be a positive integer: {max_pairs!r}",
                blocking=True,
            )
        )
        return

    original_coords = [obj.matrix_world @ vertex.co for vertex in obj.data.vertices]
    finding = _close_vertex_finding(
        obj, original_coords, threshold, max_pairs, "rest mesh"
    )
    if finding is not None:
        issues.append(finding)
        return
    issues.extend(_evaluated_mesh_findings(obj, threshold, max_pairs))


def _find_twist_parent_issues(armature):
    """Return unmet twist-parent findings and safe repairs for present targets."""
    issues = []
    repairs = []
    normalized = {}
    for bone in armature.data.bones:
        normalized.setdefault(_canonical_twist_bone_name(bone.name), bone)

    for canonical_name, expected_parent in EXPECTED_TWIST_PARENTS.items():
        bone = normalized.get(canonical_name)
        if bone is None:
            continue
        parent = bone.parent
        if (
            parent is not None
            and _canonical_twist_bone_name(parent.name) == expected_parent
        ):
            continue

        issues.append(
            ValidationIssue(
                "Rig",
                armature.name,
                f"twist bone '{bone.name}' should be parented to '{expected_parent}'",
            )
        )
        wanted = normalized.get(expected_parent)
        if wanted is not None and bone != wanted:
            repairs.append((bone.name, wanted.name))

    return issues, repairs


def _reparent_twist_bones(armature, repairs):
    """Re-parent twist bones while preserving rest + current pose and scene state."""
    if not repairs:
        return

    view_layer = bpy.context.view_layer
    objects = view_layer.objects
    original_active = objects.active
    original_mode = armature.mode
    original_selected = list(bpy.context.selected_objects)
    original_active_bone_name = None
    if original_mode == "EDIT":
        if armature.data.edit_bones.active is not None:
            original_active_bone_name = armature.data.edit_bones.active.name
    elif armature.data.bones.active is not None:
        original_active_bone_name = armature.data.bones.active.name

    affected_names = {child_name for child_name, _wanted_name in repairs}
    pose_states = {}
    for name in affected_names:
        pose_bone = armature.pose.bones.get(name)
        if pose_bone is not None:
            pose_states[name] = (
                pose_bone.rotation_mode,
                pose_bone.matrix.copy(),
                pose_bone.select,
            )

    restoration_errors = []
    original_exception = None
    rest_states = {}

    try:
        if armature.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        bpy.ops.object.select_all(action="DESELECT")
        armature.select_set(True)
        view_layer.objects.active = armature
        bpy.ops.object.mode_set(mode="EDIT")
        edit_bones = armature.data.edit_bones

        for child_name, wanted_name in repairs:
            child = edit_bones.get(child_name)
            wanted = edit_bones.get(wanted_name)
            if child is None or wanted is None:
                continue

            rest_state = (
                child.parent,
                child.matrix.copy(),
                child.head.copy(),
                child.tail.copy(),
                child.roll,
                child.use_connect,
            )
            rest_states[child_name] = rest_state
            child.parent = wanted
            child.head = rest_state[2]
            child.tail = rest_state[3]
            child.roll = rest_state[4]
            child.matrix = rest_state[1]
            child.head = rest_state[2]
            child.tail = rest_state[3]
            child.roll = rest_state[4]
    except BaseException as error:
        original_exception = error
        if armature.mode == "EDIT":
            for child_name, rest_state in rest_states.items():
                child = armature.data.edit_bones.get(child_name)
                if child is None:
                    continue
                original_parent = rest_state[0]
                _restore_step(
                    f"twist '{child_name}' original parent",
                    lambda child=child, original_parent=original_parent: setattr(
                        child, "parent", original_parent
                    ),
                    restoration_errors,
                )
                _restore_step(
                    f"twist '{child_name}' original rest",
                    lambda child=child, rest_state=rest_state: _restore_edit_rest(
                        child, rest_state
                    ),
                    restoration_errors,
                )
        raise
    finally:
        if any(obj == armature for obj in objects):
            if armature.mode != "OBJECT":
                _restore_step(
                    "twist restoration object mode",
                    lambda: bpy.ops.object.mode_set(mode="OBJECT"),
                    restoration_errors,
                )

            if original_exception is None:
                # Re-parenting changes inheritance; reapply original evaluated pose.
                for name in affected_names:
                    if name not in pose_states:
                        continue
                    pose_bone = armature.pose.bones.get(name)
                    if pose_bone is not None:
                        _restore_step(
                            f"twist '{name}' preserved pose",
                            lambda pose_bone=pose_bone, matrix=pose_states[name][1]: (
                                setattr(pose_bone, "matrix", matrix)
                            ),
                            restoration_errors,
                        )
            else:
                _restore_pose(armature, pose_states, restoration_errors)

            _restore_scene(
                armature=armature,
                objects=objects,
                original_active=original_active,
                original_mode=original_mode,
                original_selected=original_selected,
                original_active_bone_name=original_active_bone_name,
                restoration_errors=restoration_errors,
            )

    if restoration_errors:
        bcPrint(f"Twist-parent restoration errors: {restoration_errors}", "warning")


def _restore_edit_rest(bone, rest_state):
    _original_parent, rest_matrix, rest_head, rest_tail, rest_roll, use_connect = (
        rest_state
    )
    bone.head = rest_head
    bone.tail = rest_tail
    bone.roll = rest_roll
    bone.use_connect = use_connect
    bone.matrix = rest_matrix
    bone.head = rest_head
    bone.tail = rest_tail
    bone.roll = rest_roll


def _restore_pose(armature, pose_states, restoration_errors):
    for name, (rotation_mode, matrix, selected) in pose_states.items():
        pose_bone = armature.pose.bones.get(name)
        if pose_bone is None:
            continue
        _restore_step(
            f"twist '{name}' original rotation mode",
            lambda pose_bone=pose_bone, rotation_mode=rotation_mode: setattr(
                pose_bone, "rotation_mode", rotation_mode
            ),
            restoration_errors,
        )
        _restore_step(
            f"twist '{name}' original pose",
            lambda pose_bone=pose_bone, matrix=matrix: setattr(
                pose_bone, "matrix", matrix
            ),
            restoration_errors,
        )
        _restore_step(
            f"twist '{name}' original selection",
            lambda pose_bone=pose_bone, selected=selected: setattr(
                pose_bone, "select", selected
            ),
            restoration_errors,
        )


def _restore_scene(
    *,
    armature,
    objects,
    original_active,
    original_mode,
    original_selected,
    original_active_bone_name,
    restoration_errors,
):
    _restore_step(
        "scene object selection restore",
        lambda: _restore_object_selection(objects, original_selected),
        restoration_errors,
    )
    _restore_step(
        "scene original active restore",
        lambda: _restore_active_object(objects, original_active),
        restoration_errors,
    )

    if original_mode != "OBJECT":
        _restore_step(
            "scene armature select for mode restore",
            lambda: armature.select_set(True),
            restoration_errors,
        )
        _restore_step(
            "scene active armature for mode restore",
            lambda: _restore_active_object(objects, armature),
            restoration_errors,
        )
        _restore_step(
            "scene original mode restore",
            lambda: bpy.ops.object.mode_set(mode=original_mode),
            restoration_errors,
        )
        _restore_step(
            "scene original active restore after mode",
            lambda: _restore_active_object(objects, original_active),
            restoration_errors,
        )
        _restore_step(
            "scene original selection restore after mode",
            lambda: _restore_object_selection(objects, original_selected),
            restoration_errors,
        )

        if original_active == armature:
            if original_mode == "EDIT":
                _restore_step(
                    "original active edit bone",
                    lambda: _restore_active_edit_bone(
                        armature, original_active_bone_name
                    ),
                    restoration_errors,
                )
            elif original_mode == "POSE":
                _restore_step(
                    "original active pose bone",
                    lambda: _restore_active_pose_bone(
                        armature, original_active_bone_name
                    ),
                    restoration_errors,
                )


def _restore_object_selection(objects, selected):
    for obj in objects:
        obj.select_set(obj in selected)


def _restore_active_object(objects, active):
    if active is None:
        objects.active = None
    elif any(obj == active for obj in objects):
        objects.active = active


def _restore_active_edit_bone(armature, name):
    armature.data.edit_bones.active = (
        armature.data.edit_bones.get(name) if name is not None else None
    )


def _restore_active_pose_bone(armature, name):
    armature.data.bones.active = (
        armature.data.bones.get(name) if name is not None else None
    )


def _check_identity_scale(armature, issues, label, scale, category="Bone"):
    scale_components = tuple(scale)
    if any(not math.isfinite(component) for component in scale_components):
        issues.append(
            ValidationIssue(
                category,
                armature.name,
                f"{label} has NaN or infinite scale; reset scale before export",
                blocking=True,
            )
        )
    elif any(abs(component - 1.0) > 1e-4 for component in scale_components):
        issues.append(
            ValidationIssue(
                category,
                armature.name,
                f"{label} has non-identity scale "
                f"{tuple(round(v, 5) for v in scale_components)}; reset scale before export",
                blocking=True,
            )
        )


def _check_bones(
    armature,
    issues,
    fix_twist_parents=False,
    unlink_weapon_children=False,
    unlink_weapon_bone_children=False,
):
    _check_identity_scale(
        armature,
        issues,
        "armature object",
        armature.scale,
        category="Transform",
    )
    animation_data = armature.animation_data
    fcurves = _action_fcurves(animation_data.action, armature) if animation_data else []

    for pose_bone in armature.pose.bones:
        _check_identity_scale(
            armature,
            issues,
            f"bone '{pose_bone.name}'",
            pose_bone.scale,
        )
        # Rest matrix: edit-bone matrices can carry shear/scale even when
        # to_scale() looks identity (lengths are normalized below).
        rest_matrix = pose_bone.bone.matrix_local
        if _matrix_has_shear(rest_matrix):
            issues.append(
                ValidationIssue(
                    "Bone",
                    armature.name,
                    f"bone '{pose_bone.name}' rest has inherited shear; "
                    "reset rest transform before export",
                    blocking=True,
                )
            )
        rest_scale = rest_matrix.to_scale()
        _check_identity_scale(
            armature,
            issues,
            f"bone '{pose_bone.name}' rest",
            rest_scale,
        )
        # Pose matrix shear (independent of decomposed scale checks).
        if _matrix_has_shear(getattr(pose_bone, "matrix", None)):
            issues.append(
                ValidationIssue(
                    "Bone",
                    armature.name,
                    f"bone '{pose_bone.name}' has shear in pose matrix; "
                    "reset pose transform before export",
                    blocking=True,
                )
            )

        escaped_name = bpy.utils.escape_identifier(pose_bone.name)
        scale_path = f'pose.bones["{escaped_name}"].scale'
        keyed_scale = [
            keyframe
            for fcurve in fcurves
            if fcurve.data_path == scale_path
            for keyframe in fcurve.keyframe_points
        ]
        if keyed_scale:
            keyed_components = [keyframe.co[1] for keyframe in keyed_scale]
            if any(not math.isfinite(value) for value in keyed_components):
                issues.append(
                    ValidationIssue(
                        "Bone",
                        armature.name,
                        f"bone '{pose_bone.name}' has NaN or infinite keyed scale; "
                        "reset keyed scale before export",
                        blocking=True,
                    )
                )
            elif any(abs(value - 1.0) > 1e-4 for value in keyed_components):
                issues.append(
                    ValidationIssue(
                        "Bone",
                        armature.name,
                        f"bone '{pose_bone.name}' has non-identity keyed scale; "
                        "reset keyed scale before export",
                        blocking=True,
                    )
                )

    twist_issues, repairs = _find_twist_parent_issues(armature)
    if fix_twist_parents:
        _reparent_twist_bones(armature, repairs)
        twist_issues, _remaining_repairs = _find_twist_parent_issues(armature)
    issues.extend(twist_issues)

    weapon_bones = [
        bone for bone in armature.data.bones if _is_weapon_bone_name(bone.name)
    ]
    for weapon_bone in weapon_bones:
        object_children = [
            obj
            for obj in bpy.data.objects
            if obj.parent == armature
            and obj.parent_type == "BONE"
            and obj.parent_bone == weapon_bone.name
        ]
        object_child_names = [obj.name for obj in object_children]
        bone_children = list(weapon_bone.children)
        bone_child_names = [child.name for child in bone_children]
        children = [*object_child_names, *bone_child_names]
        if children:
            issues.append(
                ValidationIssue(
                    "Rig",
                    armature.name,
                    f"weapon bone '{weapon_bone.name}' has children "
                    f"({', '.join(children[:8])}); unlink before export",
                )
            )
            if unlink_weapon_children:
                for obj in object_children:
                    matrix = obj.matrix_world.copy()
                    obj.parent = None
                    obj.parent_type = "OBJECT"
                    obj.parent_bone = ""
                    obj.matrix_world = matrix
            if unlink_weapon_bone_children and bone_children:
                _unlink_weapon_bone_children(armature, weapon_bone.name)


def _unlink_weapon_bone_children(armature, weapon_bone_name):
    """Detach child bones while restoring scene selection/mode afterwards."""
    original_active = bpy.context.view_layer.objects.active
    original_mode = armature.mode
    original_selected = list(bpy.context.selected_objects)
    original_bone_selection = {}
    original_active_bone_name = None
    if original_mode == "EDIT":
        original_active_bone_name = (
            armature.data.edit_bones.active.name
            if armature.data.edit_bones.active is not None
            else None
        )
        original_bone_selection = {
            bone.name: (bone.select, bone.select_head, bone.select_tail)
            for bone in armature.data.edit_bones
        }
    elif original_mode == "POSE":
        original_active_bone_name = (
            armature.data.bones.active.name
            if armature.data.bones.active is not None
            else None
        )
        original_bone_selection = {
            bone.name: bone.select for bone in armature.pose.bones
        }

    pose_matrices = {}
    pose_bases = {}
    unlinked_child_names = []
    try:
        if armature.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")

        weapon_bone = armature.data.bones.get(weapon_bone_name)
        if weapon_bone is not None:
            for child in weapon_bone.children:
                pose_bone = armature.pose.bones.get(child.name)
                if pose_bone is not None:
                    pose_matrices[child.name] = pose_bone.matrix.copy()
                    pose_bases[child.name] = pose_bone.matrix_basis.copy()

        bpy.ops.object.select_all(action="DESELECT")
        armature.select_set(True)
        bpy.context.view_layer.objects.active = armature
        bpy.ops.object.mode_set(mode="EDIT")
        edit_bones = armature.data.edit_bones
        weapon_edit_bone = edit_bones.get(weapon_bone_name)
        if weapon_edit_bone is not None:
            for child in list(weapon_edit_bone.children):
                child_name = child.name
                rest_matrix = child.matrix.copy()
                rest_head = child.head.copy()
                rest_tail = child.tail.copy()
                rest_roll = child.roll
                child.parent = None
                unlinked_child_names.append(child_name)
                child.head = rest_head
                child.tail = rest_tail
                child.roll = rest_roll
                # Re-apply armature-space rest orientation without dropping head/tail.
                child.matrix = rest_matrix
                child.head = rest_head
                child.tail = rest_tail
                child.roll = rest_roll
    finally:
        if armature.name in bpy.data.objects:
            if armature.mode != "OBJECT":
                bpy.ops.object.mode_set(mode="OBJECT")

            # Removing inheritance changes which local pose components produce
            # the same armature-space pose; restore the evaluated pose explicitly.
            for child_name in unlinked_child_names:
                pose_bone = armature.pose.bones.get(child_name)
                if pose_bone is None or child_name not in pose_matrices:
                    continue

                target_matrix = pose_matrices[child_name]
                pose_bone.matrix = target_matrix
                bpy.context.view_layer.update()
                pose_error = sum(
                    abs(pose_bone.matrix[row][col] - target_matrix[row][col])
                    for row in range(4)
                    for col in range(4)
                )
                if pose_error > 1e-4 and child_name in pose_bases:
                    # Blender cannot always recreate inherited shear after a
                    # parent is removed. Keep original local pose components
                    # rather than silently discarding them.
                    pose_bone.matrix_basis = pose_bases[child_name]
                    bpy.context.view_layer.update()
            bpy.context.view_layer.update()
            bpy.ops.object.select_all(action="DESELECT")
            for obj in original_selected:
                if obj.name in bpy.data.objects:
                    obj.select_set(True)
            if original_mode != "OBJECT":
                armature.select_set(True)
                bpy.context.view_layer.objects.active = armature
                bpy.ops.object.mode_set(mode=original_mode)

                if original_mode == "EDIT":
                    for name, selection in original_bone_selection.items():
                        bone = armature.data.edit_bones.get(name)
                        if bone is not None:
                            bone.select, bone.select_head, bone.select_tail = selection
                    armature.data.edit_bones.active = (
                        armature.data.edit_bones.get(original_active_bone_name)
                        if original_active_bone_name is not None
                        else None
                    )
                elif original_mode == "POSE":
                    for name, selected in original_bone_selection.items():
                        bone = armature.pose.bones.get(name)
                        if bone is not None:
                            bone.select = selected
                    armature.data.bones.active = (
                        armature.data.bones.get(original_active_bone_name)
                        if original_active_bone_name is not None
                        else None
                    )

            if original_active is not None and original_active.name in bpy.data.objects:
                bpy.context.view_layer.objects.active = original_active
            else:
                bpy.context.view_layer.objects.active = armature


def validate_scene(
    *,
    min_vertex_distance=0.0008,
    max_close_vertex_pairs=32,
    check_transforms=True,
    check_materials=True,
    check_vertices=True,
    check_shape_keys=True,
    check_color_layers=True,
    check_bones=True,
    check_game_profile=True,
    target_profile=None,
    fix_twist_parents=False,
    unlink_weapon_children=False,
    unlink_weapon_bone_children=False,
    selected_only=False,
):
    """Run CryTools Export Check on all mesh export nodes."""
    issues = []

    for group in utils.get_mesh_export_nodes(selected_only):
        if check_game_profile:
            _check_game_profile_node(group, issues, target_profile)
        for obj in group.objects:
            if obj.type != "MESH" or not obj.data:
                continue
            if check_transforms:
                _check_object_transform(obj, issues)
            if check_materials:
                _check_materials(obj, issues)
            if check_game_profile:
                _check_skin_influences(obj, issues, target_profile)
            if check_shape_keys:
                _check_shape_keys(obj, issues, group)
            if check_color_layers:
                _check_color_layers(obj, issues)
            if check_vertices:
                _check_close_vertices(
                    obj, min_vertex_distance, max_close_vertex_pairs, issues
                )

    if check_bones:
        for armature in _armatures_for_export(selected_only):
            _check_bones(
                armature,
                issues,
                fix_twist_parents=fix_twist_parents,
                unlink_weapon_children=unlink_weapon_children,
                unlink_weapon_bone_children=unlink_weapon_bone_children,
            )
    # Blocking findings first so the Export Check output reads errors on
    # top and warnings below; the sort is stable, so the check order
    # inside each severity group is preserved.
    issues.sort(key=lambda issue: not issue.blocking)
    return issues


def blocking_issues(issues: Iterable[ValidationIssue]):
    return [issue for issue in issues if issue.blocking]
