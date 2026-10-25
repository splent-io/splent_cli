"""Tests for the version command and its pure helpers."""

import json
import re

import pytest
from click.testing import CliRunner

from splent_cli.commands import version as version_mod
from splent_cli.commands.version import (
    _feature_location,
    _fingerprint,
    _parse_feature_ref,
    version,
)


def _write_product(ws, features, name="test_app", ver="1.0.0"):
    items = ", ".join(f'"{f}"' for f in features)
    (ws / name / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\nversion = "{ver}"\n'
        f"[tool.splent]\nfeatures = [{items}]\n"
    )


def _write_pkg(ws, pkg, ver):
    (ws / pkg).mkdir(exist_ok=True)
    (ws / pkg / "pyproject.toml").write_text(
        f'[project]\nname = "{pkg}"\nversion = "{ver}"\n'
    )


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


# ---------------------------------------------------------------------------
# _fingerprint
# ---------------------------------------------------------------------------


class TestFingerprint:
    def test_returns_8_char_hex(self):
        result = _fingerprint(["a", "b", "c"])
        assert len(result) == 8
        assert all(c in "0123456789abcdef" for c in result)

    def test_same_inputs_same_output(self):
        assert _fingerprint(["x", "y"]) == _fingerprint(["x", "y"])

    def test_different_inputs_different_output(self):
        assert _fingerprint(["a"]) != _fingerprint(["b"])

    def test_order_matters(self):
        assert _fingerprint(["a", "b"]) != _fingerprint(["b", "a"])

    def test_empty_list(self):
        result = _fingerprint([])
        assert len(result) == 8


# ---------------------------------------------------------------------------
# _parse_feature_ref
# ---------------------------------------------------------------------------


class TestParseFeatureRef:
    def test_namespaced_versioned(self):
        name, ver = _parse_feature_ref("splent_io/auth@v1.2.3")
        assert name == "auth"
        assert ver == "v1.2.3"

    def test_namespaced_no_version(self):
        name, ver = _parse_feature_ref("splent_io/auth")
        assert name == "auth"
        assert ver is None

    def test_no_namespace_versioned(self):
        name, ver = _parse_feature_ref("auth@v2.0.0")
        assert name == "auth"
        assert ver == "v2.0.0"

    def test_no_namespace_no_version(self):
        name, ver = _parse_feature_ref("auth")
        assert name == "auth"
        assert ver is None


# ---------------------------------------------------------------------------
# _feature_location
# ---------------------------------------------------------------------------


class TestFeatureLocation:
    def test_returns_cache_when_versioned_dir_exists(self, tmp_path):
        cache_dir = (
            tmp_path / ".splent_cache" / "features" / "splent_io" / "auth@v1.0.0"
        )
        cache_dir.mkdir(parents=True)
        result = _feature_location(str(tmp_path), "splent_io/auth@v1.0.0")
        assert result == "cache"

    def test_returns_missing_when_versioned_dir_absent(self, tmp_path):
        result = _feature_location(str(tmp_path), "splent_io/auth@v1.0.0")
        assert result == "missing"

    def test_returns_workspace_when_editable_at_root(self, tmp_path):
        (tmp_path / "auth").mkdir()
        result = _feature_location(str(tmp_path), "splent_io/auth")
        assert result == "workspace"

    def test_returns_cache_when_editable_in_cache(self, tmp_path):
        cache_dir = tmp_path / ".splent_cache" / "features" / "splent_io" / "auth"
        cache_dir.mkdir(parents=True)
        result = _feature_location(str(tmp_path), "splent_io/auth")
        assert result == "cache"

    def test_returns_missing_when_editable_not_found(self, tmp_path):
        result = _feature_location(str(tmp_path), "splent_io/auth")
        assert result == "missing"

    def test_handles_dashed_namespace(self, tmp_path):
        cache_dir = (
            tmp_path / ".splent_cache" / "features" / "splent_io" / "auth@v1.0.0"
        )
        cache_dir.mkdir(parents=True)
        result = _feature_location(str(tmp_path), "splent-io/auth@v1.0.0")
        assert result == "cache"

    def test_no_namespace_defaults_to_splent_io(self, tmp_path):
        cache_dir = (
            tmp_path / ".splent_cache" / "features" / "splent_io" / "auth@v1.0.0"
        )
        cache_dir.mkdir(parents=True)
        result = _feature_location(str(tmp_path), "auth@v1.0.0")
        assert result == "cache"


# ---------------------------------------------------------------------------
# version command
# ---------------------------------------------------------------------------


