"""
Tests for check:forge and its hidden alias check:github.

All HTTP calls are mocked, no real host is contacted.
"""

import json
import urllib.error
import pytest
from unittest.mock import patch, MagicMock
from click.testing import CliRunner

from splent_cli.commands.check.check_github import check_forge_alias as check_github


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


def _mock_response(
    login="testuser",
    name="Test User",
    plan="free",
    rate_remaining="4999",
    rate_limit="5000",
):
    """Build a fake urllib response."""
    body = json.dumps({"login": login, "name": name, "plan": {"name": plan}}).encode()
    mock_resp = MagicMock()
    mock_resp.read.return_value = body
    mock_resp.headers.get = lambda key, default="?": {
        "X-RateLimit-Remaining": rate_remaining,
        "X-RateLimit-Limit": rate_limit,
    }.get(key, default)
    mock_resp.__enter__ = lambda s: s
    mock_resp.__exit__ = MagicMock(return_value=False)
    return mock_resp


# ---------------------------------------------------------------------------
# Missing credentials
# ---------------------------------------------------------------------------


class TestMissingCredentials:
    def test_exits_when_no_github_user(self, runner, monkeypatch):
        monkeypatch.delenv("GITHUB_USER", raising=False)
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        result = runner.invoke(check_github, [])
        assert result.exit_code == 1
        assert "GITHUB_USER" in result.output

    def test_exits_when_no_token(self, runner, monkeypatch):
        monkeypatch.setenv("GITHUB_USER", "testuser")
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        result = runner.invoke(check_github, [])
        assert result.exit_code == 1
        assert "GITHUB_TOKEN" in result.output


# ---------------------------------------------------------------------------
# Successful authentication
# ---------------------------------------------------------------------------


class TestSuccessfulAuth:
    def test_exits_0_when_valid(self, runner, monkeypatch):
        monkeypatch.setenv("GITHUB_USER", "testuser")
        monkeypatch.setenv("GITHUB_TOKEN", "ghp_" + "a" * 36)

        with patch("urllib.request.urlopen", return_value=_mock_response("testuser")):
            result = runner.invoke(check_github, [])
        assert result.exit_code == 0
        assert "OK" in result.output

    def test_shows_authenticated_user(self, runner, monkeypatch):
        monkeypatch.setenv("GITHUB_USER", "testuser")
        monkeypatch.setenv("GITHUB_TOKEN", "ghp_" + "a" * 36)

        with patch("urllib.request.urlopen", return_value=_mock_response("testuser")):
            result = runner.invoke(check_github, [])
        assert "testuser" in result.output

    def test_token_user_mismatch_is_a_warning_not_a_failure(self, runner, monkeypatch):
        monkeypatch.setenv("GITHUB_USER", "myuser")
        monkeypatch.setenv("GITHUB_TOKEN", "ghp_" + "a" * 36)

        with patch("urllib.request.urlopen", return_value=_mock_response("otheruser")):
            result = runner.invoke(check_github, [])
        assert result.exit_code == 0, result.output
        assert "Token belongs to 'otheruser', but GITHUB_USER is 'myuser'" in (
            result.output
        )
        assert "Authenticated as" not in result.output

    def test_github_shows_plan_and_rate_limit(self, runner, monkeypatch):
        monkeypatch.setenv("GITHUB_USER", "testuser")
        monkeypatch.setenv("GITHUB_TOKEN", "ghp_" + "a" * 36)

        limits = {"limit": 5000, "remaining": 4999, "reset": 0}
        with (
            patch("urllib.request.urlopen", return_value=_mock_response("testuser")),
            patch(
                "splent_cli.services.registry.github_rate_limit", return_value=limits
            ),
        ):
            result = runner.invoke(check_github, [])
        assert "Plan: free" in result.output
        assert "Rate limit: 4999/5000 remaining" in result.output


# ---------------------------------------------------------------------------
# HTTP errors
# ---------------------------------------------------------------------------


