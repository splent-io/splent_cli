import os
import re
import tomllib

import click
from pathlib import Path

from splent_cli.services import context, compose
from splent_cli.utils.feature_utils import (
    FEATURE_LIST_KEYS,
    editable_feature_dirs,
    parse_feature_entry,
    read_feature_list,
)
from splent_cli.utils.template_drift import (
    CLI_VERSION,
    FEATURE_FILES,
    count_changed_lines,
    feature_ctx,
    file_diff,
    get_stored_cli_version,
    render_template,
    resolve_feature_rel,
)


def _product_pin(workspace: Path, ns_fs: str, feature_name: str) -> str | None:
    """The version the active product pins for the feature, if any."""
    product = context.active_app()
    if not product:
        return None
    pyproject = workspace / product / "pyproject.toml"
    if not pyproject.is_file():
        return None
    try:
        with open(pyproject, "rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return None
    for key in FEATURE_LIST_KEYS:
        for entry in read_feature_list(data, key):
            ns, name, version = parse_feature_entry(entry)
            if name == feature_name and ns == ns_fs and version:
                return version
    return None


_SEMVER = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")


def _snapshot_order(version: str) -> tuple:
    """Sort key for snapshot versions: semantic versions, highest last.

    v1.10.0 sorts after v1.9.0; a version that is not semantic sorts first.
    """
    m = _SEMVER.match(version)
    if not m:
        return (0, (0, 0, 0), version)
    return (1, tuple(int(g) for g in m.groups()), version)


def _is_plain_name(name: str) -> bool:
    """True for a single directory name: no separator, not '.' or '..'.

    Namespaces and feature names become path components under the
    workspace, so anything else could point outside it.
    """
    if not name or name in (".", ".."):
        return False
    seps = {"/", "\\", os.sep} | ({os.altsep} if os.altsep else set())
    return not any(sep in name for sep in seps) and "\0" not in name


def _resolve_feature_dir(
    feature_identifier: str, workspace: Path
) -> tuple[Path, str, str] | None:
    """
    Return (feature_dir, org_safe, feature_name) for a feature identifier,
    or None if not found.

    The editable copy at the workspace root comes first, then a legacy
    editable copy in .splent_cache. Otherwise a versioned snapshot is
    returned: the one the identifier names (``name@v1.2.3``), else the one
    the active product pins, else the highest semantic version. Snapshots
    are immutable, so callers that write must refuse a path whose name
    holds an ``@``.
    """
    _, _, ns_fs, rest = compose.parse_feature_identifier(feature_identifier)
    feature_name, _, version = rest.partition("@")
    if not (_is_plain_name(ns_fs) and _is_plain_name(feature_name)):
        return None
    explicit_ns = "/" in feature_identifier
    cache_root = workspace / ".splent_cache" / "features"

    if not version:
        for ns, leaf, path in editable_feature_dirs(workspace):
            if leaf == feature_name and (not explicit_ns or ns == ns_fs):
                return Path(path), ns, feature_name

        # Legacy editable copy inside the cache (no @version suffix)
        editable = cache_root / ns_fs / feature_name
        if editable.is_dir() and _inside_cache_or_root(
            editable, cache_root / ns_fs, workspace
        ):
            return editable, ns_fs, feature_name

    ns_dir = cache_root / ns_fs
    snapshots: dict[str, Path] = {}
    try:
        entries = list(ns_dir.iterdir()) if ns_dir.is_dir() else []
    except OSError:
        entries = []
    for d in entries:
        name, sep, ver = d.name.partition("@")
        if sep and name == feature_name and ver and d.is_dir():
            snapshots[ver] = d

    if version:
        found = snapshots.get(version)
        return (found, ns_fs, feature_name) if found else None

    pinned = _product_pin(workspace, ns_fs, feature_name)
    if pinned and pinned in snapshots:
        return snapshots[pinned], ns_fs, feature_name

    if snapshots:
        newest = max(snapshots, key=_snapshot_order)
        return snapshots[newest], ns_fs, feature_name

    return None


def _inside_cache_or_root(path: Path, ns_dir: Path, workspace: Path) -> bool:
    """True when *path* resolves to an entry of *ns_dir* or of the workspace.

    A legacy editable copy may be a symlink to the editable copy at the
    workspace root; anything that resolves elsewhere is not a feature copy.
    """
    try:
        real = path.resolve()
        if real.parent == ns_dir.resolve():
            return True
        return real.parent == workspace.resolve() and real.name.startswith(
            "splent_feature_"
        )
    except (OSError, RuntimeError):
        return False


def writable_feature_dir(path: Path, workspace: Path) -> bool:
    """True when *path* is a feature copy a command may write to.

    That is a ``splent_feature_*`` directory at the workspace root, or a
    ``<namespace>/<feature>`` directory in .splent_cache/features, once
    symlinks are resolved, and never a ``<name>@<version>`` snapshot.
    """
    try:
        real = path.resolve()
        ws = workspace.resolve()
        cache = (workspace / ".splent_cache" / "features").resolve()
    except (OSError, RuntimeError):
        return False
    if real.parent == ws and real.name.startswith("splent_feature_"):
        rel_parts = (real.name,)
    elif real.is_relative_to(cache) and len(real.relative_to(cache).parts) == 2:
        rel_parts = real.relative_to(cache).parts  # <namespace>/<feature>
    else:
        return False
    return not any("@" in part for part in rel_parts)


def is_snapshot(path: Path) -> bool:
    """True for a versioned snapshot directory (``<name>@<version>``)."""
    return "@" in os.path.basename(os.path.normpath(str(path)))


def _print_diff_lines(diff: list[str]) -> None:
    for line in diff:
        line = line.rstrip()
        if line.startswith("+++") or line.startswith("---"):
            click.secho("        " + line, fg="bright_black")
        elif line.startswith("+"):
            click.secho("        " + line, fg="green")
        elif line.startswith("-"):
            click.secho("        " + line, fg="red")
        elif line.startswith("@@"):
            click.secho("        " + line, fg="cyan")
        else:
            click.echo("        " + line)


@click.command(
    "feature:drift",
    short_help="Show differences between feature scaffold files and the latest SPLENT template.",
)
@click.argument("feature_identifier")
@click.option(
    "--verbose",
    "-v",
    is_flag=True,
    help="Show full unified diff for changed files.",
)
@context.requires_product
def feature_drift(feature_identifier, verbose):
    """
    Compare SPLENT-owned files in a feature against the current templates.
    Only scaffold files are checked (webpack.config.js, MANIFEST.in, .gitignore).
    Developer-owned source files are never touched.
    Does not modify any files. Reads the editable copy at the workspace
    root, or else the snapshot the product pins (or the newest one).

    \b
    Examples:
        splent feature:drift splent_feature_auth
        splent feature:drift splent_feature_auth --verbose
    """
    workspace = context.workspace()
    result = _resolve_feature_dir(feature_identifier, workspace)
    if result is None:
        click.secho(
            f"  Feature '{feature_identifier}' not found at the workspace root "
            "or in .splent_cache.",
            fg="red",
        )
        raise SystemExit(1)

    cache_path, org_safe, feature_name = result
    stored_ver = get_stored_cli_version(cache_path / "pyproject.toml")
    ver_note = (
        f"generated with CLI v{stored_ver}"
        if stored_ver
        else "generated with unknown CLI version"
    )

    click.echo()
    click.echo(
        click.style(
            f"  Drift report for {org_safe}/{feature_name}"
            f"   ({ver_note}, current CLI v{CLI_VERSION})",
            bold=True,
        )
    )
    click.echo(click.style(f"  {'─' * 72}", fg="bright_black"))
    click.echo(click.style(f"  {cache_path}", dim=True))
    click.echo()
    click.echo(
        click.style(
            "  scaffold files  [SPLENT-owned — safe to update]",
            bold=True,
        )
    )

    ctx = feature_ctx(org_safe, feature_name)
    any_drift = False

    for rel_tpl, tpl_name in FEATURE_FILES.items():
        rel_path = resolve_feature_rel(rel_tpl, org_safe, feature_name)
        abs_path = cache_path / rel_path
        expected = render_template(tpl_name, ctx)
        diff = file_diff(abs_path, expected)

        filename = Path(rel_path).name
        if diff is None:
            status = click.style("✔  up to date", fg="green")
        else:
            n = count_changed_lines(diff)
            status = click.style(f"⚠  {n} line(s) changed", fg="yellow")
            any_drift = True

        click.echo(f"    {filename:<50} {status}")
        if verbose and diff is not None:
            _print_diff_lines(diff)

    click.echo()
    if any_drift:
        click.secho(
            "  Run 'splent feature:sync-template' to apply changes.",
            fg="yellow",
        )
    else:
        click.secho("  ✅ All SPLENT-owned files are up to date.", fg="green")
    click.echo()


cli_command = feature_drift
