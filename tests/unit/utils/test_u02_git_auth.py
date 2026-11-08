"""Forge credentials never reach .git/config, a command line or the output.

The token used to travel as URL userinfo (https://<token>@host/...). git
stores whatever URL it clones from as remote.origin.url, so every cached
snapshot and every unlocked checkout kept the token in plain text, and the
token was visible to anyone listing processes. Credentials now reach git per
command, through GIT_CONFIG_* environment variables that set a host-scoped
http.extraHeader, and URLs stay credential-free.
"""

import base64
import os
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from splent_cli.utils import forge, git_url, proc


SECRET = "s3cr3t_forge_tok"


@pytest.fixture(autouse=True)
def no_workspace_credentials(monkeypatch):
    """The workspace .env (loaded when the CLI is imported) must not leak in."""
    for name in (
        "GITHUB_TOKEN",
        "GITHUB_USER",
        "SPLENT_FORGE_TOKEN",
        "SPLENT_FORGE_USER",
        "SPLENT_FORGE_API",
        "SPLENT_FORGE_KIND",
        "SPLENT_FORGE_SSH_HOST",
        "SPLENT_FORGE_SSH_PORT",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_KEY_0",
        "GIT_CONFIG_VALUE_0",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(git_url, "_ssh_available_cache", None)


def _ok(*_a, **_k):
    return MagicMock(returncode=0, stdout="", stderr="")


# ---------------------------------------------------------------------------
# forge.https_url / forge.git_auth_env
# ---------------------------------------------------------------------------


class TestHttpsUrlCarriesNoCredential:
    def test_both_values_are_the_plain_url_with_a_token_set(self, monkeypatch):
        monkeypatch.setenv("SPLENT_FORGE_TOKEN", SECRET)
        real, display = forge.https_url("splent-io", "x")
        assert real == display == "https://github.com/splent-io/x.git"

    def test_candidate_urls_never_carry_the_token(self, monkeypatch):
        monkeypatch.setenv("GITHUB_TOKEN", SECRET)
        for real, display, _ in git_url.candidate_urls("splent_io", "x"):
            assert SECRET not in real
            assert SECRET not in display


class TestGitAuthEnv:
    def test_empty_without_a_token(self):
        assert forge.git_auth_env() == {}

    def test_header_is_scoped_to_the_forge_host(self, monkeypatch):
        monkeypatch.delenv("SPLENT_FORGE_HOST", raising=False)
        monkeypatch.setenv("SPLENT_FORGE_TOKEN", SECRET)
        env = forge.git_auth_env({})
        assert env["GIT_CONFIG_COUNT"] == "1"
        assert env["GIT_CONFIG_KEY_0"] == "http.https://git.splent.io/.extraHeader"
        scheme, _, encoded = env["GIT_CONFIG_VALUE_0"].partition("Basic ")
        assert scheme == "Authorization: "
        assert base64.b64decode(encoded).decode() == f"x-access-token:{SECRET}"

    def test_uses_the_forge_user_when_known(self, monkeypatch):
        monkeypatch.setenv("SPLENT_FORGE_TOKEN", SECRET)
        monkeypatch.setenv("SPLENT_FORGE_USER", "alice")
        value = forge.git_auth_env({})["GIT_CONFIG_VALUE_0"]
        encoded = value.rsplit(" ", 1)[1]
        assert base64.b64decode(encoded).decode() == f"alice:{SECRET}"

    def test_appends_to_entries_the_environment_already_has(self, monkeypatch):
        monkeypatch.setenv("SPLENT_FORGE_TOKEN", SECRET)
        base = {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.autocrlf",
            "GIT_CONFIG_VALUE_0": "false",
        }
        env = forge.git_auth_env(base)
        assert env["GIT_CONFIG_COUNT"] == "2"
        assert "GIT_CONFIG_KEY_0" not in env
        assert env["GIT_CONFIG_KEY_1"].endswith(".extraHeader")

    def test_git_itself_sees_the_header_for_the_forge_only(self, monkeypatch):
        """End to end: a real git resolves the header for forge URLs only."""
        monkeypatch.setenv("SPLENT_FORGE_TOKEN", SECRET)
        env = {**os.environ, **forge.git_auth_env()}
        forge_url = "https://github.com/splent-io/x.git"
        other_url = "https://example.org/splent-io/x.git"
        seen = subprocess.run(
            ["git", "config", "--get-urlmatch", "http.extraheader", forge_url],
            capture_output=True,
            text=True,
            env=env,
        )
        assert seen.stdout.startswith("Authorization: Basic ")
        other = subprocess.run(
            ["git", "config", "--get-urlmatch", "http.extraheader", other_url],
            capture_output=True,
            text=True,
            env=env,
        )
        assert other.stdout == ""


class TestRedactCredentials:
    def test_masks_the_token_and_any_url_userinfo(self, monkeypatch):
        monkeypatch.setenv("SPLENT_FORGE_TOKEN", SECRET)
        monkeypatch.setenv("GITHUB_TOKEN", "ghp_other")
        text = (
            f"fatal: https://{SECRET}@git.splent.io/a/b.git and ghp_other and "
            "https://someone:pw@example.org/x"
        )
        out = forge.redact_credentials(text)
        assert SECRET not in out
        assert "ghp_other" not in out
        assert "someone:pw" not in out
        assert "https://***@git.splent.io/a/b.git" in out

    def test_leaves_plain_text_alone(self):
        text = "git@github.com:splent-io/x.git https://github.com/a/b"
        assert forge.redact_credentials(text) == text


# ---------------------------------------------------------------------------
# proc.run adds the credential to git, and only to git
# ---------------------------------------------------------------------------


class TestProcRunGitAuth:
    def test_git_inherits_the_auth_env(self, monkeypatch):
        monkeypatch.setenv("SPLENT_FORGE_TOKEN", SECRET)
        with patch("splent_cli.utils.proc.subprocess.run", side_effect=_ok) as sp:
            proc.run(["git", "fetch", "origin"])
        env = sp.call_args.kwargs["env"]
        assert env["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraHeader"
        assert all(SECRET not in str(a) for a in sp.call_args.args[0])

    def test_other_tools_get_no_header(self, monkeypatch):
        monkeypatch.setenv("SPLENT_FORGE_TOKEN", SECRET)
        with patch("splent_cli.utils.proc.subprocess.run", side_effect=_ok) as sp:
            proc.run(["docker", "ps"])
        assert "env" not in sp.call_args.kwargs

    def test_nothing_is_added_without_a_token(self):
        with patch("splent_cli.utils.proc.subprocess.run", side_effect=_ok) as sp:
            proc.run(["git", "status"])
        assert "env" not in sp.call_args.kwargs

    def test_an_explicit_env_is_left_untouched(self, monkeypatch):
        monkeypatch.setenv("SPLENT_FORGE_TOKEN", SECRET)
        explicit = {"PATH": "/usr/bin"}
        with patch("splent_cli.utils.proc.subprocess.run", side_effect=_ok) as sp:
            proc.run(["git", "status"], env=explicit)
        assert sp.call_args.kwargs["env"] == {"PATH": "/usr/bin"}

    def test_entries_the_environment_already_has_are_kept(self, monkeypatch):
        monkeypatch.setenv("SPLENT_FORGE_TOKEN", SECRET)
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.autocrlf")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", "false")
        with patch("splent_cli.utils.proc.subprocess.run", side_effect=_ok) as sp:
            proc.run(["git", "status"])
        env = sp.call_args.kwargs["env"]
        assert env["GIT_CONFIG_COUNT"] == "2"
        assert env["GIT_CONFIG_KEY_0"] == "core.autocrlf"
        assert env["GIT_CONFIG_KEY_1"] == "http.https://github.com/.extraHeader"

    def test_the_header_is_not_added_twice(self, monkeypatch):
        monkeypatch.setenv("SPLENT_FORGE_TOKEN", SECRET)
        for name, value in forge.git_auth_env({}).items():
            monkeypatch.setenv(name, value)
        with patch("splent_cli.utils.proc.subprocess.run", side_effect=_ok) as sp:
            proc.run(["git", "status"])
        assert "env" not in sp.call_args.kwargs


# ---------------------------------------------------------------------------
# clone() and the release snapshot
# ---------------------------------------------------------------------------


class TestCloneNeverPersistsTheToken:
    def test_clone_argv_and_env(self, monkeypatch, tmp_path):
        monkeypatch.setenv("SPLENT_FORGE_TOKEN", SECRET)
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs))
            if cmd[-2].startswith("https://"):
                return MagicMock(returncode=0, stdout="", stderr="")
            return MagicMock(returncode=128, stdout="", stderr="Permission denied")

        monkeypatch.setattr(git_url, "run", fake_run)
        outcome, used, _ = git_url.clone("splent-io", "x", str(tmp_path / "d"))

        assert outcome == git_url.CLONE_SUCCESS
        assert used == "https://github.com/splent-io/x.git"
        for cmd, kwargs in calls:
            assert all(SECRET not in str(a) for a in cmd)
        https_cmd, https_kwargs = calls[-1]
        assert https_cmd[-2] == "https://github.com/splent-io/x.git"
        assert https_kwargs["env"]["GIT_CONFIG_KEY_0"] == (
            "http.https://github.com/.extraHeader"
        )

    def test_release_snapshot_clones_a_credential_free_url(self, monkeypatch, tmp_path):
        from splent_cli.commands.feature import feature_release

        monkeypatch.setenv("SPLENT_FORGE_TOKEN", SECRET)
        monkeypatch.setattr(git_url, "_ssh_available", lambda *a: False)
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return MagicMock(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(feature_release, "run", fake_run)
        monkeypatch.setattr(
            "splent_cli.utils.cache_utils.make_feature_readonly", lambda p: None
        )
        feature_release.create_versioned_snapshot(
            "splent_io", "splent_feature_x", "v1.0.0", str(tmp_path)
        )
        clone_cmd = next(c for c in calls if "clone" in c)
        assert all(SECRET not in str(a) for a in clone_cmd)
        assert "https://github.com/splent-io/splent_feature_x.git" in clone_cmd


class TestBuildGitUrlMessage:
    def test_says_the_token_is_sent_per_command(self, monkeypatch, capsys):
        monkeypatch.setenv("SPLENT_FORGE_TOKEN", SECRET)
        monkeypatch.setattr(git_url, "_ssh_available", lambda *a: False)
        real, display = git_url.build_git_url("splent-io", "x")
        out = capsys.readouterr().out
        assert real == display == "https://github.com/splent-io/x.git"
        assert "HTTPS with token" not in out
        assert "SSH not available, using HTTPS authenticated with" in out
        assert SECRET not in out


# ---------------------------------------------------------------------------
# scrub_remote_credentials
# ---------------------------------------------------------------------------


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


class TestScrubRemoteCredentials:
    def test_rewrites_a_tokened_origin_to_the_display_url(self, tmp_path):
        repo = tmp_path / "r"
        repo.mkdir()
        _git(repo, "init", "-q")
        _git(
            repo,
            "remote",
            "add",
            "origin",
            f"https://{SECRET}@github.com/splent-io/x.git",
        )

        assert git_url.scrub_remote_credentials(str(repo)) is True
        assert _git(repo, "config", "--get", "remote.origin.url") == (
            "https://github.com/splent-io/x.git"
        )
        assert SECRET not in (repo / ".git" / "config").read_text()

    def test_keeps_host_and_port_of_the_original(self, tmp_path):
        repo = tmp_path / "r"
        repo.mkdir()
        _git(repo, "init", "-q")
        _git(
            repo,
            "remote",
            "add",
            "origin",
            "https://user:pw@old.example.org:8443/acme/x",
        )
        assert git_url.scrub_remote_credentials(str(repo)) is True
        assert _git(repo, "config", "--get", "remote.origin.url") == (
            "https://old.example.org:8443/acme/x"
        )

    @pytest.mark.parametrize(
        "url",
        [
            "https://github.com/splent-io/x.git",
            "git@github.com:splent-io/x.git",
            "ssh://git@git.splent.io:2223/splent-io/x.git",
        ],
    )
    def test_clean_remotes_are_not_touched(self, tmp_path, url):
        repo = tmp_path / "r"
        repo.mkdir()
        _git(repo, "init", "-q")
        _git(repo, "remote", "add", "origin", url)
        assert git_url.scrub_remote_credentials(str(repo)) is False
        assert _git(repo, "config", "--get", "remote.origin.url") == url

    def test_a_directory_without_git_is_ignored(self, tmp_path):
        assert git_url.scrub_remote_credentials(str(tmp_path)) is False
