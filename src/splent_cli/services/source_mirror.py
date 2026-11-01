"""A product's official repository, when it is not the forge it releases to.

A product lives on the forge, with its CI, its tags and its image registry, and
its public home can be somewhere else. A release has to reach that home too: the
page of a version is often linked from the app itself, so an image that reaches
production before its release exists there links to a 404.

    [tool.splent.release.source_mirror]
    url = "https://github.com/org/repo"
    branches = ["main", "develop"]

A release moves every branch named to the commit of its tag, pushes the tag and
creates the release there, before the image goes out. Branches only ever move
forward: a mirror with commits this repository lacks refuses the release at the
gate, before anything changes.

The push goes over SSH, as the forge's does. The API call takes a token, from
SPLENT_SOURCE_MIRROR_TOKEN, GH_TOKEN, the GitHub CLI's login or GITHUB_TOKEN.
"""

from __future__ import annotations

import dataclasses
import os
import shutil
import subprocess
import tomllib
from urllib.parse import urlparse

import click

from splent_cli.services import registry, release_gate
from splent_cli.utils.git_url import _non_interactive_env

CHANNEL = "mirror"
GITHUB_HOST = "github.com"
GIT_NETWORK_TIMEOUT = 600


class MirrorDeclarationError(ValueError):
    """[tool.splent.release.source_mirror] does not say what a release needs."""


class MirrorUnreachable(Exception):
    """The mirror could not be asked what it has."""


@dataclasses.dataclass(frozen=True)
class SourceMirror:
    host: str
    org: str
    repo: str
    branches: tuple[str, ...]
    push_url: str

    @property
    def web_url(self) -> str:
        return f"https://{self.host}/{self.org}/{self.repo}"

    @property
    def is_github(self) -> bool:
        return self.host == GITHUB_HOST

    @property
    def api_base(self) -> str:
        if self.is_github:
            return "https://api.github.com"
        return f"https://{self.host}/api/v1"


