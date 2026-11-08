"""What an account tells a command about its host, without naming a vendor."""

import pytest

from splent_cli.services import remote
from splent_cli.utils import forge


@pytest.fixture
def no_product(tmp_path, monkeypatch):
    monkeypatch.setattr(
        forge, "_product_pyproject", lambda: str(tmp_path / "missing.toml")
    )
    monkeypatch.delenv("SPLENT_FORGE_HOST", raising=False)
    monkeypatch.delenv("SPLENT_FORGE_API", raising=False)


class TestTokenScopes:
    def test_github_asks_for_packages_too(self, no_product):
        assert remote.account_for_host("github.com").token_scopes == (
            "repo",
            "write:packages",
        )

    def test_gitlab_asks_for_the_registry_too(self, no_product):
        assert remote.account_for_host("gitlab.com").token_scopes == (
            "api",
            "write_registry",
        )

    def test_a_self_hosted_forge_asks_for_its_own_scopes(self, no_product):
        scopes = remote.account_for_host("git.example.org").token_scopes
        assert scopes == ("write:repository", "write:organization", "write:package")

    def test_the_write_scope_is_among_them(self, no_product):
        for host in ("github.com", "gitlab.com", "git.example.org"):
            acct = remote.account_for_host(host)
            assert acct.write_scope in acct.token_scopes


class TestShadowingVars:
    def test_the_per_host_names_are_read_before_the_vendor_ones(self, no_product):
        acct = remote.account_for_host("github.com")
        assert acct.shadowing_vars == (
            "SPLENT_USER_github_com",
            "SPLENT_TOKEN_github_com",
        )
        assert acct.token_var not in acct.shadowing_vars

    def test_nothing_shadows_the_default_host(self, no_product):
        acct = remote.account()
        assert acct.is_default
        assert acct.shadowing_vars == ()

    def test_nothing_shadows_a_host_without_vendor_names(self, no_product):
        assert remote.account_for_host("git.example.org").shadowing_vars == ()


class TestApi:
    def test_github_has_its_own_api_host(self, no_product):
        assert remote.account_for_host("github.com").api == "https://api.github.com"

    def test_a_self_hosted_forge_serves_its_api_under_the_host(self, no_product):
        assert (
            remote.account_for_host("git.example.org").api
            == "https://git.example.org/api/v1"
        )


class TestAccountForHost:
    def test_a_host_the_product_does_not_use_still_has_an_account(self, no_product):
        acct = remote.account_for_host("git.example.org")
        assert acct.host == "git.example.org"
        assert not acct.is_default
        assert acct.token_var == "SPLENT_TOKEN_git_example_org"
        assert acct.user_var == "SPLENT_USER_git_example_org"

    def test_its_token_is_read_from_its_own_variable(self, no_product, monkeypatch):
        monkeypatch.setenv("SPLENT_TOKEN_git_example_org", "abc")
        assert remote.account_for_host("git.example.org").token == "abc"


class TestIsCredentialVar:
    @pytest.mark.parametrize(
        "name",
        [
            "SPLENT_FORGE_TOKEN",
            "SPLENT_FORGE_USER",
            "SPLENT_TOKEN_git_example_org",
            "SPLENT_USER_gitlab_com",
            "GITHUB_TOKEN",
            "GH_TOKEN",
            "GITLAB_TOKEN",
        ],
    )
    def test_a_credential(self, no_product, name):
        assert remote.is_credential_var(name)

    @pytest.mark.parametrize(
        "name", ["SPLENT_FORGE_HOST", "SPLENT_FORGE_API", "DATABASE_URL", "SECRET_KEY"]
    )
    def test_not_a_credential(self, no_product, name):
        assert not remote.is_credential_var(name)
