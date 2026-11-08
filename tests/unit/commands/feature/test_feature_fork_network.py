"""feature:fork goes through the remote facade and fails cleanly.

Covers:
  * Missing token / user -> clean error naming the host's variables, exit 1.
  * Fork request fails (network, rate limit, other status) -> clean message.
  * The host does not say where the fork is -> clean message.
  * Polling errors are tolerated.
  * Happy path invokes clone with the fork's reference.
  * A feature on another host is forked and cloned there.

The network is mocked at the registry boundary the facade delegates to; the
downstream feature_clone invocation is patched so no real git runs.
"""

from unittest.mock import patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature.feature_fork import feature_fork
from splent_cli.services import registry

_CLONE = "splent_cli.commands.feature.feature_fork.feature_clone"


@pytest.fixture
def creds(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_USER", "octocat")
    monkeypatch.setattr(
        "splent_cli.commands.feature.feature_fork.time.sleep", lambda *a, **k: None
    )
    return tmp_path


def _fork_ok(monkeypatch, owner="octocat", calls=None):
    def fake_fork(org, repo, token, **kwargs):
        if calls is not None:
            calls.append(("fork", org, repo, token))
        return {"owner": {"login": owner}, "html_url": "x"}

    def fake_repo(org, repo, token=None):
        if calls is not None:
            calls.append(("repo", org, repo, token))
        return {"html_url": "x"}

    monkeypatch.setattr(registry, "create_fork", fake_fork)
    monkeypatch.setattr(registry, "fetch_repo", fake_repo)


def _fork_raises(monkeypatch, error):
    def fake_fork(*a, **k):
        raise error

    monkeypatch.setattr(registry, "create_fork", fake_fork)


class TestCredentialsRequired:
    def test_missing_token_and_user_clean_exit(self, tmp_path, monkeypatch):
        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        result = CliRunner(mix_stderr=False).invoke(
            feature_fork, ["splent_feature_auth"]
        )
        assert result.exit_code == 1
        assert "GITHUB_TOKEN" in result.output
        assert "Traceback" not in result.output


class TestForkErrors:
    def test_network_error_clean_message(self, creds, monkeypatch):
        _fork_raises(monkeypatch, registry.RegistryError("Network error: boom"))
        with patch(_CLONE) as clone:
            result = CliRunner(mix_stderr=False).invoke(
                feature_fork, ["splent_feature_auth"]
            )
        assert result.exit_code == 2
        assert "Could not reach GitHub" in result.output
        assert "Traceback" not in result.output
        clone.assert_not_called()

    def test_rate_limited_clean_message(self, creds, monkeypatch):
        _fork_raises(
            monkeypatch,
            registry.RegistryError("refused", status=403, rate_limited=True),
        )
        result = CliRunner(mix_stderr=False).invoke(
            feature_fork, ["splent_feature_auth"]
        )
        assert result.exit_code == 2
        assert "rate limit" in result.output.lower()
        assert "GITHUB_TOKEN" in result.output
        assert "Traceback" not in result.output

    def test_unexpected_status_clean_message(self, creds, monkeypatch):
        _fork_raises(monkeypatch, registry.RegistryError("refused", status=404))
        result = CliRunner(mix_stderr=False).invoke(feature_fork, ["nope"])
        assert result.exit_code == 2
        assert "Fork failed" in result.output
        assert "404" in result.output
        assert "Traceback" not in result.output

    def test_no_owner_in_response_falls_back_to_user(self, creds, monkeypatch):
        monkeypatch.setattr(registry, "create_fork", lambda *a, **k: None)
        monkeypatch.setattr(registry, "fetch_repo", lambda *a, **k: {"x": 1})
        with patch(_CLONE) as clone:
            result = CliRunner(mix_stderr=False).invoke(
                feature_fork, ["splent_feature_auth"]
            )
        assert result.exit_code == 0, result.output
        assert (
            clone.call_args.kwargs["full_name"] == "octocat/splent_feature_auth@v1.0.0"
        )


class TestPollHandlesErrors:
    def test_poll_error_is_tolerated(self, creds, monkeypatch):
        _fork_ok(monkeypatch)

        def flaky(*a, **k):
            raise registry.RegistryError("Network error: flaky")

        monkeypatch.setattr(registry, "fetch_repo", flaky)
        with patch(_CLONE):
            result = CliRunner(mix_stderr=False).invoke(
                feature_fork, ["splent_feature_auth"]
            )
        assert result.exit_code == 0
        assert "Traceback" not in result.output
        assert "still" in result.output.lower()


class TestForkHappyPath:
    def test_successful_fork_invokes_clone(self, creds, monkeypatch):
        calls = []
        _fork_ok(monkeypatch, calls=calls)
        with patch(_CLONE) as clone:
            result = CliRunner(mix_stderr=False).invoke(
                feature_fork, ["splent_feature_auth", "--version", "v2.0.0"]
            )
        assert result.exit_code == 0, result.output
        assert "Fork created: https://github.com/octocat/splent_feature_auth" in (
            result.output
        )
        assert "Fork is ready" in result.output
        assert calls[0] == ("fork", "splent-io", "splent_feature_auth", "tok")
        assert calls[1][:3] == ("repo", "octocat", "splent_feature_auth")
        assert (
            clone.call_args.kwargs["full_name"] == "octocat/splent_feature_auth@v2.0.0"
        )

    def test_token_never_in_output(self, creds, monkeypatch):
        monkeypatch.setenv("GITHUB_TOKEN", "super_secret_value")
        _fork_ok(monkeypatch)
        with patch(_CLONE):
            result = CliRunner(mix_stderr=False).invoke(
                feature_fork, ["splent_feature_auth"]
            )
        assert "super_secret_value" not in result.output


class TestForkOnAnotherHost:
    def test_gitlab_feature_is_forked_and_cloned_there(self, tmp_path, monkeypatch):
        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        monkeypatch.setenv("GITLAB_TOKEN", "gl")
        monkeypatch.setenv("GITLAB_USER", "me")
        calls = []
        _fork_ok(monkeypatch, owner="me", calls=calls)
        with patch(_CLONE) as clone:
            result = CliRunner(mix_stderr=False).invoke(
                feature_fork, ["gitlab.com/acme/splent_feature_billing"]
            )
        assert result.exit_code == 0, result.output
        assert "on GitLab" in result.output
        assert calls[0] == ("fork", "acme", "splent_feature_billing", "gl")
        assert clone.call_args.kwargs["full_name"] == (
            "gitlab.com/me/splent_feature_billing@v1.0.0"
        )

    def test_missing_credentials_name_that_hosts_variables(self, tmp_path, monkeypatch):
        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        result = CliRunner(mix_stderr=False).invoke(
            feature_fork, ["gitlab.com/acme/splent_feature_billing"]
        )
        assert result.exit_code == 1
        assert "GITLAB_TOKEN" in result.output
        assert "GITHUB_TOKEN" not in result.output
