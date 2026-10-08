"""product:missing --fail exits with code 2.

That is what its own help, the documentation and product:validate say; it
used to raise a ClickException, which exits 1, so a CI step keyed on 2 never
saw the failure as the documented one.

The UVL structure is stubbed (parsing it needs flamapy); the implications are
read from the file text, exactly as the command does.
"""

import pytest
from click.testing import CliRunner

from splent_cli.commands.product import product_missing as pm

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


def _setup(product_workspace, monkeypatch, features):
    uvl = product_workspace / "model.uvl"
    uvl.write_text(UVL)
    entries = ", ".join(f'"{f}"' for f in features)
    (product_workspace / "test_app" / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n'
        f"[tool.splent]\nfeatures = [{entries}]\n"
    )
    monkeypatch.setattr(pm, "_resolve_uvl_path", lambda ws, app, data: str(uvl))
    monkeypatch.setattr(
        pm, "_list_all_features_from_uvl", lambda path: (["Root", "a", "b"], "Root")
    )


class TestFailFlag:
    def test_missing_dependency_with_fail_exits_2(
        self, runner, product_workspace, monkeypatch
    ):
        _setup(product_workspace, monkeypatch, ["splent-io/splent_feature_a"])

        result = runner.invoke(pm.product_missing, ["--fail"])

        assert result.exit_code == 2
        assert "a requires b" in result.output
        assert "Missing dependencies found" in result.stderr
        assert "Traceback" not in result.output + result.stderr

    def test_missing_dependency_without_fail_exits_0(
        self, runner, product_workspace, monkeypatch
    ):
        _setup(product_workspace, monkeypatch, ["splent-io/splent_feature_a"])

        result = runner.invoke(pm.product_missing, [])

        assert result.exit_code == 0
        assert "Missing features to add: b" in result.output

    def test_nothing_missing_with_fail_exits_0(
        self, runner, product_workspace, monkeypatch
    ):
        _setup(
            product_workspace,
            monkeypatch,
            ["splent-io/splent_feature_a", "splent-io/splent_feature_b"],
        )

        result = runner.invoke(pm.product_missing, ["--fail"])

        assert result.exit_code == 0
        assert "no missing dependencies" in result.output


def _setup_lists(product_workspace, monkeypatch, *, base, dev=(), prod=()):
    uvl = product_workspace / "model.uvl"
    uvl.write_text(UVL)

    def arr(items):
        return "[" + ", ".join(f'"{i}"' for i in items) + "]"

    (product_workspace / "test_app" / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n'
        f"[tool.splent]\nfeatures = {arr(base)}\n"
        f"features_dev = {arr(dev)}\nfeatures_prod = {arr(prod)}\n"
    )
    monkeypatch.setattr(pm, "_resolve_uvl_path", lambda ws, app, data: str(uvl))
    monkeypatch.setattr(
        pm, "_list_all_features_from_uvl", lambda path: (["Root", "a", "b"], "Root")
    )


class TestEnvironmentLists:
    """The selection is the one product:validate checks: base plus the
    features_<SPLENT_ENV> list, dev when SPLENT_ENV is unset."""

    def test_missing_counts_features_dev(self, runner, product_workspace, monkeypatch):
        monkeypatch.delenv("SPLENT_ENV", raising=False)
        _setup_lists(
            product_workspace,
            monkeypatch,
            base=["splent-io/splent_feature_a"],
            dev=["splent-io/splent_feature_b@v1.0.0"],
        )

        result = runner.invoke(pm.product_missing, ["--fail"])

        assert result.exit_code == 0, result.output + result.stderr
        assert "no missing dependencies" in result.output

    def test_missing_counts_features_prod_under_prod(
        self, runner, product_workspace, monkeypatch
    ):
        monkeypatch.setenv("SPLENT_ENV", "prod")
        _setup_lists(
            product_workspace,
            monkeypatch,
            base=["splent-io/splent_feature_a"],
            prod=["splent-io/splent_feature_b@v1.0.0"],
        )

        result = runner.invoke(pm.product_missing, ["--fail"])

        assert result.exit_code == 0, result.output + result.stderr

    def test_dev_selection_does_not_borrow_the_prod_list(
        self, runner, product_workspace, monkeypatch
    ):
        monkeypatch.setenv("SPLENT_ENV", "dev")
        _setup_lists(
            product_workspace,
            monkeypatch,
            base=["splent-io/splent_feature_a"],
            prod=["splent-io/splent_feature_b@v1.0.0"],
        )

        result = runner.invoke(pm.product_missing, ["--fail"])

        assert result.exit_code == 2
        assert "a requires b" in result.output
