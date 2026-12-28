"""User-facing text names the forge, not GitHub.

The features live on git.splent.io now. Help texts that still said GitHub,
and hints that told people to set GITHUB_TOKEN on a forge that reads
SPLENT_FORGE_TOKEN, sent them to the wrong place. The GITHUB_TOKEN fallback
itself is untouched; the wording follows forge.token_env_name().
"""

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature.feature_outdated import feature_outdated
from splent_cli.commands.marketplace.marketplace_search import marketplace_search
from splent_cli.commands.feature.feature_upgrade import feature_upgrade
from splent_cli.commands.feature.feature_versions import feature_versions
from splent_cli.commands.marketplace.marketplace_index import marketplace_index
from splent_cli.commands.product.product_resolve import product_sync
from splent_cli.services import registry


@pytest.fixture
def forgejo(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_FORGE_HOST", "git.example.org")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("SPLENT_FORGE_TOKEN", raising=False)


@pytest.mark.parametrize(
    "command",
    [
        feature_versions,
        feature_upgrade,
        feature_outdated,
        marketplace_search,
        marketplace_index,
        product_sync,
    ],
)
def test_help_does_not_say_github(command):
    result = CliRunner().invoke(command, ["--help"])
    assert result.exit_code == 0, result.output
    assert "GitHub" not in result.output


def test_versions_takes_forge_only():
    opts = {opt for param in feature_versions.params for opt in param.opts}
    assert "--forge" in opts
    assert "--github" not in opts


class TestLiveSearchHints:
    def test_a_rate_limit_hint_names_the_forge_token(self, forgejo, monkeypatch):
        def _limited(*a, **k):
            raise registry.RegistryError(
                "API error (HTTP 403)", status=403, rate_limited=True
            )

        monkeypatch.setattr(registry, "list_org_repos", _limited)

        result = CliRunner(mix_stderr=False).invoke(
            marketplace_search, ["--org", "my-org"]
        )

        assert result.exit_code == 1
        assert "SPLENT_FORGE_TOKEN" in result.output
        assert "GitHub" not in result.output
        assert "GITHUB_TOKEN" not in result.output
