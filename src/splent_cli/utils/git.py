"""The one way the CLI runs git.

Every git command used to be its own ``subprocess.run`` or a ``_git`` helper of
the module at hand, ten of them, each a little different: some with a timeout,
some authenticated to the forge, some turning a failure into a ClickException
and most raising what subprocess raises. :func:`git` is what they all were.

* It runs in ``cwd`` with the output captured as text.
* It never waits forever: :data:`GIT_TIMEOUT` unless the caller says otherwise.
  A commit runs the repository's hooks, which take what they take, so a
  commit passes ``timeout=None``; a fetch or a push passes its own bound.
* A git that inherits the environment is authenticated to the forge, through
  ``GIT_CONFIG_*`` variables and never its URL (see ``remote.git_env``). An
  explicit ``env``, such as ``remote.batch_env()``, is the caller's decision.

Its errors are what subprocess raises and a ClickException at once, so a
caller that handles ``CalledProcessError``, ``TimeoutExpired`` or ``OSError``
keeps doing so, one that handles ClickException too, and an error no one
handles ends the command with its message instead of a traceback.
"""

from __future__ import annotations

import errno
import os
import subprocess
from pathlib import Path

import click

from splent_cli.utils.proc import CommandTimeout

# Local commands answer in milliseconds; this only stops one that never does.
GIT_TIMEOUT = 120

# What a fetch, a push or an ls-remote passes: they wait on a remote, and a
# slow push that succeeds must not be turned into a failure.
GIT_NETWORK_TIMEOUT = 600

_INSTALL_HINT = "Install git: https://git-scm.com/downloads"


class GitNotFound(click.ClickException, FileNotFoundError):
    """git is not installed or not on PATH."""

    def __init__(self):
        super().__init__(f"'git' is not installed or not on PATH.\n{_INSTALL_HINT}")
        self.errno = errno.ENOENT
        self.strerror = os.strerror(errno.ENOENT)
        self.filename = "git"


class GitTimeout(subprocess.TimeoutExpired, CommandTimeout):
    """git ran longer than its timeout and was killed."""

    def __init__(self, cmd, timeout, output=None, stderr=None):
        subprocess.TimeoutExpired.__init__(self, cmd, timeout, output, stderr)
        CommandTimeout.__init__(self, "git", timeout)

    def __str__(self):
        return self.message


class GitFailed(subprocess.CalledProcessError, click.ClickException):
    """git exited non-zero and the caller asked for ``check=True``."""

    def __init__(self, returncode, cmd, output=None, stderr=None):
        subprocess.CalledProcessError.__init__(self, returncode, cmd, output, stderr)
        detail = stderr or output or ""
        if isinstance(detail, bytes):
            detail = detail.decode(errors="replace")
        detail = detail.strip()
        click.ClickException.__init__(
            self,
            f"'git' failed (exit {returncode})." + (f"\n{detail}" if detail else ""),
        )

    def __str__(self):
        return self.message


def git(
    cwd: str | Path | None,
    *args: str,
    check: bool = False,
    capture: bool = True,
    text: bool = True,
    timeout: float | None = GIT_TIMEOUT,
    env: dict[str, str] | None = None,
    input: str | bytes | None = None,
) -> subprocess.CompletedProcess:
    """Run ``git *args`` in *cwd* and return the CompletedProcess.

    ``check=True`` raises :class:`GitFailed` on a non-zero exit. A timeout
    raises :class:`GitTimeout`, a missing git :class:`GitNotFound`.
    """
    from splent_cli.services import remote

    cmd = ["git", *args]
    if cwd is not None and not os.path.isdir(cwd):
        # A missing directory is git's error, exit 128, the way `git -C`
        # reports it, and not an exception from subprocess: the callers check
        # the exit code, and they came from both spellings.
        cmd = ["git", "-C", os.fspath(cwd), *args]
        cwd = None
    if env is None:
        auth = remote.git_env()
        env = {**os.environ, **auth} if auth else None
    try:
        return subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=capture,
            text=text,
            timeout=timeout,
            env=env,
            input=input,
            check=check,
        )
    except subprocess.CalledProcessError as e:
        raise GitFailed(e.returncode, cmd, e.output, e.stderr) from e
    except FileNotFoundError as e:
        raise GitNotFound() from e
    except subprocess.TimeoutExpired as e:
        raise GitTimeout(cmd, timeout, e.output, e.stderr) from e


def git_out(
    cwd: str | Path | None, *args: str, timeout: float | None = GIT_TIMEOUT
) -> str | None:
    """What git printed, stripped, or None when it failed."""
    result = git(cwd, *args, timeout=timeout)
    return (result.stdout or "").strip() if result.returncode == 0 else None


def is_ancestor(cwd: str | Path | None, ancestor: str, descendant: str) -> bool:
    """Whether *descendant*'s history contains *ancestor*."""
    return git(cwd, "merge-base", "--is-ancestor", ancestor, descendant).returncode == 0
