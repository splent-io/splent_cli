"""
Subprocess helpers that turn the two most common "happy-path" failures into
actionable messages instead of raw tracebacks:

  * the tool is not installed / not on PATH  (FileNotFoundError)
  * the tool ran but failed                  (non-zero exit code)

Use these everywhere the CLI shells out to git / docker / pip / mysql / pytest
/ ruff / etc. so a developer on a fresh machine sees *what* to fix.

``run`` also authenticates git to the forge: a git command that inherits the
environment gets the token through ``forge.git_auth_env()``, never through
its URL, so no credential lands in ``.git/config`` or on the command line.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from typing import Sequence

import click

from splent_cli.utils import forge


class CommandTimeout(click.ClickException):
    """A command ran longer than its ``timeout`` and was killed.

    A ``ClickException`` like every other failure of :func:`run`, so callers
    that catch those keep working, and a type of its own so a caller with a
    fallback (another transport, another URL) can tell a stall apart.
    """

    def __init__(self, tool: str, timeout: float | None):
        super().__init__(f"'{tool}' timed out after {timeout}s and was aborted.")
        self.tool = tool
        self.timeout = timeout


def _tool_of(cmd) -> str:
    if isinstance(cmd, (list, tuple)) and cmd:
        return str(cmd[0])
    return str(cmd).split()[0] if str(cmd).strip() else "command"


def _is_git(cmd) -> bool:
    if not isinstance(cmd, (list, tuple)) or not cmd:
        return False
    name = os.path.basename(str(cmd[0])).lower()
    return name in ("git", "git.exe")


def _with_git_auth(cmd, kwargs: dict) -> dict:
    """Add the forge credential to a git command that inherits the environment.

    An explicit ``env`` is the caller's decision and is left as it is.
    ``GIT_CONFIG_*`` entries the environment already has are kept, and the
    header is not added twice (see ``forge.git_auth_env``).
    """
    if not _is_git(cmd) or kwargs.get("env") is not None:
        return kwargs
    auth = forge.git_auth_env()
    if not auth:
        return kwargs
    return {**kwargs, "env": {**os.environ, **auth}}


def require_tool(name: str, install_hint: str | None = None) -> None:
    """Abort with a clear message if ``name`` is not on PATH."""
    if shutil.which(name) is None:
        msg = f"'{name}' is required but was not found on PATH."
        if install_hint:
            msg += f"\n{install_hint}"
        raise click.ClickException(msg)


def require_docker() -> None:
    """Ensure docker is installed AND the daemon is reachable (without sudo)."""
    require_tool(
        "docker",
        "Install Docker Desktop or Docker Engine: https://docs.docker.com/get-docker/",
    )
    try:
        result = subprocess.run(
            ["docker", "info"], capture_output=True, text=True, timeout=15
        )
    except subprocess.TimeoutExpired:
        raise click.ClickException("Docker daemon did not respond (timed out).")
    if result.returncode != 0:
        err = (result.stderr or "").lower()
        if "permission denied" in err or "connect: permission" in err:
            raise click.ClickException(
                "Docker is installed but not reachable without sudo (permission denied).\n"
                "Add your user to the 'docker' group, then re-login:\n"
                "  sudo usermod -aG docker $USER && newgrp docker"
            )
        raise click.ClickException(
            "Docker daemon is not running. Start Docker and try again."
        )


def run(
    cmd: Sequence[str],
    *,
    check: bool = True,
    capture: bool = False,
    text: bool = True,
    timeout: float | None = None,
    tool_hint: str | None = None,
    **kwargs,
) -> subprocess.CompletedProcess:
    """Run a subprocess with friendly error translation.

    Parameters mirror ``subprocess.run`` but:
      * ``capture`` is a shorthand for ``capture_output``.
      * ``FileNotFoundError`` (tool missing) becomes a ``ClickException``
        naming the tool, with an optional ``tool_hint``.
      * a timeout becomes :class:`CommandTimeout`, a ``ClickException``.
      * a git command without an explicit ``env`` is authenticated to the
        forge through ``GIT_CONFIG_*`` variables (see ``forge.git_auth_env``).
      * a non-zero exit (when ``check=True``) becomes a ``ClickException`` that
        includes the captured stderr/stdout when available.

    Returns the ``CompletedProcess`` so callers can still inspect
    ``returncode`` / ``stdout`` when ``check=False``.
    """
    tool = _tool_of(cmd)
    kwargs = _with_git_auth(cmd, kwargs)
    try:
        result = subprocess.run(
            cmd,
            capture_output=capture,
            text=text,
            timeout=timeout,
            **kwargs,
        )
    except FileNotFoundError:
        hint = tool_hint or f"Install '{tool}' and make sure it is on your PATH."
        raise click.ClickException(f"'{tool}' is not installed or not on PATH.\n{hint}")
    except subprocess.TimeoutExpired:
        raise CommandTimeout(tool, timeout)

    if check and result.returncode != 0:
        detail = ""
        if capture:
            err = (result.stderr or result.stdout or "").strip()
            if err:
                detail = f"\n{err}"
        raise click.ClickException(
            f"'{tool}' failed (exit {result.returncode})." + detail
        )
    return result
