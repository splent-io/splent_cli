"""Scenario tests: whole flows through the real ``splent`` binary.

A unit test calls one command with its collaborators faked, so it cannot see
what breaks between two commands: a file one writes and the next misreads, a
prompt nobody answers, a cache another command fills. A scenario runs the
commands a developer runs, one process each, in a workspace of its own.

Nothing reaches the network. The forge is a folder of bare repositories that
git reaches through ``url.insteadOf``, under the URLs the CLI really builds,
and HTTP goes to a proxy that refuses every connection, so a command that
fetches fails here instead of passing on whatever the internet holds.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

FORGE_URLS = ("https://git.splent.io/", "ssh://git@git.splent.io:2223/")
NO_NETWORK = "http://127.0.0.1:9"
LEAKS = ("SPLENT_", "GIT_", "GITHUB_", "FORGEJO_", "GITEA_", "RUNNER_")


class Sandbox:
    def __init__(self, root: Path):
        self.root = root
        self.home = root / "home"
        self.forge = root / "forge"
        self.home.mkdir()
        self.forge.mkdir()
        self.gitconfig = self.home / ".gitconfig"
        rewrites = "".join(f"\tinsteadOf = {url}\n" for url in FORGE_URLS)
        self.gitconfig.write_text(
            "[user]\n\tname = SPLENT Scenario\n\temail = scenario@splent.io\n"
            "[init]\n\tdefaultBranch = main\n"
            f'[url "file://{self.forge}/"]\n{rewrites}'
        )

    def _env(self, workspace: Path) -> dict:
        # A developer's shell: nothing of the machine's workspace, forge
        # credentials or the CI runner the suite happens to run on.
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(LEAKS) and not k.endswith("_TOKEN") and k != "CI"
        }
        env.update(
            HOME=str(self.home),
            GIT_CONFIG_GLOBAL=str(self.gitconfig),
            GIT_CONFIG_NOSYSTEM="1",
            GIT_TERMINAL_PROMPT="0",
            XDG_CACHE_HOME=str(self.home / ".cache"),
            WORKING_DIR=str(workspace),
            NO_PROXY="",
            no_proxy="",
        )
        for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
            env[name] = NO_NETWORK
        return env

    def workspace(self, name: str) -> Path:
        path = self.root / name
        path.mkdir()
        return path

    def splent(
        self, workspace: Path, *args: str, input: str = "", ok: bool = True
    ) -> subprocess.CompletedProcess:
        """Run ``splent`` in ``workspace``; with ``ok`` it must exit 0."""
        proc = subprocess.run(
            [sys.executable, "-m", "splent_cli", *args],
            cwd=workspace,
            env=self._env(workspace),
            input=input,
            capture_output=True,
            text=True,
            timeout=180,
        )
        proc.output = proc.stdout + proc.stderr
        if ok and proc.returncode != 0:
            pytest.fail(
                f"splent {' '.join(args)} exited {proc.returncode}\n{proc.output}"
            )
        return proc

    def git(self, cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            env=self._env(cwd),
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    def publish(self, repo: Path, namespace: str, tag: str | None = None) -> None:
        """Push ``repo`` to the forge, as ``feature:release`` would."""
        bare = self.forge / namespace / f"{repo.name}.git"
        if not bare.exists():
            bare.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                ["git", "init", "--quiet", "--bare", str(bare)],
                env=self._env(repo),
                check=True,
            )
            self.git(
                repo,
                "remote",
                "add",
                "origin",
                f"{FORGE_URLS[0]}{namespace}/{repo.name}.git",
            )
        self.git(repo, "push", "--quiet", "-u", "origin", "main")
        if tag:
            self.git(repo, "tag", tag)
            self.git(repo, "push", "--quiet", "origin", tag)


@pytest.fixture
def sandbox(tmp_path) -> Sandbox:
    return Sandbox(tmp_path)


@pytest.fixture
def shop(sandbox):
    """A workspace with a line, a feature in it and a valid product using it.

    Returns the workspace. ``shop`` is selected.
    """
    ws = sandbox.workspace("ws")
    sandbox.splent(ws, "spl:create", "shop_line")
    sandbox.splent(
        ws, "feature:create", "splent-io/splent_feature_notes", "--type", "light"
    )
    sandbox.splent(
        ws, "spl:add-feature", "shop_line", "splent_feature_notes", input="y\n"
    )
    sandbox.splent(ws, "product:create", "shop", "--spl", "shop_line")
    sandbox.splent(ws, "product:select", "shop")
    sandbox.splent(ws, "feature:add", "splent-io/splent_feature_notes")
    return ws
