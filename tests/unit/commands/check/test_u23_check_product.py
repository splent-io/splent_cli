"""check:product is a diagnostic: it reads, it never prompts or writes.

It used to call the contract freshness helper with its interactive default,
so it asked 'Update stale contracts now? [Y/n]' and on Enter rewrote a
feature's pyproject.toml. With no stdin the prompt aborted. A pinned entry
even pointed it at the unrelated editable checkout at the workspace root.
"""

import os

import pytest
from click.testing import CliRunner

from splent_cli.commands.check.check_product import check_product
from splent_cli.utils import dynamic_imports

OLD = 1_000_000.0
NEW = 2_000_000.0


@pytest.fixture
def ws(tmp_path, monkeypatch):
    """A workspace with product test_app in the current [tool.splent] layout."""
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    product = tmp_path / "test_app"
    (product / "docker").mkdir(parents=True)
    (product / "docker" / ".env").write_text("SOME_VAR=1\n")

    def no_app():
        raise RuntimeError("no app in unit tests")

    monkeypatch.setattr(dynamic_imports, "get_app", no_app)
    return tmp_path


def _product(ws, features=(), features_dev=()):
    def lst(items):
        return "[" + ", ".join(f'"{i}"' for i in items) + "]"

    (ws / "test_app" / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n\n'
        f"[tool.splent]\nfeatures = {lst(features)}\n"
        f"features_dev = {lst(features_dev)}\n"
    )


def _stale_feature(root, name, body="[project]\nname = 'x'\n"):
    pkg = root / "src" / "splent_io" / name
    pkg.mkdir(parents=True)
    (pkg / "routes.py").write_text("x = 1\n")
    (root / "pyproject.toml").write_text(body)
    os.utime(root / "pyproject.toml", (OLD, OLD))
    os.utime(pkg / "routes.py", (NEW, NEW))
    return root / "pyproject.toml"


class TestStaleContractsAreReportedNotRewritten:
    @pytest.mark.parametrize("tty", [True, False])
    @pytest.mark.parametrize("stdin", ["y\n", None])
    def test_files_stay_byte_identical(self, ws, monkeypatch, stdin, tty):
        """Even on a terminal: check:product is read only, not just quiet in CI."""
        from splent_cli.utils import contract_freshness

        monkeypatch.setattr(contract_freshness, "_stdin_is_tty", lambda: tty)
        editable = _stale_feature(ws / "splent_feature_notes", "splent_feature_notes")
        # The product pins auth; the root checkout of auth is another version.
        pinned_root = _stale_feature(ws / "splent_feature_auth", "splent_feature_auth")
        _product(
            ws,
            features=[
                "splent-io/splent_feature_notes",
                "splent-io/splent_feature_auth@v1.0.0",
            ],
        )
        before = {p: p.read_bytes() for p in (editable, pinned_root)}

        result = CliRunner().invoke(check_product, input=stdin)

        assert "Update stale contracts" not in result.output
        assert "Aborted" not in result.output
        assert "contract updated" not in result.output
        assert "splent feature:contract <feature> --write" in result.output
        assert "splent_feature_notes" in result.output
        for path, data in before.items():
            assert path.read_bytes() == data, f"{path} was rewritten"

    def test_the_pinned_feature_is_not_listed_as_stale(self, ws):
        _stale_feature(ws / "splent_feature_auth", "splent_feature_auth")
        _product(ws, features=["splent-io/splent_feature_auth@v1.0.0"])
        result = CliRunner().invoke(check_product)
        assert "stale contracts" not in result.output


class TestMalformedFeaturePyproject:
    def test_a_bad_feature_file_is_a_clean_fail_naming_it(self, ws):
        bad = ws / "splent_feature_bad"
        bad.mkdir()
        (bad / "pyproject.toml").write_text("[tool.splent\nbroken = \n")
        good = ws / "splent_feature_good"
        good.mkdir()
        (good / "pyproject.toml").write_text(
            "[tool.splent.contract.requires]\nenv_vars = ['GOOD_VAR']\n"
        )
        _product(
            ws,
            features=["splent-io/splent_feature_bad", "splent-io/splent_feature_good"],
        )

        result = CliRunner().invoke(check_product)

        assert result.exception is None or isinstance(result.exception, SystemExit)
        assert result.exit_code == 1
        assert str(bad / "pyproject.toml") in result.output
        assert "not valid TOML" in result.output
        # The other feature was still checked.
        assert "GOOD_VAR" in result.output


class TestEnvironmentDefault:
    def test_dev_only_feature_is_checked_when_env_is_unset(self, ws):
        """check:env documents an unset SPLENT_ENV as dev, and so does
        context.resolve_env. check:product used to read only the base list."""
        (ws / "test_app" / "features").mkdir()
        _product(ws, features_dev=["splent-io/splent_feature_mailhog"])
        result = CliRunner().invoke(check_product)
        assert "No features declared" not in result.output
        assert "mailhog" in result.output

    def test_prod_does_not_see_dev_features(self, ws, monkeypatch):
        monkeypatch.setenv("SPLENT_ENV", "prod")
        _product(ws, features_dev=["splent-io/splent_feature_mailhog"])
        result = CliRunner().invoke(check_product)
        assert "No features declared" in result.output
