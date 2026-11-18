"""Container shell bootstrap and host pre-flight, exercised without Docker.

- setup_prompt.sh (P12-13): the .bashrc block must load /workspace/.env
  without running it as shell code, act only in interactive shells (root's
  .bashrc has no guard of its own), and installing it again must leave the
  same file.
- cli-entrypoint.sh (P12-30): the runtime UID comes from the workspace owner
  when HOST_UID is unset, and the chown never reaches the bind-mounted
  ~/.gitconfig nor walks across mounts. The prompt block is refreshed from
  the mounted CLI for splent and root at every start.
- preflight_cli.sh (P12-22, D06-22): exit codes with and without docker, and
  the documented "before make setup" run on a workspace with no .env.
"""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

CLI_ROOT = Path(__file__).resolve().parents[2]
SETUP_PROMPT = CLI_ROOT / "scripts" / "setup_prompt.sh"
ENTRYPOINT = CLI_ROOT / "docker" / "entrypoints" / "cli-entrypoint.sh"
BASH = shutil.which("bash")


# One multi-call stub, reached through symlinks named after each command. macOS
# scans every new executable on its first run, which costs seconds per file,
# so the stubs are one file created once per module rather than one per name
# per test.
MULTISTUB = r"""#!BASH
name="${0##*/}"
[ -n "${STUB_LOG:-}" ] && printf '%s\n' "$name $*" >> "$STUB_LOG"
case "$name" in
  id)
    f="${STUB_STATE:-/nonexistent}$1"
    if [ -f "$f" ]; then read -r v < "$f"; echo "$v"; else echo 1000; fi ;;
  usermod)
    case "$1" in
      -u|-g) [ -n "${STUB_STATE:-}" ] && printf '%s\n' "$2" > "$STUB_STATE$1" ;;
    esac ;;
  getent) exit 2 ;;
  stat)
    case "$2:$3" in
      %u:/workspace) printf '%s\n' "${STUB_WS_UID:-}" ;;
      %g:/workspace) printf '%s\n' "${STUB_WS_GID:-}" ;;
      %d:*) case " ${STUB_MOUNTED:-} " in *" $3 "*) echo 99 ;; *) echo 1 ;; esac ;;
      *) echo 0 ;;
    esac ;;
  docker)
    case "$*" in
      "--version") echo "Docker version 0.0-stub" ;;
      "compose version --short") echo "2.0.0-stub" ;;
    esac ;;
esac
exit 0
"""

ENTRY_STUBS = (
    "mkdir",
    "touch",
    "chown",
    "find",
    "groupmod",
    "groupadd",
    "git",
    "runuser",
    "getent",
    "usermod",
    "id",
    "stat",
)
REAL_TOOLS = (
    "bash",
    "grep",
    "sed",
    "sort",
    "uniq",
    "comm",
    "cut",
    "paste",
    "cat",
    "dirname",
    "git",
    "stat",
    "chmod",
    "mktemp",
    "mv",
    "rm",
    "cp",
)


@pytest.fixture(scope="module")
def bins(tmp_path_factory):
    """entry: stubs for the entrypoint; docker: a docker stub; tools: real tools."""
    root = tmp_path_factory.mktemp("u26bins")
    stub = root / "multistub"
    stub.write_text(MULTISTUB.replace("BASH", BASH, 1))
    stub.chmod(0o755)
    dirs = {name: root / name for name in ("entry", "docker", "tools")}
    for d in dirs.values():
        d.mkdir()
    for name in ENTRY_STUBS:
        (dirs["entry"] / name).symlink_to(stub)
    (dirs["entry"] / "cut").symlink_to(shutil.which("cut"))
    (dirs["docker"] / "docker").symlink_to(stub)
    for name in REAL_TOOLS:
        real = shutil.which(name)
        assert real, name
        (dirs["tools"] / name).symlink_to(real)
    return dirs


