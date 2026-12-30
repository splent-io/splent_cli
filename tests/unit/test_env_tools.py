"""Host-side .env tooling (scripts/env_tools.sh)."""

import os
import shutil
import stat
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


# ---------------------------------------------------------------------------
# Helpers for the cases below
# ---------------------------------------------------------------------------


def _env(workspace):
    return workspace / ".env"


def _good_env(workspace, extra=""):
    """A .env that passes check with no hard problem."""
    _run(workspace, "fix-workdir")
    if extra:
        with open(_env(workspace), "a") as fh:
            fh.write(extra)


needs_non_root = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="root ignores file permissions",
)


# ---------------------------------------------------------------------------
# P03-02: an unreadable or unwritable .env is never replaced
# ---------------------------------------------------------------------------


@needs_non_root
@pytest.mark.parametrize("command", ["fix-workdir", "fix-app", "fix-env"])
def test_fix_refuses_unreadable_env(workspace, command):
    secrets = "SPLENT_FORGE_TOKEN=secret\nTWINE_PASSWORD=pypi-x\nSPLENT_APP=gone\n"
    env = _env(workspace)
    env.write_text(secrets)
    env.chmod(0o000)
    try:
        result = _run(workspace, command)
    finally:
        env.chmod(0o600)

    assert result.returncode == 1
    assert env.read_text() == secrets
    assert "[✔]" not in result.stdout
    assert sorted(p.name for p in workspace.iterdir()) == [".env", "splent_cli"]


@needs_non_root
def test_fix_workdir_refuses_unwritable_env(workspace):
    env = _env(workspace)
    env.write_text("SPLENT_FORGE_TOKEN=secret\n")
    env.chmod(0o400)
    try:
        result = _run(workspace, "fix-workdir")
    finally:
        env.chmod(0o600)

    assert result.returncode == 1
    assert env.read_text() == "SPLENT_FORGE_TOKEN=secret\n"


def test_check_fails_on_unreadable_env(workspace):
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root ignores file permissions")
    env = _env(workspace)
    env.write_text("WORKING_DIR=/workspace\n")
    env.chmod(0o000)
    try:
        result = _run(workspace, "check")
    finally:
        env.chmod(0o600)
    assert result.returncode == 1


def test_upsert_keeps_mode_and_leaves_no_temp_file(workspace):
    env = _env(workspace)
    env.write_text("SPLENT_FORGE_TOKEN=secret\n")
    env.chmod(0o640)

    result = _run(workspace, "fix-workdir")

    assert result.returncode == 0, result.stderr
    assert stat.S_IMODE(env.stat().st_mode) == 0o640
    assert "SPLENT_FORGE_TOKEN=secret" in env.read_text()
    assert sorted(p.name for p in workspace.iterdir()) == [".env", "splent_cli"]


def test_upsert_through_symlink_keeps_the_target_mode(workspace):
    real = workspace / "real.env"
    real.write_text("SPLENT_FORGE_TOKEN=secret\n")
    real.chmod(0o600)
    env = _env(workspace)
    env.symlink_to(real)

    result = _run(workspace, "fix-workdir")

    assert result.returncode == 0, result.stderr
    assert "SPLENT_FORGE_TOKEN=secret" in env.read_text()
    assert stat.S_IMODE(env.stat().st_mode) & 0o077 == 0
    assert stat.S_IMODE(os.lstat(env).st_mode) & 0o077 == 0


# ---------------------------------------------------------------------------
# P03-12: one key-matching rule, so fix-workdir converges on indented lines
# ---------------------------------------------------------------------------


def test_fix_workdir_collapses_indented_duplicate(workspace):
    _env(workspace).write_text("  WORKING_DIR=/old\nWORKING_DIR=/workspace\n")

    first = _run(workspace, "fix-workdir")
    assert first.returncode == 0, first.stderr
    env = _env(workspace).read_text()
    assert env.count("WORKING_DIR=") == 1
    assert "WORKING_DIR=/workspace" in env
    assert "/old" not in env

    second = _run(workspace, "fix-workdir")
    assert "WORKING_DIR already correct" in second.stdout
    assert "collapsed" not in second.stdout
    assert _run(workspace, "check").returncode == 0


def test_fix_workdir_replaces_indented_definition(workspace):
    _env(workspace).write_text("   WORKING_DIR=/old\n")

    _run(workspace, "fix-workdir")

    lines = _env(workspace).read_text().splitlines()
    assert "WORKING_DIR=/workspace" in lines
    assert not any("/old" in line for line in lines)


# ---------------------------------------------------------------------------
# P03-16 / D06-22: check exit codes, the other commands, --embed, .vagrant
# ---------------------------------------------------------------------------


def test_check_passes_on_a_prepared_env(workspace):
    _good_env(workspace)
    result = _run(workspace, "check")
    assert result.returncode == 0, result.stdout
    assert result.stderr == ""


def test_check_duplicate_key_exits_1(workspace):
    _good_env(workspace, "TWINE_PASSWORD=again\n")
    result = _run(workspace, "check")
    assert result.returncode == 1
    assert "Duplicate variable 'TWINE_PASSWORD'" in result.stdout


