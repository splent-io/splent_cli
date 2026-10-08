"""The release bumps [project].version and nothing else.

A product's pyproject carries a second ``version =`` line under
``[tool.splent.spl_model]``, the label of the SPL model it is pinned to. A
release that rewrites it with the product version points every later derive at
a model version that does not exist.
"""

import tomllib

import pytest

from splent_cli.services import release, release_dry_run
from splent_cli.utils import io_utils

PRODUCT_PYPROJECT = """\
[build-system]
requires = ["setuptools"]

[project]
name = "diversolab_app"
version = "1.0.3"
description = "demo"

[project.urls]
Homepage = "https://example.org"

[tool.splent]
features = []

[tool.splent.spl_model]
name = "cms_spl"
version = "4"
"""


def _write(tmp_path, text=PRODUCT_PYPROJECT):
    p = tmp_path / "pyproject.toml"
    p.write_text(text, encoding="utf-8")
    return p


def _parse(p):
    return tomllib.loads(p.read_text(encoding="utf-8"))


def test_update_version_only_touches_project_table(tmp_path):
    p = _write(tmp_path)
    release.update_version(str(p), "1.0.4")
    data = _parse(p)
    assert data["project"]["version"] == "1.0.4"
    assert data["tool"]["splent"]["spl_model"]["version"] == "4"


def test_a_version_key_in_a_table_above_project_is_left_alone(tmp_path):
    p = _write(
        tmp_path,
        '[tool.other]\nversion = "9.9.9"\n\n[project]\nname = "x"\nversion = "0.1.0"\n',
    )
    release.update_version(str(p), "0.2.0")
    data = _parse(p)
    assert data["project"]["version"] == "0.2.0"
    assert data["tool"]["other"]["version"] == "9.9.9"


def test_missing_project_version_is_refused_and_nothing_is_written(tmp_path):
    text = (
        '[project]\nname = "x"\ndynamic = ["version"]\n\n'
        '[tool.splent.spl_model]\nversion = "4"\n'
    )
    p = _write(tmp_path, text)
    with pytest.raises(SystemExit) as exc:
        release.update_version(str(p), "1.0.0")
    assert exc.value.code == 1
    assert p.read_text(encoding="utf-8") == text


def test_update_version_is_atomic(tmp_path, monkeypatch):
    """A write that fails half way never leaves a truncated pyproject."""
    p = _write(tmp_path)

    def _boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(io_utils.os, "replace", _boom)
    with pytest.raises((SystemExit, OSError)):
        release.update_version(str(p), "1.0.4")
    assert p.read_text(encoding="utf-8") == PRODUCT_PYPROJECT
    assert [f.name for f in tmp_path.iterdir()] == ["pyproject.toml"]


def test_dry_run_set_version_uses_the_same_scope(tmp_path):
    p = _write(tmp_path)
    release_dry_run._set_version(str(p), "1.0.4")
    data = _parse(p)
    assert data["project"]["version"] == "1.0.4"
    assert data["tool"]["splent"]["spl_model"]["version"] == "4"
