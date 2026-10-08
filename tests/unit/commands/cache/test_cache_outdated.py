"""Tests for pure helper functions in cache_outdated.py."""

from splent_cli.commands.cache.cache_outdated import (
    _get_cache_versions,
    _get_product_features,
    _latest,
)


class TestGetCacheVersions:
    def test_finds_versioned_entries(self, tmp_path):
        ns = tmp_path / "splent_io"
        (ns / "auth@v1.0.0").mkdir(parents=True)
        (ns / "auth@v1.1.0").mkdir(parents=True)
        result = _get_cache_versions(tmp_path)
        assert "v1.0.0" in result[("splent_io", "auth")]
        assert "v1.1.0" in result[("splent_io", "auth")]

    def test_groups_multiple_features(self, tmp_path):
        ns = tmp_path / "splent_io"
        (ns / "auth@v1.0.0").mkdir(parents=True)
        (ns / "profile@v2.0.0").mkdir(parents=True)
        result = _get_cache_versions(tmp_path)
        assert ("splent_io", "auth") in result
        assert ("splent_io", "profile") in result

    def test_ignores_unversioned_entries(self, tmp_path):
        ns = tmp_path / "splent_io"
        (ns / "auth").mkdir(parents=True)
        result = _get_cache_versions(tmp_path)
        assert ("splent_io", "auth") not in result

    def test_empty_when_cache_missing(self, tmp_path):
        result = _get_cache_versions(tmp_path / "nonexistent")
        assert dict(result) == {}

    def test_keeps_namespaces_apart(self, tmp_path):
        (tmp_path / "splent_io" / "auth@v2.0.0").mkdir(parents=True)
        (tmp_path / "alice" / "auth@v1.0.0").mkdir(parents=True)
        result = _get_cache_versions(tmp_path)
        assert result[("splent_io", "auth")] == ["v2.0.0"]
        assert result[("alice", "auth")] == ["v1.0.0"]

    def test_empty_when_namespace_dir_is_empty(self, tmp_path):
        (tmp_path / "splent_io").mkdir()
        result = _get_cache_versions(tmp_path)
        assert dict(result) == {}


class TestLatest:
    def test_picks_highest_semver(self):
        assert _latest(["v1.0.0", "v1.2.0", "v1.1.0"]) == "v1.2.0"

    def test_handles_v_prefix(self):
        assert _latest(["v2.0.0", "v1.9.9"]) == "v2.0.0"

    def test_single_version(self):
        assert _latest(["v1.0.0"]) == "v1.0.0"

    def test_patch_version_ordering(self):
        assert _latest(["v1.0.1", "v1.0.9", "v1.0.2"]) == "v1.0.9"

    def test_major_version_wins(self):
        assert _latest(["v1.9.9", "v2.0.0"]) == "v2.0.0"

    def test_invalid_version_loses_to_valid(self):
        result = _latest(["not-semver", "v1.0.0"])
        assert result == "v1.0.0"


class TestGetProductFeatures:
    def _make_product(
        self, tmp_path, name, features_list, features_dev=(), features_prod=()
    ):
        """A product declaring its features where products declare them today."""
        product = tmp_path / name
        product.mkdir()

        def _entries(items):
            return ", ".join(f'"{f}"' for f in items)

        (product / "pyproject.toml").write_text(
            f"[tool.splent]\nfeatures = [{_entries(features_list)}]\n"
            f"features_dev = [{_entries(features_dev)}]\n"
            f"features_prod = [{_entries(features_prod)}]\n"
        )
        return product

    def test_reads_every_environment_list(self, tmp_path):
        self._make_product(
            tmp_path,
            "myapp",
            ["ns/feat_a@v1.0.0"],
            features_dev=["ns/feat_dev"],
            features_prod=["ns/feat_prod@v2.0.0"],
        )
        result = _get_product_features(tmp_path)
        assert result["myapp"] == {
            ("ns", "feat_a"): "v1.0.0",
            ("ns", "feat_dev"): None,
            ("ns", "feat_prod"): "v2.0.0",
        }

    def test_reads_legacy_layout(self, tmp_path):
        product = tmp_path / "legacy"
        product.mkdir()
        (product / "pyproject.toml").write_text(
            '[project.optional-dependencies]\nfeatures = ["ns/feat_a@v1.0.0"]\n'
        )
        result = _get_product_features(tmp_path)
        assert result["legacy"][("ns", "feat_a")] == "v1.0.0"

    def test_skips_malformed_pyproject(self, tmp_path):
        broken = tmp_path / "broken"
        broken.mkdir()
        (broken / "pyproject.toml").write_text("[tool.splent\nfeatures = [")
        result = _get_product_features(tmp_path)
        assert "broken" not in result

    def test_parses_versioned_features(self, tmp_path):
        self._make_product(tmp_path, "myapp", ["ns/feat_a@v1.0.0"])
        result = _get_product_features(tmp_path)
        assert "myapp" in result
        assert result["myapp"][("ns", "feat_a")] == "v1.0.0"

    def test_parses_editable_features(self, tmp_path):
        self._make_product(tmp_path, "myapp", ["ns/feat_b"])
        result = _get_product_features(tmp_path)
        assert result["myapp"][("ns", "feat_b")] is None

    def test_keys_by_normalised_namespace(self, tmp_path):
        self._make_product(tmp_path, "myapp", ["splent-io/auth@v2.0.0"])
        result = _get_product_features(tmp_path)
        assert result["myapp"] == {("splent_io", "auth"): "v2.0.0"}

    def test_skips_dirs_without_pyproject(self, tmp_path):
        (tmp_path / "empty_app").mkdir()
        result = _get_product_features(tmp_path)
        assert "empty_app" not in result

    def test_skips_hidden_dirs(self, tmp_path):
        hidden = tmp_path / ".hidden"
        hidden.mkdir()
        (hidden / "pyproject.toml").write_text(
            '[tool.splent]\nfeatures = ["ns/feat"]\n'
        )
        result = _get_product_features(tmp_path)
        assert ".hidden" not in result

    def test_skips_product_with_no_features_section(self, tmp_path):
        product = tmp_path / "myapp"
        product.mkdir()
        (product / "pyproject.toml").write_text('[project]\nname = "myapp"\n')
        result = _get_product_features(tmp_path)
        assert "myapp" not in result
