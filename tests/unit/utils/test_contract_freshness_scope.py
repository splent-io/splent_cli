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
