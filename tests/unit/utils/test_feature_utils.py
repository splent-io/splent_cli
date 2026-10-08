"""
Tests for splent_cli.utils.feature_utils

This module is a shim — it re-exports from splent_framework and adds one
CLI-specific helper: get_normalize_feature_name_in_splent_format().
"""

from splent_cli.utils.feature_utils import (
    get_normalize_feature_name_in_splent_format,
    read_all_feature_entries,
    workspace_feature_entries,
)


class TestNormalizeFeatureName:
    def test_adds_prefix_when_missing(self):
        assert (
            get_normalize_feature_name_in_splent_format("auth") == "splent_feature_auth"
        )

    def test_no_double_prefix(self):
        assert (
            get_normalize_feature_name_in_splent_format("splent_feature_auth")
            == "splent_feature_auth"
        )

    def test_preserves_full_name(self):
        assert (
            get_normalize_feature_name_in_splent_format("splent_feature_profile")
            == "splent_feature_profile"
        )

    def test_bare_name_with_underscores(self):
        assert (
            get_normalize_feature_name_in_splent_format("my_feature")
            == "splent_feature_my_feature"
        )


class TestReadAllFeatureEntries:
    def test_merges_the_three_lists_in_order(self):
        data = {
            "tool": {
                "splent": {
                    "features": ["ns/a@v1", "ns/b"],
                    "features_dev": ["ns/c", "ns/a@v1"],
                    "features_prod": ["ns/d@v2"],
                }
            }
        }
        assert read_all_feature_entries(data) == ["ns/a@v1", "ns/b", "ns/c", "ns/d@v2"]

    def test_legacy_optional_dependencies_fallback(self):
        data = {"project": {"optional-dependencies": {"features": ["ns/a@v1"]}}}
        assert read_all_feature_entries(data) == ["ns/a@v1"]

    def test_tool_splent_wins_over_legacy(self):
        data = {
            "project": {"optional-dependencies": {"features": ["ns/old"]}},
            "tool": {"splent": {"features": ["ns/new"]}},
        }
        assert read_all_feature_entries(data) == ["ns/new"]

    def test_nothing_declared(self):
        assert read_all_feature_entries({}) == []
        assert read_all_feature_entries({"tool": {"splent": {"features": "x"}}}) == []


class TestWorkspaceFeatureEntries:
    def _product(self, root, name, body):
        d = root / name
        d.mkdir()
        (d / "pyproject.toml").write_text(body)

    def test_keys_products_by_directory_name(self, tmp_path):
        self._product(tmp_path, "app_a", '[tool.splent]\nfeatures = ["ns/x@v1"]\n')
        self._product(
            tmp_path,
            "app_b",
            '[tool.splent]\nfeatures = []\nfeatures_prod = ["ns/y"]\n',
        )
        assert workspace_feature_entries(tmp_path) == {
            "app_a": ["ns/x@v1"],
            "app_b": ["ns/y"],
        }

    def test_skips_hidden_dirs_files_and_dirs_without_pyproject(self, tmp_path):
        self._product(tmp_path, ".splent_cache", '[tool.splent]\nfeatures = ["ns/x"]\n')
        (tmp_path / "loose.toml").write_text("")
        (tmp_path / "no_pyproject").mkdir()
        assert workspace_feature_entries(tmp_path) == {}

    def test_skips_products_without_features_and_malformed_toml(self, tmp_path):
        self._product(tmp_path, "splent_cli", '[project]\nname = "splent_cli"\n')
        self._product(tmp_path, "broken", "[tool.splent\nfeatures = [")
        self._product(tmp_path, "app", '[tool.splent]\nfeatures = ["ns/x"]\n')
        assert workspace_feature_entries(tmp_path) == {"app": ["ns/x"]}

    def test_missing_workspace_is_empty(self, tmp_path):
        assert workspace_feature_entries(tmp_path / "nowhere") == {}
