"""feature:versions: --all survives a repo missing from the forge, and
--status tells an undeclared feature apart from an editable one.

The forge is mocked at registry.list_tags; PyPI is never reached.
"""

from unittest.mock import patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature.feature_versions import feature_versions
from splent_cli.services.registry import RegistryError

MOD = "splent_cli.commands.feature.feature_versions"


def _product(tmp_path, monkeypatch, body):
    product = tmp_path / "test_app"
    product.mkdir()
    (product / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n' + body
    )
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    return product


def _tags(org, repo, token=None, **kw):
    if repo == "splent_feature_local":
        raise RegistryError(
            f"{org}/{repo} does not exist or this token cannot see it", status=404
        )
    if repo == "splent_feature_flaky":
        raise RegistryError("Network error: timed out")
    return ["v1.1.0", "v1.0.0"]


@pytest.fixture(autouse=True)
def _no_token(monkeypatch):
    for var in ("GITHUB_TOKEN", "SPLENT_FORGE_TOKEN"):
        monkeypatch.delenv(var, raising=False)


def test_versions_all_continues_after_404(tmp_path, monkeypatch):
    _product(
        tmp_path,
        monkeypatch,
        "[tool.splent]\nfeatures = ["
        '"splent-io/splent_feature_local", '
        '"splent-io/splent_feature_flaky@v1.0.0", '
        '"splent-io/splent_feature_auth@v1.0.0"]\n',
    )
    with patch("splent_cli.services.registry.list_tags", side_effect=_tags):
        result = CliRunner().invoke(feature_versions, ["--all"])

    assert result.exit_code == 0, result.output
    rows = {
        line.split()[0]: line
        for line in result.output.splitlines()
        if line.strip().startswith("splent_feature_")
    }
    assert set(rows) == {
        "splent_feature_local",
        "splent_feature_flaky",
        "splent_feature_auth",
    }
    assert "(not on forge)" in rows["splent_feature_local"]
    assert "unknown" in rows["splent_feature_flaky"]
    assert "1 behind" in rows["splent_feature_auth"]


def test_versions_single_feature_404_still_exits_1(tmp_path, monkeypatch):
    _product(tmp_path, monkeypatch, "[tool.splent]\nfeatures = []\n")
    with patch("splent_cli.services.registry.list_tags", side_effect=_tags):
        result = CliRunner().invoke(
            feature_versions, ["splent_feature_local", "--forge"]
        )
    assert result.exit_code == 1
    assert "does not exist" in result.output


def test_status_for_undeclared_feature(tmp_path, monkeypatch):
    _product(
        tmp_path,
        monkeypatch,
        '[tool.splent]\nfeatures = ["splent-io/splent_feature_auth@v1.0.0"]\n',
    )
    with patch("splent_cli.services.registry.list_tags", side_effect=_tags):
        result = CliRunner().invoke(
            feature_versions, ["splent_feature_mail", "--status"]
        )
    assert result.exit_code == 0, result.output
    assert "(editable)" not in result.output
    assert "(not declared)" in result.output


def test_status_for_editable_feature(tmp_path, monkeypatch):
    _product(
        tmp_path,
        monkeypatch,
        '[tool.splent]\nfeatures = ["splent-io/splent_feature_mail"]\n',
    )
    with patch("splent_cli.services.registry.list_tags", side_effect=_tags):
        result = CliRunner().invoke(
            feature_versions, ["splent_feature_mail", "--status"]
        )
    assert result.exit_code == 0, result.output
    assert "(editable)" in result.output
    assert "not declared" not in result.output


@pytest.mark.parametrize("key", ["features_dev", "features_prod"])
def test_status_reads_env_lists(tmp_path, monkeypatch, key):
    _product(
        tmp_path,
        monkeypatch,
        "[tool.splent]\nfeatures = []\n"
        f'{key} = ["splent-io/splent_feature_mail@v1.0.0"]\n',
    )
    with patch("splent_cli.services.registry.list_tags", side_effect=_tags):
        result = CliRunner().invoke(
            feature_versions, ["splent_feature_mail", "--status"]
        )
    assert result.exit_code == 0, result.output
    assert "v1.0.0" in result.output
    assert "1 behind" in result.output
