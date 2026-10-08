"""feature:list: grouped output and a clean error on a malformed pyproject."""

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature.feature_list import feature_list


@pytest.fixture
def list_product(tmp_path, monkeypatch):
    product = tmp_path / "test_app"
    product.mkdir()
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    return product / "pyproject.toml"


def _write(path, tool):
    path.write_text('[project]\nname = "test_app"\nversion = "1.0.0"\n' + tool)


def test_groups_and_total(list_product):
    _write(
        list_product,
        "[tool.splent]\n"
        'features = ["splent-io/splent_feature_auth", "splent-io/splent_feature_mail"]\n'
        'features_dev = ["splent-io/splent_feature_mailhog"]\n'
        'features_prod = ["splent-io/splent_feature_mail"]\n',
    )
    result = CliRunner().invoke(feature_list, [])
    assert result.exit_code == 0, result.output
    assert "All environments — [tool.splent.features] (2):" in result.output
    assert "Dev only — [tool.splent.features_dev] (1):" in result.output
    assert "Prod only — [tool.splent.features_prod] (1):" in result.output
    assert "    - splent-io/splent_feature_mailhog" in result.output
    assert "Total: 3 features" in result.output


def test_no_features_declared(list_product):
    _write(list_product, "[tool.splent]\nfeatures = []\n")
    result = CliRunner().invoke(feature_list, [])
    assert result.exit_code == 0
    assert "No features declared" in result.output


def test_missing_pyproject_exits_1(list_product):
    result = CliRunner().invoke(feature_list, [])
    assert result.exit_code == 1
    assert "pyproject.toml not found" in result.output


def test_invalid_toml_clean_error(list_product):
    list_product.write_text("[tool.splent\nfeatures = [")
    result = CliRunner(mix_stderr=False).invoke(feature_list, [])
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "Invalid TOML" in result.stderr
    assert str(list_product) in result.stderr


def test_invalid_pyproject_clean_error(list_product):
    _write(list_product, '[tool.splent]\nfeatures = []\nfeatures_dev = "b"\n')
    result = CliRunner(mix_stderr=False).invoke(feature_list, [])
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "[tool.splent.features_dev]" in result.stderr
    assert "must be a list" in result.stderr
