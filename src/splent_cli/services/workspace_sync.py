"""Bring a whole workspace up to date: the toolchain, every checkout, and
whatever the marketplace offers that the workspace does not hold yet.

Two halves, both safe to run at any time:

1. **Update.** Every git repository at the workspace root is fetched and
   fast-forwarded to its upstream. A checkout with uncommitted changes to
   tracked files, a detached HEAD, no upstream, or commits of its own that
   the upstream does not have (diverged) is left exactly as it was and
   reported. Nothing is ever merged, rebased, reset or stashed. A checkout
   whose repository the forge no longer has is reported as ``gone``, not as
   a failure: its folder may be the last copy of that history.

2. **Clone.** What the workspace is missing is cloned, with full history,
   into the workspace root, where an editable checkout lives (unlike
   ``feature:clone``, which fills the cache with a released version):

   * features: every entry of the marketplace index;
   * product lines: each repository of the organisations whose
     ``metadata.toml`` holds a line the index lists;
   * products: each repository of the organisations whose
     ``pyproject.toml`` lists features or names an spl.

   The index does not list products, so they are found by reading the
   organisations themselves.

The CLI's own checkout is updated last: the process that is running has
already imported it, and a failure anywhere else should not leave a half
pulled CLI behind it.
"""

from __future__ import annotations

import concurrent.futures
import dataclasses
import os
import tomllib
from collections.abc import Callable, Iterable
from pathlib import Path

import click

from splent_cli.services import marketplace, remote
from splent_cli.utils import workspace_entities as entities
from splent_cli.utils.proc import CommandTimeout
from splent_cli.utils.git import git

CLI_PROJECT = "splent_cli"
FRAMEWORK_PROJECT = "splent_framework"

DEFAULT_INDEX_URL = (
    "https://git.splent.io/splent-io/splent_index/raw/branch/main/index.json"
)
DEFAULT_ORG = "splent-io"

KIND_TOOLCHAIN = entities.TOOLCHAIN
KIND_FEATURE = entities.FEATURE
KIND_SPL = entities.SPL
KIND_PRODUCT = entities.PRODUCT
KIND_OTHER = entities.OTHER
KINDS = (KIND_TOOLCHAIN, KIND_FEATURE, KIND_SPL, KIND_PRODUCT)

# Outcomes of updating one checkout.
UPDATED = "updated"
CURRENT = "current"
AHEAD = "ahead"
DIRTY = "dirty"
DIVERGED = "diverged"
DETACHED = "detached"
NO_UPSTREAM = "no-upstream"
WOULD_UPDATE = "would-update"
FAILED = "failed"
#: The forge answered that the checkout's repository does not exist (it was
#: deleted). Reported with what to do about the folder, not an error.
GONE = "gone"
#: Outcomes that leave a checkout as it was on purpose: reported, not errors.
SKIPPED = frozenset({DIRTY, DIVERGED, DETACHED, NO_UPSTREAM})

# Outcomes of cloning one repository.
CLONED = "cloned"
WOULD_CLONE = "would-clone"

FETCH_TIMEOUT = 120
GIT_TIMEOUT = 60


@dataclasses.dataclass
class Result:
    """What happened to one repository."""

    name: str
    kind: str
    outcome: str
    detail: str = ""
    old: str = ""
    new: str = ""
    commits: int = 0
    #: Files the fast-forward changed, so a caller can tell a dependency bump.
    changed: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True)
class Missing:
    """A repository the workspace should hold and does not."""

    name: str
    kind: str
    ref: str


# ── What a checkout is ────────────────────────────────────────────────


def _read_toml(text: str | None) -> dict:
    if not text:
        return {}
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return {}


def kind_of(path: Path) -> str:
    """Which part of the workspace the checkout at *path* is, by its content."""
    return entities.entity_at(path).kind


def is_cli(path: Path) -> bool:
    """Whether *path* holds the CLI's own checkout, whatever it is called."""
    entity = entities.entity_at(path)
    return entity.kind == KIND_TOOLCHAIN and entity.name == CLI_PROJECT


