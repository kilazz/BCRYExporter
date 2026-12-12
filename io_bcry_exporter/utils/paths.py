# ------------------------------------------------------------------------------
# Name:        utils/paths.py
# Purpose:     Path manipulation, absolute/relative conversions, and validations
# ------------------------------------------------------------------------------

import os
import re
import sys

import bpy

# Import core dependencies safely to maintain hierarchical structure
from ..core import exceptions


def _validate_path_value(path, name="path"):
    """Reject missing, empty and non-string paths with a clear error."""
    if not isinstance(path, str):
        raise TypeError(f"{name} must be a string, got {type(path).__name__}.")
    if not path.strip():
        raise ValueError(f"{name} must not be empty.")
    return path


def get_absolute_path(file_path):
    """Converts a Blender relative or system path into an absolute file system path."""
    file_path = _validate_path_value(file_path, "file_path")
    is_relative, file_path = strip_blender_path_prefix(file_path)

    if is_relative:
        blend_file_path = os.path.dirname(bpy.data.filepath)
        file_path = f"{blend_file_path}/{file_path}"

    return os.path.abspath(os.path.expanduser(file_path))


def get_absolute_path_for_rc(file_path):
    """Prepares absolute paths for the Windows-based Resource Compiler.

    Prepends Wine's default drive letter 'z:' on Unix/Linux systems.
    A path that already carries a Wine drive prefix or a Windows drive
    letter is returned unchanged, so re-applying the helper is safe.
    """
    WINE_DEFAULT_DRIVE_LETTER = "z:"

    file_path = get_absolute_path(file_path)

    if sys.platform != "win32" and re.match(r"^[A-Za-z]:", file_path) is None:
        file_path = f"{WINE_DEFAULT_DRIVE_LETTER}{file_path}"

    return file_path


def strip_wine_prefix(path):
    """Return the local path behind a Wine 'z:' (or any drive) prefix.

    RC output scanning and local remove/rename must use the local path;
    only the argument handed to the Windows RC binary carries 'z:'.
    """
    if isinstance(path, str) and re.match(r"^[A-Za-z]:", path):
        return path[2:]
    return path


def get_relative_path(filepath, start=None):
    """Converts a system path into a relative path starting from the specified root directory."""
    blend_file_directory = os.path.dirname(bpy.data.filepath)
    is_relative_to_blend_file, filepath = strip_blender_path_prefix(filepath)

    if not start:
        if is_relative_to_blend_file:
            return filepath

        # Path is not relative, so construct a path relative to the active blend file
        start = blend_file_directory

        if not start:
            raise exceptions.BlendNotSavedException()

    else:
        # Construct absolute path to ensure accurate relative resolution
        if is_relative_to_blend_file:
            filepath = os.path.normpath(os.path.join(blend_file_directory, filepath))

    return make_relative_path(filepath, start)


def strip_blender_path_prefix(path):
    """Removes Blender's relative path prefix '//' and returns prefix existence boolean."""
    is_relative = False
    BLENDER_RELATIVE_PATH_PREFIX = "//"
    prefix_length = len(BLENDER_RELATIVE_PATH_PREFIX)

    if path.startswith(BLENDER_RELATIVE_PATH_PREFIX):
        path = path[prefix_length:]
        is_relative = True

    return is_relative, path


def make_relative_path(filepath, start):
    """Return path relative to start; on another drive return the absolute path.

    ``os.path.relpath`` raises ``ValueError`` for paths on different
    drives. An absolute path still points at the file, so fall back to it
    instead of aborting the export.
    """
    try:
        return os.path.relpath(filepath, start)
    except ValueError:
        return os.path.abspath(filepath)


def get_path_with_new_extension(path, extension):
    """Swaps the active extension of a path with a new specified extension."""
    return f"{os.path.splitext(path)[0]}.{extension}"


def strip_extension_from_path(path):
    """Removes the extension from a given system file path."""
    return os.path.splitext(path)[0]


def get_extension_from_path(path):
    """Extracts and returns the extension of a given path."""
    return os.path.splitext(path)[1]


def normalize_path(path):
    """Normalizes path delimiters to standard forward slashes, stripping duplicate bounds."""
    path = _validate_path_value(path)
    path = path.replace("\\", "/")

    multiple_paths = re.compile("/{2,}")
    if path.startswith("//"):
        # Preserve Windows UNC roots (`//server/share`) instead of turning
        # them into unrelated relative paths. Collapse duplicates inside.
        body = multiple_paths.sub("/", path[2:])
        path = "//" + body
    else:
        path = multiple_paths.sub("/", path)
        if path and path[0] == "/":
            path = path[1:]

    if path and path[-1] == "/":
        path = path[:-1]

    return path


def build_path(*components):
    """Aggregates system path components, normalizing standard separator delimiters."""
    if not components:
        raise ValueError("build_path needs at least one component.")
    path = "/".join(
        _validate_path_value(component, "component") for component in components
    )
    return normalize_path(path)


def get_filename(path):
    """Extracts and returns the raw filename without the extension or path headers."""
    path_normalized = normalize_path(path)
    components = path_normalized.split("/")
    name = os.path.splitext(components[-1])[0]
    return name


def trim_path_to(path, trim_to):
    """Trim everything before the first matching component.

    Matching is case-insensitive because CryEngine asset paths are treated
    case-insensitively by the Windows RC and by Wine drive mappings. A
    multi-component ``trim_to`` matches a contiguous sequence of components.
    """
    path_normalized = normalize_path(path)
    if not isinstance(trim_to, str) or not trim_to:
        raise ValueError("trim_to must be a non-empty string.")
    components = path_normalized.split("/")
    needle = [part for part in normalize_path(trim_to).split("/") if part]
    if not needle:
        raise ValueError("trim_to must be a non-empty string.")
    needle_folded = [part.casefold() for part in needle]
    components_folded = [part.casefold() for part in components]
    for index in range(len(components) - len(needle_folded) + 1):
        if components_folded[index : index + len(needle_folded)] == needle_folded:
            return build_path(*components[index:])
    # Keep the path unchanged when there is nothing to trim.
    return path_normalized


def check_output_directory(filepath):
    """Raise `BCryException` when the export target folder cannot take files."""
    path = get_absolute_path(filepath)
    directory = os.path.dirname(path)
    if not os.path.isdir(directory):
        raise exceptions.BCryException(
            f"Output directory does not exist: {directory!r}. "
            "Choose an existing folder before exporting."
        )
    if not os.access(directory, os.W_OK):
        raise exceptions.BCryException(
            f"Output directory is not writable: {directory!r}."
        )
    return directory
