"""feature:order: --help description, a clean error on a dependency cycle,
and the same feature list FeatureManager loads (base plus SPLENT_ENV list).

The UVL is a legacy product-local file ([tool.splent.uvl].file), so no SPL
cache or network is involved.
"""

import json

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature.feature_order import feature_order

UVL_HEADER = """features
    app
        optional
            a {org 'splent-io', package 'splent_feature_a'}
            b {org 'splent-io', package 'splent_feature_b'}
            mailhog {org 'splent-io', package 'splent_feature_mailhog'}
constraints
"""


def _product(tmp_path, monkeypatch, features, constraints, extra=""):
    product = tmp_path / "test_app"
    (product / "uvl").mkdir(parents=True)
    (product / "uvl" / "app.uvl").write_text(UVL_HEADER + constraints)
    entries = ", ".join(f'"{f}"' for f in features)
    (product / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n'
        f"[tool.splent]\nfeatures = [{entries}]\n{extra}"
        '[tool.splent.uvl]\nfile = "app.uvl"\n'
    )
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    return product


def test_order_help_has_description():
    result = CliRunner().invoke(feature_order, ["--help"])
    assert result.exit_code == 0
    assert "Display the order in which features are loaded" in result.output


def test_feature_order_cycle_clean_error(tmp_path, monkeypatch):
    _product(
        tmp_path,
        monkeypatch,
        ["splent-io/splent_feature_a", "splent-io/splent_feature_b"],
        "    a => b\n    b => a\n",
    )
    result = CliRunner().invoke(feature_order, [])
    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "Circular dependency detected among features" in result.output
    assert "Review the 'constraints' section in your .uvl file." in result.output


def test_order_includes_env_features(tmp_path, monkeypatch):
    _product(
        tmp_path,
        monkeypatch,
        ["splent-io/splent_feature_a"],
        "    a => mailhog\n",
        extra='features_dev = ["splent-io/splent_feature_mailhog"]\n',
    )
    monkeypatch.setenv("SPLENT_ENV", "dev")
    result = CliRunner().invoke(feature_order, ["--json"])
    assert result.exit_code == 0, result.output
    names = [row["name"] for row in json.loads(result.output)]
    assert names == ["splent_feature_mailhog", "splent_feature_a"]


def test_order_reverse_sees_env_features(tmp_path, monkeypatch):
    _product(
        tmp_path,
        monkeypatch,
        ["splent-io/splent_feature_a"],
        "    a => mailhog\n",
        extra='features_dev = ["splent-io/splent_feature_mailhog"]\n',
    )
    monkeypatch.setenv("SPLENT_ENV", "dev")
    result = CliRunner().invoke(feature_order, ["--reverse", "mailhog"])
    assert result.exit_code == 0, result.output
    assert "would break 1 feature(s)" in result.output


@pytest.mark.parametrize("env", [None, "prod"])
def test_order_without_matching_env_lists_only_base(tmp_path, monkeypatch, env):
    _product(
        tmp_path,
        monkeypatch,
        ["splent-io/splent_feature_a"],
        "",
        extra='features_dev = ["splent-io/splent_feature_mailhog"]\n',
    )
    if env:
        monkeypatch.setenv("SPLENT_ENV", env)
    result = CliRunner().invoke(feature_order, ["--json"])
    assert result.exit_code == 0, result.output
    names = [row["name"] for row in json.loads(result.output)]
    assert names == ["splent_feature_a"]


def test_order_invalid_pyproject_clean_error(tmp_path, monkeypatch):
    product = _product(tmp_path, monkeypatch, [], "")
    (product / "pyproject.toml").write_text("[tool.splent\nfeatures = [")
    result = CliRunner().invoke(feature_order, [])
    assert result.exit_code == 1
    assert "Invalid TOML" in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)
