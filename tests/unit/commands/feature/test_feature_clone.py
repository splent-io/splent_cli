"""Tests for feature:clone — path traversal validation and error handling."""

import os
from unittest.mock import patch, MagicMock
from click.testing import CliRunner
from splent_cli.commands.feature.feature_clone import (
    feature_clone,
    _validate_identifier_part,
)
from splent_cli.utils.git_url import (
    CLONE_REF_NOT_FOUND,
    CLONE_SUCCESS,
    https_url,
    ssh_url,
    candidate_urls,
)

_RUN = "splent_cli.utils.git_url.run"
_REQUIRE_TOOL = "splent_cli.commands.feature.feature_clone.require_tool"
_READONLY = "splent_cli.commands.feature.feature_clone.make_feature_readonly"


class TestPathTraversalValidation:
    def test_rejects_path_traversal_in_namespace(self, tmp_path, monkeypatch):
        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        runner = CliRunner(mix_stderr=False)
        result = runner.invoke(feature_clone, ["../../evil/repo@v1.0.0"])
        assert result.exit_code == 1
        assert "Invalid" in result.output

    def test_rejects_slash_in_repo_name(self, tmp_path, monkeypatch):
        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        runner = CliRunner(mix_stderr=False)
        result = runner.invoke(feature_clone, ["org/re/po@v1.0.0"])
        # re/po as repo name after split — "re" is valid, "po@v1.0.0" is
        # valid, depends on split. Actually the split is on "/" so
        # "org/re/po@v1.0.0" → namespace="org", rest="re/po@v1.0.0"
        # → should fail
        assert result.exit_code == 1

    def test_accepts_valid_identifier(self):
        # Should not raise
        _validate_identifier_part("splent-io", "namespace")
        _validate_identifier_part("splent_feature_auth", "repo")
        _validate_identifier_part("my.org", "namespace")

    def test_rejects_special_chars(self):
        import pytest

        with pytest.raises(SystemExit):
            _validate_identifier_part("../../evil", "namespace")

    def test_rejects_empty_string(self):
        import pytest

        with pytest.raises(SystemExit):
            _validate_identifier_part("", "namespace")


class TestTokenNotExposedInURL:
    def test_https_display_url_has_no_token(self, monkeypatch):
        monkeypatch.setenv("GITHUB_TOKEN", "secret_token_abc")
        real_url, display_url = https_url("myorg", "myrepo")
        assert "secret_token_abc" not in display_url
        assert "github.com/myorg/myrepo" in display_url
        # The token never travels in a URL: git gets it per command as an
        # HTTP header scoped to the forge host (forge.git_auth_env).
        assert "secret_token_abc" not in real_url
        assert real_url == display_url

    def test_ssh_url_format(self):
        assert ssh_url("myorg", "myrepo") == "git@github.com:myorg/myrepo.git"

    def test_candidate_urls_ssh_first_https_second(self, monkeypatch):
        monkeypatch.setenv("GITHUB_TOKEN", "secret_token_abc")
        cands = candidate_urls("myorg", "myrepo")
        assert [c[2] for c in cands] == ["ssh", "https"]
        # SSH candidate: real == display, no token.
        assert cands[0][0] == "git@github.com:myorg/myrepo.git"
        assert cands[0][0] == cands[0][1]
        # HTTPS candidate: no token in either URL; it reaches git through
        # the environment as an extraHeader, never through the URL.
        assert "secret_token_abc" not in cands[1][0]
        assert "secret_token_abc" not in cands[1][1]


class TestMissingVersion:
    """The repo exists, the tag does not.

    The command keeps its historical fallback to the default branch, with a
    warning. A caller that is about to pin the version (feature:attach) asks
    for the exact one and gets CLONE_REF_NOT_FOUND back instead, with nothing
    left in the cache under that version's name.
    """

    def _git(self, calls):
        def run(cmd, **kwargs):
            calls.append(cmd)
            if "--branch" in cmd:
                return MagicMock(
                    returncode=128,
                    stderr="fatal: Remote branch v9.9.9 not found in upstream origin",
                    stdout="",
                )
            os.makedirs(cmd[-1], exist_ok=True)
            return MagicMock(returncode=0, stderr="", stdout="")

        return run

    def test_the_command_falls_back_to_the_default_branch(self, workspace):
        calls = []
        with (
            patch(_REQUIRE_TOOL),
            patch(_READONLY),
            patch(_RUN, side_effect=self._git(calls)),
        ):
            result = CliRunner(mix_stderr=False).invoke(
                feature_clone, ["testns/myrepo@v9.9.9"]
            )

        assert result.exit_code == 0, result.output
        assert "not found" in result.output
        assert any("--branch" not in cmd for cmd in calls)
        assert (
            workspace / ".splent_cache" / "features" / "testns" / "myrepo@v9.9.9"
        ).is_dir()

    def test_a_caller_that_needs_the_exact_version_is_told_it_is_missing(
        self, workspace
    ):
        calls = []
        with (
            patch(_REQUIRE_TOOL),
            patch(_READONLY),
            patch(_RUN, side_effect=self._git(calls)),
        ):
            outcome = feature_clone.callback(
                full_name="testns/myrepo@v9.9.9", allow_default_branch=False
            )

        assert outcome == CLONE_REF_NOT_FOUND
        # Never retried without the tag.
        assert calls and all("--branch" in cmd for cmd in calls)
        cache = workspace / ".splent_cache" / "features" / "testns"
        assert not (cache / "myrepo@v9.9.9").exists()

    def test_a_clone_that_finds_the_version_reports_success(self, workspace):
        def git(cmd, **kwargs):
            os.makedirs(cmd[-1], exist_ok=True)
            return MagicMock(returncode=0, stderr="", stdout="")

        with patch(_REQUIRE_TOOL), patch(_READONLY), patch(_RUN, side_effect=git):
            outcome = feature_clone.callback(
                full_name="testns/myrepo@v1.0.0", allow_default_branch=False
            )

        assert outcome == CLONE_SUCCESS
        assert (
            workspace / ".splent_cache" / "features" / "testns" / "myrepo@v1.0.0"
        ).is_dir()


class TestRepoNotFound:
    def test_shows_clean_error_when_repo_not_found(self, tmp_path, monkeypatch):
        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        runner = CliRunner(mix_stderr=False)

        # The clone now runs through git_url.clone, which shells out via the
        # proc.run wrapper (imported into git_url as `run`). Patch that and
        # require_tool so a host without git doesn't short-circuit first.
        with (
            patch("splent_cli.commands.feature.feature_clone.require_tool"),
            patch("splent_cli.utils.git_url.run") as mock_run,
        ):
            mock_run.return_value = MagicMock(
                returncode=128,
                stderr="fatal: repository not found",
                stdout="",
            )
            result = runner.invoke(feature_clone, ["splent-io/nonexistent@v1.0.0"])

        assert result.exit_code == 1
        assert "not found" in result.output.lower() or "❌" in result.output
        # Crucially: no traceback
        assert "Traceback" not in result.output
        assert "CalledProcessError" not in result.output
