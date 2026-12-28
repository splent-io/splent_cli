"""product:missing --add reads every feature list and never writes a duplicate.

The selection follows product:validate (base plus features_<SPLENT_ENV>, dev
when unset). Before writing, a required feature whose bare name is declared in
any of the three lists, pinned or not, is left alone: adding it to the base
list produced a pyproject the pre-flight rejects as a duplicate.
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
            c {org 'splent-io', package 'splent_feature_c'}

constraints
    a => b
    a => c
"""


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


def _setup(product_workspace, monkeypatch, *, base, dev=(), prod=()):
    uvl = product_workspace / "model.uvl"
    uvl.write_text(UVL)

    def arr(items):
        return "[" + ", ".join(f'"{i}"' for i in items) + "]"

    pyproject = product_workspace / "test_app" / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n'
        f"[tool.splent]\nfeatures = {arr(base)}\n"
        f"features_dev = {arr(dev)}\nfeatures_prod = {arr(prod)}\n"
    )
    monkeypatch.setattr(ar, "_resolve_uvl_path", lambda ws, app, data: str(uvl))
    monkeypatch.setattr(
        ar,
        "_list_all_features_from_uvl",
        lambda path: (["Root", "a", "b", "c"], "Root"),
    )
    return pyproject


def _lists(pyproject):
    with open(pyproject, "rb") as f:
        splent = tomllib.load(f)["tool"]["splent"]
    return splent["features"], splent["features_dev"], splent["features_prod"]


def _bare_names(*lists):
    return [e.split("/")[-1].split("@")[0] for lst in lists for e in lst]


class TestEnvironmentLists:
    def test_add_counts_env_lists(self, runner, product_workspace, monkeypatch):
        monkeypatch.delenv("SPLENT_ENV", raising=False)
        pyproject = _setup(
            product_workspace,
            monkeypatch,
            base=["splent-io/splent_feature_a"],
            dev=["splent-io/splent_feature_b@v1.0.0", "splent-io/splent_feature_c"],
        )
        before = pyproject.read_bytes()

        result = runner.invoke(product_missing, ["--add", "--yes"])

        assert result.exit_code == 0, result.output + result.stderr
        assert "nothing to add" in result.output
        assert pyproject.read_bytes() == before

    def test_add_does_not_duplicate_env_lists(
        self, runner, product_workspace, monkeypatch
    ):
        # Under dev, b (declared only for prod) is missing from the selection,
        # but it is declared, so it must not land in the base list too.
        monkeypatch.setenv("SPLENT_ENV", "dev")
        pyproject = _setup(
            product_workspace,
            monkeypatch,
            base=["splent-io/splent_feature_a"],
            prod=["splent-io/splent_feature_b@v1.0.0"],
        )

        result = runner.invoke(product_missing, ["--add", "--yes"])

        assert result.exit_code == 0, result.output + result.stderr
        base, dev, prod = _lists(pyproject)
        names = _bare_names(base, dev, prod)
        assert len(names) == len(set(names)), (base, dev, prod)
        assert base == ["splent-io/splent_feature_a", "splent-io/splent_feature_c"]
        assert prod == ["splent-io/splent_feature_b@v1.0.0"]
        assert "b is already declared in features_prod" in result.output

    def test_only_declared_elsewhere_changes_nothing(
        self, runner, product_workspace, monkeypatch
    ):
        monkeypatch.setenv("SPLENT_ENV", "dev")
        pyproject = _setup(
            product_workspace,
            monkeypatch,
            base=["splent-io/splent_feature_a", "splent-io/splent_feature_c@v2.0.0"],
            prod=["splent-io/splent_feature_b@v1.0.0"],
        )
        before = pyproject.read_bytes()

        result = runner.invoke(product_missing, ["--add", "--yes"])

        assert result.exit_code == 0, result.output + result.stderr
        assert pyproject.read_bytes() == before
        assert "b is already declared in features_prod" in result.output

    def test_missing_feature_is_still_added(
        self, runner, product_workspace, monkeypatch
    ):
        monkeypatch.delenv("SPLENT_ENV", raising=False)
        pyproject = _setup(
            product_workspace,
            monkeypatch,
            base=["splent-io/splent_feature_a"],
            dev=["splent-io/splent_feature_b"],
        )

        result = runner.invoke(product_missing, ["--add", "--yes"])

        assert result.exit_code == 0, result.output + result.stderr
        base, dev, _ = _lists(pyproject)
        assert base == ["splent-io/splent_feature_a", "splent-io/splent_feature_c"]
        assert dev == ["splent-io/splent_feature_b"]
