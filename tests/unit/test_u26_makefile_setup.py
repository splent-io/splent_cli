"""P12-22: the gate in front of make setup-rebuild, pinned without Docker.

setup-rebuild runs `docker compose down -v` and `docker image prune -a -f`.
_confirm-rebuild is the only thing in front of them, so its contract is
pinned here: it is the first prerequisite, it refuses without a TTY unless
FORCE or CI is set, and nothing destructive runs while it is being asked.

Every make call runs in a copy of the Makefiles, with a docker stub first on
PATH that records any call, so the tests can never reach a real daemon.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

CLI_ROOT = Path(__file__).resolve().parents[2]
MAKE = shutil.which("make")

pytestmark = pytest.mark.skipif(MAKE is None, reason="make is not installed")


@pytest.fixture(scope="module")
def cli_copy(tmp_path_factory):
    root = tmp_path_factory.mktemp("u26make")
    cli = root / "splent_cli"
    cli.mkdir()
    shutil.copy(CLI_ROOT / "Makefile", cli / "Makefile")
    shutil.copytree(CLI_ROOT / "makefiles", cli / "makefiles")
    stub_dir = root / "stubs"
    stub_dir.mkdir()
    log = root / "docker.log"
    docker = stub_dir / "docker"
    docker.write_text(f'#!/bin/sh\necho "docker $*" >> "{log}"\nexit 1\n')
    docker.chmod(0o755)
    return cli, stub_dir, log


def _make(cli_copy, *args, extra_env=None):
    cli, stub_dir, _ = cli_copy
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("FORCE", "CI", "MAKEFLAGS", "MAKELEVEL", "MFLAGS")
    }
    env["PATH"] = f"{stub_dir}{os.pathsep}{env.get('PATH', '')}"
    env.update(extra_env or {})
    with open(os.devnull) as devnull:
        return subprocess.run(
            [MAKE, *args],
            cwd=cli,
            stdin=devnull,
            capture_output=True,
            text=True,
            env=env,
        )


def _docker_calls(cli_copy):
    log = cli_copy[2]
    return log.read_text() if log.exists() else ""


def test_setup_rebuild_lists_confirm_first():
    text = (CLI_ROOT / "makefiles" / "Makefile.setup").read_text()
    match = re.search(r"^setup-rebuild:\s*([^#\n]*)", text, re.M)
    assert match
    prereqs = match.group(1).split()
    assert prereqs[0] == "_confirm-rebuild"


def test_make_n_setup_rebuild_runs_the_gate_before_anything(cli_copy):
    result = _make(cli_copy, "-n", "setup-rebuild")

    assert result.returncode == 0, result.stderr
    out = result.stdout
    gate = out.find("no TTY to confirm")
    assert gate != -1, out
    for later in ("env_tools.sh fix-workdir", "down -v", "image prune -a -f"):
        pos = out.find(later)
        assert pos != -1, later
        assert gate < pos, later
    assert _docker_calls(cli_copy) == ""


def test_confirm_rebuild_refuses_without_tty(cli_copy):
    result = _make(cli_copy, "_confirm-rebuild")

    assert result.returncode != 0
    assert "no TTY to confirm" in result.stdout
    assert "FORCE=1" in result.stdout
    assert _docker_calls(cli_copy) == ""


@pytest.mark.parametrize("var", ["FORCE", "CI"])
def test_confirm_rebuild_is_bypassed_by_force_or_ci(cli_copy, var):
    result = _make(cli_copy, "_confirm-rebuild", extra_env={var: "1"})

    assert result.returncode == 0, result.stdout + result.stderr
    assert "no TTY" not in result.stdout
    assert _docker_calls(cli_copy) == ""


def test_setup_rebuild_without_tty_stops_before_docker(cli_copy):
    result = _make(cli_copy, "setup-rebuild")

    assert result.returncode != 0
    assert "no TTY to confirm" in result.stdout
    assert _docker_calls(cli_copy) == ""
    assert not (cli_copy[0].parent / ".env").exists()
