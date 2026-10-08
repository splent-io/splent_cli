"""
Tests for the feature:status command.
"""

import json
import pytest
from click.testing import CliRunner
from unittest.mock import patch

from splent_cli.commands.feature.feature_status import feature_status
from splent_cli.utils.manifest import set_feature_state, feature_key


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


def _write_pyproject(product_path, features: list[str], features_dev=None):
    """A product pyproject in the current layout, [tool.splent].features."""
    import tomli_w

    splent = {"features": features}
    if features_dev is not None:
        splent["features_dev"] = features_dev
    data = {"project": {"name": "test_product"}, "tool": {"splent": splent}}
    with open(product_path / "pyproject.toml", "wb") as f:
        tomli_w.dump(data, f)


def _row(output: str, label: str) -> str:
    """The table row for ``label``; the legend names every state, so a
    state is only asserted on the row itself."""
    rows = [line for line in output.splitlines() if label in line]
    assert len(rows) == 1, output
    return rows[0]


def _invoke(runner, workspace, args=()):
    with (
        patch(
            "splent_cli.commands.feature.feature_status.context.require_app",
            return_value="test_product",
        ),
        patch(
            "splent_cli.commands.feature.feature_status.context.workspace",
            return_value=workspace,
        ),
    ):
        return runner.invoke(feature_status, list(args))


class TestFeatureStatusWithManifest:
    def test_shows_product_name(self, runner, workspace):
        product_path = workspace / "test_product"
        product_path.mkdir()
        _write_pyproject(product_path, ["splent_io/splent_feature_auth@v1.1.1"])
        key = feature_key("splent_io", "splent_feature_auth", "v1.1.1")
        set_feature_state(
            str(product_path),
            "test_product",
            key,
            "declared",
            namespace="splent_io",
            name="splent_feature_auth",
            version="v1.1.1",
            mode="pinned",
        )
        with (
            patch(
                "splent_cli.commands.feature.feature_status.context.require_app",
                return_value="test_product",
            ),
            patch(
                "splent_cli.commands.feature.feature_status.context.workspace",
                return_value=workspace,
            ),
        ):
            result = runner.invoke(feature_status, [])
        assert result.exit_code == 0
        assert "Feature status — test_product" in result.output
        assert "splent_io/splent_feature_auth@v1.1.1" in result.output

    def test_shows_feature_name(self, runner, workspace):
        product_path = workspace / "test_product"
        product_path.mkdir()
        _write_pyproject(product_path, ["splent_io/splent_feature_auth@v1.1.1"])
        key = feature_key("splent_io", "splent_feature_auth", "v1.1.1")
        set_feature_state(
            str(product_path),
            "test_product",
            key,
            "active",
            namespace="splent_io",
            name="splent_feature_auth",
            version="v1.1.1",
            mode="pinned",
        )
        with (
            patch(
                "splent_cli.commands.feature.feature_status.context.require_app",
                return_value="test_product",
            ),
            patch(
                "splent_cli.commands.feature.feature_status.context.workspace",
                return_value=workspace,
            ),
        ):
            result = runner.invoke(feature_status, [])
        row = _row(result.output, "splent_io/splent_feature_auth@v1.1.1")
        assert "pinned" in row
        assert row.rstrip().endswith("active")

    def test_shows_state(self, runner, workspace):
        product_path = workspace / "test_product"
        product_path.mkdir()
        _write_pyproject(product_path, ["splent_io/splent_feature_redis@v1.1.0"])
        key = feature_key("splent_io", "splent_feature_redis", "v1.1.0")
        set_feature_state(
            str(product_path),
            "test_product",
            key,
            "installed",
            namespace="splent_io",
            name="splent_feature_redis",
            version="v1.1.0",
            mode="pinned",
        )
        with (
            patch(
                "splent_cli.commands.feature.feature_status.context.require_app",
                return_value="test_product",
            ),
            patch(
                "splent_cli.commands.feature.feature_status.context.workspace",
                return_value=workspace,
            ),
        ):
            result = runner.invoke(feature_status, [])
        row = _row(result.output, "splent_io/splent_feature_redis@v1.1.0")
        assert row.rstrip().endswith("installed")

    def test_row_shows_feature_state(self, runner, workspace):
        """Each row carries its own mode and state, not its neighbour's."""
        product_path = workspace / "test_product"
        product_path.mkdir()
        _write_pyproject(
            product_path,
            ["splent_io/splent_feature_auth@v1.1.1", "splent_io/splent_feature_notes"],
        )
        set_feature_state(
            str(product_path),
            "test_product",
            feature_key("splent_io", "splent_feature_auth", "v1.1.1"),
            "migrated",
            namespace="splent_io",
            name="splent_feature_auth",
            version="v1.1.1",
            mode="pinned",
        )
        set_feature_state(
            str(product_path),
            "test_product",
            feature_key("splent_io", "splent_feature_notes"),
            "declared",
            namespace="splent_io",
            name="splent_feature_notes",
        )

        result = _invoke(runner, workspace)

        auth = _row(result.output, "splent_feature_auth")
        notes = _row(result.output, "splent_feature_notes")
        assert "pinned" in auth and auth.rstrip().endswith("migrated")
        assert "editable" in notes and notes.rstrip().endswith("declared")


