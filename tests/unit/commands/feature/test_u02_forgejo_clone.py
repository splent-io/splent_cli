"""feature:clone and feature:fork on the default Forgejo forge.

The suite pins SPLENT_FORGE_HOST=github.com, so the default forge (git.splent.io)
had no test on these paths, and the workspace's GITHUB_TOKEN/GITHUB_USER leaked
in through load_dotenv(). These tests clear both.
"""

from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature.feature_clone import feature_clone
from splent_cli.commands.feature.feature_fork import feature_fork
from splent_cli.services import registry
from splent_cli.utils import git_url


@pytest.fixture(autouse=True)
def default_forge(monkeypatch, tmp_path):
    for name in (
        "GITHUB_TOKEN",
        "GITHUB_USER",
        "SPLENT_FORGE_HOST",
        "SPLENT_FORGE_SSH_HOST",
        "SPLENT_FORGE_SSH_PORT",
        "SPLENT_FORGE_API",
        "SPLENT_FORGE_KIND",
        "SPLENT_FORGE_TOKEN",
        "SPLENT_FORGE_USER",
        "SPLENT_DEFAULT_ORG",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    return tmp_path


def _fail(cmd, **kwargs):
    return MagicMock(
        returncode=128, stdout="", stderr="fatal: Authentication failed for"
    )


class TestCloneOnForgejo:
    def test_failure_hint_names_the_forge_token(self):
        with (
            patch("splent_cli.commands.feature.feature_clone.require_tool"),
            patch.object(git_url, "run", side_effect=_fail),
        ):
            result = CliRunner().invoke(feature_clone, ["splent-io/x@v1.0.0"])

        assert result.exit_code == 1
        assert "SPLENT_FORGE_TOKEN" in result.output
        assert "GITHUB_TOKEN" not in result.output

    def test_candidates_target_the_default_forge(self, monkeypatch):
        monkeypatch.setenv("SPLENT_FORGE_TOKEN", "tok_forgejo")
        seen = []

        def fake_run(cmd, **kwargs):
            seen.append((cmd[-2], kwargs.get("env", {})))
            return MagicMock(returncode=0, stdout="", stderr="")

        with (
            patch("splent_cli.commands.feature.feature_clone.require_tool"),
            patch("splent_cli.commands.feature.feature_clone.make_feature_readonly"),
            patch.object(git_url, "run", side_effect=fake_run),
        ):
            result = CliRunner().invoke(feature_clone, ["splent-io/x@v1.0.0"])

        assert result.exit_code == 0, result.output
        url, env = seen[0]
        assert url == "ssh://git@git.splent.io:2223/splent-io/x.git"
        assert env["GIT_CONFIG_KEY_0"] == "http.https://git.splent.io/.extraHeader"
        assert "tok_forgejo" not in result.output


class TestForkOnForgejo:
    def test_fork_goes_to_the_default_forge(self, monkeypatch):
        monkeypatch.setenv("SPLENT_FORGE_TOKEN", "tok")
        monkeypatch.setenv("SPLENT_FORGE_USER", "alice")
        calls = []

        def fake_fork(org, repo, token, **kwargs):
            calls.append(("fork", org, repo, token))
            return {"owner": {"login": "alice"}}

        def fake_repo(org, repo, token=None):
            calls.append(("repo", org, repo))
            return {"html_url": "x"}

        monkeypatch.setattr(registry, "create_fork", fake_fork)
        monkeypatch.setattr(registry, "fetch_repo", fake_repo)
        with patch("splent_cli.commands.feature.feature_fork.feature_clone") as clone:
            result = CliRunner().invoke(feature_fork, ["splent_feature_auth"])

        assert result.exit_code == 0, result.output
        assert calls[0] == ("fork", "splent-io", "splent_feature_auth", "tok")
        assert calls[1] == ("repo", "alice", "splent_feature_auth")
        assert "https://git.splent.io/alice/splent_feature_auth" in result.output
        assert clone.call_args.kwargs["full_name"] == (
            "alice/splent_feature_auth@v1.0.0"
        )

    def test_missing_credentials_name_the_forge_variables(self):
        result = CliRunner().invoke(feature_fork, ["splent_feature_auth"])
        assert result.exit_code == 1
        assert "SPLENT_FORGE_TOKEN" in result.output
        assert "SPLENT_FORGE_USER" in result.output