def local_repos(workspace: Path) -> list[Path]:
    """Every git checkout at the workspace root, the CLI's own last."""
    found = [
        d
        for d in sorted(workspace.iterdir())
        if d.is_dir() and not d.name.startswith(".") and (d / ".git").exists()
    ]
    found.sort(key=is_cli)
    return found


# ── Updating one checkout ─────────────────────────────────────────────


def _git(path: Path, *args: str, timeout: int = GIT_TIMEOUT):
    return git(path, *args, timeout=timeout, env=remote.batch_env())


def _out(path: Path, *args: str) -> str | None:
    """Stripped stdout of a git command, ``None`` when it failed."""
    result = _git(path, *args)
    if result.returncode != 0:
        return None
    return (result.stdout or "").strip()


def _error(result) -> str:
    text = (result.stderr or result.stdout or "").strip()
    lines = [line for line in text.splitlines() if line.strip()]
    return remote.redact(lines[-1] if lines else f"exit {result.returncode}")


def _remote_url(path: Path) -> str | None:
    """The URL a plain ``git fetch`` in *path* reads from."""
    branch = _out(path, "symbolic-ref", "--quiet", "--short", "HEAD")
    name = (branch and _out(path, "config", "--get", f"branch.{branch}.remote")) or (
        "origin"
    )
    return _out(path, "remote", "get-url", name) or None


def ask_the_forge(path: Path) -> tuple[str, str]:
    """What the forge says about the repository a failed fetch could not read.

    Returns ``(gone, hint)``, at most one of them non-empty:

    * *gone*, the forge answered an authenticated request with 404: the
      repository was deleted, or the token cannot see it. A renamed one is
      not gone, the forge redirects to its new name and git follows.
    * *hint*, the same 404 to an anonymous request, which a forge also gives
      for a private repository, so it only says how to tell the two apart.

    Both are empty when the remote is not on a forge (a path, an unknown
    host), when the forge has the repository, or when it cannot be reached:
    the fetch failed for some other reason and its own error says why.
    """
    url = _remote_url(path)
    repository = remote.from_url(url) if url else None
    if repository is None:
        return "", ""
    try:
        if repository.info() is not None:
            return "", ""
    except remote.RemoteError:
        return "", ""
    if repository.credential:
        return (
            f"the forge has no {repository.source} "
            "(deleted, or out of your token's reach)",
            "",
        )
    return "", (
        f"{repository.source} is not visible without a token: deleted, or "
        f"private; set {repository.account.token_var} to tell"
    )


