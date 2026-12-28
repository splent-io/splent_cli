"""feature:versions and marketplace:search name the token of the host they ask."""

import pytest
from click.testing import CliRunner

from splent_cli.commands.marketplace.marketplace_search import marketplace_search
from splent_cli.commands.feature.feature_versions import feature_versions
from splent_cli.services import registry


@pytest.fixture
def no_tokens(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.delenv("SPLENT_APP", raising=False)
    monkeypatch.delenv("SPLENT_INDEX_URL", raising=False)
    for var in ("GITHUB_TOKEN", "GITLAB_TOKEN"):
        monkeypatch.delenv(var, raising=False)


def test_versions_on_another_host_names_its_token(no_tokens, monkeypatch):
    def limited(*a, **k):
        raise registry.RegistryError("rate limited", status=429, rate_limited=True)

    monkeypatch.setattr(registry, "list_tags", limited)

    result = CliRunner().invoke(
        feature_versions, ["gitlab.com/acme/splent_feature_billing", "--forge"]
    )

    assert result.exit_code == 0, result.output
    assert "GitLab API rate limit" in result.output
    assert "GITLAB_TOKEN" in result.output
    assert "GITHUB_TOKEN" not in result.output


def test_search_on_another_host_names_its_token(no_tokens, monkeypatch):
    monkeypatch.setattr(
        registry,
        "list_org_repos",
        lambda org, token=None: [{"name": "splent_feature_billing"}],
    )
    monkeypatch.setattr(
        registry, "latest_semver_tag", lambda org, repo, token=None, **kw: "v1.0.0"
    )

    result = CliRunner().invoke(marketplace_search, ["--org", "gitlab.com/acme"])

    assert result.exit_code == 0, result.output
    assert "splent_feature_billing" in result.output
    assert "GITLAB_TOKEN" in result.output
    assert "GITHUB_TOKEN" not in result.output
