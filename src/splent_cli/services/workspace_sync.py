"""Bring a whole workspace up to date: the toolchain, every checkout, and
whatever the marketplace offers that the workspace does not hold yet.

Two halves, both safe to run at any time:

1. **Update.** Every git repository at the workspace root is fetched and
   fast-forwarded to its upstream. A checkout with uncommitted changes to
   tracked files, a detached HEAD, no upstream, or commits of its own that
   the upstream does not have (diverged) is left exactly as it was and
   reported. Nothing is ever merged, rebased, reset or stashed.

2. **Clone.** What the workspace is missing is cloned, with full history,
   into the workspace root, where an editable checkout lives (unlike
   ``feature:clone``, which fills the cache with a released version):

   * features: every entry of the marketplace index;
   * product lines: each ``splent_spl_<name>`` repository of the
     organisations whose ``<name>`` (or ``<name>_spl``) is a line of the
     index;
   * products: each repository of the organisations whose
     ``pyproject.toml`` declares ``[tool.splent] features``.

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
from splent_cli.utils.proc import CommandTimeout, run

FEATURE_PREFIX = "splent_feature_"
SPL_PREFIX = "splent_spl_"
CLI_REPO = "splent_cli"
FRAMEWORK_REPO = "splent_framework"
#: The repositories that make up SPLENT itself rather than something built
#: with it. They are updated when present and never cloned.
TOOLCHAIN = (FRAMEWORK_REPO, "splent_docs", "splent_claude", CLI_REPO)
#: Repositories of the organisation that are neither a feature, a line nor a
#: product, so reading their pyproject would be a wasted request.
NOT_PRODUCTS = frozenset({*TOOLCHAIN, "splent_index", "splent_catalog"})

DEFAULT_INDEX_URL = (
    "https://git.splent.io/splent-io/splent_index/raw/branch/main/index.json"
)
DEFAULT_ORG = "splent-io"

KIND_TOOLCHAIN = "toolchain"
KIND_FEATURE = "feature"
KIND_SPL = "spl"
KIND_PRODUCT = "product"
KIND_OTHER = "other"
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


def _read_pyproject(text: str | None) -> dict:
    if not text:
        return {}
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return {}


def is_product_pyproject(data: dict) -> bool:
    """A product's pyproject lists the features it is made of."""
    splent = (data.get("tool") or {}).get("splent") or {}
    return isinstance(splent, dict) and "features" in splent


def kind_of(path: Path) -> str:
    """Which part of the workspace the checkout at *path* is."""
    name = path.name
    if name in TOOLCHAIN:
        return KIND_TOOLCHAIN
    if name.startswith(FEATURE_PREFIX):
        return KIND_FEATURE
    if name.startswith(SPL_PREFIX):
        return KIND_SPL
    pyproject = path / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = _read_pyproject(pyproject.read_text(encoding="utf-8"))
        except OSError:
            data = {}
        if is_product_pyproject(data):
            return KIND_PRODUCT
    return KIND_OTHER


def local_repos(workspace: Path) -> list[Path]:
    """Every git checkout at the workspace root, the CLI's own last."""
    found = [
        d
        for d in sorted(workspace.iterdir())
        if d.is_dir() and not d.name.startswith(".") and (d / ".git").exists()
    ]
    found.sort(key=lambda d: d.name == CLI_REPO)
    return found


# ── Updating one checkout ─────────────────────────────────────────────


def _git(path: Path, *args: str, timeout: int = GIT_TIMEOUT):
    return run(
        ["git", "-C", str(path), *args],
        check=False,
        capture=True,
        timeout=timeout,
        env=remote.batch_env(),
    )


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


def update_repo(path: Path, kind: str, *, dry_run: bool = False) -> Result:
    """Fetch the checkout at *path* and fast-forward it when that is safe."""
    name = path.name
    try:
        fetched = _git(path, "fetch", "--quiet", "--prune", timeout=FETCH_TIMEOUT)
    except CommandTimeout as exc:
        return Result(name, kind, FAILED, exc.message)
    if fetched.returncode != 0:
        return Result(name, kind, FAILED, f"fetch failed: {_error(fetched)}")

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


def spl_repo_names(index: dict) -> set[str]:
    """Repository names a product line of the index may live in."""
    names = set()
    for line in index.get("spls") or []:
        name = (line or {}).get("name")
        if not isinstance(name, str) or not name:
            continue
        names.add(SPL_PREFIX + name)
        names.add(SPL_PREFIX + name.removesuffix("_spl"))
    return names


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
    """Product lines and products of *org*, read from the organisation."""
    try:
        listing = remote.namespace(org).repositories()
    except remote.RemoteError as exc:
        problems.append(f"{org}: {exc}")
        return []
    if listing is None:
        problems.append(f"{org}: organisation not found")
        return []

    lines = spl_repo_names(index or {})
    found: list[Missing] = []
    candidates: list[str] = []
    for item in listing:
        name = (item or {}).get("name")
        if not isinstance(name, str) or item.get("archived"):
            continue
        if name.startswith(SPL_PREFIX):
            if name in lines:
                found.append(Missing(name, KIND_SPL, f"{org}/{name}"))
        elif not name.startswith(FEATURE_PREFIX) and name not in NOT_PRODUCTS:
            candidates.append(name)

    def is_product(name: str) -> bool:
        try:
            text = remote.namespace(org).repository(name).read_file("pyproject.toml")
        except remote.RemoteError:
            return False
        return is_product_pyproject(_read_pyproject(text))

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        verdicts = list(pool.map(is_product, candidates))
    found.extend(
        Missing(name, KIND_PRODUCT, f"{org}/{name}")
        for name, product in zip(candidates, verdicts)
        if product
    )
    return found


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
        and r.name in (CLI_REPO, FRAMEWORK_REPO)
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