def update_repo(path: Path, kind: str, *, dry_run: bool = False) -> Result:
    """Fetch the checkout at *path* and fast-forward it when that is safe."""
    name = path.name
    try:
        fetched = _git(path, "fetch", "--quiet", "--prune", timeout=FETCH_TIMEOUT)
    except CommandTimeout as exc:
        return Result(name, kind, FAILED, exc.message)
    if fetched.returncode != 0:
        gone, hint = ask_the_forge(path)
        if gone:
            return Result(name, kind, GONE, gone)
        detail = f"fetch failed: {_error(fetched)}"
        return Result(name, kind, FAILED, f"{detail} ({hint})" if hint else detail)

    branch = _out(path, "symbolic-ref", "--quiet", "--short", "HEAD")
    if not branch:
        return Result(name, kind, DETACHED, "HEAD is not on a branch")
    upstream = _out(path, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    if not upstream:
        return Result(name, kind, NO_UPSTREAM, f"{branch} tracks no remote branch")

    counts = _out(path, "rev-list", "--left-right", "--count", "HEAD...@{u}")
    try:
        ahead, behind = (int(n) for n in (counts or "").split())
    except ValueError:
        return Result(name, kind, FAILED, f"cannot compare {branch} with {upstream}")

    if behind == 0:
        if ahead:
            return Result(
                name, kind, AHEAD, f"{ahead} local commit(s) not pushed", commits=ahead
            )
        return Result(name, kind, CURRENT)
    if ahead:
        return Result(
            name,
            kind,
            DIVERGED,
            f"{ahead} local and {behind} upstream commit(s) on {branch}",
        )

    changes = _out(path, "status", "--porcelain", "--untracked-files=no")
    if changes:
        return Result(
            name,
            kind,
            DIRTY,
            f"uncommitted changes; {behind} upstream commit(s) waiting",
            commits=behind,
        )

    old = _out(path, "rev-parse", "--short", "HEAD") or ""
    if dry_run:
        return Result(name, kind, WOULD_UPDATE, old=old, commits=behind)

    merged = _git(path, "merge", "--ff-only", "--quiet", "@{u}")
    if merged.returncode != 0:
        return Result(name, kind, FAILED, f"fast-forward failed: {_error(merged)}")
    new = _out(path, "rev-parse", "--short", "HEAD") or ""
    files = _out(path, "diff", "--name-only", f"{old}..{new}") if old and new else ""
    return Result(
        name,
        kind,
        UPDATED,
        old=old,
        new=new,
        commits=behind,
        changed=tuple((files or "").splitlines()),
    )


# ── What the marketplace has ──────────────────────────────────────────


def index_url() -> str:
    return os.getenv(marketplace.INDEX_URL_ENV) or DEFAULT_INDEX_URL


def load_index(workspace: Path) -> tuple[dict | None, str]:
    """The published index, refreshed into the workspace cache.

    Falls back to the cached copy when the published one cannot be read.
    Returns ``(index, origin)`` with origin ``"url"``, ``"cache"`` or ``""``.
    """
    cache = marketplace.index_cache_path(str(workspace))
    index = marketplace.fetch_remote_index(index_url())
    if index is not None:
        marketplace.save_index(index, cache)
        return index, "url"
    index = marketplace.load_index_file(cache)
    if index is not None:
        return index, "cache"
    return None, ""


def features_from_index(index: dict) -> list[Missing]:
    found = []
    for entry in index.get("features") or []:
        repo = (entry or {}).get("repo")
        ref = entry.get("ref") or entry.get("id")
        if isinstance(repo, str) and isinstance(ref, str) and "/" in ref:
            found.append(Missing(repo, KIND_FEATURE, ref))
    return found


def org_repos(
    org: str, index: dict | None, *, jobs: int = 8, problems: list[str]
) -> list[Missing]:
    """Product lines and products of *org*, read from what each repository holds.

    The features come from the index; every other repository is read: a
    pyproject.toml that lists features or names an spl is a product, a
    metadata.toml with an ``[spl]`` table is a product line, kept when the
    index lists that line. Nothing is decided by a repository's name.
    """
    try:
        listing = remote.namespace(org).repositories()
    except remote.RemoteError as exc:
        problems.append(f"{org}: {exc}")
        return []
    if listing is None:
        problems.append(f"{org}: organisation not found")
        return []

    index = index or {}
    indexed = {
        (e or {}).get("repo")
        for e in index.get("features") or []
        if isinstance(e, dict)
    }
    lines = {(line or {}).get("name") for line in index.get("spls") or [] if line} - {
        None
    }
    candidates = [
        item["name"]
        for item in listing
        if isinstance((item or {}).get("name"), str)
        and not item.get("archived")
        and item["name"] not in indexed
    ]

    def classify(name: str) -> str | None:
        repository = remote.namespace(org).repository(name)
        try:
            data = _read_toml(repository.read_file("pyproject.toml"))
        except remote.RemoteError:
            data = {}
        if data:
            if entities.is_feature_data(data):
                return None  # a feature the index does not list
            if entities.is_product_data(data):
                return KIND_PRODUCT
            return None
        try:
            meta = _read_toml(repository.read_file("metadata.toml"))
        except remote.RemoteError:
            return None
        spl = meta.get("spl")
        if isinstance(spl, dict) and spl.get("name") in lines:
            return KIND_SPL
        return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        kinds = list(pool.map(classify, candidates))
    found = [
        Missing(name, kind, f"{org}/{name}")
        for name, kind in zip(candidates, kinds)
        if kind is not None
    ]
    return sorted(found, key=lambda m: (KINDS.index(m.kind), m.name))


def missing_repos(
    workspace: Path, offered: Iterable[Missing], kinds: Iterable[str]
) -> list[Missing]:
    """What is offered, of the wanted kinds, with no folder in the workspace."""
    wanted = set(kinds)
    seen: set[str] = set()
    out = []
    for item in offered:
        if item.kind not in wanted or item.name in seen:
            continue
        seen.add(item.name)
        if not (workspace / item.name).exists():
            out.append(item)
    return sorted(out, key=lambda m: (KINDS.index(m.kind), m.name))


# ── Cloning ───────────────────────────────────────────────────────────


def clone_repo(workspace: Path, item: Missing, *, dry_run: bool = False) -> Result:
    if dry_run:
        return Result(item.name, item.kind, WOULD_CLONE, item.ref)
    repository = remote.lookup(item.ref)
    dest = str(workspace / item.name)
    outcome, url, stderr = repository.clone(dest, depth=None)
    if outcome == remote.CLONE_SUCCESS:
        return Result(item.name, item.kind, CLONED, url)
    lines = [line for line in (stderr or "").splitlines() if line.strip()]
    detail = remote.redact(lines[-1]) if lines else "could not reach the repository"
    return Result(item.name, item.kind, FAILED, f"clone failed: {detail}")


# ── Running many ──────────────────────────────────────────────────────


def in_parallel(
    work: Callable[[object], Result],
    items: list,
    *,
    jobs: int,
    on_result: Callable[[Result], None] | None = None,
) -> list[Result]:
    """Run *work* on every item, reporting each result as it lands.

    Results come back in the order of *items*, whatever order they finish in.
    """
    results: list[Result | None] = [None] * len(items)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        futures = {pool.submit(work, item): i for i, item in enumerate(items)}
        for future in concurrent.futures.as_completed(futures):
            result = future.result()
            results[futures[future]] = result
            if on_result:
                on_result(result)
    return [r for r in results if r is not None]


def needs_reinstall(results: Iterable[Result]) -> list[str]:
    """Toolchain checkouts whose fast-forward touched their dependencies."""
    return [
        r.name
        for r in results
        if r.outcome == UPDATED
        and r.kind == KIND_TOOLCHAIN
        and "pyproject.toml" in r.changed
    ]


# ── Reporting ─────────────────────────────────────────────────────────

_STYLE = {
    UPDATED: ("green", "updated"),
    WOULD_UPDATE: ("cyan", "behind"),
    CURRENT: ("bright_black", "current"),
    AHEAD: ("yellow", "ahead"),
    DIRTY: ("yellow", "skipped"),
    DIVERGED: ("yellow", "skipped"),
    DETACHED: ("yellow", "skipped"),
    NO_UPSTREAM: ("yellow", "skipped"),
    CLONED: ("green", "cloned"),
    WOULD_CLONE: ("cyan", "missing"),
    FAILED: ("red", "failed"),
    GONE: ("yellow", "gone"),
}


def echo_result(result: Result, *, verbose: bool = False, kind: bool = True) -> None:
    """One line for *result*, the same in every command that updates checkouts.

    An up-to-date checkout is only listed when *verbose*.
    """
    if result.outcome == CURRENT and not verbose:
        return
    color, label = _STYLE.get(result.outcome, ("white", result.outcome))
    detail = result.detail
    if result.outcome == UPDATED:
        detail = f"{result.old} → {result.new}  ({result.commits} commit(s))"
    elif result.outcome == WOULD_UPDATE:
        detail = f"{result.commits} commit(s) to pull"
    column = click.style(f"{result.kind:<9} ", fg="bright_black") if kind else ""
    click.echo(
        f"  {click.style(f'{label:<8}', fg=color)} {column}{result.name:<40} {detail}"
    )


def echo_gone(results: Iterable[Result], *, indent: str = "  ") -> None:
    """What to do with the checkouts whose repository the forge no longer has.

    Their folder may be the only copy of that history left, so nothing is
    deleted for the user: they are named, with the two ways out.
    """
    gone = [r.name for r in results if r.outcome == GONE]
    if not gone:
        return
    click.echo()
    click.secho(
        f"{indent}{len(gone)} checkout(s) point at a repository the forge "
        "no longer has:",
        fg="yellow",
    )
    for name in gone:
        click.echo(f"{indent}  {name}")
    click.secho(
        f"{indent}Each folder may be the last copy of its history. To keep it, "
        "move it out of the workspace root,\n"
        f"{indent}which is the only place sync and pull look; otherwise delete it.",
        fg="bright_black",
    )
