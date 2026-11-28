from __future__ import annotations

import json
from pathlib import Path
import re
import tomllib

from fastapi.testclient import TestClient

from miniconstruct import __version__
from miniconstruct.app import app
from tools import release as release_tools

ROOT = Path(__file__).resolve().parents[1]
VERSION_PATHS = {
    "pyproject.toml": ("version = \"", "\""),
    "miniconstruct/__init__.py": ("__version__ = \"", "\""),
    "miniconstruct/app.py": ("    version=\"", "\","),
    "miniconstruct/api/routes.py": ("\"version\": \"", "\""),
}


def _version_source(root: Path) -> dict[str, str]:
    with (root / "pyproject.toml").open("rb") as source_file:
        declared = tomllib.load(source_file)["project"]["version"]
    return {
        "pyproject.toml": declared,
        "miniconstruct/__init__.py": _single_value(root, "miniconstruct/__init__.py", r'^(__version__ = ")(.*)(")$'),
        "miniconstruct/app.py": _single_value(root, "miniconstruct/app.py", r'^(    version=")(.*)(",)$'),
        "miniconstruct/api/routes.py": _single_value(root, "miniconstruct/api/routes.py", r'("version": ")(.*)(")'),
    }


def _single_value(root: Path, relative: str, pattern: str) -> str:
    text = (root / relative).read_text(encoding="utf-8")
    matches = list(re.finditer(pattern, text, re.MULTILINE))
    assert len(matches) == 1, f"expected one version field in {relative}"
    return matches[0].group(2)


def _assert_consistent(versions: dict[str, str], health_version: str) -> str:
    assert len(set(versions.values())) == 1
    version = next(iter(versions.values()))
    assert health_version == version
    return version


def test_source_version_is_consistent_across_package_openapi_and_health():
    versions = _version_source(ROOT)
    with TestClient(app) as client:
        response = client.get("/api/health")
    assert response.status_code == 200
    assert _assert_consistent(versions, response.json()["version"]) == app.version == __version__


def test_public_overlay_version_replacement_uses_isolated_fixture_and_preserves_target():
    config = json.loads((ROOT / "release/overlay.json").read_text(encoding="utf-8"))
    assert "reviewed_readme_replacement" not in config
    patterns = config["version_fields"]
    assert set(patterns) == set(VERSION_PATHS)
    actual_versions = _version_source(ROOT)
    _assert_consistent(actual_versions, actual_versions["pyproject.toml"])
    for path, pattern in patterns.items():
        actual_text = (ROOT / path).read_text(encoding="utf-8")
        assert len(list(re.finditer(pattern, actual_text, re.MULTILINE))) == 1

    # Minimal source fixture exercises the same four anchors and the production
    # release replacement function without assembling/reapplying the full overlay.
    source = {
        path: (prefix + "7.8.9" + suffix).encode("utf-8")
        for path, (prefix, suffix) in VERSION_PATHS.items()
    }
    files, _ = release_tools.assemble(
        source,
        {"version_fields": patterns},
        {},
        "9.8.7",
    )

    before = {path: re.search(pattern, source[path].decode("utf-8"), re.MULTILINE).group(0) for path, pattern in patterns.items()}
    after = {path: re.search(pattern, files[path].decode("utf-8"), re.MULTILINE).group(0) for path, pattern in patterns.items()}
    source_version = _assert_consistent({path: value.split('"')[-2] for path, value in before.items()}, "7.8.9")
    exported_version = _assert_consistent({path: value.split('"')[-2] for path, value in after.items()}, "9.8.7")
    assert source_version != exported_version
