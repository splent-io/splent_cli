"""feature:info reads a feature without an index through the host it lives on."""

from click.testing import CliRunner

from splent_cli.commands.feature.feature_info import feature_info
from splent_cli.services import registry

CONTRACT = """
[project]
name = "splent_feature_billing"
version = "1.0.0"

[tool.splent.contract]
description = "billing for tests"
archetype = "service"
"""


def _no_index(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.delenv("SPLENT_APP", raising=False)
    monkeypatch.delenv("SPLENT_INDEX_URL", raising=False)


def test_a_gitlab_feature_is_read_with_its_own_token(tmp_path, monkeypatch):
    _no_index(tmp_path, monkeypatch)
    monkeypatch.setenv("GITLAB_TOKEN", "gl")
    monkeypatch.setenv("GITHUB_TOKEN", "gh")
    seen = []

    def latest(org, repo, token=None, **kw):
        seen.append(("latest", org, repo, token))
        return "v1.0.0"

    def fetch(org, repo, path, ref=None, token=None):
        seen.append(("file", org, repo, ref, token))
        return CONTRACT

    monkeypatch.setattr(registry, "latest_semver_tag", latest)
    monkeypatch.setattr(registry, "fetch_file", fetch)

    result = CliRunner().invoke(
        feature_info, ["gitlab.com/acme/splent_feature_billing"]
    )

    assert result.exit_code == 0, result.output
    assert "billing for tests" in result.output
    assert "gitlab.com (live)" in result.output
    assert "gitlab.com/acme/splent_feature_billing" in result.output
    assert seen == [
        ("latest", "acme", "splent_feature_billing", "gl"),
        ("file", "acme", "splent_feature_billing", "v1.0.0", "gl"),
    ]


def test_a_refused_read_names_that_hosts_variable(tmp_path, monkeypatch):
    _no_index(tmp_path, monkeypatch)

    def refused(*a, **k):
        raise registry.RegistryError("not found", status=404)

    monkeypatch.setattr(registry, "latest_semver_tag", refused)

    result = CliRunner().invoke(
        feature_info, ["gitlab.com/acme/splent_feature_billing"]
    )

    assert result.exit_code == 1
    assert "GITLAB_TOKEN" in result.output
    assert "GITHUB_TOKEN" not in result.output
