"""feature:contract runs end to end, and never writes into .splent_cache.

The only other CliRunner test of the command mocks the scan and the diff, so
the dry run that reports changes and the real --write never ran under test.
A cached copy (a pinned ``name@version`` snapshot, or a legacy unversioned
clone) is what products use as fetched: --write on it used to crash with a
PermissionError traceback, or, as root in the CLI container, rewrite it.
"""

import os
import stat
import tomllib

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature.feature_contract import feature_contract

NAME = "splent_feature_probe"

STALE_PYPROJECT = """[project]
name = "splent_feature_probe"
version = "1.0.0"

# Kept: a comment above the contract.
[tool.splent.contract]
description = "Probe"

[tool.splent.contract.provides]
routes = []
"""


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    (tmp_path / "test_app").mkdir()
    return tmp_path


def _feature(root):
    pkg = root / "src" / "splent_io" / NAME
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "routes.py").write_text(
        "from flask import Blueprint\n"
        "bp = Blueprint('probe', __name__)\n\n"
        "@bp.route('/probe')\n"
        "def index():\n"
        "    return ''\n"
    )
    (root / "pyproject.toml").write_text(STALE_PYPROJECT)
    return root


def _routes(root):
    with open(root / "pyproject.toml", "rb") as f:
        data = tomllib.load(f)
    return data["tool"]["splent"]["contract"]["provides"]["routes"]


def _readonly(root):
    for dirpath, dirnames, filenames in os.walk(root):
        for f in filenames:
            os.chmod(os.path.join(dirpath, f), stat.S_IRUSR | stat.S_IRGRP)


def _writable(root):
    for dirpath, dirnames, filenames in os.walk(root):
        for f in filenames:
            os.chmod(os.path.join(dirpath, f), stat.S_IRUSR | stat.S_IWUSR)


class TestEditableFeature:
    def test_contract_dry_run_reports_changes_and_write_applies_them(self, ws):
        root = _feature(ws / NAME)

        dry = CliRunner().invoke(feature_contract, [NAME])

        assert dry.exit_code == 0, dry.output
        assert "Changes detected" in dry.output
        assert "+ routes: /probe" in dry.output
        assert "--write" in dry.output
        assert (root / "pyproject.toml").read_text() == STALE_PYPROJECT

        written = CliRunner().invoke(feature_contract, [NAME, "--write"])

        assert written.exit_code == 0, written.output
        assert "Contract written to pyproject.toml" in written.output
        assert _routes(root) == ["/probe"]

        again = CliRunner().invoke(feature_contract, [NAME])
        assert "already up to date" in again.output

    def test_a_write_error_is_reported_without_traceback(self, ws):
        root = _feature(ws / NAME)
        if os.geteuid() == 0:
            pytest.skip("root ignores file permissions")
        _readonly(root)
        os.chmod(root, stat.S_IRUSR | stat.S_IXUSR)
        try:
            result = CliRunner().invoke(feature_contract, [NAME, "--write"])
        finally:
            os.chmod(root, stat.S_IRWXU)
            _writable(root)

        assert result.exit_code == 1
        assert "Traceback" not in result.output
        assert "Could not write" in result.output
        assert (root / "pyproject.toml").read_text() == STALE_PYPROJECT


class TestCachedCopy:
    @pytest.mark.parametrize("leaf", [f"{NAME}@v1.0.0", NAME])
    def test_contract_write_refuses_cached_copy(self, ws, leaf):
        cached = ws / ".splent_cache" / "features" / "splent_io" / leaf
        _feature(cached)
        ref = f"{NAME}@v1.0.0" if "@" in leaf else NAME

        result = CliRunner().invoke(feature_contract, [ref, "--write"])

        assert result.exit_code == 1
        assert "Traceback" not in result.output
        assert "feature:unlock" in result.output
        assert (cached / "pyproject.toml").read_text() == STALE_PYPROJECT

    def test_contract_write_refuses_pinned_snapshot_read_only(self, ws):
        cached = ws / ".splent_cache" / "features" / "splent_io" / f"{NAME}@v1.0.0"
        _feature(cached)
        _readonly(cached)
        try:
            result = CliRunner().invoke(feature_contract, [f"{NAME}@v1.0.0", "--write"])
        finally:
            _writable(cached)

        assert result.exit_code == 1
        assert "Traceback" not in result.output
        assert result.exception is None or isinstance(result.exception, SystemExit)
        assert "feature:unlock" in result.output

    def test_dry_run_on_a_snapshot_still_works(self, ws):
        cached = ws / ".splent_cache" / "features" / "splent_io" / f"{NAME}@v1.0.0"
        _feature(cached)

        result = CliRunner().invoke(feature_contract, [f"{NAME}@v1.0.0"])

        assert result.exit_code == 0, result.output
        assert "+ routes: /probe" in result.output
        assert (cached / "pyproject.toml").read_text() == STALE_PYPROJECT