# ---------------------------------------------------------------------------
# setup_prompt.sh
# ---------------------------------------------------------------------------


def _bashrc_block() -> str:
    text = SETUP_PROMPT.read_text()
    match = re.search(r"<<'EOF' >> \"\$BASHRC\"\n(.*?)\nEOF\b", text, re.S)
    assert match, "SPLENT .bashrc block not found"
    return match.group(1)


def test_setup_prompt_does_not_source_env():
    block = _bashrc_block()
    assert ". /workspace/.env" not in block
    assert "source /workspace/.env" not in block


@pytest.fixture
def loaded_shell(tmp_path):
    """Run the .bashrc block against a .env in tmp_path and report the result."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python3").symlink_to(sys.executable)
    env_file = tmp_path / ".env"
    rc = tmp_path / "bashrc"
    rc.write_text(_bashrc_block().replace("/workspace/.env", str(env_file)))

    def run(env_text: str, script: str):
        env_file.write_text(env_text)
        env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp_path),
        }
        # Interactive, as the block only acts in an interactive shell; --norc
        # so the only rc read is the block.
        return subprocess.run(
            [BASH, "--norc", "-i", "-c", f'. "$1"\n{script}', "_", str(rc)],
            capture_output=True,
            text=True,
            cwd=tmp_path,
            env=env,
        )

    run.tmp_path = tmp_path
    run.rc = rc
    run.env_file = env_file
    return run


def test_env_values_reach_the_shell_intact(loaded_shell):
    marker = loaded_shell.tmp_path / "ran"
    result = loaded_shell(
        "DB_PASSWORD=Xy$9ab$cdEF\n"
        "SPLENT_FORGE_TOKEN=tok`echo INJECTED`end\n"
        "TITLE=My Product\n"
        f"SIDE=$(touch {marker})\n"
        "QUOTED='a b c'\n"
        "SPLENT_APP=demo\n",
        'printf "%s|%s|%s|%s|%s" "$DB_PASSWORD" "$SPLENT_FORGE_TOKEN" '
        '"$TITLE" "$QUOTED" "$SPLENT_APP"',
    )

    assert result.returncode == 0, result.stderr
    assert "command not found" not in result.stderr
    assert "INJECTED" not in result.stdout.replace("`echo INJECTED`", "")
    assert not marker.exists()
    values = result.stdout.split("|")
    assert values[0] == "Xy$9ab$cdEF"
    assert values[1] == "tok`echo INJECTED`end"
    assert values[2] == "My Product"
    assert values[3] == "a b c"
    assert values[4] == "demo"


def test_variables_are_exported_to_child_processes(loaded_shell):
    result = loaded_shell(
        "SPLENT_APP=demo\n",
        "python3 -c \"import os; print(os.environ.get('SPLENT_APP'))\"",
    )
    assert result.stdout.strip() == "demo", result.stderr


def test_env_is_loaded_once_per_shell(loaded_shell):
    result = loaded_shell(
        "SPLENT_APP=demo\n",
        'printf "%s" "$SPLENT_ENV_LOADED"',
    )
    assert result.stdout == "1", result.stderr


def test_block_does_nothing_in_a_non_interactive_shell(loaded_shell):
    """Root's .profile reads root's .bashrc in every `bash -lc`."""
    loaded_shell.env_file.write_text("SPLENT_APP=demo\n")
    result = subprocess.run(
        [
            BASH,
            "-c",
            '. "$1"\nprintf "%s|%s|%s" "$SPLENT_APP" "$(declare -F splent)" '
            '"$PROMPT_COMMAND"',
            "_",
            str(loaded_shell.rc),
        ],
        capture_output=True,
        text=True,
        cwd=loaded_shell.tmp_path,
        env={"PATH": os.environ["PATH"], "HOME": str(loaded_shell.tmp_path)},
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == "||"


def test_setup_prompt_installs_in_each_home_and_again_leaves_the_same_file(
    tmp_path,
):
    """The entrypoint runs it at every start: no second block, no blank lines."""
    user, root = tmp_path / "splent", tmp_path / "root"
    user.mkdir()
    (user / ".bashrc").write_text("# skeleton\nalias ll='ls -l'\n")

    def install():
        result = subprocess.run(
            [BASH, str(SETUP_PROMPT), str(user), str(root)],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        return (user / ".bashrc").read_text(), (root / ".bashrc").read_text()

    first = install()
    second = install()

    assert second == first
    for text in first:
        assert text.count("# --- SPLENT CLI enhancements ---") == 1
        assert text.count("# --- END SPLENT CLI ---") == 1
        assert "\n\n\n" not in text
    assert first[0].startswith("# skeleton\nalias ll='ls -l'\n")


# ---------------------------------------------------------------------------
# cli-entrypoint.sh
# ---------------------------------------------------------------------------


@pytest.fixture
def entrypoint(tmp_path, bins):
    """Run the entrypoint with every system command replaced by a logging stub."""
    log = tmp_path / "calls.log"
    state = tmp_path / "uid"

    def run(**env_vars):
        env = {
            "PATH": str(bins["entry"]),
            "STUB_LOG": str(log),
            "STUB_STATE": str(state),
            # Never the real script: run in the container, it would rewrite
            # the real .bashrc files.
            "SPLENT_PROMPT_SCRIPT": str(tmp_path / "no-prompt-script"),
        }
        env.update(env_vars)
        result = subprocess.run(
            [BASH, str(ENTRYPOINT)], capture_output=True, text=True, env=env
        )
        calls = log.read_text().splitlines() if log.exists() else []
        return result, calls

    return run


def test_entrypoint_derives_uid_from_workspace_owner(entrypoint):
    result, calls = entrypoint(STUB_WS_UID="1234", STUB_WS_GID="1234")

    assert result.returncode == 0, result.stderr
    assert "usermod -u 1234 splent" in calls


def test_entrypoint_prefers_host_uid(entrypoint):
    result, calls = entrypoint(
        HOST_UID="1500", HOST_GID="1500", STUB_WS_UID="1234", STUB_WS_GID="1234"
    )

    assert result.returncode == 0, result.stderr
    assert "usermod -u 1500 splent" in calls
    assert "usermod -u 1234 splent" not in calls


def test_entrypoint_never_takes_root_as_the_workspace_owner(entrypoint):
    result, calls = entrypoint(STUB_WS_UID="0", STUB_WS_GID="0")

    assert result.returncode == 0, result.stderr
    assert not any(c.startswith("usermod -u 0") for c in calls)


def test_entrypoint_does_not_chown_workspace_recursively(entrypoint):
    result, calls = entrypoint(
        STUB_WS_UID="1234",
        STUB_WS_GID="1234",
        STUB_MOUNTED="/home/splent/.gitconfig /home/splent/.ssh",
    )

    assert result.returncode == 0, result.stderr
    assert not any(c.startswith("chown") for c in calls), calls
    finds = [c for c in calls if c.startswith("find ")]
    ws_find = [c for c in finds if c.startswith("find /workspace ")]
    assert ws_find, finds
    assert all("-xdev" in c and "-user 0" in c for c in ws_find)
    assert all("chown -h 1234:1234" in c for c in ws_find)

    home_find = [c for c in finds if c.startswith("find /home/splent ")]
    assert home_find, finds
    for c in home_find:
        assert "-xdev" in c
        assert "-path /home/splent/.gitconfig -prune" in c
        assert "-path /home/splent/.ssh -prune" in c


def test_entrypoint_hands_back_a_gitconfig_it_created(entrypoint):
    """Not bind-mounted: the file touch just made is root's and goes back."""
    result, calls = entrypoint(STUB_WS_UID="1234", STUB_WS_GID="1234")

    assert result.returncode == 0, result.stderr
    home_find = [c for c in calls if c.startswith("find /home/splent ")]
    assert home_find
    assert all(".gitconfig -prune" not in c for c in home_find)


