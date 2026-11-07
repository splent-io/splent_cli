"""
Shared release pipeline helpers.

Used by feature:release, product:release, release:cli, and release:framework.
All release commands delegate to these functions instead of reimplementing
git, PyPI, or git host logic.
"""

import importlib.util
import os
import re
import sys
import subprocess
import time
import tomllib

import click

from splent_cli.services import release_gate
from splent_cli.services import source_mirror as source_mirror_service
from splent_cli.utils import forge
from splent_cli.utils.git_url import _non_interactive_env
from splent_cli.utils.io_utils import atomic_write
from splent_cli.utils.proc import require_tool, run


# ── Environment validation ────────────────────────────────────────────


def validate_release_env(
    *,
    require_pypi: bool = True,
    require_docker: bool = False,
    require_forge: bool = True,
    require_github: bool | None = None,
    image_targets=None,
):
    """Check that the required credentials are present in the environment.

    Presence only. Whether the credentials WORK, and whether either channel is
    accepting publications at all, is the release gate's job
    (:mod:`splent_cli.services.release_gate`), which runs before the first
    mutation and refuses instead of warning.
    """
    missing = []
    if require_github is not None:
        require_forge = require_github

    if require_forge and not forge.token():
        click.secho(
            f"  warn: {forge.token_env_name()} not set, the release gate will "
            "refuse the forge channel",
            fg="yellow",
        )

    if require_pypi:
        username, password = release_gate.pypi_credentials()
        if not username:
            missing.append("TWINE_USERNAME or PYPI_USERNAME")
        if not password:
            missing.append("TWINE_PASSWORD or PYPI_PASSWORD")

    if require_docker:
        # The registries the image must reach. A mirror is best effort and is
        # never required here; the gate says when it will be left out.
        for target in [t for t in image_targets or [] if not t.mirror]:
            for name, value in zip(target.credential_names(), target.credentials()):
                if not value and name not in missing:
                    missing.append(name)

    if missing:
        click.secho("  Missing required environment variables:", fg="red")
        for m in missing:
            click.echo(f"    - {m}")
        click.echo()
        click.secho(
            "  Run 'splent tokens:setup' for instructions on how to obtain them.",
            fg="bright_black",
        )
        raise SystemExit(1)


# ── Git helpers ───────────────────────────────────────────────────────


def extract_repo(remote_url: str) -> str:
    """Extract 'org/repo' from a git remote URL (HTTPS or SSH).

    The parsing lives in :mod:`splent_cli.utils.forge` and is host-agnostic on
    purpose: the remotes of a checkout point at whichever forge hosts it, so a
    per-host pattern rejects every repository the day the host changes.
    """
    parsed = forge.parse_remote_url(remote_url)
    if not parsed:
        raise SystemExit(
            f"  error: cannot extract org/repo from the git remote URL: {remote_url}"
        )
    org, repo = parsed
    return f"{org}/{repo}"


def get_repo_from_path(cwd: str) -> str:
    """Read the remote.origin.url from git config and extract org/repo."""
    require_tool("git", "Install git: https://git-scm.com/downloads")
    r = subprocess.run(
        ["git", "config", "--get", "remote.origin.url"],
        capture_output=True,
        text=True,
        cwd=cwd,
    )
    remote_url = r.stdout.strip()
    if r.returncode != 0 or not remote_url:
        raise click.ClickException(
            f"  error: no 'origin' remote configured for the repository at {cwd}.\n"
            "  Add one with: git remote add origin <repository-url>"
        )
    return extract_repo(remote_url)


# ── Version management ────────────────────────────────────────────────


_PROJECT_HEADER_RE = re.compile(r"^[ \t]*\[project\][ \t]*(?:#.*)?$", re.MULTILINE)
_TABLE_HEADER_RE = re.compile(r"^[ \t]*\[", re.MULTILINE)
_VERSION_KEY_RE = re.compile(
    r"""^([ \t]*version[ \t]*=[ \t]*)(["']).*?\2""", re.MULTILINE
)


def set_project_version(content: str, version: str) -> str | None:
    """*content* with ``[project].version`` set to *version*, or ``None``.

    Only the ``version`` key of the ``[project]`` table is touched. Other
    tables carry a ``version`` key of their own, such as the SPL model pin in
    ``[tool.splent.spl_model]``, and that one belongs to spl:pin, not to a
    release. ``None`` means there is no ``[project].version`` to replace.
    """
    header = _PROJECT_HEADER_RE.search(content)
    if not header:
        return None
    start = header.end()
    following = _TABLE_HEADER_RE.search(content, start)
    end = following.start() if following else len(content)
    body, count = _VERSION_KEY_RE.subn(
        lambda m: f'{m.group(1)}"{version}"', content[start:end], count=1
    )
    if not count:
        return None
    new_content = content[:start] + body + content[end:]
    try:
        written = tomllib.loads(new_content).get("project", {}).get("version")
    except tomllib.TOMLDecodeError:
        return None
    return new_content if written == version else None


def update_version(pyproject_path: str, version: str):
    """Write *version* into ``[project].version`` of a pyproject.toml file.

    Refuses, without writing anything, when there is no such key, and writes
    atomically, so a failure never leaves the file truncated.
    """
    with open(pyproject_path, "r", encoding="utf-8") as f:
        content = f.read()
    new_content = set_project_version(content, version)
    if new_content is None:
        click.secho(
            f"  error: no version under [project] in {pyproject_path}, so there "
            "is nothing to bump.",
            fg="red",
        )
        click.secho(
            '  Add a line such as version = "0.1.0" to the [project] table and '
            "retry. Nothing was changed.",
            fg="yellow",
        )
        raise SystemExit(1)
    try:
        atomic_write(pyproject_path, new_content)
    except OSError as e:
        click.secho(f"  error: could not write {pyproject_path}: {e}", fg="red")
        click.secho("  The file was left as it was. Nothing was changed.", fg="yellow")
        raise SystemExit(1)
    click.echo(f"  version  {version} written to pyproject.toml")


_RELEASE_VERSION_RE = re.compile(r"v?\d+\.\d+\.\d+")


def require_release_version(version: str | None) -> None:
    """Refuse a VERSION that is not MAJOR.MINOR.PATCH, before anything runs.

    The gate compares versions as MAJOR.MINOR.PATCH, so anything else (1.11,
    v2, latest, 1.2.3rc1) could not be checked against the newest tag, and a
    published version can never be taken back.
    """
    if version and _RELEASE_VERSION_RE.fullmatch(version):
        return
    click.secho(
        f"  error: '{version or ''}' is not a release version. Use "
        "MAJOR.MINOR.PATCH, for example 1.4.0 or v1.4.0.",
        fg="red",
    )
    click.secho("  Nothing was changed.", fg="bright_black")
    raise SystemExit(1)


def untracked_files(cwd: str) -> set[str]:
    """Paths git does not track and does not ignore, relative to ``cwd``."""
    r = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard"],
        capture_output=True,
        text=True,
        cwd=cwd,
    )
    return {line for line in r.stdout.splitlines() if line.strip()}


