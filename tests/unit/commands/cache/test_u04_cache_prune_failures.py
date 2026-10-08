"""
cache:prune must never delete what an unreadable product pins, must compare
namespaces, and must survive a failing deletion without leaving the
workspace half cleaned.
"""

import os

import pytest
from click.testing import CliRunner

from splent_cli.commands.cache import cache_prune as prune_mod
from splent_cli.commands.cache.cache_prune import cache_prune


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


def _make_cache(workspace, namespace, name, version=None):
    dir_name = f"{name}@{version}" if version else name
    path = workspace / ".splent_cache" / "features" / namespace / dir_name
    path.mkdir(parents=True, exist_ok=True)
    return path


def _make_product(workspace, name, features):
    product_dir = workspace / name
    product_dir.mkdir(parents=True, exist_ok=True)
    items = "\n".join(f'  "{f}",' for f in features)
    (product_dir / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\nversion = "1.0.0"\n\n'
        f"[tool.splent]\nfeatures = [\n{items}\n]\n"
    )
    return product_dir


def _link_into_product(workspace, product, entry):
    """A product features/ symlink pointing at a cache entry."""
    link_dir = workspace / product / "features" / entry.parent.name
    link_dir.mkdir(parents=True, exist_ok=True)
    link = link_dir / entry.name.split("@")[0]
    link.symlink_to(os.path.relpath(entry, link_dir))
    return link


class TestUnreadablePyprojectAbortsPrune:
    def test_malformed_pyproject_aborts_prune(self, runner, workspace):
        entry = _make_cache(workspace, "splent_io", "splent_feature_auth", "v1.0.0")
        broken = workspace / "broken_app"
        broken.mkdir()
        (broken / "pyproject.toml").write_text("[tool.splent\nfeatures = [")
        link = _link_into_product(workspace, "broken_app", entry)

        result = runner.invoke(cache_prune, ["--yes"])

        assert result.exit_code == 1
        assert "broken_app" in result.output + result.stderr
        assert "Nothing was deleted" in result.output + result.stderr
        assert entry.exists()
        assert link.is_symlink() and link.exists()
        assert "Pruned" not in result.output

    def test_names_every_unreadable_directory(self, runner, workspace):
        _make_cache(workspace, "splent_io", "splent_feature_auth", "v1.0.0")
        for name in ("app_a", "app_b"):
            d = workspace / name
            d.mkdir()
            (d / "pyproject.toml").write_text("not = [valid")

        result = runner.invoke(cache_prune, ["--yes"])
        out = result.output + result.stderr
        assert result.exit_code == 1
        assert "app_a" in out and "app_b" in out

    def test_directory_without_pyproject_is_ignored(self, runner, workspace):
        entry = _make_cache(workspace, "splent_io", "splent_feature_auth", "v1.0.0")
        (workspace / "notes").mkdir()

        result = runner.invoke(cache_prune, ["--yes"])
        assert result.exit_code == 0
        assert not entry.exists()


class TestNamespaceAwarePrune:
    def test_same_name_in_other_namespace_is_pruned(self, runner, workspace):
        official = _make_cache(workspace, "splent_io", "splent_feature_auth", "v1.0.0")
        fork = _make_cache(workspace, "alice", "splent_feature_auth", "v1.0.0")
        _make_product(workspace, "test_app", ["splent-io/splent_feature_auth@v1.0.0"])

        result = runner.invoke(cache_prune, ["--yes"])
        assert result.exit_code == 0
        assert official.exists()
        assert not fork.exists()

    def test_bare_reference_keeps_default_namespace_entry(self, runner, workspace):
        official = _make_cache(workspace, "splent_io", "splent_feature_auth", "v1.0.0")
        _make_product(workspace, "test_app", ["splent_feature_auth@v1.0.0"])

        result = runner.invoke(cache_prune, ["--yes"])
        assert result.exit_code == 0
        assert "Nothing to prune" in result.output
        assert official.exists()


class TestDeletionFailures:
    def test_readonly_orphan_is_pruned(self, runner, workspace):
        entry = _make_cache(workspace, "splent_io", "splent_feature_auth", "v1.0.0")
        sub = entry / "src"
        sub.mkdir()
        (sub / "a.py").write_text("x")
        os.chmod(sub / "a.py", 0o444)
        os.chmod(sub, 0o555)

        result = runner.invoke(cache_prune, ["--yes"])
        assert result.exit_code == 0, result.output + result.stderr
        assert not entry.exists()

    def test_failure_is_reported_others_removed_symlinks_cleaned(
        self, runner, workspace, monkeypatch
    ):
        bad = _make_cache(workspace, "splent_io", "splent_feature_a", "v1.0.0")
        good = _make_cache(workspace, "splent_io", "splent_feature_b", "v1.0.0")
        dangling_dir = workspace / "test_app" / "features" / "splent_io"
        dangling_dir.mkdir(parents=True)
        dangling = dangling_dir / "splent_feature_gone"
        dangling.symlink_to(workspace / "nonexistent")

        real = prune_mod.rmtree_force

        def flaky(path):
            if os.path.basename(str(path)) == bad.name:
                raise PermissionError(13, "Permission denied", str(path))
            real(path)

        monkeypatch.setattr(prune_mod, "rmtree_force", flaky)

        result = runner.invoke(cache_prune, ["--yes"])
        out = result.output + result.stderr

        assert result.exit_code == 1
        assert "splent_feature_a@v1.0.0" in out
        assert "Permission denied" in out
        assert bad.exists()
        assert not good.exists()
        assert not os.path.lexists(dangling)
        assert "Traceback" not in out
