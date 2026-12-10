# ------------------------------------------------------------------------------
# Name:        utils/mesh_attributes.py
# Purpose:     Shared Blender mesh attribute helpers
# ------------------------------------------------------------------------------


def get_color_attribute(
    mesh, name, create=False, *, type="BYTE_COLOR", domain="CORNER"
):
    """Return a color attribute, optionally creating it as BYTE_COLOR / CORNER."""
    attr = mesh.color_attributes.get(name)
    if attr is None and create:
        attr = mesh.color_attributes.new(name=name, type=type, domain=domain)
    return attr


def get_or_create_color_attribute(mesh, name, *, type="BYTE_COLOR", domain="CORNER"):
    """Return an existing color attribute or create it."""
    return get_color_attribute(mesh, name, create=True, type=type, domain=domain)


def set_active_color(mesh, attr):
    """Make a color attribute active for painting/editing and active for rendering/export."""
    if attr is None:
        return None
    mesh.color_attributes.active = attr
    mesh.color_attributes.active_color = attr
    return attr