def commit_locally(
    cwd: str,
    version: str,
    subject: str = "bump version",
    leave_out: set[str] | None = None,
) -> None:
    """Stage the release's changes and commit. Nothing leaves the machine here.

    A local commit is reversible, so it happens before the first irreversible
    step and is pushed only once the un-undoable channel has accepted.

    ``leave_out`` are the untracked files that were already there before the
    release started. They are not staged: the marketplace's first release
    committed a derive log and other files lying around, and the server then
    refused to update over its own copies of them. What a release has to
    version on purpose (a product's deploy bundle and pins) its own hook
    stages explicitly.
    """
    r = subprocess.run(
        ["git", "status", "--porcelain"],
        capture_output=True,
        text=True,
        cwd=cwd,
    )
    if not r.stdout.strip():
        click.echo("  commit   working tree clean, nothing to commit")
        return

    leave_out = set(leave_out or ())
    if leave_out:
        click.secho(
            f"  commit   leaving {len(leave_out)} file(s) out that were untracked "
            "before the release: "
            + ", ".join(sorted(leave_out)[:5])
            + (" ..." if len(leave_out) > 5 else ""),
            fg="bright_black",
        )
    try:
        subprocess.run(
            ["git", "add", "-u"], cwd=cwd, check=True, capture_output=True, text=True
        )
        created = sorted(untracked_files(cwd) - leave_out)
        if created:
            subprocess.run(
                ["git", "add", "--", *created],
                cwd=cwd,
                check=True,
                capture_output=True,
                text=True,
            )
        staged = subprocess.run(
            ["git", "diff", "--cached", "--quiet"], cwd=cwd, capture_output=True
        )
        if staged.returncode == 0:
            click.echo("  commit   nothing the release changed, nothing to commit")
            return
        subprocess.run(
            ["git", "commit", "-m", f"chore: {subject} to {version}"],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as e:
        click.secho(
            f"  error: git operation failed: {e.stderr.strip() if e.stderr else e}",
            fg="red",
        )
        click.secho(
            "  The version was bumped but not committed. Fix and retry.", fg="yellow"
        )
        raise SystemExit(1)
    click.echo("  commit   changes committed locally")


# Pushes and fetches run after the PyPI upload, when the version can no longer
# be taken back. They never wait for input (no credential, passphrase or
# host-key prompt) and never hang forever, so a stuck remote ends in the
# divergence notice instead of a frozen terminal. The bound is generous: a slow
# push that succeeds must not be turned into a failure.
GIT_NETWORK_TIMEOUT = 600


def _git_out(cwd: str, args: list[str]) -> str | None:
    r = subprocess.run(["git", *args], capture_output=True, text=True, cwd=cwd)
    return r.stdout.strip() if r.returncode == 0 else None


_RELEASE_BRANCHES: dict[str, str] = {}


def release_branch(cwd: str) -> str:
    """The branch a release pushes to: the one origin calls its default.

    A repository whose default branch is master would otherwise get a second
    branch called main that no clone checks out, and a server pulling master
    would never see the release. Origin's HEAD as this clone recorded it,
    else as origin reports it, else the branch checked out here, else main.
    """
    key = os.path.realpath(cwd)
    if key in _RELEASE_BRANCHES:
        return _RELEASE_BRANCHES[key]
    branch = None
    ref = _git_out(
        cwd, ["symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"]
    )
    if ref and ref.startswith("origin/"):
        branch = ref[len("origin/") :]
    if not branch:
        try:
            r = subprocess.run(
                ["git", "ls-remote", "--symref", "origin", "HEAD"],
                cwd=cwd,
                capture_output=True,
                text=True,
                env=_non_interactive_env(),
                timeout=GIT_NETWORK_TIMEOUT,
            )
            out = r.stdout if isinstance(r.stdout, str) else ""
            m = re.search(r"^ref: refs/heads/(\S+)\s+HEAD", out, re.M)
            branch = m.group(1) if m else None
        except subprocess.TimeoutExpired:
            branch = None
    if not branch:
        current = _git_out(cwd, ["rev-parse", "--abbrev-ref", "HEAD"])
        if current and current != "HEAD":
            branch = current
    _RELEASE_BRANCHES[key] = branch or "main"
    return _RELEASE_BRANCHES[key]


def push_main(cwd: str) -> None:
    """Push HEAD to the release branch and verify that origin really carries it.

    Pushing is not the same as having pushed. A tag whose commit is on no remote
    branch shows up on the git host as a release of source nobody can find, and
    that is what happens when a clean working tree is read as "nothing to do".
    """
    env = _non_interactive_env()
    branch = release_branch(cwd)
    try:
        subprocess.run(
            ["git", "push", "origin", f"HEAD:{branch}"],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
            env=env,
            timeout=GIT_NETWORK_TIMEOUT,
        )
    except subprocess.CalledProcessError as e:
        stderr = e.stderr.strip() if e.stderr else str(e)
        click.secho(f"  error: could not push to origin/{branch}: {stderr}", fg="red")
        raise SystemExit(1)
    except subprocess.TimeoutExpired:
        click.secho(
            f"  error: the push to origin/{branch} did not finish within "
            f"{GIT_NETWORK_TIMEOUT // 60} minutes.",
            fg="red",
        )
        raise SystemExit(1)

    head = _git_out(cwd, ["rev-parse", "HEAD"])
    try:
        subprocess.run(
            ["git", "fetch", "origin", branch],
            cwd=cwd,
            capture_output=True,
            text=True,
            env=env,
            timeout=GIT_NETWORK_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        # The push itself moved the remote branch in this clone, which is what the
        # check below reads.
        pass
    remote = _git_out(cwd, ["rev-parse", f"origin/{branch}"])
    if head and remote and head != remote:
        # Not necessarily wrong (someone else may have pushed on top), but the
        # tag must describe a commit the remote branch contains.
        contains = subprocess.run(
            ["git", "merge-base", "--is-ancestor", head, f"origin/{branch}"],
            cwd=cwd,
            capture_output=True,
        )
        if contains.returncode != 0:
            click.secho(
                f"  error: origin/{branch} does not contain the commit being released.",
                fg="red",
            )
            click.secho(
                "  Tagging it would publish a version whose source is on no branch. "
                "Reconcile the branch and retry.",
                fg="yellow",
            )
            raise SystemExit(1)
    click.echo(f"  push     origin/{branch} updated")


def git_is_clean(cwd: str) -> bool:
    """Whether the working tree has no uncommitted change."""
    r = subprocess.run(
        ["git", "status", "--porcelain"], capture_output=True, text=True, cwd=cwd
    )
    return r.returncode == 0 and not r.stdout.strip()


def local_tag_exists(cwd: str, tag: str) -> bool:
    r = subprocess.run(
        ["git", "rev-parse", "--verify", f"refs/tags/{tag}"],
        capture_output=True,
        text=True,
        cwd=cwd,
    )
    return r.returncode == 0


def head_is_at_tag(cwd: str, tag: str) -> bool:
    """Whether HEAD is the exact commit *tag* points at.

    Resuming builds the package from the working tree, so this is what stops a
    resume from uploading artifacts that do not match what the tag says they are.
    """

    def _commit(ref: str) -> str | None:
        r = subprocess.run(
            ["git", "rev-list", "-n", "1", ref],
            capture_output=True,
            text=True,
            cwd=cwd,
        )
        return r.stdout.strip() if r.returncode == 0 else None

    head = _commit("HEAD")
    tagged = _commit(f"refs/tags/{tag}")
    return bool(head and tagged and head == tagged)


def read_project_version(pyproject_path: str) -> str | None:
    """The version currently written in ``[project].version``."""
    try:
        with open(pyproject_path, "rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return None
    version = data.get("project", {}).get("version")
    return version if isinstance(version, str) and version.strip() else None


def sync_main_if_needed(cwd: str) -> None:
    """Make sure the release branch on origin carries the commit about to be tagged.

    A resume can run on a repository where the release commit was made and
    never pushed, which is exactly the state a failed upload leaves behind.
    Pushing the tag alone there would publish a version whose source is on no
    branch. Only a fast-forward is ever pushed; anything else is reported and
    left alone, because a recovery command must not resolve a divergence in
    someone's branch on its own.
    """
    branch = release_branch(cwd)
    try:
        subprocess.run(
            ["git", "fetch", "origin", branch],
            cwd=cwd,
            capture_output=True,
            text=True,
            env=_non_interactive_env(),
            timeout=GIT_NETWORK_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        pass
    head = _git_out(cwd, ["rev-parse", "HEAD"])
    remote = _git_out(cwd, ["rev-parse", f"origin/{branch}"])
    if not head or not remote or head == remote:
        return

    def _is_ancestor(a: str, b: str) -> bool:
        return (
            subprocess.run(
                ["git", "merge-base", "--is-ancestor", a, b],
                cwd=cwd,
                capture_output=True,
            ).returncode
            == 0
        )

    if _is_ancestor(head, f"origin/{branch}"):
        return
    if _is_ancestor(remote, "HEAD"):
        push_main(cwd)
        return
    click.secho(
        f"  warn: origin/{branch} and this checkout have diverged, so the commit "
        "being tagged was not pushed. Reconcile the branch yourself.",
        fg="yellow",
    )


def create_and_push_tag(cwd: str, version: str, *, push: bool = True):
    """Create an annotated tag at HEAD and, unless told otherwise, push it.

    An existing tag that points somewhere else is refused rather than reused:
    the artifacts are built from this working tree, so a tag describing another
    commit would mean the published source and the published package differ,
    and neither of the two can be corrected afterwards.
    """
    tag = version if version.startswith("v") else f"v{version}"
    env = _non_interactive_env()
    try:
        # With the forge off nothing has to reach it, so the fetch is best
        # effort: an unreachable origin still gets its local tag.
        try:
            fetched = subprocess.run(
                ["git", "fetch", "origin", "--tags"],
                cwd=cwd,
                check=push,
                capture_output=True,
                text=True,
                env=env,
                timeout=GIT_NETWORK_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            if push:
                raise
            fetched = None
        if not push and (fetched is None or fetched.returncode != 0):
            click.secho(
                "  warn: could not fetch the tags from origin, checking the local "
                "ones only.",
                fg="yellow",
            )
        tags = subprocess.run(
            ["git", "tag"],
            capture_output=True,
            text=True,
            cwd=cwd,
            check=True,
        ).stdout.splitlines()

        if tag not in tags:
            subprocess.run(
                ["git", "tag", "-a", tag, "-m", f"Release {tag}"],
                cwd=cwd,
                check=True,
                capture_output=True,
                text=True,
            )
            click.echo(f"  tag      {tag} created")
        elif head_is_at_tag(cwd, tag):
            click.secho(
                f"  tag      {tag} already exists at this commit, kept", fg="yellow"
            )
        else:
            click.secho(
                f"  error: {tag} already exists and points at another commit.",
                fg="red",
            )
            click.secho(
                "  The package is built from this working tree, so publishing it "
                f"under {tag} would describe source that is not what {tag} contains. "
                "Release a new version instead.",
                fg="yellow",
            )
            raise SystemExit(1)

        if not push:
            click.secho(
                f"  tag      {tag} kept LOCAL, the forge is off for this release",
                fg="yellow",
            )
            return tag

        subprocess.run(
            ["git", "push", "origin", tag],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
            env=env,
            timeout=GIT_NETWORK_TIMEOUT,
        )
        click.echo(f"  tag      {tag} pushed to origin")
    except subprocess.CalledProcessError as e:
        stderr = e.stderr.strip() if e.stderr else str(e)
        click.secho(f"  error: git tag operation failed: {stderr}", fg="red")
        raise SystemExit(1)
    except subprocess.TimeoutExpired as e:
        click.secho(
            f"  error: '{' '.join(e.cmd)}' did not finish within "
            f"{GIT_NETWORK_TIMEOUT // 60} minutes.",
            fg="red",
        )
        raise SystemExit(1)

    return tag


# ── GitHub release ────────────────────────────────────────────────────


def release_body(
    repo: str, tag: str, *, on_pypi: bool = True, package: str | None = None
) -> str:
    """The Markdown body of a release on the git host.

    When the release does not go to PyPI the body says so, so the asymmetry is
    visible to anyone reading the release instead of only to whoever typed the
    flag.
    """
    version_number = tag.lstrip("v")
    # The PyPI name, which is the repository name unless [project].name says
    # otherwise (a release under a name of one's own).
    package = package or repo.split("/")[-1]
    body = (
        f"## {tag}\n\n"
        f"Automated release by **SPLENT**.\n\n"
        f"| | |\n|---|---|\n"
        f"| Tag | `{tag}` |\n"
        f"| Package | `{package}` |\n"
        f"| Version | `{version_number}` |\n\n"
    )
    if on_pypi:
        body += f"### Install\n```\npip install {package}=={version_number}\n```\n"
    else:
        # 'org/repo' is what web_url() takes apart, and it is the forge that
        # knows which host the tag can actually be installed from.
        namespace, _, name = repo.rpartition("/")
        body += (
            "### Install\n"
            "This version is **not published on PyPI**. It was released on the "
            "git host only, on purpose. Install it from this tag.\n"
            f"```\npip install git+{forge.web_url(namespace, name)}@{tag}\n```\n"
        )
    return body


def manual_github_release_command(repo: str, tag: str, resume_target: str) -> str:
    """The exact command that finishes the whole release, not just its GitHub half."""
    return f"splent release:resume {resume_target}"


def create_github_release(
    repo: str,
    version: str,
    token: str | None,
    *,
    on_pypi: bool = True,
    resume_target: str | None = None,
    fatal: bool = True,
    package: str | None = None,
) -> str | None:
    """Create the release on the git host via its API.

    Returns ``None`` on success and the reason on failure. A failure is never
    swallowed: with ``fatal`` it exits non zero, and without it the caller is
    responsible for reporting it, which is what lets a release finish the
    channels that CAN still be finished before it reports the one that cannot.
    """
    tag = version if version.startswith("v") else f"v{version}"
    target = resume_target or repo.split("/")[-1]

    def _fail(reason: str, *, extra: str = "") -> str:
        click.secho(f"  forge    release FAILED, {reason}", fg="red")
        if extra:
            click.secho(f"           {extra}", fg="bright_black")
        if fatal:
            click.echo()
            click.secho(
                f"  error: {repo} is now tagged {tag} with no release on the git "
                "host. The channels have diverged.",
                fg="red",
                bold=True,
            )
            click.secho(
                "  Finish the publication, on every channel that is still missing, "
                "without bumping the version with",
                fg="yellow",
            )
            click.echo(f"    {manual_github_release_command(repo, tag, target)}")
            click.echo()
            raise SystemExit(1)
        return reason

    if not token:
        return _fail(f"{forge.token_env_name()} is not set")

    if "/" not in repo:
        return _fail(f"'{repo}' is not an org/repo reference")
    org, name = repo.split("/", 1)

    from splent_cli.services import registry

    try:
        result = registry.github_create_release(
            org,
            name,
            tag=tag,
            name=f"Release {tag}",
            body=release_body(repo, tag, on_pypi=on_pypi, package=package),
            token=token,
        )
    except registry.RegistryError as e:
        return _fail(f"the git host could not be reached ({e})")

    if result.created:
        click.echo(f"  forge    release created {result.url or tag}")
        return None
    if result.already_exists:
        click.secho(f"  forge    release for {tag} already exists, kept", fg="yellow")
        return None
    if result.rate_limited:
        return _fail(
            f"the git host is rate limiting this token (HTTP {result.status})",
            extra="This is a rate limit, not a credential problem.",
        )
    if result.status == 401:
        return _fail(
            f"{forge.token_env_name()} was rejected (HTTP 401)",
            extra="The token is invalid, expired or revoked.",
        )
    if result.status == 403:
        # Only GitHub calls the permission a 'repo' scope, so the hint that
        # names it is the one place this branches on the forge.
        scope = (
            "The token needs the 'repo' scope for this repository."
            if forge.is_github()
            else "The token needs write access to this repository."
        )
        return _fail(
            f"{forge.token_env_name()} is not allowed to create releases here "
            "(HTTP 403)",
            extra=scope,
        )
    return _fail(f"the git host answered HTTP {result.status}", extra=result.detail)


# ── PyPI ──────────────────────────────────────────────────────────────


def _looks_rate_limited(output: str) -> bool:
    """Whether twine's output is PyPI saying "too many", not "who are you"."""
    lowered = (output or "").lower()
    return "429" in lowered or "too many" in lowered


def _looks_forbidden(output: str) -> bool:
    """Whether twine's output is PyPI refusing the credentials or the scope."""
    lowered = (output or "").lower()
    return (
        "403" in lowered
        or "401" in lowered
        or "forbidden" in lowered
        or "not allowed to upload" in lowered
        or "invalid or non-existent authentication" in lowered
    )


def read_project_name(pyproject_path: str) -> str | None:
    """The distribution name from ``[project].name``, or ``None``.

    This is the name PyPI knows the package by, which is not always the
    directory name, and it is what the gate must ask PyPI about.
    """
    try:
        with open(pyproject_path, "rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return None
    name = data.get("project", {}).get("name")
    return name if isinstance(name, str) and name.strip() else None


def twine_env() -> dict:
    """The environment twine will run with, carrying the credentials the gate checked.

    twine reads TWINE_USERNAME and TWINE_PASSWORD and nothing else, so the
    PYPI_USERNAME / PYPI_PASSWORD spelling the rest of the CLI accepts is
    written under the names twine reads. Without this the gate can verify one
    credential and the upload run with none.
    """
    env = os.environ.copy()
    username, password = release_gate.pypi_credentials()
    if username:
        env["TWINE_USERNAME"] = username
    if password:
        env["TWINE_PASSWORD"] = password
    return env


def _twine_upload(
    path: str, dist_files: list[str]
) -> subprocess.CalledProcessError | None:
    """Run twine once. ``None`` on success, the failure otherwise."""
    # twine reads TWINE_USERNAME / TWINE_PASSWORD from the environment and
    # nothing else, so twine_env() puts the resolved credentials under exactly
    # those names. --non-interactive makes twine fail loudly instead of blocking
    # on a credentials prompt; --skip-existing keeps re-runs idempotent (a
    # half-uploaded release can be retried safely).
    try:
        subprocess.run(
            [
                sys.executable,
                "-m",
                "twine",
                "upload",
                "--non-interactive",
                "--skip-existing",
                *dist_files,
            ],
            env=twine_env(),
            check=True,
            cwd=path,
            stderr=subprocess.PIPE,
            text=True,
        )
    except subprocess.CalledProcessError as e:
        return e
    return None


def build_and_upload_pypi(
    path: str,
    *,
    resume_target: str | None = None,
    diverged: bool = True,
    package: str | None = None,
    new_project: bool = False,
    wait: bool = False,
):
    """Build the package and upload to PyPI.

    ``diverged`` says whether a failure here leaves the channels out of step. In
    the release pipeline the upload runs BEFORE anything is pushed, so a refusal
    costs a retry and nothing else; on a resume the tag is already out there and
    the failure is a real divergence. The message says which of the two it is.

    ``new_project`` says this upload creates the project on PyPI. A success is
    then written to the creation ledger (:mod:`splent_cli.services.pypi_quota`),
    and a refusal on the creation limit is waited out ONCE, for exactly as long
    as PyPI or the ledger says, never retried in a loop.
    """
    from splent_cli.services import pypi_quota

    click.echo("  pypi     building package...")
    subprocess.run(["rm", "-rf", "dist"], cwd=path)
    try:
        subprocess.run(
            [sys.executable, "-m", "build"],
            check=True,
            cwd=path,
            capture_output=True,
        )
    except subprocess.CalledProcessError as e:
        click.secho(
            f"  error: package build failed: {e.stderr.strip() if e.stderr else ''}",
            fg="red",
        )
        raise SystemExit(1)

    click.echo("  pypi     uploading...")

    # Expand dist/* ourselves: subprocess runs without a shell, so a literal
    # "dist/*" would be passed verbatim to twine and never match any file.
    import glob

    dist_files = sorted(glob.glob(os.path.join(path, "dist", "*")))
    if not dist_files:
        click.secho("  error: no built artifacts found in dist/", fg="red")
        raise SystemExit(1)

    target = resume_target or "<name>"
    name = package or target
    e = _twine_upload(path, dist_files)
    creation_wait = None
    if e is not None and pypi_quota.is_creation_refusal(e.stderr):
        # A rejected creation is not counted by PyPI, so one retry after the
        # full wait is safe. Anything sooner is refused again and changes nothing.
        stderr = (e.stderr or "").strip()
        if stderr:
            click.secho(stderr, fg="bright_black")
        creation_wait = pypi_quota.wait_after_refusal(stderr)
        pypi_quota.record_refusal(creation_wait)
        pypi_quota.wait_or_stop(
            name,
            creation_wait,
            "PyPI refused it, too many new projects created (HTTP 429)",
            force_wait=wait,
            advice=(
                "Nothing was pushed, the channels did NOT diverge. The version "
                "bump is committed locally. Finish it then, without bumping, with"
                if not diverged
                else "The tag is already pushed, so the git host and PyPI have "
                "DIVERGED for this version. Finish it then with"
            ),
            command=f"splent release:resume {target}",
        )
        click.echo("  pypi     uploading again...")
        e = _twine_upload(path, dist_files)

    if e is not None:
        stderr = (e.stderr or "").strip()
        if stderr:
            click.secho(stderr, fg="bright_black")

        if pypi_quota.is_creation_refusal(stderr):
            wait_s = pypi_quota.wait_after_refusal(stderr)
            pypi_quota.record_refusal(wait_s)
            click.secho(
                f"  error: PyPI REFUSED creating {name} again, too many new "
                f"projects (exit {e.returncode}).",
                fg="red",
            )
            click.secho(
                "  This is a rate limit, not a credential problem. New projects "
                "are allowed again at "
                + pypi_quota.format_at(time.time() + wait_s)
                + ". Not retrying before then.",
                fg="yellow",
            )
        elif _looks_rate_limited(stderr):
            click.secho(
                f"  error: PyPI REFUSED the upload, rate limited (exit {e.returncode}).",
                fg="red",
            )
            click.secho(
                "  This is a rate limit, not a credential problem. "
                + release_gate.pypi_window(None),
                fg="yellow",
            )
        elif _looks_forbidden(stderr):
            click.secho(
                f"  error: PyPI REFUSED the upload, not authorized (exit "
                f"{e.returncode}).",
                fg="red",
            )
            click.secho(
                "  This is a credential or token scope problem, not a rate limit. "
                "Waiting will not fix it.",
                fg="yellow",
            )
        else:
            click.secho(
                f"  error: PyPI upload failed (exit {e.returncode}).",
                fg="red",
            )

        click.echo()
        if diverged:
            click.secho(
                "  The tag is already pushed, so the git host and PyPI have "
                "DIVERGED for this version.",
                fg="red",
                bold=True,
            )
            click.secho(
                "  Finish the publication without bumping the version with", fg="yellow"
            )
            click.echo(f"    splent release:resume {target}")
        else:
            click.secho(
                "  Nothing was pushed. No tag, no release on the git host, so the "
                "channels did NOT diverge.",
                fg="yellow",
                bold=True,
            )
            click.secho(
                "  The version bump is committed locally. Retry the same version, "
                "without bumping it again, with",
                fg="yellow",
            )
            click.echo(f"    splent release:resume {target}")
        click.secho(
            "  The artifacts are already built in dist/, so a manual "
            "'twine upload dist/*' also works.",
            fg="bright_black",
        )
        raise SystemExit(1)

    if new_project or creation_wait is not None:
        pypi_quota.record_creation(name)
    click.echo("  pypi     upload complete")


# ── Semver wizard ─────────────────────────────────────────────────────


def fetch_latest_tag(org: str, repo_name: str, *, strict: bool = False) -> str | None:
    """Return the highest semver tag from the git host, or None.

    Fetches the repository's tags and sorts by semver (not creation date). With
    ``strict`` a failure raises instead of answering ``None``, so "this repo has
    no tags" is never manufactured out of "the git host did not answer".
    """
    from splent_cli.services import registry

    return registry.latest_semver_tag(org, repo_name, strict=strict)


def local_latest_tag(cwd: str) -> str | None:
    """The highest semver tag in the local clone, or ``None``.

    Local truth the wizard can fall back on when the git host will not answer. A
    clone that was ever fetched knows its own tags without the network.
    """
    from splent_cli.services import registry

    r = subprocess.run(["git", "tag"], capture_output=True, text=True, cwd=cwd)
    if r.returncode != 0:
        return None
    ordered = registry.semver_sorted(r.stdout.split())
    return ordered[0] if ordered else None


def highest_known_version(
    remote_tag: str | None, local_tag: str | None, project_version: str | None
) -> str | None:
    """The highest of the three things that know what version this package is at.

    The wizard offers the NEXT version, so it has to start from the highest
    version any source knows about. Starting from a lower one produces a bump
    that goes backwards, and a tag cannot be taken back.
    """
    best = None
    best_key = None
    for candidate in (remote_tag, local_tag, project_version):
        if not candidate:
            continue
        key = release_gate.semver_key(candidate)
        if key is None:
            continue
        if best_key is None or key > best_key:
            best, best_key = candidate, key
    return best


def bump(version_str: str, bump_type: str) -> str:
    """Return the next version string for the given bump type."""
    clean = version_str.lstrip("v")
    parts = clean.split(".")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        raise click.ClickException(
            f"Cannot parse version '{version_str}', expected vMAJOR.MINOR.PATCH"
        )
    major, minor, patch = int(parts[0]), int(parts[1]), int(parts[2])

    if bump_type == "major":
        return f"v{major + 1}.0.0"
    if bump_type == "minor":
        return f"v{major}.{minor + 1}.0"
    return f"v{major}.{minor}.{patch + 1}"


def guard_incomplete_release(
    org: str,
    repo_name: str,
    package: str,
    *,
    channels=None,
    resume_target: str | None = None,
) -> None:
    """Refuse to start a NEW release while the last one never finished.

    Bumping over an unfinished release is how versions get burned: the tag is
    already out there, the package never reached PyPI, and a rerun asks for the
    next number instead of finishing the previous one.

    This is the early, friendly copy of the check. The binding one lives in the
    gate (:func:`release_gate.run_gate`), which runs on every path, including
    the one that passes the version on the command line and never opens the
    wizard. A lookup failure here is reported and left to the gate, which
    refuses rather than assuming everything is fine.
    """
    from splent_cli.services import registry

    try:
        incomplete = release_gate.find_incomplete_release(
            f"{org}/{repo_name}", package, channels=channels, strict=True
        )
    except registry.RegistryError as e:
        click.secho(
            f"  warn: could not check whether the last release finished ({e}).",
            fg="yellow",
        )
        return
    if not incomplete:
        return

    click.echo()
    click.secho(
        f"  error: {incomplete.description}.",
        fg="red",
        bold=True,
    )
    click.secho(
        "  That release never finished, so the channels are already diverged. "
        "Releasing a new version now would burn a version number and leave the "
        "old one broken.",
        fg="yellow",
    )
    click.secho("  Finish it first with", fg="yellow")
    click.echo(f"    splent release:resume {resume_target or repo_name}")
    click.secho(
        "  If that version is never going to be finished, re-run with the new "
        "version given explicitly and --allow-unfinished.",
        fg="bright_black",
    )
    click.secho(
        "  A package that never publishes to one of the channels declares it "
        "once in [tool.splent.release] channels in its pyproject.toml.",
        fg="bright_black",
    )
    click.echo()
    raise SystemExit(1)


def read_current_version(
    org: str, repo_name: str, path: str | None = None
) -> str | None:
    """The version this package is at now, or ``None`` before its first release.

    The highest of what the git host reports, what the local clone is tagged
    with, and what pyproject.toml says. A host failing to answer is reported
    as a failure, never as "no tags found", because the two lead to very
    different offers and one of them regresses the version permanently. When
    nothing at all is known after such a failure it refuses rather than guess.
    """
    click.echo()
    click.secho("  Reading the current version...", fg="bright_black")

    from splent_cli.services import registry

    remote = None
    remote_failed = None
    try:
        remote = fetch_latest_tag(org, repo_name, strict=True)
    except registry.RegistryError as e:
        remote_failed = str(e)

    local = local_latest_tag(path) if path else None
    declared = (
        read_project_version(os.path.join(path, "pyproject.toml")) if path else None
    )
    current = highest_known_version(remote, local, declared)

    if remote_failed:
        click.secho(
            f"  warn: the git host would not list the tags of {org}/{repo_name} "
            f"({remote_failed}).",
            fg="yellow",
        )
        if current:
            click.secho(
                f"  Using the highest version this clone knows about, {current}. "
                "It may be behind the remote.",
                fg="yellow",
            )
        else:
            click.secho(
                "  Nothing local knows about a version either, so the current "
                "version is unknown.",
                fg="red",
            )
            click.secho(
                "  Refusing to guess. A version chosen from a failed lookup can "
                "land below what is already tagged, and a tag cannot be taken back.",
                fg="yellow",
            )
            raise SystemExit(1)
    return current


BUMP_TYPES = ("patch", "minor", "major")


def next_version(
    org: str,
    repo_name: str,
    bump_type: str,
    package: str | None = None,
    *,
    channels=None,
    resume_target: str | None = None,
    path: str | None = None,
    guard: bool = True,
) -> str:
    """The wizard without the questions: read the current version and bump it.

    For scripts, CI and dry runs, where nobody is there to pick from a menu.
    The current version is read exactly as the wizard reads it.
    """
    if bump_type not in BUMP_TYPES:
        raise click.ClickException(
            f"Unknown bump '{bump_type}', expected one of {', '.join(BUMP_TYPES)}"
        )
    current = read_current_version(org, repo_name, path)
    if guard and package:
        guard_incomplete_release(
            org,
            repo_name,
            package,
            channels=channels,
            resume_target=resume_target,
        )
    if current:
        click.echo(f"  Current version: {click.style(current, fg='cyan', bold=True)}")
    else:
        click.secho(
            "  No tags on the git host, none locally, and no version in "
            "pyproject.toml. This is the first release.",
            fg="yellow",
        )
        current = "v0.0.0"
    chosen = bump(current, bump_type)
    click.echo(f"  {bump_type} bump: {click.style(chosen, fg='cyan', bold=True)}")
    return chosen


def semver_wizard(
    org: str,
    repo_name: str,
    package: str | None = None,
    *,
    channels=None,
    resume_target: str | None = None,
    path: str | None = None,
) -> str:
    """Interactive wizard: read the current version, offer bumps, return the choice.

    The current version comes from :func:`read_current_version`.
    """
    current = read_current_version(org, repo_name, path)

    if package:
        guard_incomplete_release(
            org,
            repo_name,
            package,
            channels=channels,
            resume_target=resume_target,
        )

    if current:
        click.echo(f"  Current version: {click.style(current, fg='cyan', bold=True)}")
    else:
        click.secho(
            "  No tags on the git host, none locally, and no version in "
            "pyproject.toml. This is the first release.",
            fg="yellow",
        )
        current = "v0.0.0"

    patch_v = bump(current, "patch")
    minor_v = bump(current, "minor")
    major_v = bump(current, "major")

    click.echo()
    click.echo(click.style("  Bump type:", bold=True))
    click.echo(
        f"    {click.style('[1]', bold=True)} patch  {click.style(patch_v, fg='green')}"
        f"   bug fixes, no new features"
    )
    click.echo(
        f"    {click.style('[2]', bold=True)} minor  {click.style(minor_v, fg='yellow')}"
        f"   new features, backward compatible"
    )
    click.echo(
        f"    {click.style('[3]', bold=True)} major  {click.style(major_v, fg='red')}"
        f"   breaking changes"
    )
    click.echo(f"    {click.style('[4]', bold=True)} cancel")
    click.echo()

    choice = click.prompt(
        "  Choice",
        type=click.Choice(["1", "2", "3", "4"]),
        show_choices=False,
    )
    if choice == "4":
        raise SystemExit("  Release cancelled.")

    chosen = {"1": patch_v, "2": minor_v, "3": major_v}[choice]

    click.echo()
    click.echo(f"  Will release as {click.style(chosen, fg='cyan', bold=True)}")
    click.confirm("  Proceed?", abort=True)
    return chosen


# ── Pre-release gate (lint + tests) ───────────────────────────────────

_RUFF_HINT = "Install it with: pip install ruff"


def _lint_path(path: str) -> bool:
    """Run ruff check + ruff format --check on `path`. True if clean.

    Mirrors `splent lint` (the project's canonical lint = ruff, NOT black).
    """
    require_tool("ruff", _RUFF_HINT)
    ok = True
    check = run(
        ["ruff", "check", path], check=False, capture=True, tool_hint=_RUFF_HINT
    )
    if check.returncode != 0:
        ok = False
        out = (check.stdout + check.stderr).strip()
        if out:
            click.secho(out, fg="red")
    fmt = run(
        ["ruff", "format", "--check", path],
        check=False,
        capture=True,
        tool_hint=_RUFF_HINT,
    )
    if fmt.returncode != 0:
        ok = False
        out = (fmt.stdout + fmt.stderr).strip()
        if out:
            click.secho(out, fg="yellow")
    return ok


def _declaring_product(feature_name: str) -> str | None:
    """The active product, when it declares FEATURE_NAME; else None."""
    from splent_cli.commands.feature.feature_test import declaring_product

    try:
        return declaring_product(feature_name)
    except (SystemExit, OSError, RuntimeError, ValueError):
        return None


def _test_feature(feature_name: str, neutral: bool = False) -> bool:
    """A feature's tests, as the release gate runs them. True if they pass.

    feature:test runs them in the active product's app, or in a neutral app
    when the product does not declare the feature (the framework, the
    feature, the releases of what it requires, the default configuration;
    services/neutral_app.py).

    With NEUTRAL the gate is the neutral app's run even for a feature the
    product declares, and the product runs them afterwards as a check of
    its own that does not block. A template, a setting or an error handler
    of one product used to stop the release of a feature other products
    use; the product still learns that the release breaks it.
    """
    command = [sys.executable, "-m", "splent_cli", "feature:test", feature_name]
    if not neutral:
        return run(command, check=False).returncode == 0
    if run([*command, "--neutral"], check=False).returncode != 0:
        return False
    product = _declaring_product(feature_name)
    if product is None:
        return True
    click.echo(f"  checks   tests in {product} too, as a check that does not block...")
    if run(command, check=False).returncode == 0:
        click.secho(f"  checks   tests in {product} OK", fg="green")
    else:
        click.secho(
            f"  warning: the tests of {feature_name} pass in the neutral app and "
            f"fail in {product}.\n"
            f"           The release goes on: the difference is {product}'s (a "
            "template, a setting,\n"
            "           an error handler of its own, the versions it pins). Look "
            f"at {product} before it\n"
            "           pins this release.",
            fg="yellow",
        )
    return True


def _pytest_workers() -> list[str]:
    """pytest-xdist arguments, when this interpreter has it.

    The suite then runs on as many processes as feature:test uses workers
    (SPLENT_TEST_JOBS, or half the CPUs up to four). Without xdist, or with
    one job, it runs in one process as before.
    """
    if importlib.util.find_spec("xdist") is None:
        return []
    from splent_cli.services.test_runs import default_jobs

    jobs = default_jobs()
    return ["-n", str(jobs)] if jobs > 1 else []


def _test_entity(kind: str, name: str, path: str, *, neutral: bool = False) -> bool:
    """Run the released entity's test suite. True if it passes.

    Uses the project's own test runners so "passing tests" means the same here
    as everywhere else:
      - cli / framework: pytest in the package directory
      - feature:         splent feature:test <name> (see _test_feature, which
                         NEUTRAL is for)
      - product:         splent product:test --product <name>
    """
    if kind in ("cli", "framework"):
        result = run(
            [sys.executable, "-m", "pytest", "tests", "-q", *_pytest_workers()],
            cwd=path,
            check=False,
        )
    elif kind == "feature":
        return _test_feature(name.split("/")[-1], neutral)
    elif kind == "product":
        # The product being released, not whichever one is active.
        result = run(
            [sys.executable, "-m", "splent_cli", "product:test", "--product", name],
            check=False,
        )
    else:
        return True
    return result.returncode == 0


def give_back_root_files(path: str, *, quiet: bool = False) -> None:
    """Hand what root owns in the package being released to its owner.

    The release's safety net for a container that ran as root here (see
    io_utils.give_back_what_root_left). Says how many it gave back, or what
    to run when it could not.
    """
    from splent_cli.utils.io_utils import give_back_what_root_left

    count, given = give_back_what_root_left(path)
    if not count:
        return
    if given:
        if not quiet:
            click.echo(
                f"  owner    gave {count} file(s) root left in "
                f"{os.path.basename(path)} back to its owner"
            )
        return
    try:
        owner = os.stat(os.path.dirname(os.path.abspath(path)))
        ids = f"{owner.st_uid}:{owner.st_gid}"
    except OSError:
        ids = "1000:1000"
    click.secho(
        f"  warning: {count} file(s) in {path} are root's, and the build may not "
        "be able to rewrite them. Give them back with:\n"
        f"           docker exec -u root splent_cli_container find {path} "
        f"-user 0 -exec chown -h {ids} {{}} +",
        fg="yellow",
    )


def run_pre_release_checks(
    kind: str, name: str, path: str, *, neutral: bool = False
) -> None:
    """Gate a release on lint + tests for the entity.

    Aborts with SystemExit(1) on any failure. Always called BEFORE the first
    irreversible step (version bump / commit / tag push / PyPI upload), so a
    failure leaves the repo and remotes untouched. NEUTRAL gates a feature
    on its tests in a neutral app (see _test_feature).
    """
    click.echo()
    click.secho("  Pre-release checks (lint + tests)", bold=True)

    click.echo("  checks   ruff (lint + format)...")
    if _lint_path(path):
        click.secho("  checks   lint OK", fg="green")
    else:
        click.secho(
            "  error: lint failed. Fix it (try `splent lint --fix`) before "
            "releasing, or re-run with --skip-checks.",
            fg="red",
        )
        raise SystemExit(1)

    click.echo("  checks   tests...")
    if _test_entity(kind, name, path, neutral=neutral):
        click.secho("  checks   tests OK", fg="green")
    else:
        click.secho(
            f"  error: tests failed for {name}. Fix them before releasing, "
            "or re-run with --skip-checks.",
            fg="red",
        )
        raise SystemExit(1)


# ── Orchestrator ──────────────────────────────────────────────────────


def no_forge_option(help_text: str):
    """``--no-forge``, plus the hidden ``--no-github`` it replaces.

    The forge channel was called "github" while the features lived there, and
    scripts that pass ``--no-github`` keep working: it means ``--no-forge``,
    and saying so is :func:`no_forge_requested`'s job.
    """

    def decorator(fn):
        fn = click.option(
            "--no-github",
            "no_github",
            is_flag=True,
            hidden=True,
            help="Deprecated name of --no-forge.",
        )(fn)
        return click.option("--no-forge", "no_forge", is_flag=True, help=help_text)(fn)

    return decorator


def no_forge_requested(no_forge: bool, no_github: bool) -> bool:
    """Whether the forge is off for this run, noting the deprecated spelling."""
    if no_github:
        click.secho(
            "  note: --no-github is now --no-forge. The old name still works, "
            "and will be removed in a future version.",
            fg="yellow",
            err=True,
        )
    return bool(no_forge or no_github)


def resolve_channels(
    path: str,
    *,
    no_forge: bool = False,
    no_pypi: bool = False,
    extra=(),
    no_github: bool = False,
):
    """The channels this release publishes to.

    Starts from what the package itself declares in ``[tool.splent.release]``
    and subtracts whatever the operator turned off for this run. Turning a
    channel off is always an explicit act, never a default and never the
    consequence of a failure, and a declaration that cannot be read is an
    error rather than a silent fallback to publishing everywhere.
    """
    try:
        channels = list(
            release_gate.declared_channels(os.path.join(path, "pyproject.toml"))
        )
    except release_gate.ChannelDeclarationError as e:
        click.secho(f"  error: {e}", fg="red")
        click.secho(
            "  Fix the declaration. Guessing here could publish to a channel this "
            "package was meant to stay off, and PyPI cannot be undone.",
            fg="yellow",
        )
        raise SystemExit(1)
    for channel in extra:
        if channel not in channels:
            channels.append(channel)
    channels = [release_gate.canonical_channel(c) for c in channels]
    if (no_forge or no_github) and release_gate.FORGE in channels:
        channels.remove(release_gate.FORGE)
    if no_pypi and release_gate.PYPI in channels:
        channels.remove(release_gate.PYPI)
    return release_gate.normalize_channels(channels)


def confirm_single_channel(
    channels,
    *,
    no_forge: bool = False,
    no_pypi: bool = False,
    no_github: bool = False,
):
    """Make an ad-hoc one-channel release an explicit, deliberate act.

    A package that publishes to one channel by policy declares it once in its
    own pyproject and is not asked again. Turning a channel off for a single
    run with a flag is different: it creates an asymmetry nobody else can see
    from the repository, so it is confirmed out loud, and refused by default
    when there is nobody to ask.
    """
    no_forge = no_forge or no_github
    if not (no_forge or no_pypi):
        return

    off = "PyPI" if no_pypi else "the forge"
    on = "the forge" if no_pypi else "PyPI"
    click.echo()
    click.secho(
        f"  Releasing to {on} ONLY. {off[0].upper() + off[1:]} is turned off.",
        fg="yellow",
        bold=True,
    )
    click.secho(
        f"  This version will exist on {on} and not on {off}. That is a divergence "
        "you are creating on purpose, and nothing will fix it later.",
        fg="yellow",
    )
    if no_forge:
        click.secho(
            "  Nothing at all goes to the forge, so the commit and the tag stay on "
            "this machine. Push them yourself if you want them there.",
            fg="yellow",
        )
    if not channels:
        click.secho("  error: that leaves no channel at all.", fg="red")
        raise SystemExit(1)
    click.confirm("  Continue?", default=False, abort=True)


def run_release_pipeline(
    name: str,
    path: str,
    version: str,
    *,
    kind: str = "package",
    require_docker: bool = False,
    skip_checks: bool = False,
    channels=None,
    resume_target: str | None = None,
    allow_unfinished: bool = False,
    image_targets=None,
    build_hook=None,
    pre_commit_hook=None,
    post_pypi_hook=None,
    wait: bool = False,
    neutral: bool = False,
    source_mirror=None,
):
    """Run the standard release pipeline.

    \b
     1. Validate the environment (presence of credentials)
     2. Release gate, every enabled channel, before anything is mutated
        and, when the upload creates a NEW PyPI project, the creation budget
     3. (optional) build_hook, e.g. the frontend bundle, then lint and tests
     4. Release gate and budget again, so the verdict acted on is seconds old
     -- everything below changes something --
     5. Update the version in pyproject.toml           (local, revertible)
     6. (optional) pre_commit_hook, e.g. the contract  (local, revertible)
     7. Commit                                         (local, revertible)
     8. Build and upload to PyPI
     9. Push the branch, the tag, and create the release on the git host
    10. (optional) the same on source_mirror, the product's official repository
    11. (optional) post_pypi_hook, e.g. the snapshot or the Docker image

    The order of 8 and 9 is the point. A PyPI version can never be replaced or
    removed; a tag that was never pushed costs nothing. Uploading first means a
    PyPI refusal, including the rate limit on creating a new project, leaves
    nothing published anywhere and no divergence to repair. The reverse order is
    what put 13 features on GitHub with nothing on PyPI.

    Creating a project on PyPI is rate limited on its own (see
    :mod:`splent_cli.services.pypi_quota`). When the budget is spent the
    pipeline waits it out with a countdown, or, when the wait is longer than
    ``pypi_quota.AUTO_WAIT_MAX`` and ``wait`` is off, stops before step 5 and
    says when to come back. A new version of an existing project never waits.

    Hooks receive (path, version) as arguments.
    """
    require_release_version(version)
    normalized = version.lstrip("v")
    tag = f"v{normalized}"
    pyproject = os.path.join(path, "pyproject.toml")

    if not os.path.isdir(path):
        raise SystemExit(f"  error: directory not found: {path}")
    if not os.path.isfile(pyproject):
        raise SystemExit(f"  error: pyproject.toml not found in {path}")

    if channels is None:
        channels = resolve_channels(path)
    channels = release_gate.normalize_channels(channels)
    if not channels:
        click.secho(
            "  error: every channel is turned off, so this release would publish "
            "nowhere.",
            fg="red",
        )
        raise SystemExit(1)

    to_pypi = release_gate.PYPI in channels
    to_forge = release_gate.FORGE in channels
    to_docker = release_gate.DOCKER in channels

    validate_release_env(
        require_pypi=to_pypi,
        require_docker=require_docker and to_docker,
        require_forge=to_forge,
        image_targets=image_targets,
    )

    # Validate git availability + origin remote up front, before any
    # state-changing step. This fails fast with an actionable message instead of
    # crashing mid-pipeline.
    repo = get_repo_from_path(path)
    package = read_project_name(pyproject) or repo.split("/")[-1]
    target = resume_target or package
    # The resume command finishes the same channels this run publishes to.
    resume_flags = []
    if not to_pypi:
        resume_flags.append("--no-pypi")
    if not to_forge:
        resume_flags.append("--no-forge")
    if kind == "product" and not to_docker:
        resume_flags.append("--no-docker")
    # A caller may already put some of them in resume_target; name each once.
    already = set(target.split())
    resume_flags = [flag for flag in resume_flags if flag not in already]
    resume_arg = " ".join([target, *resume_flags])

    click.echo()
    click.echo(click.style(f"  Releasing {name} {tag}", bold=True))

    def _gate(deep: bool, header: bool = True):
        report = release_gate.run_gate(
            repo=repo,
            package=package,
            version=normalized,
            channels=channels,
            image_targets=image_targets,
            deep=deep,
            allow_unfinished=allow_unfinished,
        )
        if source_mirror and to_forge:
            report.statuses.append(
                source_mirror_service.check(source_mirror, path, tag)
            )
        release_gate.render(report, header=header)
        if not report.ok:
            release_gate.refuse(report, resume_target=target)
        return report

    def _creation_budget(report) -> float:
        """Wait for, or refuse on, PyPI's new-project limit. Seconds waited."""
        st = report.pypi
        if not (to_pypi and st and st.new_project and not st.already_published):
            return 0.0
        from splent_cli.services import pypi_quota

        return pypi_quota.ensure_can_create(
            package,
            force_wait=wait,
            advice="Nothing was changed. No version bump, no commit, no tag, no "
            "release. Run the same release command again after that time.",
        )

    # Gate, pass 1: cheap and early, so a bad token or an already published
    # version costs seconds instead of a full test run. Its verdict is not the
    # one acted on; pass 2 below is. The creation budget is asked here too, so
    # a release that would have to stop does so before the test run.
    _creation_budget(_gate(deep=False))

    # What the release builds and ships besides the package (a feature's
    # frontend bundle), before the tests so they run against it. It writes
    # build output only, and a build that fails stops the release here,
    # before anything versioned changes. Never skipped: it is not a check.
    if build_hook:
        build_hook(path, normalized)

    # Lint + tests, still before the first mutation. Skippable for emergencies.
    if skip_checks:
        click.echo()
        click.secho(
            "  WARNING  skipping pre-release lint and tests (--skip-checks).",
            fg="yellow",
        )
    else:
        run_pre_release_checks(kind, name, path, neutral=neutral)

    # Gate, pass 2: the binding one. It runs immediately before the first
    # mutation, so the answer acted on cannot have gone stale during the test
    # run, and it names the project to PyPI, which is what exercises the
    # project-creation rate limit and the per-project token scope.
    click.echo()
    click.secho("  Re-checking the channels, right before publishing", bold=True)
    report = _gate(deep=True, header=False)
    if _creation_budget(report):
        # Whatever was waited for, the verdict above is now that much older.
        report = _gate(deep=True, header=False)

    if report.unproven:
        # Whatever could not be proven, the ordering below means a refusal
        # cannot leave the channels diverged. Say so instead of asking.
        click.echo()
        click.secho(
            "  Part of this could not be proven in advance. PyPI is published "
            "first, so if it refuses, nothing will have been pushed and nothing "
            "will have diverged.",
            fg="yellow",
        )

    # ── Everything below this line changes the world ──────────────────
    click.echo()

    # Files nobody versioned before the release started are the developer's
    # business (a log, a local note), not the release's.
    left_alone = untracked_files(path)

    # What a container running as root left here stops the build halfway,
    # with the version already bumped.
    give_back_root_files(path)

    update_version(pyproject, normalized)

    if pre_commit_hook:
        pre_commit_hook(path, normalized)

    commit_locally(path, tag, subject=f"release {name}", leave_out=left_alone)

    # Where this version is already published. From the first entry on, any
    # failure leaves the channels out of step, and is reported as such.
    accepted: list[str] = []

    # PyPI first: it is the only step that can never be undone or retried for
    # the same version.
    if to_pypi:
        from splent_cli.commands.clear.clear_build import clean_build_artifacts

        clean_build_artifacts(path, quiet=True)
        build_and_upload_pypi(
            path,
            resume_target=resume_arg,
            diverged=False,
            package=package,
            new_project=bool(report.pypi and report.pypi.new_project),
            wait=wait,
        )
        accepted.append("PyPI")
    else:
        click.secho(
            "  pypi     upload SKIPPED on purpose (--no-pypi), "
            f"{package} {normalized} will not exist on PyPI",
            fg="yellow",
        )

    def _diverged(headline: str) -> None:
        click.echo()
        click.secho(f"  error: {headline}", fg="red", bold=True)
        click.secho(
            "  The channels have DIVERGED for this version. Finish it, without "
            "bumping the version, with",
            fg="yellow",
        )
        click.echo(f"    splent release:resume {resume_arg}")
        click.echo()

    failures: list[str] = []

    try:
        if to_forge:
            push_main(path)
            accepted.append(f"origin/{release_branch(path)}")
            create_and_push_tag(path, tag)
            accepted.append(f"the {tag} tag on the forge")
            failure = create_github_release(
                repo,
                tag,
                forge.token(),
                on_pypi=to_pypi,
                resume_target=resume_arg,
                fatal=False,
                package=package,
            )
            if failure:
                failures.append(f"the release for {tag} on the git host ({failure})")
            # Before the image: the version the image reaches production with
            # must already have its page where the app links to it.
            if source_mirror:
                failure = source_mirror_service.publish(source_mirror, path, tag)
                if failure:
                    failures.append(f"{tag} on {source_mirror.web_url} ({failure})")
                else:
                    accepted.append(source_mirror.web_url)
        else:
            create_and_push_tag(path, tag, push=False)
            click.secho(
                "  forge    nothing published, --no-forge. The commit and the tag "
                "are local only.",
                fg="yellow",
            )

        if post_pypi_hook:
            post_pypi_hook(path, normalized)
    except KeyboardInterrupt:
        if accepted:
            _diverged(
                f"{name} {tag} was interrupted after reaching "
                + " and ".join(accepted)
                + "."
            )
        raise
    except (
        SystemExit,
        click.ClickException,
        OSError,
        subprocess.TimeoutExpired,
    ) as e:
        if isinstance(e, SystemExit) and not e.code:
            raise
        if not accepted:
            raise
        if isinstance(e, SystemExit):
            if isinstance(e.code, str):
                click.secho(e.code, fg="red")
        elif isinstance(e, click.ClickException):
            message = e.format_message().strip()
            if message.lower().startswith("error:"):
                message = message[len("error:") :].strip()
            click.secho(f"  error: {message}", fg="red")
        elif isinstance(e, subprocess.TimeoutExpired):
            cmd = " ".join(e.cmd) if isinstance(e.cmd, (list, tuple)) else e.cmd
            click.secho(
                f"  error: '{cmd}' did not finish within {e.timeout} seconds.",
                fg="red",
            )
        else:
            click.secho(f"  error: {e}", fg="red")
        headline = f"{name} {tag} is already on " + " and ".join(accepted)
        if failures:
            headline += ", but " + " and ".join(failures) + " could not be created"
        _diverged(headline + ", and a later step failed.")
        raise SystemExit(1) from e

    if failures:
        done = [c for c in channels if c != release_gate.FORGE]
        where = "published on " + ", ".join(done) if done else "tagged"
        _diverged(
            f"{name} {tag} is {where} but "
            + " and ".join(failures)
            + " could not be created."
        )
        raise SystemExit(1)

    click.echo()

    if hasattr(os, "geteuid") and os.geteuid() == 0:
        # A release run as root built as root: dist/, build/ and the
        # egg-info would stay root's for the next one.
        give_back_root_files(path, quiet=True)

    # The index the marketplace serves lives in another repository, so a
    # release here does not reach it on its own. Ask it to rebuild, as the
    # last step and best effort: the release is already done.
    from splent_cli.services import index_refresh

    index_refresh.request_rebuild()

    click.secho(f"  {name} {tag} released.", fg="green")
    if not to_pypi or not to_forge:
        published = ", ".join(channels)
        click.secho(
            f"  Published to {published} only. The channels do not match for this "
            "version, on purpose.",
            fg="yellow",
        )
    click.echo()