def test_entrypoint_refreshes_the_prompt_for_splent_and_root(
    entrypoint, bins, tmp_path
):
    """From the mounted CLI, before the chown that hands .bashrc back."""
    script = tmp_path / "setup_prompt.sh"
    script.write_text('printf "%s\\n" "setup_prompt $*" >> "$STUB_LOG"\n')
    bash_dir = tmp_path / "bash-bin"
    bash_dir.mkdir()
    (bash_dir / "bash").symlink_to(BASH)

    result, calls = entrypoint(
        STUB_WS_UID="1234",
        STUB_WS_GID="1234",
        SPLENT_PROMPT_SCRIPT=str(script),
        PATH=f"{bins['entry']}{os.pathsep}{bash_dir}",
    )

    assert result.returncode == 0, result.stderr
    assert "setup_prompt /home/splent /root" in calls
    home_chown = next(i for i, c in enumerate(calls) if c.startswith("find /home/"))
    assert calls.index("setup_prompt /home/splent /root") < home_chown


def test_entrypoint_starts_when_the_prompt_script_fails(entrypoint, bins, tmp_path):
    script = tmp_path / "setup_prompt.sh"
    script.write_text("exit 1\n")
    bash_dir = tmp_path / "bash-bin"
    bash_dir.mkdir()
    (bash_dir / "bash").symlink_to(BASH)

    result, calls = entrypoint(
        SPLENT_PROMPT_SCRIPT=str(script),
        PATH=f"{bins['entry']}{os.pathsep}{bash_dir}",
    )

    assert result.returncode == 0, result.stderr
    assert "Could not refresh the shell prompt" in result.stdout
    assert any(c.startswith("runuser") for c in calls)


