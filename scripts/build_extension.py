"""Build the BCRY Exporter Blender extension `.zip` into `dist/`.

Blender extensions are plain zip archives whose root contains the
`blender_manifest.toml` file alongside the add-on's Python package.
This script zips the contents of `io_bcry_exporter/` so the manifest
sits at the zip root, excluding caches, byte-compiled files, and
other dev artefacts. It replaces the manual
`blender --command extension build` step, which needs Blender to
build only; this script runs on plain Python.

Usage:
    python scripts/build_extension.py [--clean] [--validate]
                                         [--blender PATH] [--output-dir DIR]

`--validate` invokes `blender --command extension validate <zip>` if
`blender` is on PATH (or at `--blender`); without Blender it warns
and skips validation.

Idea adapted from CryBlend's `scripts/build_extension.py` (MIT);
rewritten for this repository's package name and layout.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover
    import tomli as tomllib  # type: ignore[no-redef]


REPO_ROOT = Path(__file__).resolve().parent.parent
ADDON_DIR = REPO_ROOT / "io_bcry_exporter"
DIST_DIR = REPO_ROOT / "dist"
MANIFEST = ADDON_DIR / "blender_manifest.toml"

EXCLUDE_DIRS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
EXCLUDE_SUFFIXES = {".pyc", ".pyo"}


def read_version() -> str:
    with MANIFEST.open("rb") as fh:
        data = tomllib.load(fh)
    version = data.get("version")
    if not version:
        raise RuntimeError(f"`version` missing from {MANIFEST}")
    return str(version)


def iter_addon_files() -> list[Path]:
    files: list[Path] = []
    for path in sorted(ADDON_DIR.rglob("*")):
        if not path.is_file():
            continue
        if any(part in EXCLUDE_DIRS for part in path.relative_to(ADDON_DIR).parts):
            continue
        if path.suffix in EXCLUDE_SUFFIXES:
            continue
        files.append(path)
    return files


def build(out_zip: Path) -> None:
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    if out_zip.exists():
        out_zip.unlink()

    files = iter_addon_files()
    with zipfile.ZipFile(
        out_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9
    ) as zf:
        for file in files:
            # Blender expects the manifest and __init__.py at the
            # archive root, not inside a top-level folder.
            arcname = file.relative_to(ADDON_DIR)
            zf.write(file, arcname.as_posix())
    print(f"Built {out_zip} ({len(files)} files, {out_zip.stat().st_size:,} bytes)")


def validate(zip_path: Path, blender: str | None) -> int:
    binary = blender or shutil.which("blender")
    if not binary:
        print("warning: `blender` not found; skipping validation", file=sys.stderr)
        return 0
    print(f"Validating with {binary} ...")
    try:
        result = subprocess.run(
            [
                binary,
                "--background",
                "--factory-startup",
                "--command",
                "extension",
                "validate",
                str(zip_path),
            ],
            check=False,
        )
    except FileNotFoundError:
        print(f"warning: `{binary}` not found; skipping validation", file=sys.stderr)
        return 0
    return result.returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--validate",
        action="store_true",
        help="Validate the built zip with `blender --command extension validate`.",
    )
    parser.add_argument(
        "--blender",
        default=None,
        help="Path to the Blender executable (default: `blender` on PATH).",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help="Directory for the zip (default: dist/ in the repo root).",
    )
    parser.add_argument(
        "--clean",
        action="store_true",
        help="Remove the output directory before building.",
    )
    args = parser.parse_args(argv)

    dist_dir = Path(args.output_dir) if args.output_dir else DIST_DIR
    if args.clean and dist_dir.exists():
        shutil.rmtree(dist_dir)

    version = read_version()
    out_zip = dist_dir / f"io_bcry_exporter-{version}.zip"
    build(out_zip)

    if args.validate:
        return validate(out_zip, args.blender)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