def test_check_malformed_line_exits_1(workspace):
    _good_env(workspace, "this line has no equals sign\n")
    result = _run(workspace, "check")
    assert result.returncode == 1
    assert "Malformed line(s)" in result.stdout


def test_check_embedded_exit_code_follows_hard_problems(workspace):
    _good_env(workspace, "TWINE_PASSWORD=again\n")
    result = _run(workspace, "check", "--embed")
    assert result.returncode == 1
    assert "SPLENT .env check" not in result.stdout


def test_check_missing_env_exits_1(workspace):
    result = _run(workspace, "check")
    assert result.returncode == 1
    assert ".env not found" in result.stdout


def test_check_missing_env_exits_0_when_embedded(workspace):
    """make preflight before make setup: the documented first step."""
    result = _run(workspace, "check", "--embed")
    assert result.returncode == 0, result.stdout
    assert ".env not created yet" in result.stdout
    assert not _env(workspace).exists()


def test_fix_app_clears_dangling_product(workspace):
    _good_env(workspace, "SPLENT_APP=gone_app\n")
    result = _run(workspace, "fix-app")

    assert result.returncode == 0, result.stderr
    assert "Cleared dangling SPLENT_APP='gone_app'" in result.stdout
    assert "SPLENT_APP" not in _env(workspace).read_text()


def test_fix_app_keeps_valid_product(workspace):
    (workspace / "my_app").mkdir()
    _good_env(workspace, "SPLENT_APP=my_app\n")
    result = _run(workspace, "fix-app")

    assert result.returncode == 0, result.stderr
    assert "is valid" in result.stdout
    assert "SPLENT_APP=my_app" in _env(workspace).read_text()


def test_fix_env_creates_env_from_template_and_passes(workspace):
    result = _run(workspace, "fix-env")

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stderr == ""
    assert "Created .env from .env.example" in result.stdout
    env = _env(workspace).read_text()
    assert "WORKING_DIR=/workspace" in env
    assert f"SPLENT_HOST_PROJECT_DIR={workspace}" in env


def test_unknown_command_exits_2(workspace):
    result = _run(workspace, "bogus")
    assert result.returncode == 2
    assert "Unknown command: 'bogus'" in result.stdout
    assert not _env(workspace).exists()


def test_vagrant_workspace_points_host_dir_at_workspace(workspace):
    (workspace / ".vagrant").mkdir()
    result = _run(workspace, "fix-workdir")

    assert result.returncode == 0, result.stderr
    assert "SPLENT_HOST_PROJECT_DIR=/workspace" in _env(workspace).read_text()
    assert _run(workspace, "check").returncode == 0


# ---------------------------------------------------------------------------
# P03-23: one KEY definition for the malformed test; ', ' separators
# ---------------------------------------------------------------------------


def test_check_flags_key_with_space_as_malformed(workspace):
    _good_env(workspace, "DB HOST=db\n")
    result = _run(workspace, "check")
    assert result.returncode == 1
    assert "Malformed line(s)" in result.stdout


def test_check_names_spaces_around_equals_in_the_hint(workspace):
    _good_env(workspace, "DB_HOST = db\n")
    result = _run(workspace, "check")
    assert result.returncode == 1
    assert "Malformed line(s)" in result.stdout
    assert "no spaces around =" in result.stdout


def test_check_accepts_indented_key_and_export_prefix(workspace):
    _good_env(workspace, "  SPLENT_ENV=dev\nexport SPLENT_APP=\n")
    result = _run(workspace, "check")
    assert "Malformed" not in result.stdout
    assert result.returncode == 0, result.stdout


def test_missing_keys_list_is_comma_separated(workspace):
    _env(workspace).write_text("WORKING_DIR=/workspace\n")
    result = _run(workspace, "check")

    line = next(ln for ln in result.stdout.splitlines() if "missing here" in ln)
    listed = line.split("missing here", 1)[1].lstrip(": ")
    keys = listed.split(", ")
    assert "SPLENT_FORGE_TOKEN" in keys
    # Nobody has to choose a host.
    assert "SPLENT_FORGE_HOST" not in keys
    assert "TWINE_PASSWORD" in keys
    assert all(" " not in k and "," not in k for k in keys)


# ---------------------------------------------------------------------------
# P03-21: keys the docs tell users to add are not reported as typos
# ---------------------------------------------------------------------------


def test_check_accepts_documented_keys(workspace):
    _good_env(
        workspace,
        "DOCKERHUB_USERNAME=me\nDOCKERHUB_PASSWORD=pw\n"
        "PYPI_USERNAME=__token__\nPYPI_PASSWORD=pypi-x\n"
        "SPLENT_FORGE_KIND=forgejo\nSPLENT_FORGE_HOST=git.example.org\n",
    )
    result = _run(workspace, "check")
    assert "unknown keys" not in result.stdout
    assert result.returncode == 0


def test_check_still_reports_marketplace_token_in_env(workspace):
    _good_env(workspace, "SPLENT_MARKETPLACE_TOKEN=abc\n")
    result = _run(workspace, "check")
    assert "SPLENT_MARKETPLACE_TOKEN" in result.stdout