def test_entrypoint_text_has_no_recursive_chown():
    text = ENTRYPOINT.read_text()
    assert "chown -R" not in text


# ---------------------------------------------------------------------------
# preflight_cli.sh
# ---------------------------------------------------------------------------


@pytest.fixture
def preflight(tmp_path, bins):
    """A workspace with a copy of the scripts and a PATH that has no real docker."""
    ws = tmp_path / "ws"
    scripts = ws / "splent_cli" / "scripts"
    scripts.mkdir(parents=True)
    for name in ("preflight_cli.sh", "env_tools.sh"):
        shutil.copy(CLI_ROOT / "scripts" / name, scripts)
    shutil.copy(CLI_ROOT / ".env.example", ws / "splent_cli" / ".env.example")
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".gitconfig").write_text("[user]\n\tname = T\n\temail = t@example.com\n")

    def run(with_docker: bool):
        path = str(bins["tools"])
        if with_docker:
            path = f"{bins['docker']}{os.pathsep}{path}"
        return subprocess.run(
            [BASH, str(scripts / "preflight_cli.sh")],
            capture_output=True,
            text=True,
            cwd=ws / "splent_cli",
            env={"PATH": path, "HOME": str(home)},
        )

    run.workspace = ws
    return run


def test_preflight_fails_without_docker(preflight):
    result = preflight(with_docker=False)
    assert result.returncode == 1
    assert "Docker is not installed." in result.stdout
    assert "Pre-flight failed" in result.stdout


def test_preflight_before_setup_reports_env_not_created_yet(preflight):
    """D06-22: make preflight on a fresh clone, before make setup."""
    result = preflight(with_docker=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert ".env not created yet" in result.stdout
    assert "Pre-flight passed." in result.stdout
    assert not (preflight.workspace / ".env").exists()


def test_preflight_fails_on_a_hard_env_problem(preflight):
    (preflight.workspace / ".env").write_text(
        "WORKING_DIR=/workspace\nWORKING_DIR=/x\n"
    )
    result = preflight(with_docker=True)
    assert result.returncode == 1
    assert "Duplicate variable 'WORKING_DIR'" in result.stdout