def declared(pyproject_path: str) -> SourceMirror | None:
    """The mirror the product's pyproject.toml declares, or None."""
    try:
        with open(pyproject_path, "rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return None
    section = (
        data.get("tool", {}).get("splent", {}).get("release", {}).get("source_mirror")
    )
    if section is None:
        return None
    if not isinstance(section, dict):
        raise MirrorDeclarationError(
            "[tool.splent.release.source_mirror] must be a table with a url."
        )

    url = section.get("url")
    parsed = urlparse(url) if isinstance(url, str) else None
    parts = [p for p in parsed.path.split("/") if p] if parsed else []
    if not parsed or parsed.scheme != "https" or not parsed.hostname or len(parts) != 2:
        raise MirrorDeclarationError(
            "[tool.splent.release.source_mirror] url must be the repository's web "
            'address, for example url = "https://github.com/org/repo".'
        )
    org, repo = parts[0], parts[1].removesuffix(".git")

    branches = section.get("branches", ["main"])
    if (
        not isinstance(branches, list)
        or not branches
        or not all(isinstance(b, str) and b.strip() for b in branches)
    ):
        raise MirrorDeclarationError(
            "[tool.splent.release.source_mirror] branches must be a list of branch "
            'names, for example branches = ["main"].'
        )
    return SourceMirror(
        host=parsed.hostname,
        org=org,
        repo=repo,
        branches=tuple(dict.fromkeys(b.strip() for b in branches)),
        push_url=f"git@{parsed.hostname}:{org}/{repo}.git",
    )


def token(mirror: SourceMirror) -> str | None:
    """The token for the mirror's API. Never printed."""
    explicit = os.getenv("SPLENT_SOURCE_MIRROR_TOKEN") or os.getenv("GH_TOKEN")
    if explicit:
        return explicit
    gh = shutil.which("gh")
    if gh:
        try:
            result = subprocess.run(
                [gh, "auth", "token", "--hostname", mirror.host],
                capture_output=True,
                text=True,
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired):
            result = None
        if result is not None and result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    return os.getenv("GITHUB_TOKEN") if mirror.is_github else None


def _git(path: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=path,
        capture_output=True,
        text=True,
        env=_non_interactive_env(),
        timeout=GIT_NETWORK_TIMEOUT,
    )


def _remote_refs(mirror: SourceMirror, path: str) -> dict[str, str]:
    """``{ref: sha}`` of the mirror's branches and tags."""
    try:
        result = _git(path, "ls-remote", "--heads", "--tags", mirror.push_url)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise MirrorUnreachable(f"git ls-remote did not finish ({e})") from e
    if result.returncode != 0:
        raise MirrorUnreachable(result.stderr.strip() or "git ls-remote failed")
    refs = {}
    for line in result.stdout.splitlines():
        sha, _, ref = line.partition("\t")
        if ref:
            refs[ref] = sha
    return refs


def _have_commit(mirror: SourceMirror, path: str, sha: str, branch: str) -> bool:
    """Whether *sha*, the tip of the mirror's *branch*, is here, fetching it if not."""
    if _git(path, "cat-file", "-e", f"{sha}^{{commit}}").returncode == 0:
        return True
    _git(path, "fetch", "--no-tags", mirror.push_url, f"refs/heads/{branch}")
    return _git(path, "cat-file", "-e", f"{sha}^{{commit}}").returncode == 0


def _is_ancestor(path: str, ancestor: str, descendant: str) -> bool:
    result = _git(path, "merge-base", "--is-ancestor", ancestor, descendant)
    return result.returncode == 0


def check(mirror: SourceMirror, path: str, tag: str) -> release_gate.ChannelStatus:
    """Will the mirror take this release? Doubt counts as blocked, as in the gate."""
    st = release_gate.ChannelStatus(CHANNEL)

    def blocked(summary: str, *hints: str) -> release_gate.ChannelStatus:
        st.summary = f"blocked, {summary}"
        st.hints.extend(hints)
        return st

    secret = token(mirror)
    if not secret:
        return blocked(
            f"no token for {mirror.host}",
            "Set SPLENT_SOURCE_MIRROR_TOKEN, or log in with the GitHub CLI.",
        )
    try:
        repository = registry.github_json(
            f"{mirror.api_base}/repos/{mirror.org}/{mirror.repo}", secret
        )
    except (registry.RegistryError, ValueError) as e:
        return blocked(f"{mirror.web_url} could not be asked ({e})")
    if repository is None:
        return blocked(f"{mirror.web_url} does not exist, or this token cannot see it")
    if repository.get("archived"):
        return blocked(f"{mirror.web_url} is archived")
    if (repository.get("permissions") or {}).get("push") is False:
        return blocked(f"this token cannot push to {mirror.web_url}")

    try:
        refs = _remote_refs(mirror, path)
    except MirrorUnreachable as e:
        return blocked(
            f"git cannot reach {mirror.push_url} ({e})",
            "The push goes over SSH, with the key this machine uses for the host.",
        )
    if f"refs/tags/{tag}" in refs:
        return blocked(
            f"{tag} is already there",
            "Finish that version with splent release:resume, or release another.",
        )
    behind = [
        branch
        for branch in mirror.branches
        if (sha := refs.get(f"refs/heads/{branch}"))
        and not (
            _have_commit(mirror, path, sha, branch) and _is_ancestor(path, sha, "HEAD")
        )
    ]
    if behind:
        names = ", ".join(behind)
        return blocked(
            f"{names} on {mirror.web_url} has commits this repository lacks",
            "A branch only moves forward. Bring them in with "
            f"git fetch {mirror.push_url} {behind[0]} && git merge FETCH_HEAD "
            "(-s ours when this repository's tree is the one that stands).",
        )
    st.ok = True
    st.summary = f"ready, {names_of(mirror)} and the release on {mirror.web_url}"
    return st


def names_of(mirror: SourceMirror) -> str:
    return ", ".join(mirror.branches)


def _branches_to_move(
    mirror: SourceMirror, path: str, commit: str, refs: dict[str, str]
) -> list[str]:
    """The branches that do not hold *commit* yet."""
    return [
        branch
        for branch in mirror.branches
        if not (
            (sha := refs.get(f"refs/heads/{branch}"))
            and _have_commit(mirror, path, sha, branch)
            and _is_ancestor(path, commit, sha)
        )
    ]


def _local_commit(path: str, tag: str) -> str | None:
    result = _git(
        path, "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}"
    )
    return result.stdout.strip() if result.returncode == 0 else None


def missing(mirror: SourceMirror, path: str, tag: str) -> list[str]:
    """What the mirror still lacks of *tag*, as steps to show. Empty when complete.

    Raises :class:`MirrorUnreachable` when it cannot tell.
    """
    refs = _remote_refs(mirror, path)
    commit = _local_commit(path, tag)
    steps = []
    if commit is None:
        move = list(mirror.branches)
    else:
        move = _branches_to_move(mirror, path, commit, refs)
    if move:
        steps.append(f"move {', '.join(move)} on {mirror.web_url} to {tag}")
    if f"refs/tags/{tag}" not in refs:
        steps.append(f"push the tag {tag} to {mirror.web_url}")
    try:
        existing = registry.github_json(
            f"{mirror.api_base}/repos/{mirror.org}/{mirror.repo}/releases/tags/{tag}",
            token(mirror),
        )
    except (registry.RegistryError, ValueError) as e:
        raise MirrorUnreachable(str(e)) from e
    if existing is None:
        steps.append(f"create the release for {tag} on {mirror.web_url}")
    return steps


def _release_failure(result, mirror: SourceMirror) -> str:
    if result.rate_limited:
        return f"{mirror.host} is rate limiting this token (HTTP {result.status})"
    if result.status == 401:
        return f"{mirror.host} rejected the token (HTTP 401)"
    if result.status == 403:
        return f"this token cannot create releases on {mirror.web_url} (HTTP 403)"
    return f"{mirror.host} answered HTTP {result.status} {result.detail}".strip()


def publish(mirror: SourceMirror, path: str, tag: str) -> str | None:
    """Bring *tag* to the mirror: branches, tag and release.

    Does only what is missing, so running it again finishes it. Returns ``None``
    on success and the reason on failure, for the caller to report once the
    channels that can still finish have.
    """
    commit = _local_commit(path, tag)
    if commit is None:
        return f"there is no {tag} here to publish"
    try:
        refs = _remote_refs(mirror, path)
        move = _branches_to_move(mirror, path, commit, refs)
        refspecs = [f"{commit}:refs/heads/{branch}" for branch in move]
        if f"refs/tags/{tag}" not in refs:
            refspecs.append(f"refs/tags/{tag}:refs/tags/{tag}")
        if refspecs:
            # All of it or none of it: a tag without its branches, or the
            # reverse, is the state this exists to avoid.
            pushed = _git(path, "push", "--atomic", mirror.push_url, *refspecs)
            if pushed.returncode != 0:
                return pushed.stderr.strip() or "git push failed"
    except (MirrorUnreachable, OSError, subprocess.TimeoutExpired) as e:
        return str(e)
    if move:
        click.echo(f"  mirror   {names_of(mirror)} at {tag} on {mirror.web_url}")

    secret = token(mirror)
    if not secret:
        return f"no token for {mirror.host}"
    try:
        result = registry.github_create_release(
            mirror.org,
            mirror.repo,
            tag=tag,
            name=f"{mirror.repo} {tag}",
            body=(
                "Released with [SPLENT](https://www.splent.io). The `deploy/` "
                "directory of this tag holds what a server needs to run this "
                "version.\n"
            ),
            token=secret,
            api_base=mirror.api_base,
            generate_notes=mirror.is_github,
        )
    except registry.RegistryError as e:
        return f"{mirror.host} could not be reached ({e})"
    if result.created:
        click.echo(f"  mirror   release created {result.url or tag}")
        return None
    if result.already_exists:
        click.secho(f"  mirror   release for {tag} already exists, kept", fg="yellow")
        return None
    return _release_failure(result, mirror)
