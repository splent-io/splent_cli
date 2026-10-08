"""
Tests for the env:show command.

env:show reads .env and compares each variable against the environment the
CLI was started with (splent_cli.SHELL_ENV, taken before any .env is loaded).
The tests set that snapshot directly; no subprocess is involved.
"""

import pytest
from click.testing import CliRunner

import splent_cli
from splent_cli.commands.env.env_show import env_show


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


def _run(runner, workspace, monkeypatch, env_content, shell_values: dict):
    (workspace / ".env").write_text(env_content)
    monkeypatch.setattr(splent_cli, "SHELL_ENV", dict(shell_values))
    return runner.invoke(env_show, [])


# ---------------------------------------------------------------------------
# Masking, the shared rule in utils/redact.py
# ---------------------------------------------------------------------------


class TestMask:
    def test_long_sensitive_value_is_masked(self, runner, workspace, monkeypatch):
        value = "my_secret_value_123_abcdefghijklm"  # 33 characters
        result = _run(
            runner, workspace, monkeypatch, f"API_KEY={value}\n", {"API_KEY": value}
        )
        assert "✅ API_KEY = my_s****jklm" in result.output
        assert value not in result.output

    def test_short_sensitive_value_is_stars(self, runner, workspace, monkeypatch):
        result = _run(runner, workspace, monkeypatch, "TOKEN=s3cr3t\n", {})
        assert "   .env: ****" in result.output
        assert "s3cr3t" not in result.output

    def test_eleven_characters_show_nothing(self, runner, workspace, monkeypatch):
        """The old rule kept six and four characters, ten of eleven."""
        result = _run(runner, workspace, monkeypatch, "DB_PASSWORD=Hunter2Hunt\n", {})
        assert "   .env: ****" in result.output
        assert "Hunt" not in result.output

    def test_non_sensitive_value_unchanged(self, runner, workspace, monkeypatch):
        result = _run(
            runner,
            workspace,
            monkeypatch,
            "APP_NAME=hello_world\n",
            {"APP_NAME": "hello_world"},
        )
        assert "✅ APP_NAME = hello_world" in result.output


# ---------------------------------------------------------------------------
# No .env file
# ---------------------------------------------------------------------------


class TestNoEnvFile:
    def test_exits_when_no_env_file(self, runner, workspace):
        result = runner.invoke(env_show, [])
        assert result.exit_code == 1
        assert "No .env" in result.output


# ---------------------------------------------------------------------------
# Variable comparison scenarios
# ---------------------------------------------------------------------------


class TestVariableComparison:
    @pytest.fixture(autouse=True)
    def _monkeypatch(self, monkeypatch):
        self.monkeypatch = monkeypatch

    def _invoke_with_env(self, runner, workspace, env_content, shell_values: dict):
        """Helper: write .env and set what the shell exported."""
        return _run(runner, workspace, self.monkeypatch, env_content, shell_values)

    def test_loaded_and_matching_shows_checkmark(self, runner, workspace):
        result = self._invoke_with_env(
            runner,
            workspace,
            "APP_NAME=myapp\n",
            {"APP_NAME": "myapp"},
        )
        assert result.exit_code == 0
        assert "APP_NAME" in result.output
        # ✅ appears for matching
        assert "✅" in result.output

    def test_not_loaded_shows_warning(self, runner, workspace):
        result = self._invoke_with_env(
            runner,
            workspace,
            "MISSING_VAR=somevalue\n",
            {"MISSING_VAR": ""},  # empty → not loaded
        )
        assert result.exit_code == 0
        assert "not loaded" in result.output

    def test_differs_shows_diff_message(self, runner, workspace):
        result = self._invoke_with_env(
            runner,
            workspace,
            "APP_ENV=dev\n",
            {"APP_ENV": "prod"},  # different value
        )
        assert result.exit_code == 0
        assert (
            "differs" in result.output.lower() or "loaded but differs" in result.output
        )

    def test_shows_tip_at_end(self, runner, workspace):
        result = self._invoke_with_env(
            runner,
            workspace,
            "APP_NAME=myapp\n",
            {"APP_NAME": "myapp"},
        )
        assert "source .env" in result.output

    def test_skips_comment_lines(self, runner, workspace):
        result = self._invoke_with_env(
            runner,
            workspace,
            "# This is a comment\nAPP_NAME=myapp\n",
            {"APP_NAME": "myapp"},
        )
        assert result.exit_code == 0
        # Comment should not appear as a variable
        assert "This is a comment" not in result.output

    def test_skips_lines_without_equals(self, runner, workspace):
        result = self._invoke_with_env(
            runner,
            workspace,
            "NOEQUALS\nAPP_NAME=myapp\n",
            {"APP_NAME": "myapp"},
        )
        assert result.exit_code == 0
        assert "NOEQUALS" not in result.output

    def test_empty_shell_value_treated_as_not_loaded(self, runner, workspace):
        result = self._invoke_with_env(
            runner, workspace, "MY_VAR=value\n", {"MY_VAR": ""}
        )
        assert result.exit_code == 0
        assert "MY_VAR not loaded" in result.output