def test_env_example_documents_the_extra_keys():
    text = (CLI_ROOT / ".env.example").read_text()
    for key in (
        "DOCKERHUB_USERNAME",
        "DOCKERHUB_PASSWORD",
        "PYPI_USERNAME",
        "PYPI_PASSWORD",
    ):
        assert f"# {key}=" in text, key
    assert "SPLENT_MARKETPLACE_TOKEN" not in text


# ---------------------------------------------------------------------------
# P03-26: a path bash would split is written quoted and read back intact
# ---------------------------------------------------------------------------


@pytest.fixture
def spaced_workspace(tmp_path):
    ws = tmp_path / "my projects" / "ws"
    cli = ws / "splent_cli"
    (cli / "scripts").mkdir(parents=True)
    shutil.copy(CLI_ROOT / "scripts" / "env_tools.sh", cli / "scripts")
    shutil.copy(CLI_ROOT / ".env.example", cli / ".env.example")
    return ws


def test_fix_workdir_path_with_space_survives_source(spaced_workspace):
    ws = spaced_workspace
    result = _run(ws, "fix-workdir")
    assert result.returncode == 0, result.stderr

    sourced = subprocess.run(
        [
            "bash",
            "-c",
            'set -a; . "$1"; printf "%s" "$SPLENT_HOST_PROJECT_DIR"',
            "_",
            str(ws / ".env"),
        ],
        capture_output=True,
        text=True,
    )
    assert sourced.stderr == ""
    assert sourced.stdout == str(ws)

    from dotenv import dotenv_values

    assert dotenv_values(ws / ".env")["SPLENT_HOST_PROJECT_DIR"] == str(ws)

    check = _run(ws, "check")
    assert "stale" not in check.stdout
    assert check.returncode == 0, check.stdout
    again = _run(ws, "fix-workdir")
    assert "SPLENT_HOST_PROJECT_DIR already correct" in again.stdout


def test_plain_path_stays_unquoted(workspace):
    _run(workspace, "fix-workdir")
    assert f"SPLENT_HOST_PROJECT_DIR={workspace}\n" in _env(workspace).read_text()


def test_check_reads_a_hand_quoted_value(workspace):
    _good_env(workspace)
    env = _env(workspace)
    text = env.read_text().replace(
        f"SPLENT_HOST_PROJECT_DIR={workspace}",
        f"SPLENT_HOST_PROJECT_DIR='{workspace}'",
    )
    env.write_text(text)
    result = _run(workspace, "check")
    assert "stale" not in result.stdout
    assert result.returncode == 0


# ---------------------------------------------------------------------------
# tokens: the sessions of gh and glab
# ---------------------------------------------------------------------------


def _tokens(workspace, tmp_path, **tools):
    """Run ``tokens`` with only the vendors' tools given, as shell scripts."""
    folder = tmp_path / "bin"
    folder.mkdir(exist_ok=True)
    # Without a session, so the machine's own tools never answer.
    for name in ("gh", "glab"):
        tool = folder / name
        tool.write_text("#!/bin/sh\n" + tools.get(name, "exit 1") + "\n")
        tool.chmod(0o755)
    return subprocess.run(
        ["bash", str(workspace / "splent_cli/scripts/env_tools.sh"), "tokens"],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{folder}{os.pathsep}{os.environ['PATH']}"},
    )


GH = 'case "$1" in auth) echo gho_secret ;; api) echo alice ;; esac'
GLAB = 'case "$3" in token) echo glpat-secret ;; user) echo bob ;; esac'


def test_tokens_takes_the_open_sessions_and_never_prints_them(workspace, tmp_path):
    result = _tokens(workspace, tmp_path, gh=GH, glab=GLAB)

    assert result.returncode == 0, result.stderr
    env = _env(workspace).read_text().splitlines()
    assert "GITHUB_TOKEN=gho_secret" in env and "GITHUB_USER=alice" in env
    assert "GITLAB_TOKEN=glpat-secret" in env and "GITLAB_USER=bob" in env
    assert "secret" not in result.stdout + result.stderr
    assert "unknown keys" not in _run(workspace, "check").stdout


def test_tokens_keeps_the_one_there_is(workspace, tmp_path):
    _good_env(workspace, "GITHUB_TOKEN=mine\n")
    _tokens(workspace, tmp_path, gh=GH)

    env = _env(workspace).read_text()
    assert "GITHUB_TOKEN=mine" in env and "gho_secret" not in env


def test_tokens_without_a_session_changes_nothing(workspace, tmp_path):
    _good_env(workspace)
    before = _env(workspace).read_text()
    result = _tokens(workspace, tmp_path)

    assert result.returncode == 0
    assert "gh auth login" in result.stdout and "glab auth login" in result.stdout
    assert _env(workspace).read_text() == before


def test_check_knows_the_token_of_any_host(workspace):
    _good_env(
        workspace, "SPLENT_TOKEN_git_example_org=x\nSPLENT_USER_git_example_org=y\n"
    )
    assert "unknown keys" not in _run(workspace, "check").stdout
