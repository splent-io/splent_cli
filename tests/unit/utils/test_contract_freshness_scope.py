"""What counts as a change to a feature's contract.

The freshness check compares pyproject.toml with the source. Found by walking
Tutorial 8: ``feature:contract --write`` followed by ``db:migrate`` left a
contract that feature:xray called stale at once, because the new migration file
was newer than pyproject.toml. Migrations and tests never change a contract.
"""

import os

from click.testing import CliRunner

from splent_cli.commands.feature import feature_contract as fc
from splent_cli.utils.contract_freshness import is_contract_stale, mark_contract_fresh

OLD = 1_000_000.0
NEW = 2_000_000.0


def _feature(root):
    pkg = root / "src" / "splent_io" / "splent_feature_x"
    pkg.mkdir(parents=True)
    (pkg / "models.py").write_text("x = 1\n")
    (root / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    os.utime(pkg / "models.py", (OLD, OLD))
    os.utime(root / "pyproject.toml", (NEW, NEW))
    return pkg


def _newer(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("y = 2\n")
    os.utime(path, (NEW + 10, NEW + 10))


class TestWhatMakesAContractStale:
    def test_a_fresh_contract_is_not_stale(self, tmp_path):
        _feature(tmp_path)
        assert is_contract_stale(str(tmp_path)) is False

    def test_a_newer_source_file_makes_it_stale(self, tmp_path):
        pkg = _feature(tmp_path)
        _newer(pkg / "routes.py")
        assert is_contract_stale(str(tmp_path)) is True

    def test_a_new_migration_does_not(self, tmp_path):
        pkg = _feature(tmp_path)
        _newer(pkg / "migrations" / "versions" / "abc123_x.py")
        assert is_contract_stale(str(tmp_path)) is False

    def test_a_new_test_does_not(self, tmp_path):
        pkg = _feature(tmp_path)
        _newer(pkg / "tests" / "unit" / "test_services.py")
        assert is_contract_stale(str(tmp_path)) is False

    def test_a_workspace_under_a_directory_called_tests_is_still_scanned(
        self, tmp_path
    ):
        """The old check skipped any path containing "/tests", so a feature
        living under such a directory was never reported stale."""
        root = tmp_path / "tests" / "feature"
        pkg = _feature(root)
        _newer(pkg / "routes.py")
        assert is_contract_stale(str(root)) is True


class TestMarkContractFresh:
    def test_it_clears_staleness(self, tmp_path):
        pkg = _feature(tmp_path)
        _newer(pkg / "routes.py")
        mark_contract_fresh(str(tmp_path))
        assert is_contract_stale(str(tmp_path)) is False

    def test_a_missing_pyproject_is_ignored(self, tmp_path):
        mark_contract_fresh(str(tmp_path / "nowhere"))


class TestFeatureContractWriteWhenUpToDate:
    """``--write`` on a contract that is already current records the check,
    so feature:xray does not offer to refresh it right after."""

    def _run(self, feat, monkeypatch, args):
        pkg = _feature(feat)
        _newer(pkg / "hooks.py")
        monkeypatch.setattr(
            fc, "_resolve_feature", lambda ref, ws: (feat, "splent_io", "x")
        )
        monkeypatch.setattr(
            fc,
            "infer_contract",
            lambda *a, **k: {"requires_features": [], "routes": []},
        )
        monkeypatch.setattr(fc, "_read_current_contract", lambda p: {})
        monkeypatch.setattr(fc, "_print_contract", lambda *a: None)
        monkeypatch.setattr(fc, "_print_diff", lambda current, inferred: False)
        monkeypatch.setattr(fc, "_check_declared_config", lambda *a: None)
        result = CliRunner().invoke(fc.feature_contract, args)
        assert result.exit_code == 0, result.output
        assert "already up to date" in result.output

    def test_write_marks_it_fresh(self, product_workspace, monkeypatch):
        feat = product_workspace / "splent_feature_x"
        self._run(feat, monkeypatch, ["x", "--write"])
        assert is_contract_stale(str(feat)) is False

    def test_a_dry_run_changes_nothing(self, product_workspace, monkeypatch):
        feat = product_workspace / "splent_feature_x"
        self._run(feat, monkeypatch, ["x"])
        assert is_contract_stale(str(feat)) is True


# ---------------------------------------------------------------------------
# check_and_refresh_contracts: which entries it looks at and when it prompts
# ---------------------------------------------------------------------------


class TestCheckAndRefreshScope:
    """A pinned entry is served from its snapshot, never from the editable
    checkout at the workspace root, so that checkout is none of its business.
    And without a terminal there is nobody to answer the prompt: click.confirm
    aborted, and doctor showed a blank 'Unexpected error'."""

    def _stale(self, ws, name):
        feat = ws / name
        pkg = _feature(feat)
        _newer(pkg / "routes.py")
        return feat / "pyproject.toml"

    def _invoke(self, ws, entries, monkeypatch, *, input=None, **kwargs):
        import click

        from splent_cli.utils import contract_freshness as cf

        updated = []
        monkeypatch.setattr(
            fc,
            "update_contract",
            lambda feature_dir, ns, name: updated.append(name),
        )

        @click.command()
        def probe():
            result = cf.check_and_refresh_contracts(str(ws), entries, **kwargs)
            click.echo(f"RESULT={result}")

        res = CliRunner().invoke(probe, input=input)
        assert res.exit_code == 0, res.output
        return res, updated

    def test_a_pinned_entry_never_reaches_the_workspace_checkout(
        self, tmp_path, monkeypatch
    ):
        pyproject = self._stale(tmp_path, "splent_feature_x")
        before = pyproject.read_bytes()
        res, updated = self._invoke(
            tmp_path,
            ["splent-io/splent_feature_x@v1.0.0"],
            monkeypatch,
            input="y\n",
            interactive=True,
        )
        assert updated == []
        assert "stale" not in res.output
        assert "Update stale contracts" not in res.output
        assert pyproject.read_bytes() == before

    def test_an_editable_entry_is_still_reported(self, tmp_path, monkeypatch):
        pyproject = self._stale(tmp_path, "splent_feature_x")
        before = pyproject.read_bytes()
        res, updated = self._invoke(
            tmp_path,
            ["splent-io/splent_feature_x"],
            monkeypatch,
            input="y\n",
            interactive=False,
        )
        assert "splent_feature_x" in res.output
        assert "splent feature:contract <feature> --write" in res.output
        assert "Update stale contracts" not in res.output
        assert updated == []
        assert pyproject.read_bytes() == before

    def test_without_a_terminal_the_default_does_not_prompt(
        self, tmp_path, monkeypatch
    ):
        from splent_cli.utils import contract_freshness as cf

        monkeypatch.setattr(cf, "_stdin_is_tty", lambda: False)
        pyproject = self._stale(tmp_path, "splent_feature_x")
        before = pyproject.read_bytes()
        res, updated = self._invoke(
            tmp_path, ["splent-io/splent_feature_x"], monkeypatch, input=None
        )
        assert "Aborted" not in res.output
        assert "Update stale contracts" not in res.output
        assert "splent feature:contract <feature> --write" in res.output
        assert updated == []
        assert pyproject.read_bytes() == before

    def test_on_a_terminal_the_default_still_offers_the_refresh(
        self, tmp_path, monkeypatch
    ):
        """feature:xray and product:diagram rely on the prompt when run by hand."""
        from splent_cli.utils import contract_freshness as cf

        monkeypatch.setattr(cf, "_stdin_is_tty", lambda: True)
        self._stale(tmp_path, "splent_feature_x")
        res, updated = self._invoke(
            tmp_path, ["splent-io/splent_feature_x"], monkeypatch, input="y\n"
        )
        assert "Update stale contracts now?" in res.output
        assert updated == ["splent_feature_x"]
