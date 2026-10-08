"""product:auto-require says which list it writes to.

It writes [tool.splent].features and used to announce
[project.optional-dependencies].features, the legacy location it migrates
away from.

The UVL structure is stubbed (parsing it needs flamapy); the implications and
the per-feature metadata are read from the file text, as the command does.
"""

import tomllib

import pytest
from click.testing import CliRunner

from splent_cli.commands.product import product_auto_require as ar

UVL = """features
    Root
        optional
            a {org 'splent-io', package 'splent_feature_a'}
            b {org 'splent-io', package 'splent_feature_b'}

constraints
    a => b
"""


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


def _setup(product_workspace, monkeypatch):
    uvl = product_workspace / "model.uvl"
    uvl.write_text(UVL)
    pyproject = product_workspace / "test_app" / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n'
        '[tool.splent]\nfeatures = ["splent-io/splent_feature_a"]\n'
    )
    monkeypatch.setattr(ar, "_resolve_uvl_path", lambda ws, app, data: str(uvl))
    monkeypatch.setattr(
        ar, "_list_all_features_from_uvl", lambda path: (["Root", "a", "b"], "Root")
    )
    return pyproject


class TestAnnouncedList:
    def test_dry_run_names_the_list_it_writes(
        self, runner, product_workspace, monkeypatch
    ):
        _setup(product_workspace, monkeypatch)

        result = runner.invoke(ar.product_complete, ["--dry-run"])

        assert result.exit_code == 0, result.output
        assert "Will add to pyproject [tool.splent].features" in result.output
        assert "[project.optional-dependencies]" not in result.output
        assert "- splent-io/splent_feature_b" in result.output

    def test_the_entries_land_in_tool_splent_features(
        self, runner, product_workspace, monkeypatch
    ):
        pyproject = _setup(product_workspace, monkeypatch)

        result = runner.invoke(ar.product_complete, ["--yes"])

        assert result.exit_code == 0, result.output
        with open(pyproject, "rb") as f:
            data = tomllib.load(f)
        assert data["tool"]["splent"]["features"] == [
            "splent-io/splent_feature_a",
            "splent-io/splent_feature_b",
        ]