class TestVersionCommand:
    def test_shows_cli_label(self, runner, workspace):
        result = runner.invoke(version)
        assert "CLI" in result.output

    def test_shows_python_label(self, runner, workspace):
        result = runner.invoke(version)
        assert "Python" in result.output

    def test_shows_fingerprint(self, runner, workspace):
        result = runner.invoke(version)
        assert "Fingerprint" in result.output

    def test_shows_product_not_selected_when_no_app(self, runner, workspace):
        result = runner.invoke(version)
        assert "not selected" in result.output

    def test_shows_product_name_when_app_set(self, runner, product_workspace):
        result = runner.invoke(version)
        assert "test_app" in result.output

    def test_json_output_is_valid(self, runner, workspace):
        result = runner.invoke(version, ["--json"])
        payload = json.loads(result.output)
        assert "cli" in payload
        assert "python" in payload
        assert "fingerprint" in payload

    def test_json_product_is_none_without_app(self, runner, workspace):
        result = runner.invoke(version, ["--json"])
        payload = json.loads(result.output)
        assert payload["product"] is None

    def test_json_product_has_name_when_app_set(self, runner, product_workspace):
        result = runner.invoke(version, ["--json"])
        payload = json.loads(result.output)
        assert payload["product"]["name"] == "test_app"

    def test_json_features_empty_when_none_declared(self, runner, product_workspace):
        result = runner.invoke(version, ["--json"])
        payload = json.loads(result.output)
        assert payload["features"] == []

    def test_json_features_listed_from_tool_splent(self, runner, product_workspace):
        _write_product(product_workspace, ["splent_io/auth@v1.0.0"])
        result = runner.invoke(version, ["--json"])
        payload = json.loads(result.output)
        assert len(payload["features"]) == 1
        assert payload["features"][0]["name"] == "auth"
        assert payload["features"][0]["version"] == "v1.0.0"

    def test_json_legacy_optional_dependencies_still_read(
        self, runner, product_workspace
    ):
        # The documented place is [tool.splent].features; the legacy
        # [project.optional-dependencies].features is still honoured.
        (product_workspace / "test_app" / "pyproject.toml").write_text(
            '[project]\nname = "test_app"\nversion = "1.0.0"\n'
            '[project.optional-dependencies]\nfeatures = ["splent_io/auth@v1.0.0"]\n'
        )
        result = runner.invoke(version, ["--json"])
        payload = json.loads(result.output)
        assert [f["name"] for f in payload["features"]] == ["auth"]

    def test_json_feature_location_missing_when_not_cached(
        self, runner, product_workspace
    ):
        _write_product(product_workspace, ["splent_io/auth@v1.0.0"])
        result = runner.invoke(version, ["--json"])
        payload = json.loads(result.output)
        assert payload["features"][0]["location"] == "missing"

    def test_json_compatible_field_is_boolean(self, runner, workspace):
        result = runner.invoke(version, ["--json"])
        payload = json.loads(result.output)
        assert isinstance(payload["compatible"], bool)


# ---------------------------------------------------------------------------
# Degraded states: malformed pyproject, missing product dir
# ---------------------------------------------------------------------------


class TestDegradedProduct:
    def test_version_survives_malformed_product_pyproject_text(
        self, runner, product_workspace
    ):
        (product_workspace / "test_app" / "pyproject.toml").write_text("[project\n")
        result = runner.invoke(version)
        assert result.exit_code == 0, result.output
        assert result.exception is None
        assert "not valid TOML" in result.output
        assert "No features declared." not in result.output

    def test_version_survives_malformed_product_pyproject_json(
        self, runner, product_workspace
    ):
        (product_workspace / "test_app" / "pyproject.toml").write_text("[tool.splent\n")
        result = runner.invoke(version, ["--json"])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["features"] == []
        assert "not valid TOML" in payload["warning"]
        assert payload["product"]["found"] is True

    def test_json_warning_is_null_when_healthy(self, runner, product_workspace):
        payload = json.loads(runner.invoke(version, ["--json"]).output)
        assert payload["warning"] is None
        assert payload["product"]["found"] is True

    def test_version_reports_missing_product_dir_text(
        self, runner, workspace, monkeypatch
    ):
        monkeypatch.setenv("SPLENT_APP", "ghost_app")
        result = runner.invoke(version)
        assert result.exit_code == 0, result.output
        assert "ghost_app" in result.output
        assert "not found" in result.output
        assert "No features declared." not in result.output
        assert "(version unknown)" not in result.output

    def test_version_reports_missing_product_dir_json(
        self, runner, workspace, monkeypatch
    ):
        monkeypatch.setenv("SPLENT_APP", "ghost_app")
        result = runner.invoke(version, ["--json"])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["product"] == {
            "name": "ghost_app",
            "version": None,
            "found": False,
        }
        assert payload["features"] == []


