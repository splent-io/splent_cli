"""
Regression tests for the cache report commands (cache:versions,
cache:status and cache:outdated): input validation, namespace-aware
comparison, deterministic "latest" and semver ordering of listings.
"""

import pytest
from click.testing import CliRunner

from splent_cli.commands.cache.cache_outdated import _latest, cache_outdated
from splent_cli.commands.cache.cache_status import cache_status
from splent_cli.commands.cache.cache_versions import cache_versions, sort_versions


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


def _snapshot(workspace, namespace, dir_name):
    path = workspace / ".splent_cache" / "features" / namespace / dir_name
    path.mkdir(parents=True, exist_ok=True)
    return path


def _product(workspace, name, features):
    product = workspace / name
    product.mkdir()
    entries = ", ".join(f'"{f}"' for f in features)
    (product / "pyproject.toml").write_text(f"[tool.splent]\nfeatures = [{entries}]\n")
    return product


def _root_feature(workspace, namespace, name, *, pyproject=True, package=True):
    root = workspace / name
    root.mkdir()
    if pyproject:
        (root / "pyproject.toml").write_text(
            f'[project]\nname = "{name}"\n\n[tool.splent.contract]\n'
        )
    if package:
        (root / "src" / namespace / name).mkdir(parents=True)
    return root


# ---------------------------------------------------------------------------
# P01-11: a pinned reference is never reported as an editable copy
# ---------------------------------------------------------------------------


class TestVersionsRefWithVersion:
    def test_versioned_ref_is_not_reported_as_editable(self, runner, workspace):
        _snapshot(workspace, "splent_io", "splent_feature_auth@v1.0.0")
        result = runner.invoke(cache_versions, ["splent_io/splent_feature_auth@v1.0.0"])
        assert result.exit_code == 0
        assert "editable" not in result.output
        assert "@v1.0.0" in result.output
        assert "Cache entries for splent_io/splent_feature_auth:" in result.output

    def test_version_suffix_is_announced_as_ignored(self, runner, workspace):
        _snapshot(workspace, "splent_io", "splent_feature_auth@v1.0.0")
        result = runner.invoke(cache_versions, ["splent_io/splent_feature_auth@v1.0.0"])
        assert "Ignoring '@v1.0.0'" in result.output

    def test_bare_at_sign_prints_no_ignore_note(self, runner, workspace):
        _snapshot(workspace, "splent_io", "splent_feature_auth@v1.0.0")
        result = runner.invoke(cache_versions, ["splent_io/splent_feature_auth@"])
        assert result.exit_code == 0
        assert "Ignoring" not in result.output
        assert "@v1.0.0" in result.output

    def test_help_example_uses_full_feature_name(self, runner):
        result = runner.invoke(cache_versions, ["--help"])
        assert "splent_io/splent_feature_auth" in result.output
        assert "splent_io/auth\n" not in result.output


# ---------------------------------------------------------------------------
# P01-20: empty or path-like names are refused
# ---------------------------------------------------------------------------


class TestVersionsRejectsPathLikeNames:
    @pytest.mark.parametrize(
        "ref",
        [
            "splent_io/",
            "/splent_feature_auth",
            "splent_io/@v1.0.0",
            "splent_io/a/b",
            "splent_io/..",
            "splent_io/../x",
            "splent_io/a\\b",
            "..\\x/feat",
            "splent_io/.",
            "./splent_feature_auth",
        ],
    )
    def test_rejects_empty_or_path_like_name(self, runner, workspace, ref):
        (workspace / ".splent_cache" / "features" / "splent_io").mkdir(parents=True)
        result = runner.invoke(cache_versions, [ref])
        assert result.exit_code == 1
        assert "namespace/feature_name" in result.output
        assert "editable" not in result.output


# ---------------------------------------------------------------------------
# P01-19: listings follow semver order
# ---------------------------------------------------------------------------


