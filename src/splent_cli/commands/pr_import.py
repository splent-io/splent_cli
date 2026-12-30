"""pr:import, Bring a pull request from a copy of the repository to its origin.

The commits arrive as they are, not made again. They keep their author, and
once they are merged the copy gets the same ones, so its host sees that the
pull request is merged and closes it.
"""

import re
import subprocess
from pathlib import Path

import click

from splent_cli.services import host_ci, release, remote
from splent_cli.utils.git import GIT_NETWORK_TIMEOUT, git, git_out, is_ancestor

_ADDRESS = re.compile(
    r"https?://(?P<host>[^/]+)/(?P<path>.+?)"
    r"(?:/pulls?|/-/merge_requests)/(?P<number>\d+)(?:[/?#].*)?"
)
_HELD = "refs/splent/pull-request"
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _plain(text: str) -> str:
    """Text of somebody else, without what a terminal would obey."""
    return _CONTROL.sub(" ", text).strip()


def _where(address: str) -> tuple[remote.Repository, int]:
    found = _ADDRESS.fullmatch(address.strip())
    namespace, _, name = (found["path"] if found else "").rpartition("/")
    if not found or not namespace:
        raise click.ClickException(
            f"{address} is not the address of a pull request, which ends in its number."
        )
    return remote.at(found["host"].lower(), namespace, name), int(found["number"])


def _network(folder: Path, *args: str) -> None:
    try:
        done = git(folder, *args, env=remote.batch_env(), timeout=GIT_NETWORK_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise click.ClickException(f"git {args[0]} did not finish.")
    if done.returncode:
        raise click.ClickException(
            f"git {args[0]} failed: {remote.redact(done.stderr.strip())}"
        )


def _on_origin(folder: Path, branch: str) -> str:
    """The commit *branch* has on origin, "" when there is no such branch."""
    listed = git(
        folder,
        "ls-remote",
        "origin",
        f"refs/heads/{branch}",
        env=remote.batch_env(),
        timeout=GIT_NETWORK_TIMEOUT,
    )
    if listed.returncode:
        raise click.ClickException(
            f"origin does not answer: {remote.redact(listed.stderr.strip())}"
        )
    return listed.stdout.split()[0] if listed.stdout.strip() else ""


@click.command(
    "pr:import", short_help="Bring a pull request from a mirror to the origin."
)
@click.argument("address", metavar="URL")
@click.option(
    "--allow-ci",
    is_flag=True,
    help="Accept a pull request that changes the CI files. Read them first, "
    "your runner runs them.",
)
@click.option(
    "--force",
    is_flag=True,
    help="Replace the branch when the author rewrote the commits.",
)
@click.option("-y", "--yes", is_flag=True, help="Do not ask before pushing.")
def pr_import(address, allow_ci, force, yes):
    """Bring the pull request at URL to the origin of the repository you are in.

    For a repository that has a copy on another host, where people open their
    pull requests. The commits keep their author. Merge it without squashing
    or rebasing, and the one in the copy closes by itself.
    """
    source, number = _where(address)
    top = git_out(Path.cwd(), "rev-parse", "--show-toplevel")
    if not top:
        raise click.ClickException("Run it inside the repository it is for.")
    folder = Path(top)
    home = release.home(str(folder))
    if home is None:
        raise click.ClickException("This repository has no origin.")
    if home.source.lower() == source.source.lower():
        raise click.ClickException(f"{address} is in {home.source} already.")

    base = release.release_branch(str(folder))
    main = f"refs/remotes/origin/{base}"
    _network(folder, "fetch", "--quiet", "origin", f"+refs/heads/{base}:{main}")
    _network(
        folder,
        "fetch",
        "--quiet",
        "--no-tags",
        source.https_url,
        f"+{source.pull_request_ref(number)}:{_HELD}",
    )
    head = git_out(folder, "rev-parse", _HELD)
    git(folder, "update-ref", "-d", _HELD)

    since = git_out(folder, "merge-base", main, head)
    if not since:
        raise click.ClickException(
            f"{source.source} is not a copy of {home.source}. They share no commit."
        )
    if is_ancestor(folder, head, main):
        click.echo(f"  {home.source} has these commits already.")
        return

    commits = git_out(
        folder, "log", "--reverse", "--format=%h %an, %s", f"{main}..{head}"
    ).splitlines()
    files = git_out(
        folder,
        "-c",
        "core.quotePath=true",
        "diff",
        "--no-renames",
        "--name-only",
        since,
        head,
    ).splitlines()
    click.echo(f"\n  {source.source} #{number} to {home.source}\n")
    for commit in commits:
        click.echo(f"    {_plain(commit)}")
    click.echo(f"\n  {len(files)} file(s) changed")

    ci = [f for f in files if host_ci.runs(f.lstrip('"'))]
    if ci and not allow_ci:
        raise click.ClickException(
            "It changes what your runner runs:\n"
            + "".join(f"    {_plain(f)}\n" for f in ci)
            + "Read those changes, and bring it with --allow-ci."
        )

    branch = f"{source.host}/pr-{number}"
    there = _on_origin(folder, branch)
    if there and there != head:
        _network(folder, "fetch", "--quiet", "origin", f"refs/heads/{branch}")
        if not is_ancestor(folder, there, head) and not force:
            raise click.ClickException(
                f"{branch} has commits that the pull request does not. The author "
                "rewrote them, or somebody added some there. --force replaces them."
            )
    if there != head:
        if not yes:
            click.confirm(f"  Push it as {branch}, where the CI runs it?", abort=True)
        # The lease keeps what somebody pushes in the meantime.
        _network(
            folder,
            "push",
            "--quiet",
            f"--force-with-lease=refs/heads/{branch}:{there}",
            "origin",
            f"{head}:refs/heads/{branch}",
        )

    title = _title(source, number) or _plain(
        git_out(folder, "log", "-1", "--format=%s", head)
    )
    try:
        page = home.open_pull_request(
            title=title,
            body=f"From {source.web_url}, number {number}.\n\n{address.strip()}\n\n"
            "Merge it without squashing or rebasing, so that one closes too.",
            branch=branch,
            base=base,
        )
    except remote.RemoteError as e:
        click.echo(f"  {branch} is on {home.host}. The pull request is not open: {e}")
        click.echo(f"  Open it at {home.new_pull_request_url(branch, base)}")
        raise SystemExit(1)
    if page:
        click.secho(f"  Open at {page}", fg="green")
    else:
        click.secho(f"  Its pull request on {home.host} is up to date.", fg="green")


def _title(source: remote.Repository, number: int) -> str:
    """What the author called it, "" when the host does not say."""
    try:
        said = source.pull_request(number) or {}
    except remote.RemoteError:
        return ""
    return _plain(said.get("title") or "")