# ---------------------------------------------------------------------------
# Text-mode states and layout
# ---------------------------------------------------------------------------


class TestTextStates:
    def test_text_output_says_no_features_declared(self, runner, product_workspace):
        _write_product(product_workspace, [])
        result = runner.invoke(version)
        assert "No features declared." in result.output

    def test_text_output_marks_missing_feature_not_found(
        self, runner, product_workspace
    ):
        _write_product(product_workspace, ["splent_io/auth@v1.0.0"])
        result = runner.invoke(version)
        assert "\u2716 not found" in result.output

    def test_text_output_version_unknown(self, runner, product_workspace):
        (product_workspace / "test_app" / "pyproject.toml").write_text(
            '[project]\nname = "test_app"\n[tool.splent]\nfeatures = []\n'
        )
        result = runner.invoke(version)
        assert "test_app  (version unknown)" in result.output

    def test_text_output_marks_major_mismatch(self, runner, workspace, monkeypatch):
        versions = {"splent_cli": "2.0.0", "splent_framework": "1.5.0"}
        monkeypatch.setattr(version_mod, "_pkg_version", versions.get)
        result = runner.invoke(version)
        assert "\u2716 mismatch" in result.output

    def test_text_output_marks_compatible(self, runner, workspace, monkeypatch):
        versions = {"splent_cli": "1.30.0", "splent_framework": "1.5.0"}
        monkeypatch.setattr(version_mod, "_pkg_version", versions.get)
        result = runner.invoke(version)
        assert "\u2714 compatible" in result.output

    @pytest.mark.parametrize("color", [False, True])
    def test_feature_columns_match_documented_layout(
        self, runner, product_workspace, color
    ):
        (product_workspace / "splent_feature_notes").mkdir()
        cache = (
            product_workspace
            / ".splent_cache"
            / "features"
            / "splent_io"
            / "splent_feature_auth@v1.5.8"
        )
        cache.mkdir(parents=True)
        _write_product(
            product_workspace,
            ["splent-io/splent_feature_notes", "splent-io/splent_feature_auth@v1.5.8"],
        )
        result = runner.invoke(version, color=color)
        plain = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
        assert (
            "  \u251c\u2500\u2500 "
            + f"{'splent_feature_notes':<32} {'editable':<18}  "
            + "\u2714 workspace root"
        ) in plain
        assert (
            "  \u2514\u2500\u2500 "
            + f"{'splent_feature_auth':<32} {'@v1.5.8':<18}  "
            + "\u2714 in cache"
        ) in plain


# ---------------------------------------------------------------------------
# Version source order
# ---------------------------------------------------------------------------


class TestWorkspacePkgVersion:
    """What runs, as check:env says it: an editable install answers with its
    checkout (running_version.installed_version), so the workspace's
    checkout is read only when the package is not installed at all."""

    def test_what_runs_wins_over_a_checkout_next_to_it(self, tmp_path, monkeypatch):
        _write_pkg(tmp_path, "splent_cli", "9.9.9")
        monkeypatch.setattr(version_mod, "_pkg_version", lambda name: "1.0.0")
        assert version_mod._workspace_pkg_version(str(tmp_path), "splent_cli") == (
            "1.0.0"
        )

    def test_the_checkout_answers_when_nothing_is_installed(
        self, tmp_path, monkeypatch
    ):
        _write_pkg(tmp_path, "splent_cli", "9.9.9")
        monkeypatch.setattr(version_mod, "_pkg_version", lambda name: None)
        assert version_mod._workspace_pkg_version(str(tmp_path), "splent_cli") == (
            "9.9.9"
        )

    def test_falls_back_to_installed_metadata(self, tmp_path, monkeypatch):
        monkeypatch.setattr(version_mod, "_pkg_version", lambda name: "1.0.0")
        assert version_mod._workspace_pkg_version(str(tmp_path), "splent_cli") == (
            "1.0.0"
        )

    def test_unknown_when_no_source_and_no_metadata(
        self, runner, workspace, monkeypatch
    ):
        monkeypatch.setattr(version_mod, "_pkg_version", lambda name: None)
        payload = json.loads(runner.invoke(version, ["--json"]).output)
        assert payload["cli"] == "unknown"
        assert payload["framework"] == "unknown"
        assert payload["compatible"] is False

    def test_pkg_version_none_for_unknown_distribution(self):
        assert version_mod._pkg_version("splent-no-such-dist-xyz") is None
        assert version_mod._pkg_version("") is None