class TestFeatureStatusEnvironments:
    """features_dev entries count only when SPLENT_ENV says dev."""

    def _seed(self, workspace):
        product_path = workspace / "test_product"
        product_path.mkdir()
        _write_pyproject(
            product_path,
            ["splent_io/splent_feature_auth@v1.1.1"],
            features_dev=["splent_io/splent_feature_tools"],
        )
        for name, version, mode in [
            ("splent_feature_auth", "v1.1.1", "pinned"),
            ("splent_feature_tools", None, "editable"),
        ]:
            set_feature_state(
                str(product_path),
                "test_product",
                feature_key("splent_io", name, version),
                "active",
                namespace="splent_io",
                name=name,
                version=version,
                mode=mode,
            )

    def test_dev_features_visible_with_splent_env_dev(
        self, runner, workspace, monkeypatch
    ):
        self._seed(workspace)
        monkeypatch.setenv("SPLENT_ENV", "dev")

        result = _invoke(runner, workspace)

        assert result.exit_code == 0, result.output
        assert _row(result.output, "splent_feature_tools").rstrip().endswith("active")
        assert "stale entries hidden" not in result.output

    def test_dev_features_hidden_as_stale_without_splent_env(self, runner, workspace):
        self._seed(workspace)

        result = _invoke(runner, workspace)

        assert result.exit_code == 0, result.output
        assert "splent_feature_tools" not in result.output
        assert "(1 stale entries hidden" in result.output

    def test_json_flag_outputs_valid_json(self, runner, workspace):
        product_path = workspace / "test_product"
        product_path.mkdir()
        key = feature_key("splent_io", "my_feature")
        set_feature_state(
            str(product_path),
            "test_product",
            key,
            "declared",
            namespace="splent_io",
            name="my_feature",
        )
        with (
            patch(
                "splent_cli.commands.feature.feature_status.context.require_app",
                return_value="test_product",
            ),
            patch(
                "splent_cli.commands.feature.feature_status.context.workspace",
                return_value=workspace,
            ),
        ):
            result = runner.invoke(feature_status, ["--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert "features" in data

    def test_empty_manifest_shows_no_features_message(self, runner, workspace):
        product_path = workspace / "test_product"
        product_path.mkdir()
        # Write empty manifest
        (product_path / "splent.manifest.json").write_text(
            '{"schema_version": "1", "features": {}, "product": "test_product"}'
        )
        with (
            patch(
                "splent_cli.commands.feature.feature_status.context.require_app",
                return_value="test_product",
            ),
            patch(
                "splent_cli.commands.feature.feature_status.context.workspace",
                return_value=workspace,
            ),
        ):
            result = runner.invoke(feature_status, [])
        assert "No features" in result.output


class TestFeatureStatusFallback:
    def test_warns_when_no_manifest(self, runner, workspace):
        product_path = workspace / "test_product"
        product_path.mkdir()
        _write_pyproject(product_path, ["splent_feature_auth@v1.1.1"])
        with (
            patch(
                "splent_cli.commands.feature.feature_status.context.require_app",
                return_value="test_product",
            ),
            patch(
                "splent_cli.commands.feature.feature_status.context.workspace",
                return_value=workspace,
            ),
        ):
            result = runner.invoke(feature_status, [])
        assert result.exit_code == 0
        assert "splent.manifest.json" in result.output

    def test_fallback_lists_pyproject_features(self, runner, workspace):
        product_path = workspace / "test_product"
        product_path.mkdir()
        _write_pyproject(
            product_path, ["splent_feature_auth@v1.1.1", "splent_feature_public@v1.1.0"]
        )
        with (
            patch(
                "splent_cli.commands.feature.feature_status.context.require_app",
                return_value="test_product",
            ),
            patch(
                "splent_cli.commands.feature.feature_status.context.workspace",
                return_value=workspace,
            ),
        ):
            result = runner.invoke(feature_status, [])
        assert "splent_feature_auth" in result.output
        assert "splent_feature_public" in result.output

    def test_fallback_shows_declared_state(self, runner, workspace):
        product_path = workspace / "test_product"
        product_path.mkdir()
        _write_pyproject(product_path, ["my_feature"])
        with (
            patch(
                "splent_cli.commands.feature.feature_status.context.require_app",
                return_value="test_product",
            ),
            patch(
                "splent_cli.commands.feature.feature_status.context.workspace",
                return_value=workspace,
            ),
        ):
            result = runner.invoke(feature_status, [])
        assert _row(result.output, "my_feature").rstrip().endswith("declared")
