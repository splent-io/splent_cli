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
    def test_fork_posts_empty_payload_with_json_accept(self, monkeypatch):
        monkeypatch.setenv("SPLENT_FORGE_TOKEN", "tok")
        monkeypatch.setenv("SPLENT_FORGE_USER", "alice")
        post_resp = MagicMock(status_code=201, text="{}")
        post_resp.json.return_value = {
            "html_url": "https://git.splent.io/alice/splent_feature_auth"
        }
        get_resp = MagicMock(status_code=200)
        with (
            patch(
                "splent_cli.commands.feature.feature_fork.requests.post",
                return_value=post_resp,
            ) as post,
            patch(
                "splent_cli.commands.feature.feature_fork.requests.get",
                return_value=get_resp,
            ) as get,
            patch("splent_cli.commands.feature.feature_fork.feature_clone") as clone,
        ):
            result = CliRunner().invoke(feature_fork, ["splent_feature_auth"])

        assert result.exit_code == 0, result.output
        assert post.call_args.args[0] == (
            "https://git.splent.io/api/v1/repos/splent-io/splent_feature_auth/forks"
        )
        assert post.call_args.kwargs["json"] == {}
        assert post.call_args.kwargs["headers"]["Accept"] == "application/json"
        assert get.call_args.args[0] == (
            "https://git.splent.io/api/v1/repos/alice/splent_feature_auth"
        )
        assert clone.call_args.kwargs["full_name"] == (
            "alice/splent_feature_auth@v1.0.0"
        )

    def test_missing_credentials_name_the_forge_variables(self):
        result = CliRunner().invoke(feature_fork, ["splent_feature_auth"])
        assert result.exit_code == 1
        assert "SPLENT_FORGE_TOKEN" in result.output
        assert "SPLENT_FORGE_USER" in result.output
