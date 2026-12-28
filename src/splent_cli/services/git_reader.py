"""Read a public repository with git alone, without its host's API.

An API answers an anonymous caller a few dozen times an hour and counts by
address, so a build that shares its address with others may find none left.
A clone has no such count.
"""

from __future__ import annotations

import os
import subprocess
import tempfile

TIMEOUT = 60


class Unreachable(Exception):
    """The repository could not be cloned."""


class GitReader:
    """The part of ``remote.Repository`` that reads, over a shallow clone.

    A context manager. The clone is deleted on the way out.
    """

    def __init__(self, repo):
        self._repo = repo
        self._url = repo.https_url
        self._tmp = tempfile.TemporaryDirectory(
            prefix="splent-read-", ignore_cleanup_errors=True
        )
        self._dir = os.path.join(self._tmp.name, "repo.git")
        self._fetched: str | None = None

    def __getattr__(self, name):
        # The name, the host and the addresses are the repository's.
        return getattr(self._repo, name)

    def __enter__(self) -> GitReader:
        try:
            self._git(
                "clone", "-q", "--bare", "--depth", "1", "--", self._url, self._dir
            )
        except BaseException:
            self._tmp.cleanup()
            raise
        return self

    def __exit__(self, *exc) -> None:
        self._tmp.cleanup()

    def _git(self, *args: str) -> str:
        try:
            done = subprocess.run(
                ["git", *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=TIMEOUT,
                # Never stop to ask for a password.
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            raise Unreachable(type(e).__name__) from e
        if done.returncode:
            lines = done.stderr.strip().splitlines()
            raise Unreachable(lines[-1] if lines else "git failed")
        return done.stdout

    def tags(self, **_) -> list[str]:
        out = self._git("-C", self._dir, "ls-remote", "--tags", "--refs", self._url)
        return [line.split("refs/tags/", 1)[1] for line in out.splitlines()]

    def read_file(self, path: str, rev: str | None = None) -> str | None:
        """The file at the tag *rev*, or on the default branch. None if absent."""
        at = "HEAD"
        if rev:
            at = "FETCH_HEAD"
            if self._fetched != rev:
                self._git(
                    *("-C", self._dir, "fetch", "-q", "--depth", "1"),
                    *(self._url, f"refs/tags/{rev}"),
                )
                self._fetched = rev
        if not self._git("-C", self._dir, "ls-tree", "--name-only", at, "--", path):
            return None
        return self._git("-C", self._dir, "show", f"{at}:{path}")
