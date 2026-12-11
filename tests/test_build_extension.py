# SPDX-License-Identifier: GPL-3.0-or-later
"""Plain-Python tests for scripts/build_extension.py (no Blender).

Run with: python -m pytest tests/test_build_extension.py -q
"""

from __future__ import annotations

import importlib.util
import zipfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
ADDON_DIR = REPO_ROOT / "io_bcry_exporter"
SCRIPT = REPO_ROOT / "scripts" / "build_extension.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("build_extension", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


build_mod = _load_module()


def test_build_places_manifest_and_init_at_zip_root(tmp_path):
    out_zip = tmp_path / "io_bcry_exporter-test.zip"
    build_mod.build(out_zip)

    names = zipfile.ZipFile(out_zip).namelist()
    assert "blender_manifest.toml" in names
    assert "__init__.py" in names
    assert not any(name.startswith("io_bcry_exporter/") for name in names)
    assert not any("__pycache__" in name for name in names)
    assert not any(name.endswith((".pyc", ".pyo")) for name in names)

    # Every package file is in the zip exactly once.
    expected = {
        p.relative_to(ADDON_DIR).as_posix() for p in build_mod.iter_addon_files()
    }
    assert set(names) == expected


def test_read_version_matches_manifest():
    with (ADDON_DIR / "blender_manifest.toml").open("rb") as fh:
        import tomllib

        version = tomllib.load(fh)["version"]
    assert build_mod.read_version() == version
    assert version


def test_main_builds_named_zip(tmp_path):
    code = build_mod.main(["--output-dir", str(tmp_path)])
    assert code == 0
    zips = list(tmp_path.glob("io_bcry_exporter-*.zip"))
    assert len(zips) == 1
    assert zipfile.is_zipfile(zips[0])


def test_validate_missing_blender_is_not_an_error():
    # Missing `--blender` path: warn and skip, never crash.
    assert build_mod.validate(Path("missing.zip"), "/nonexistent/blender-xyz") == 0
    assert build_mod.validate(Path("missing.zip"), None) in (0, 1)


@pytest.mark.parametrize(
    "bad_version",
    ["", None],
)
def test_empty_version_is_rejected(tmp_path, monkeypatch, bad_version):
    manifest = tmp_path / "blender_manifest.toml"
    manifest.write_text(f'version = "{bad_version or ""}"\n', encoding="utf-8")
    monkeypatch.setattr(build_mod, "MANIFEST", manifest)
    with pytest.raises(RuntimeError):
        build_mod.read_version()