class TestHttpErrors:
    def test_exits_1_on_401(self, runner, monkeypatch):
        monkeypatch.setenv("GITHUB_USER", "testuser")
        monkeypatch.setenv("GITHUB_TOKEN", "bad_token")

        err = urllib.error.HTTPError("url", 401, "Unauthorized", {}, None)
        with patch("urllib.request.urlopen", side_effect=err):
            result = runner.invoke(check_github, [])
        assert result.exit_code == 1
        assert "401" in result.output or "invalid" in result.output.lower()

    def test_exits_1_on_403(self, runner, monkeypatch):
        monkeypatch.setenv("GITHUB_USER", "testuser")
        monkeypatch.setenv("GITHUB_TOKEN", "bad_token")

        err = urllib.error.HTTPError("url", 403, "Forbidden", {}, None)
        with patch("urllib.request.urlopen", side_effect=err):
            result = runner.invoke(check_github, [])
        assert result.exit_code == 1

    def test_exits_1_on_network_error(self, runner, monkeypatch):
        monkeypatch.setenv("GITHUB_USER", "testuser")
        monkeypatch.setenv("GITHUB_TOKEN", "some_token")

        err = urllib.error.URLError("Network unreachable")
        with patch("urllib.request.urlopen", side_effect=err):
            result = runner.invoke(check_github, [])
        assert result.exit_code == 1
        assert "Network" in result.output or "error" in result.output.lower()


# ---------------------------------------------------------------------------
# check:forge, the name the command goes by now that the forge is git.splent.io
# ---------------------------------------------------------------------------


class TestCheckForge:
    def _forge(self, monkeypatch):
        monkeypatch.setenv("SPLENT_FORGE_HOST", "git.example.org")
        for var in ("GITHUB_USER", "GITHUB_TOKEN", "SPLENT_FORGE_USER"):
            monkeypatch.delenv(var, raising=False)

    def test_names_the_forge_variables_when_unset(self, runner, monkeypatch):
        from splent_cli.commands.check.check_github import check_forge

        self._forge(monkeypatch)
        monkeypatch.delenv("SPLENT_FORGE_TOKEN", raising=False)
        result = runner.invoke(check_forge, [])
        assert result.exit_code == 1
        assert "SPLENT_FORGE_USER not set" in result.output

    def test_reads_splent_forge_user_and_token(self, runner, monkeypatch):
        from splent_cli.commands.check.check_github import check_forge

        self._forge(monkeypatch)
        monkeypatch.setenv("SPLENT_FORGE_USER", "alice")
        monkeypatch.setenv("SPLENT_FORGE_TOKEN", "t" * 40)
        with patch("urllib.request.urlopen", return_value=_mock_response("alice")):
            result = runner.invoke(check_forge, [])
        assert result.exit_code == 0, result.output
        assert "SPLENT_FORGE_USER = alice" in result.output
        assert "Authenticated as alice" in result.output

    def test_github_user_still_works_as_a_fallback(self, runner, monkeypatch):
        from splent_cli.commands.check.check_github import check_forge

        self._forge(monkeypatch)
        monkeypatch.setenv("GITHUB_USER", "alice")
        monkeypatch.setenv("SPLENT_FORGE_TOKEN", "t" * 40)
        with patch("urllib.request.urlopen", return_value=_mock_response("alice")):
            result = runner.invoke(check_forge, [])
        assert result.exit_code == 0, result.output

    def test_forgejo_uses_full_name_and_hides_github_only_lines(
        self, runner, monkeypatch
    ):
        from splent_cli.commands.check.check_github import check_forge

        self._forge(monkeypatch)
        monkeypatch.setenv("SPLENT_FORGE_USER", "alice")
        monkeypatch.setenv("SPLENT_FORGE_TOKEN", "t" * 40)
        body = json.dumps({"login": "alice", "full_name": "Alice Doe"}).encode()
        resp = _mock_response("alice")
        resp.read.return_value = body
        seen = []

        def fake_urlopen(req, timeout=None):
            seen.append(req)
            return resp

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            result = runner.invoke(check_forge, [])
        assert result.exit_code == 0, result.output
        assert "Name: Alice Doe" in result.output
        assert "Plan:" not in result.output
        assert "Rate limit" not in result.output
        assert seen[0].full_url == "https://git.example.org/api/v1/user"
        assert seen[0].get_header("Accept") == "application/json"
        assert seen[0].get_header("X-github-api-version") is None
        assert "Credentials for git.example.org OK." in result.output

    def test_forgejo_403_names_write_repository_scope(self, runner, monkeypatch):
        from splent_cli.commands.check.check_github import check_forge

        self._forge(monkeypatch)
        monkeypatch.setenv("SPLENT_FORGE_USER", "alice")
        monkeypatch.setenv("SPLENT_FORGE_TOKEN", "t" * 40)
        err = urllib.error.HTTPError("url", 403, "Forbidden", {}, None)
        with patch("urllib.request.urlopen", side_effect=err):
            result = runner.invoke(check_forge, [])
        assert result.exit_code == 1
        assert "403 Forbidden" in result.output
        assert "the token needs the 'write:repository' scope" in result.output

    def test_github_403_names_repo_scope(self, runner, monkeypatch):
        monkeypatch.setenv("GITHUB_USER", "testuser")
        monkeypatch.setenv("GITHUB_TOKEN", "bad_token_value")
        err = urllib.error.HTTPError("url", 403, "Forbidden", {}, None)
        with patch("urllib.request.urlopen", side_effect=err):
            result = runner.invoke(check_github, [])
        assert "the token needs the 'repo' scope" in result.output

    def test_check_github_is_a_hidden_alias(self):
        from splent_cli.commands.check import check_github as mod

        names = {c.name: c for c in mod.cli_commands}
        assert mod.check_forge_alias.name == "check:github"
        assert set(names) == {"check:forge", "check:github"}
        assert names["check:github"].hidden
        assert not names["check:forge"].hidden


