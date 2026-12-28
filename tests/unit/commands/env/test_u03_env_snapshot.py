"""env:list compares .env against the shell, not against itself.

cli.py (and framework modules it imports) run load_dotenv() before any
command, so every .env key was already in os.environ when env:list read it.
The '·' indicator and --unset could never report anything. The CLI now keeps
the environment it was started with (splent_cli.SHELL_ENV), taken before any
.env is read, and compares against that.
"""

import os
import subprocess
import sys
import textwrap

import pytest
from click.testing import CliRunner

import splent_cli
from splent_cli import cli as cli_module


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


@pytest.fixture
def real_cli(monkeypatch):
    """The real `splent` group, with feature discovery (which would build the
    product's app) switched off."""
    monkeypatch.setattr(cli_module.cli, "_load_feature_commands", lambda: {})
    return cli_module.cli


@pytest.fixture
def shell(monkeypatch):
    """Set what the shell exported before the CLI started."""

    def _set(values: dict):
        monkeypatch.setattr(splent_cli, "SHELL_ENV", dict(values), raising=False)

    return _set


def _loaded_by_dotenv(monkeypatch, **values):
    """What cli.py's load_dotenv() does to the process environment."""
    for key, value in values.items():
        monkeypatch.setenv(key, value)


# ---------------------------------------------------------------------------
# Through the real group, after the CLI loaded .env itself
# ---------------------------------------------------------------------------


class TestThroughTheRealGroup:
    def test_env_list_marks_a_key_the_shell_never_exported(
        self, runner, real_cli, workspace, monkeypatch
    ):
        (workspace / ".env").write_text("U03_FILE_ONLY=from_file\n")
        _loaded_by_dotenv(monkeypatch, U03_FILE_ONLY="from_file")

        result = runner.invoke(real_cli, ["env:list", "--no-mask"])

        assert result.exit_code == 0, result.output
        line = next(x for x in result.output.splitlines() if "U03_FILE_ONLY" in x)
        assert "·" in line
        assert "✔" not in line

    def test_env_list_unset_lists_a_key_the_shell_never_exported(
        self, runner, real_cli, workspace, monkeypatch
    ):
        (workspace / ".env").write_text("U03_FILE_ONLY=from_file\n")
        _loaded_by_dotenv(monkeypatch, U03_FILE_ONLY="from_file")

        result = runner.invoke(real_cli, ["env:list", "--unset", "--keys-only"])

        assert result.exit_code == 0, result.output
        assert "U03_FILE_ONLY" in result.output.split()
        assert "All variables are set" not in result.output


def test_the_snapshot_is_taken_before_any_env_file_is_loaded(tmp_path):
    """End to end in a child process: the real import chain (cli.py, the
    framework modules it pulls in) loads .env, and env:list --unset still
    names the key the shell never exported. find_dotenv is pointed at a
    scratch file, so the developer's workspace .env is never read."""
    env_file = tmp_path / ".env"
    env_file.write_text("U03_CHILD_ONLY=from_file\nU03_EXPORTED=same\n")
    script = textwrap.dedent(
        f"""
        from splent_framework.utils import workspace_env
        workspace_env.find_dotenv = lambda *a, **k: {str(env_file)!r}
        import os, sys
        from splent_cli.cli import cli
        assert os.environ.get("U03_CHILD_ONLY") == "from_file", "not loaded"
        sys.argv = ["splent", "env:list", "--unset", "--keys-only"]
        cli()
        """
    )
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "WORKING_DIR": str(tmp_path),
        "SPLENT_APP": "",
        "U03_EXPORTED": "same",
    }
    proc = subprocess.run(
        [sys.executable, "-I", "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout.split() == ["U03_CHILD_ONLY"]


# ---------------------------------------------------------------------------
# env:list parses the file and runs nothing
# ---------------------------------------------------------------------------


class TestEnvListParsing:
    def _line(self, runner, workspace, content, shell, values, key):
        from splent_cli.commands.env.env_list import env_list

        (workspace / ".env").write_text(content)
        shell(values)
        result = runner.invoke(env_list, [])
        assert result.exit_code == 0, result.output
        lines = result.output.splitlines()
        at = next(n for n, line in enumerate(lines) if f" {key} " in line)
        return lines[at], lines[at + 1]

    def test_it_never_executes_keys(self, runner, workspace, shell):
        marker = workspace / "PWNED"
        content = f"A$(touch {marker})=1\nGOOD=1\n"
        line, _ = self._line(runner, workspace, content, shell, {"GOOD": "1"}, "GOOD")
        assert not marker.exists()
        assert "✔" in line

    @pytest.mark.parametrize(
        "content, value",
        [
            ("NAME='abc'\n", "abc"),
            ('NAME="x y"\n', "x y"),
            ("export NAME=bar\n", "bar"),
            ('NAME="a  b   *"\n', "a  b   *"),
        ],
    )
    def test_a_quoted_or_exported_value_matches(
        self, runner, workspace, shell, content, value
    ):
        line, _ = self._line(runner, workspace, content, shell, {"NAME": value}, "NAME")
        assert "✔" in line
        assert value in line

    def test_a_value_that_differs_shows_both(self, runner, workspace, shell):
        line, below = self._line(
            runner, workspace, "APP_ENV=dev\n", shell, {"APP_ENV": "prod"}, "APP_ENV"
        )
        assert "≠" in line and "dev" in line
        assert below.strip() == "in the shell, prod"


# ---------------------------------------------------------------------------
# Secrets are masked with the shared rule
# ---------------------------------------------------------------------------


def _shown(length: int) -> int:
    """How many leading characters the shared mask may show."""
    return 0 if length < 12 else min(4, length // 8)


@pytest.mark.parametrize("length", [1, 6, 8, 9, 11, 12, 16, 40])
def test_env_list_never_prints_a_secret(runner, workspace, shell, length):
    from splent_cli.commands.env.env_list import env_list

    secret = "Zq7Hunter2Hunt9xYwVb3Kp0LmNo4RsTu5Wv6XyAb1C"[:length]
    (workspace / ".env").write_text(
        f"DB_PASSWORD={secret}\nREDIS_URL=redis://u:{secret}@redis:6379/0\n"
    )
    shell({"DB_PASSWORD": "shell" + secret})
    result = runner.invoke(env_list, [])
    assert result.exit_code == 0, result.output
    assert secret not in result.output
    assert secret[: _shown(length) + 2] not in result.output
    assert "redis://u:****@redis:6379/0" in result.output