class TestSortVersions:
    def test_semver_order_with_unparseable_last(self):
        assert sort_versions(["v1.10.0", "nightly", "v1.2.0", "v10.0.0", "v2.0.0"]) == [
            "v1.2.0",
            "v1.10.0",
            "v2.0.0",
            "v10.0.0",
            "nightly",
        ]

    def test_sentinels_are_placed_around_versions(self):
        assert sort_versions(["workspace", "v1.10.0", None, "v1.2.0"]) == [
            None,
            "v1.2.0",
            "v1.10.0",
            "workspace",
        ]

    def test_versions_listing_in_semver_order(self, runner, workspace):
        _snapshot(workspace, "splent_io", "splent_feature_auth@v1.10.0")
        _snapshot(workspace, "splent_io", "splent_feature_auth@v1.2.0")
        result = runner.invoke(cache_versions, ["splent_io/splent_feature_auth"])
        assert result.exit_code == 0
        assert result.output.index("@v1.2.0") < result.output.index("@v1.10.0")

    def test_status_listing_in_semver_order(self, runner, workspace):
        _snapshot(workspace, "splent_io", "splent_feature_auth@v1.10.0")
        _snapshot(workspace, "splent_io", "splent_feature_auth@v1.2.0")
        result = runner.invoke(cache_status, [])
        assert result.exit_code == 0
        assert result.output.index("@v1.2.0") < result.output.index("@v1.10.0")

    def test_outdated_also_cached_in_semver_order(self, runner, workspace):
        for v in ("v1.10.0", "v1.2.0", "v1.9.0", "v2.0.0"):
            _snapshot(workspace, "splent_io", f"splent_feature_auth@{v}")
        _product(workspace, "app", ["splent_io/splent_feature_auth@v1.2.0"])
        result = runner.invoke(cache_outdated, [])
        assert result.exit_code == 0
        assert "also cached: v1.2.0, v1.9.0, v1.10.0" in result.output


# ---------------------------------------------------------------------------
# P01-18: _latest does not depend on the order of its input
# ---------------------------------------------------------------------------


class TestLatestIsDeterministic:
    def test_non_semver_choice_is_order_independent(self):
        assert _latest(["foo", "bar"]) == _latest(["bar", "foo"])

    def test_valid_still_beats_invalid_in_any_order(self):
        assert _latest(["v1.0.0", "zzz"]) == "v1.0.0"
        assert _latest(["zzz", "v1.0.0"]) == "v1.0.0"


# ---------------------------------------------------------------------------
# P01-05 + P01-17: cache:outdated end to end
# ---------------------------------------------------------------------------


class TestCacheOutdatedCommand:
    def test_reports_older_version_with_namespace(self, runner, workspace):
        _snapshot(workspace, "splent_io", "splent_feature_auth@v1.0.0")
        _snapshot(workspace, "splent_io", "splent_feature_auth@v1.2.0")
        _product(workspace, "app", ["splent_io/splent_feature_auth@v1.0.0"])
        result = runner.invoke(cache_outdated, [])
        assert result.exit_code == 0
        assert "Outdated features (1):" in result.output
        assert "app  splent_io/splent_feature_auth  v1.0.0 → v1.2.0" in result.output
        assert "also cached: v1.0.0" in result.output

    def test_editable_entry_is_marked(self, runner, workspace):
        _snapshot(workspace, "splent_io", "splent_feature_auth@v1.0.0")
        _product(workspace, "app", ["splent_io/splent_feature_auth"])
        result = runner.invoke(cache_outdated, [])
        assert result.exit_code == 0
        assert "(editable) → v1.0.0" in result.output

    def test_all_latest(self, runner, workspace):
        _snapshot(workspace, "splent_io", "splent_feature_auth@v1.2.0")
        _product(workspace, "app", ["splent_io/splent_feature_auth@v1.2.0"])
        result = runner.invoke(cache_outdated, [])
        assert result.exit_code == 0
        assert "All products are on the latest cached version." in result.output

    def test_no_snapshots(self, runner, workspace):
        _product(workspace, "app", ["splent_io/splent_feature_auth@v1.2.0"])
        result = runner.invoke(cache_outdated, [])
        assert result.exit_code == 0
        assert "No versioned snapshots in cache." in result.output

    def test_no_products(self, runner, workspace):
        _snapshot(workspace, "splent_io", "splent_feature_auth@v1.2.0")
        result = runner.invoke(cache_outdated, [])
        assert result.exit_code == 0
        assert "No products with declared features found." in result.output

    def test_other_namespace_snapshots_are_ignored(self, runner, workspace):
        _snapshot(workspace, "splent_io", "splent_feature_auth@v2.0.0")
        _snapshot(workspace, "alice", "splent_feature_auth@v1.0.0")
        _product(workspace, "app", ["alice/splent_feature_auth@v1.0.0"])
        result = runner.invoke(cache_outdated, [])
        assert result.exit_code == 0
        assert "v2.0.0" not in result.output
        assert "All products are on the latest cached version." in result.output

    def test_dashed_namespace_matches_cache_dir(self, runner, workspace):
        _snapshot(workspace, "splent_io", "splent_feature_auth@v1.2.0")
        _product(workspace, "app", ["splent-io/splent_feature_auth@v1.0.0"])
        result = runner.invoke(cache_outdated, [])
        assert "splent_io/splent_feature_auth  v1.0.0 → v1.2.0" in result.output

    def test_non_semver_equality_fallback(self, runner, workspace):
        _snapshot(workspace, "splent_io", "splent_feature_auth@nightly")
        _product(workspace, "same", ["splent_io/splent_feature_auth@nightly"])
        _product(workspace, "other", ["splent_io/splent_feature_auth@weekly"])
        result = runner.invoke(cache_outdated, [])
        assert result.exit_code == 0
        assert "Outdated features (1):" in result.output
        assert "other  splent_io/splent_feature_auth  weekly → nightly" in result.output
        assert "same  " not in result.output

    def test_non_semver_latest_is_stable(self, runner, workspace):
        _snapshot(workspace, "splent_io", "splent_feature_auth@bar")
        _snapshot(workspace, "splent_io", "splent_feature_auth@foo")
        _product(workspace, "app", ["splent_io/splent_feature_auth@foo"])
        result = runner.invoke(cache_outdated, [])
        assert result.exit_code == 0
        assert "All products are on the latest cached version." in result.output


