"""feature:contract finds a feature by any of the names the CLI accepts.

A short name (``auth``) was looked up as a directory of that very name, at
the workspace root and then in the cache, and failed with "Feature not
found: /workspace/.splent_cache/features/splent_io/auth" for every feature
the workspace held only as a pinned snapshot, while splent_feature_auth
worked. A snapshot was also picked by name order, so v1.9.0 won over
v1.10.0.
"""

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature.feature_contract import (
    _resolve_feature,
    feature_contract,
)

NAME = "splent_feature_probe"


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    (tmp_path / "test_app").mkdir()
    (tmp_path / "test_app" / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n'
        "[tool.splent]\nfeatures = []\n"
    )
    return tmp_path


def _feature(root, version="1.0.0"):
    pkg = root / "src" / "splent_io" / NAME
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{NAME}"\nversion = "{version}"\n\n[tool.splent.contract]\n'
    )
    return root


def _snapshot(ws, version):
    root = ws / ".splent_cache" / "features" / "splent_io" / f"{NAME}@{version}"
    return _feature(root, version.lstrip("v"))


class TestEditableAtTheWorkspaceRoot:
    @pytest.mark.parametrize(
        "ref",
        ["probe", NAME, "splent-io/probe", "splent_io/probe", f"splent-io/{NAME}"],
    )
    def test_every_spelling_finds_it(self, ws, ref):
        root = _feature(ws / NAME)

        path, ns, name = _resolve_feature(ref, str(ws))

        assert (path, ns, name) == (root, "splent_io", NAME)


class TestPinnedInTheCache:
    @pytest.mark.parametrize("ref", ["probe", NAME, "splent-io/probe"])
    def test_a_short_name_finds_the_snapshot(self, ws, ref):
        snap = _snapshot(ws, "v1.0.0")

        path, _, name = _resolve_feature(ref, str(ws))

        assert (path, name) == (snap, NAME)

    def test_the_highest_version_not_the_last_in_name_order(self, ws):
        _snapshot(ws, "v1.9.0")
        newest = _snapshot(ws, "v1.10.0")

        path, _, _ = _resolve_feature("probe", str(ws))

        assert path == newest

    def test_the_version_the_product_pins_comes_first(self, ws):
        pinned = _snapshot(ws, "v1.9.0")
        _snapshot(ws, "v1.10.0")
        (ws / "test_app" / "pyproject.toml").write_text(
            '[project]\nname = "test_app"\nversion = "1.0.0"\n'
            f'[tool.splent]\nfeatures = ["splent-io/{NAME}@v1.9.0"]\n'
        )

        path, _, _ = _resolve_feature("probe", str(ws))

        assert path == pinned

    def test_an_explicit_version(self, ws):
        old = _snapshot(ws, "v1.9.0")
        _snapshot(ws, "v1.10.0")

        path, _, _ = _resolve_feature("probe@v1.9.0", str(ws))

        assert path == old

    def test_the_command_runs_on_a_short_name(self, ws):
        _snapshot(ws, "v1.0.0")

        result = CliRunner().invoke(feature_contract, ["probe"])

        assert result.exit_code == 0, result.output
        assert NAME in result.output


class TestNotFound:
    def test_it_names_the_feature_and_where_it_looked(self, ws):
        with pytest.raises(SystemExit) as exc:
            _resolve_feature("ghost", str(ws))

        message = str(exc.value)
        assert "Feature not found: splent_feature_ghost" in message
        assert ".splent_cache/features/splent_io/" in message
        assert "splent feature:clone splent-io/splent_feature_ghost" in message