# ---------------------------------------------------------------------------
# Every host the product uses
# ---------------------------------------------------------------------------


class TestEveryAccount:
    def _account(self, host, *, default, token="t" * 40, user="alice"):
        acct = MagicMock()
        acct.host = acct.name = host
        acct.is_default = default
        acct.token, acct.user = token, user
        acct.token_var = f"TOKEN_{host.split('.')[0].upper()}"
        acct.user_var = f"USER_{host.split('.')[0].upper()}"
        acct.write_scope = "write:repository"
        acct.whoami.return_value = {"login": user or "alice"}
        acct.rate_limit.return_value = None
        return acct

    def test_checks_each_host(self, runner):
        from splent_cli.commands.check.check_github import check_forge

        a = self._account("git.splent.io", default=True)
        b = self._account("git.other.org", default=False)
        with patch("splent_cli.services.remote.accounts", return_value=[a, b]):
            result = runner.invoke(check_forge, [])
        assert result.exit_code == 0, result.output
        assert "Credentials for git.splent.io OK." in result.output
        assert "Credentials for git.other.org OK." in result.output
        a.whoami.assert_called_once()
        b.whoami.assert_called_once()

    def test_another_host_without_a_token_only_warns(self, runner):
        from splent_cli.commands.check.check_github import check_forge

        a = self._account("git.splent.io", default=True)
        b = self._account("git.other.org", default=False, token=None)
        with patch("splent_cli.services.remote.accounts", return_value=[a, b]):
            result = runner.invoke(check_forge, [])
        assert result.exit_code == 0, result.output
        assert "TOKEN_GIT not set, git.other.org is read anonymously" in result.output
        b.whoami.assert_not_called()

    def test_a_failing_second_host_fails_the_check(self, runner):
        from splent_cli.commands.check.check_github import check_forge
        from splent_cli.services import remote

        a = self._account("git.splent.io", default=True)
        b = self._account("git.other.org", default=False)
        b.whoami.side_effect = remote.RemoteError("Unauthorized", status=401)
        with patch("splent_cli.services.remote.accounts", return_value=[a, b]):
            result = runner.invoke(check_forge, [])
        assert result.exit_code == 1
        assert "Credentials for git.splent.io OK." in result.output
        assert "Token invalid or expired" in result.output
