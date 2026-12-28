"""
Tests for the cache:prune command.
"""

import pytest
from click.testing import CliRunner

from splent_cli.commands.cache.cache_prune import cache_prune


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


def _make_cache(workspace, namespace, name, version=None):
    dir_name = f"{name}@{version}" if version else name
    path = workspace / ".splent_cache" / "features" / namespace / dir_name
    path.mkdir(parents=True, exist_ok=True)
    return path


def _toml_list(items):
    return "\n".join(f'  "{f}",' for f in (items or []))


def _make_product(
    workspace, name, features=None, features_dev=None, features_prod=None
):
    """A product declaring its features where products declare them today."""
    product_dir = workspace / name
    product_dir.mkdir(parents=True, exist_ok=True)
    (product_dir / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\nversion = "1.0.0"\n\n'
        f"[tool.splent]\nfeatures = [\n{_toml_list(features)}\n]\n"
        f"features_dev = [\n{_toml_list(features_dev)}\n]\n"
        f"features_prod = [\n{_toml_list(features_prod)}\n]\n"
    )
    return product_dir


def _make_legacy_product(workspace, name, features=None):
    """The pre-[tool.splent] layout, still read through the legacy fallback."""
    product_dir = workspace / name
    product_dir.mkdir(parents=True, exist_ok=True)
    (product_dir / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\nversion = "1.0.0"\n\n'
        f"[project.optional-dependencies]\nfeatures = [\n{_toml_list(features)}\n]\n"
    )
    return product_dir


# ---------------------------------------------------------------------------
# Empty cache
# ---------------------------------------------------------------------------


class TestEmptyCache:
    def test_empty_cache_shows_info(self, runner, workspace):
        result = runner.invoke(cache_prune, ["--yes"])
        assert result.exit_code == 0
        assert "empty" in result.output.lower()


# ---------------------------------------------------------------------------
# Nothing to prune
# ---------------------------------------------------------------------------


class TestNothingToPrune:
    def test_all_referenced_nothing_pruned(self, runner, workspace):
        _make_cache(workspace, "splent_io", "splent_feature_auth", "v1.0.0")
        _make_product(workspace, "test_app", ["splent_io/splent_feature_auth@v1.0.0"])

        result = runner.invoke(cache_prune, ["--yes"])
        assert result.exit_code == 0
        assert "Nothing to prune" in result.output


# ---------------------------------------------------------------------------
# Orphan pruning
# ---------------------------------------------------------------------------


class TestOrphanPruning:
    def test_prunes_unreferenced_entry_with_yes(self, runner, workspace):
        entry = _make_cache(workspace, "splent_io", "splent_feature_auth", "v1.0.0")

        result = runner.invoke(cache_prune, ["--yes"])
        assert result.exit_code == 0
        assert "Pruned" in result.output
        assert not entry.exists()

    def test_cancel_at_prompt_keeps_entry(self, runner, workspace):
        entry = _make_cache(workspace, "splent_io", "splent_feature_auth", "v1.0.0")

        result = runner.invoke(cache_prune, [], input="n\n")
        assert result.exit_code == 0
        assert "Cancelled" in result.output
        assert entry.exists()

    def test_confirm_at_prompt_prunes(self, runner, workspace):
        entry = _make_cache(workspace, "splent_io", "splent_feature_auth", "v1.0.0")

        result = runner.invoke(cache_prune, [], input="y\n")
        assert result.exit_code == 0
        assert "Pruned" in result.output
        assert not entry.exists()

    def test_shows_orphan_name_before_confirmation(self, runner, workspace):
        _make_cache(workspace, "splent_io", "splent_feature_auth", "v1.0.0")

        result = runner.invoke(cache_prune, [], input="n\n")
        assert "splent_feature_auth" in result.output

    def test_only_orphans_removed_referenced_kept(self, runner, workspace):
        orphan = _make_cache(workspace, "splent_io", "splent_feature_orphan", "v1.0.0")
        referenced = _make_cache(
            workspace, "splent_io", "splent_feature_auth", "v1.0.0"
        )
        _make_product(workspace, "test_app", ["splent_io/splent_feature_auth@v1.0.0"])

        result = runner.invoke(cache_prune, ["--yes"])
        assert result.exit_code == 0
        assert not orphan.exists()
        assert referenced.exists()

    def test_editable_entry_pruned_when_unreferenced(self, runner, workspace):
        entry = _make_cache(workspace, "splent_io", "splent_feature_auth")  # editable

        result = runner.invoke(cache_prune, ["--yes"])
        assert result.exit_code == 0
        assert not entry.exists()


