"""Publish the release of a line from its CI, and remember what did not pass.

A release that passes goes to the branch of the line with its tag, in one
push. What stays out goes to an issue of its repository, with the tests it
breaks. What was tried is kept in a branch of its own, so that a CI that
looks every hour tests each set of versions once.
"""

import os
import tomllib
from datetime import date, timedelta
from pathlib import Path

import click
import tomli_w
from splent_framework.utils.product_line import LINE_FILE

from splent_cli.services import remote
from splent_cli.utils.git import GIT_NETWORK_TIMEOUT, git

#: Never merged. Delete it to forget what was tried.
TRIED_BRANCH = "splent/tried"
TRIED_FILE = "splent.tried.toml"

#: What did not pass is tried again after this, with nothing new. A test may
#: have failed for something of that day.
AGAIN_AFTER = timedelta(days=7)

#: The token of the CI for the repository it runs in.
TOKEN_VAR = "SPLENT_CI_TOKEN"

_MARKER = "<!-- splent:line-held -->"
_MOST_TESTS = 10


def held(tried: dict) -> dict[str, dict]:
    """What a ``splent.tried.toml`` says stays out: ``{feature: {version,
    stays, tests}}``."""
    return tried.get("held", {})


def catch_up(folder) -> None:
    """Bring the working copy to the branch of the line as it is now.

    A run of the CI starts at the commit it was queued with, and another run
    or a person may have published since.
    """

    def run(*args):
        found = git(folder, *args, timeout=GIT_NETWORK_TIMEOUT)
        if found.returncode != 0:
            raise click.ClickException(
                f"{folder} could not be brought up to date with its origin.\n"
                f"{remote.redact(found.stderr.strip())}"
            )
        return found.stdout.strip()

    branch = run("branch", "--show-current")
    run("fetch", "--quiet", "origin", f"refs/heads/{branch}")
    run("merge", "--quiet", "--ff-only", "FETCH_HEAD")