# ---------------------------------------------------------------------------
# P01-12: cache:status lists editable features at the workspace root
# ---------------------------------------------------------------------------


class TestStatusWorkspaceRootFeatures:
    def test_root_feature_listed_with_pinned_sibling(self, runner, workspace):
        _snapshot(workspace, "splent_io", "splent_feature_profile@v1.2.7")
        _root_feature(workspace, "splent_io", "splent_feature_profile")
        result = runner.invoke(cache_status, [])
        assert result.exit_code == 0
        assert "1 feature(s), 2 total entries" in result.output
        assert "splent_io/splent_feature_profile" in result.output
        assert "├── @v1.2.7 (pinned)" in result.output
        assert "└── editable (workspace root)" in result.output

    def test_legacy_editable_cache_copy_label(self, runner, workspace):
        _snapshot(workspace, "splent_io", "splent_feature_notes")
        result = runner.invoke(cache_status, [])
        assert "editable (cache)" in result.output
        assert "(pinned)" not in result.output

    def test_dir_without_pyproject_is_ignored(self, runner, workspace):
        _root_feature(workspace, "splent_io", "splent_feature_a", pyproject=False)
        result = runner.invoke(cache_status, [])
        assert "empty" in result.output.lower()

    def test_dir_without_package_layout_is_ignored(self, runner, workspace):
        _root_feature(workspace, "splent_io", "splent_feature_a", package=False)
        result = runner.invoke(cache_status, [])
        assert "empty" in result.output.lower()

    def test_a_folder_without_a_contract_is_not_a_feature(self, runner, workspace):
        """What a folder is comes from its pyproject, never from its name."""
        root = _root_feature(workspace, "splent_io", "splent_feature_looks_like_one")
        (root / "pyproject.toml").write_text('[project]\nname = "x"\n')
        result = runner.invoke(cache_status, [])
        assert "empty" in result.output.lower()

    def test_a_feature_in_a_folder_of_any_name_is_found(self, runner, workspace):
        root = _root_feature(workspace, "acme", "ofelia")
        root.rename(workspace / "OFELIA")
        result = runner.invoke(cache_status, [])
        assert "acme/ofelia" in result.output

    def test_namespace_read_from_package_layout(self, runner, workspace):
        _root_feature(workspace, "alice", "splent_feature_blog")
        result = runner.invoke(cache_status, [])
        assert "alice/splent_feature_blog" in result.output
        assert "editable (workspace root)" in result.output