# ---------------------------------------------------------------------------
# Broken symlink cleanup
# ---------------------------------------------------------------------------


class TestBrokenSymlinks:
    def test_broken_symlinks_removed_after_prune(self, runner, workspace):
        _make_cache(workspace, "splent_io", "splent_feature_auth", "v1.0.0")
        features_dir = workspace / "test_app" / "features" / "splent_io"
        features_dir.mkdir(parents=True)
        broken = features_dir / "splent_feature_auth"
        broken.symlink_to(workspace / "nonexistent")

        result = runner.invoke(cache_prune, ["--yes"])
        assert result.exit_code == 0
        assert "symlink" in result.output.lower()

    def test_no_symlinks_message_when_clean(self, runner, workspace):
        _make_cache(workspace, "splent_io", "splent_feature_auth", "v1.0.0")

        result = runner.invoke(cache_prune, ["--yes"])
        assert result.exit_code == 0
        assert "No broken symlinks" in result.output


# ---------------------------------------------------------------------------
# Where the feature lists are read from
# ---------------------------------------------------------------------------


class TestFeatureListsAreRead:
    def test_feature_only_in_features_prod_is_kept(self, runner, workspace):
        entry = _make_cache(workspace, "splent_io", "splent_feature_auth", "v1.0.0")
        _make_product(
            workspace,
            "test_app",
            features_prod=["splent_io/splent_feature_auth@v1.0.0"],
        )

        result = runner.invoke(cache_prune, ["--yes"])
        assert result.exit_code == 0
        assert "Nothing to prune" in result.output
        assert entry.exists()

    def test_feature_only_in_features_dev_is_kept(self, runner, workspace):
        entry = _make_cache(workspace, "splent_io", "splent_feature_debug", "v0.1.0")
        _make_product(
            workspace,
            "test_app",
            features_dev=["splent_io/splent_feature_debug@v0.1.0"],
        )

        result = runner.invoke(cache_prune, ["--yes"])
        assert result.exit_code == 0
        assert entry.exists()

    def test_legacy_layout_is_still_read(self, runner, workspace):
        entry = _make_cache(workspace, "splent_io", "splent_feature_auth", "v1.0.0")
        _make_legacy_product(
            workspace, "test_app", ["splent_io/splent_feature_auth@v1.0.0"]
        )

        result = runner.invoke(cache_prune, ["--yes"])
        assert result.exit_code == 0
        assert entry.exists()

    def test_malformed_pyproject_aborts_prune(self, runner, workspace):
        """An unreadable product could pin anything: prune must stop instead
        of treating every entry it pins as orphaned."""
        entry = _make_cache(workspace, "splent_io", "splent_feature_auth", "v1.0.0")
        broken = workspace / "broken_app"
        broken.mkdir()
        (broken / "pyproject.toml").write_text("[tool.splent\nfeatures = [")

        result = runner.invoke(cache_prune, ["--yes"])
        assert result.exit_code == 1
        assert "broken_app" in result.output + result.stderr
        assert entry.exists()


class TestDryRun:
    def test_it_lists_the_orphans_and_deletes_nothing(self, runner, workspace):
        kept = _make_cache(workspace, "splent_io", "splent_feature_auth", "v1.0.0")
        orphan = _make_cache(workspace, "alice", "splent_feature_auth", "v1.0.0")
        _make_product(workspace, "app", ["splent-io/splent_feature_auth@v1.0.0"])

        result = runner.invoke(cache_prune, ["--dry-run"])

        assert result.exit_code == 0, result.output
        assert "alice/splent_feature_auth@v1.0.0" in result.output
        assert "splent_io/splent_feature_auth" not in result.output
        assert "Nothing deleted" in result.output
        assert kept.is_dir() and orphan.is_dir()

    def test_with_yes_it_still_deletes_nothing(self, runner, workspace):
        orphan = _make_cache(workspace, "alice", "splent_feature_auth", "v1.0.0")
        runner.invoke(cache_prune, ["--dry-run", "--yes"])
        assert orphan.is_dir()
