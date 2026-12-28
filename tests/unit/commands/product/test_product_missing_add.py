"""product:missing --add says which list it writes to.

It writes [tool.splent].features and used to announce
[project.optional-dependencies].features, the legacy location it migrates
away from.

The UVL structure is stubbed (parsing it needs flamapy); the implications and
the per-feature metadata are read from the file text, as the command does.
"""

import tomllib

import pytest
from click.testing import CliRunner

from splent_cli.commands.product.product_missing import product_missing
from splent_cli.services import missing_features as ar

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

        result = runner.invoke(product_missing, ["--add"], input="n\n")

        assert result.exit_code == 0, result.output
        assert "Will add to pyproject [tool.splent].features" in result.output
        assert "[project.optional-dependencies]" not in result.output
        assert "- splent-io/splent_feature_b" in result.output

    def test_the_entries_land_in_tool_splent_features(
        self, runner, product_workspace, monkeypatch
    ):
        pyproject = _setup(product_workspace, monkeypatch)

        result = runner.invoke(product_missing, ["--add", "--yes"])

        assert result.exit_code == 0, result.output
        with open(pyproject, "rb") as f:
            data = tomllib.load(f)
        assert data["tool"]["splent"]["features"] == [
            "splent-io/splent_feature_a",
            "splent-io/splent_feature_b",
        ]


class TestOptions:
    def test_without_add_nothing_is_written(
        self, runner, product_workspace, monkeypatch
    ):
        from splent_cli.commands.product import product_missing as missing_module

        pyproject = _setup(product_workspace, monkeypatch)
        uvl = str(product_workspace / "model.uvl")
        monkeypatch.setattr(missing_module, "_resolve_uvl_path", lambda *a: uvl)
        monkeypatch.setattr(
            missing_module,
            "_list_all_features_from_uvl",
            lambda path: (["Root", "a", "b"], "Root"),
        )
        before = pyproject.read_bytes()

        result = runner.invoke(product_missing, [])

        assert result.exit_code == 0, result.output
        assert "Add them with: splent product:missing --add" in result.output
        assert pyproject.read_bytes() == before

    def test_yes_needs_add(self, runner, product_workspace):
        result = runner.invoke(product_missing, ["--yes"])
        assert result.exit_code == 2
        assert "goes with --add" in result.stderr

    def test_there_is_no_default_org(self, runner, product_workspace):
        result = runner.invoke(product_missing, ["--add", "--default-org", "x"])
        assert result.exit_code == 2
        assert "No such option" in result.stderr

    def test_fail_only_reports(self, runner, product_workspace):
        result = runner.invoke(product_missing, ["--add", "--fail"])
        assert result.exit_code == 2