class Publisher:
    """The release of one line, on its way to its repository."""

    def __init__(self, line: str, folder, repository: remote.Repository, newest: dict):
        self.line, self.folder = line, Path(folder)
        self.repository = repository.with_token(os.getenv(TOKEN_VAR))
        self.trying = {
            "model": newest["model"],
            "runtime": newest["runtime"],
            "features": {n: f["version"] for n, f in newest["features"].items()},
        }

    # ── What was tried ────────────────────────────────────────────────

    def tried_on(self) -> str | None:
        """When these very versions were tried, unless it is time to try
        them again."""
        ref = f"refs/heads/{TRIED_BRANCH}"
        if self._git("fetch", "--quiet", "origin", ref).returncode != 0:
            return None
        found = self._git("show", f"FETCH_HEAD:{TRIED_FILE}")
        if found.returncode != 0:
            return None
        try:
            tried = tomllib.loads(found.stdout)
            when = date.fromisoformat(tried["date"])
        except (tomllib.TOMLDecodeError, KeyError, ValueError):
            return None
        if tried.get("tried") != self.trying or date.today() - when >= AGAIN_AFTER:
            return None
        return when.isoformat()

    def _remember(self, left: dict) -> None:
        text = (
            "# Written by splent spl:release --publish. What it tested last, and "
            "what stays out.\n\n"
            + tomli_w.dumps(
                {"date": date.today().isoformat(), "tried": self.trying, "held": left}
            )
        )
        # A commit with this file alone, that touches neither the index nor
        # the files of the working copy.
        blob = self._out("hash-object", "-w", "--stdin", text=text)
        tree = self._out("mktree", text=f"100644 blob {blob}\t{TRIED_FILE}\n")
        commit = self._out("commit-tree", tree, "-m", "What was tried last")
        pushed = self._git(
            "push",
            "--quiet",
            "--force",
            "origin",
            f"{commit}:refs/heads/{TRIED_BRANCH}",
        )
        if pushed.returncode != 0:
            raise click.ClickException(
                f"The branch {TRIED_BRANCH} was refused, so the next run would test "
                f"the same again.\n{remote.redact(pushed.stderr.strip())}"
            )

    # ── The release ───────────────────────────────────────────────────

    def publish(self, number: str, *, by_itself: bool) -> bool:
        """Commit splent.line.toml, tag it and push both.

        It stays written and not committed when a person has to see it first,
        because it is a major or because the branch is protected.

        False when the branch changed during the tests. The release was put
        together for what it had before, so it is dropped and the next run
        starts from what there is.
        """
        click.echo()
        if not by_itself:
            click.secho(
                f"  {self.line} {number} passes. It is for a person to merge.",
                fg="yellow",
            )
            return True
        branch = self._out("branch", "--show-current")
        self._out("fetch", "--quiet", "origin", f"refs/heads/{branch}")
        if self._git("merge-base", "--is-ancestor", "FETCH_HEAD", "HEAD").returncode:
            self._out("checkout", "--quiet", "HEAD", "--", LINE_FILE)
            click.secho(
                f"  {branch} changed during the tests, so {number} is not published. "
                "The next run starts from what it has now.",
                fg="yellow",
            )
            return False
        tag = f"v{number}"
        self._out("add", LINE_FILE)
        self._out("commit", "--quiet", "-m", f"Release {number}", "--", LINE_FILE)
        self._out("tag", tag)
        pushed = self._git(
            "push", "--quiet", "--atomic", "origin", f"HEAD:refs/heads/{branch}", tag
        )
        if pushed.returncode == 0:
            click.secho(f"  {self.line} {number} is published", fg="green", bold=True)
            return True
        self._out("tag", "--delete", tag)
        self._out("reset", "--quiet", "HEAD~1")
        click.secho(
            f"  {self.line} {number} passes. {branch} does not take it from the CI, "
            "so it is for a person to merge.",
            fg="yellow",
        )
        click.secho(f"  {remote.redact(pushed.stderr.strip())}", dim=True)
        return True

    # ── What stays out ────────────────────────────────────────────────

    def nothing_held(self) -> None:
        """The release has the newest of everything."""
        try:
            self.repository.close_issue(_MARKER)
        except remote.RemoteError as e:
            click.secho(f"  The issues could not be read: {e}", fg="yellow")

    def holds(self, left, waiting=()) -> None:
        """*left* are the upgrades that stay out, with the tests they break.
        *waiting* are the ones a person has to bring in."""
        self._remember(
            {
                u.name: {"version": u.new, "stays": u.old, "tests": tests[:_MOST_TESTS]}
                for u, tests in left
            }
            | {
                u.name: {"version": u.new, "stays": u.old, "waits": True}
                for u in waiting
            }
        )
        if not left and not waiting:
            self.nothing_held()
            return
        names = ", ".join(f"{u.name} {u.new}" for u, _ in left)
        title = f"{names} does not pass in {self.line}"
        if not left:
            names = ", ".join(f"{u.name} {u.new}" for u in waiting)
            title = f"{names} waits for a person in {self.line}"
        parts = [f"Tested with {self._runtime()}. The line goes on without them."]
        for u, tests in left:
            parts.append(f"### {u.name} {u.new}, stays at {u.old}\n\n{_listed(tests)}")
        for u in waiting:
            parts.append(
                f"### {u.name} {u.new}, stays at {u.old}\n\nIt changes its model, and "
                "the one of the line then needs a new DOI. Run `splent spl:release "
                f"{self.line}` in a workspace with the line."
            )
        self._tell(title, parts)

    def fails(self, tests: list[str], failing: int, total: int) -> None:
        """Nothing passes, whatever upgrade stays out."""
        self._remember({})
        self._tell(
            f"{self.line} does not pass with {self._runtime()}",
            [
                f"{failing} of {total} configurations fail, and leaving upgrades of "
                "features out does not fix them. There is no new release.",
                _listed(tests),
            ],
        )

    def _runtime(self) -> str:
        runtime = self.trying["runtime"]
        return (
            f"framework {runtime.get('splent_framework', '?')} "
            f"and CLI {runtime.get('splent_cli', '?')}"
        )

    def _tell(self, title: str, parts: list[str]) -> None:
        parts = [
            *parts,
            f"It is tested again when something newer is published, or in "
            f"{AGAIN_AFTER.days} days. This issue closes by itself when it passes.",
        ]
        try:
            page = self.repository.keep_issue(
                _MARKER, title=title, body="\n\n".join(parts)
            )
        except remote.RemoteError as e:
            # Somebody has to know, and then the run that fails says it.
            raise click.ClickException(f"{title}. The issue could not be opened: {e}")
        click.secho(f"  {title}. {page or ''}", fg="yellow")

    # ── git ───────────────────────────────────────────────────────────

    def _git(self, *args, **kwargs):
        return git(self.folder, *args, timeout=GIT_NETWORK_TIMEOUT, **kwargs)

    def _out(self, *args, text: str | None = None) -> str:
        return git(self.folder, *args, input=text, check=True).stdout.strip()


def _listed(tests: list[str]) -> str:
    rows = [f"- `{t}`" for t in tests[:_MOST_TESTS]]
    if len(tests) > _MOST_TESTS:
        rows.append(f"- and {len(tests) - _MOST_TESTS} more")
    return "\n".join(rows)
