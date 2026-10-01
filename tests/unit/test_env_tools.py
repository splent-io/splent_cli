"""Host-side .env tooling (scripts/env_tools.sh)."""

import shutil
import subprocess
from pathlib import Path

import pytest

CLI_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def workspace(tmp_path):
    """A throwaway workspace holding a copy of splent_cli's scripts and template."""
    cli = tmp_path / "splent_cli"
    (cli / "scripts").mkdir(parents=True)
    shutil.copy(CLI_ROOT / "scripts" / "env_tools.sh", cli / "scripts")
    shutil.copy(CLI_ROOT / ".env.example", cli / ".env.example")
    return tmp_path


def _run(workspace, *args):
    return subprocess.run(
        ["bash", str(workspace / "splent_cli" / "scripts" / "env_tools.sh"), *args],
        capture_output=True,
        text=True,
    )


def test_fix_workdir_on_new_workspace_has_no_shell_errors(workspace):
    result = _run(workspace, "fix-workdir")

    assert result.returncode == 0
    assert "integer" not in result.stderr
    assert "entero" not in result.stderr
    assert result.stderr == ""
    env = (workspace / ".env").read_text()
    assert f"SPLENT_HOST_PROJECT_DIR={workspace}" in env


def test_fix_workdir_is_idempotent(workspace):
    _run(workspace, "fix-workdir")
    result = _run(workspace, "fix-workdir")

    assert result.stderr == ""
    assert "already correct" in result.stdout
    env = (workspace / ".env").read_text()
    assert env.count("SPLENT_HOST_PROJECT_DIR=") == 1
