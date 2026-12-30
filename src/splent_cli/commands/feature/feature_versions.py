import os

import click

from splent_cli.services import compose, registry, remote, whereabouts
from splent_cli.utils.feature_utils import (
    FEATURE_LIST_KEYS,
    load_product_features,
    load_product_pyproject,
    read_feature_list,
)
from splent_cli.utils.refs import bare_name, unpinned


# ── Source fetchers ───────────────────────────────────────────────────────────


def _remote_versions(org: str, repo: str, *, strict: bool = True) -> list[str]:
    """Return all tag names from the feature's host, newest first.

    A rate limit is a warning and ``[]``. Any other failure exits 1, or with
    ``strict=False`` raises the RemoteError for the caller to report.
    """
    repository = remote.lookup(org, repo)
    try:
        return repository.tags()
    except remote.RemoteError as e:
        if e.rate_limited or e.status in (403, 429):
            account = repository.account
            hint = account.hint("raise the limit")
            click.secho(
                f"⚠️  {account.name} API rate limit or access denied "
                f"(HTTP {e.status}). {hint}".rstrip(),
                fg="yellow",
            )
            return []
        if not strict:
            raise
        click.secho(f"❌ {e}.", fg="red")
        raise SystemExit(1)


def _pypi_versions(package: str) -> list[str]:
    """Return all PyPI release versions, newest first."""
    return registry.pypi_versions(package)


# ── Version helpers ───────────────────────────────────────────────────────────


# The feature is not declared in the active product at all, which is a
# different fact from an editable entry (declared with no version).
NOT_DECLARED = object()


def _strip_v(v: str) -> str:
    return v.lstrip("v")


def _versions_behind(declared: str, tags: list[str]) -> int:
    """Return how many positions ahead of declared the latest tag is (0 = up to date)."""
    norm_declared = _strip_v(declared)
    norm_list = [_strip_v(v) for v in tags]
    if norm_declared not in norm_list:
        return -1
    return norm_list.index(norm_declared)


def _declared_label(declared) -> str:
    """Text for the Declared column."""
    if declared is NOT_DECLARED:
        return "(not declared)"
    return declared or "(editable)"


def _status_label(declared, tags: list[str]) -> tuple[str, str]:
    """Return (label, color) for the status column."""
    if declared is NOT_DECLARED:
        return "not declared", "bright_black"
    if declared is None:
        return "(editable)", "bright_black"
    if not tags:
        return "unknown", "bright_black"
    behind = _versions_behind(declared, tags)
    if behind == 0:
        return "✔ up to date", "green"
    if behind > 0:
        return f"⚠  {behind} behind", "yellow"
    return "? not in tags", "bright_black"


# ── Pyproject helpers ─────────────────────────────────────────────────────────


def _load_active_product_features(all_lists: bool = False) -> list[str]:
    """Return raw feature entries from the active product's pyproject.toml.

    Only ``[tool.splent].features`` by default; with ``all_lists`` also
    ``features_dev`` and ``features_prod``.
    """
    try:
        from splent_cli.services import context

        workspace = str(context.workspace())
        product = context.require_app()
    except SystemExit:
        return []
    product_dir = os.path.join(workspace, product)
    try:
        if not all_lists:
            return load_product_features(product_dir)
        data = load_product_pyproject(product_dir)
    except FileNotFoundError:
        return []
    return [e for key in FEATURE_LIST_KEYS for e in read_feature_list(data, key)]


def _declared_version(features: list[str], feature_name: str):
    """Return the declared version for a feature.

    None when it is declared editable (no version), NOT_DECLARED when no
    entry declares it.
    """
    for entry in features:
        bare = bare_name(entry)
        if bare == feature_name:
            if "@" in entry:
                return entry.split("@", 1)[1]
            return None
    return NOT_DECLARED


# ── Diff helper ───────────────────────────────────────────────────────────────


def _pypi_version_exists(package: str, version: str) -> bool:
    """Check if a specific version exists on PyPI via the per-version endpoint.

    The main /json endpoint is CDN-cached and may lag after a fresh release.
    The per-version endpoint is always up to date.
    """
    return registry.pypi_version_exists(package, version)


def _semver_sort_key(v: str) -> tuple:
    clean = _strip_v(v)
    try:
        return tuple(int(x) for x in clean.split(".")[:3])
    except ValueError:
        return (0, 0, 0)


def _print_diff_table(tags: list[str], pypi_versions: list[str], package: str) -> None:
    """Unified version sync table with arrows and colours."""
    tag_norm = {_strip_v(v): v for v in tags}
    pypi_norm = {_strip_v(v): v for v in pypi_versions}

    all_norm = sorted(
        tag_norm.keys() | pypi_norm.keys(),
        key=_semver_sort_key,
        reverse=True,
    )

    COL_VER = 10
    COL_SRC = 16

    click.echo()
    click.echo(
        click.style(f"  {'Version':<{COL_VER}}", bold=True)
        + click.style(f"  {'Forge':<{COL_SRC}}", bold=True, fg="cyan")
        + click.style("     ")
        + click.style(f"{'PyPI':<{COL_SRC}}", bold=True, fg="magenta")
    )
    click.echo(
        click.style(f"  {'─' * (COL_VER + COL_SRC * 2 + 10)}", fg="bright_black")
    )

    all_in_sync = True
    for v in all_norm:
        tagged = v in tag_norm
        in_pypi = v in pypi_norm

        # For versions only on the forge, verify against per-version endpoint
        # to avoid false positives from CDN lag after a fresh release.
        if tagged and not in_pypi:
            in_pypi_live = _pypi_version_exists(package, v)
            cdn_lag = in_pypi_live
        else:
            in_pypi_live = in_pypi
            cdn_lag = False

        display_ver = click.style(
            f"  {tag_norm.get(v, pypi_norm.get(v, v)):<{COL_VER}}",
            fg="bright_white",
        )

        if tagged and in_pypi_live:
            tag_col = click.style(f"  {'✔  tagged':<{COL_SRC}}", fg="green")
            arrow = click.style("  ↔  ", fg="green", bold=True)
            pypi_label = "✔  published"
            if cdn_lag:
                pypi_label += " *"
            pypi_col = click.style(f"{pypi_label:<{COL_SRC}}", fg="green")
        elif tagged:
            all_in_sync = False
            tag_col = click.style(f"  {'✔  tagged':<{COL_SRC}}", fg="green")
            arrow = click.style("  →  ", fg="yellow", bold=True)
            pypi_col = click.style(f"{'✗  not published':<{COL_SRC}}", fg="red")
        else:
            all_in_sync = False
            tag_col = click.style(f"  {'✗  no tag':<{COL_SRC}}", fg="red")
            arrow = click.style("  ←  ", fg="yellow", bold=True)
            pypi_col = click.style(f"{'✔  published':<{COL_SRC}}", fg="magenta")

        click.echo(display_ver + tag_col + arrow + pypi_col)

    click.echo()
    if all_in_sync:
        click.secho("  ✔  Forge and PyPI are in sync.", fg="green", bold=True)
    else:
        click.secho(
            "  ↔  in sync   →  only on the forge   ←  only on PyPI",
            fg="bright_black",
        )


# ── Command ───────────────────────────────────────────────────────────────────


@click.command(
    "feature:versions",
    short_help="List all available versions of a feature on the forge and PyPI.",
)
@click.argument("feature_identifier", required=False, default=None)
@click.option(
    "--forge",
    "only_forge",
    is_flag=True,
    default=False,
    help="Show only forge tags.",
)
@click.option(
    "--pypi", "only_pypi", is_flag=True, default=False, help="Show only PyPI releases."
)
@click.option(
    "--diff",
    "show_diff",
    is_flag=True,
    default=False,
    help="Show versions missing from one source or the other.",
)
@click.option(
    "--latest",
    "show_latest",
    is_flag=True,
    default=False,
    help="Show only the latest available version.",
)
@click.option(
    "--status",
    "show_status",
    is_flag=True,
    default=False,
    help="Compare declared version in pyproject against the latest on the forge.",
)
@click.option(
    "--all",
    "show_all",
    is_flag=True,
    default=False,
    help="Check all features declared in the active product.",
)
def feature_versions(
    feature_identifier,
    only_forge,
    only_pypi,
    show_diff,
    show_latest,
    show_status,
    show_all,
):
    """
    List all released versions of a feature from forge tags and PyPI.

    \b
    Examples:
        splent feature:versions splent_feature_auth
        splent feature:versions splent_feature_auth --latest
        splent feature:versions splent_feature_auth --status
        splent feature:versions splent_feature_auth --diff
        splent feature:versions splent_feature_auth --forge
        splent feature:versions splent_feature_auth --pypi
        splent feature:versions --all
        splent feature:versions --all --status
    """
    if show_all:
        if feature_identifier:
            raise click.UsageError("Cannot pass a feature name with --all.")
        _cmd_all(show_status)
        return

    if not feature_identifier:
        raise click.UsageError(
            "Missing argument '<feature_name>'. Use --all to check all features."
        )

    try:
        feature_identifier = whereabouts.full_ref(feature_identifier)
    except remote.BadReference as exc:
        raise click.ClickException(str(exc)) from exc
    _, namespace_remote, _, feature_name = compose.parse_feature_identifier(
        feature_identifier
    )
    feature_name = unpinned(feature_name)
    token_hint = remote.lookup(namespace_remote, feature_name).account.hint(
        "avoid rate limits"
    )

    show_forge = not only_pypi
    show_pypi = not only_forge

    click.echo()
    click.echo(
        click.style(f"  Versions for {namespace_remote}/{feature_name}", bold=True)
    )
    click.echo(click.style(f"  {'─' * 50}", fg="bright_black"))

    tags = (
        _remote_versions(namespace_remote, feature_name)
        if (show_forge or show_diff or show_status)
        else []
    )
    pypi_versions = _pypi_versions(feature_name) if (show_pypi or show_diff) else []

    # ── Latest ────────────────────────────────────────────────────────────────
    if show_latest:
        latest_tag = tags[0] if tags else "(none)"
        latest_pypi = pypi_versions[0] if pypi_versions else "(none)"
        click.echo()
        if show_forge or (not only_forge and not only_pypi):
            click.echo(f"  {'Forge:':10} {click.style(latest_tag, fg='cyan')}")
        if show_pypi or (not only_forge and not only_pypi):
            click.echo(f"  {'PyPI:':10} {click.style(latest_pypi, fg='cyan')}")
        click.echo()
        return

    # ── Status ────────────────────────────────────────────────────────────────
    if show_status:
        features = _load_active_product_features(all_lists=True)
        declared = _declared_version(features, feature_name)
        latest_tag = tags[0] if tags else None
        label, color = _status_label(declared, tags)
        click.echo()
        click.echo(
            f"  {'Declared:':12} {click.style(_declared_label(declared), fg='bright_white')}"
        )
        click.echo(
            f"  {'Latest tag:':12} {click.style(latest_tag or '(none)', fg='cyan')}"
        )
        click.echo(f"  {'Status:':12} {click.style(label, fg=color)}")
        click.echo()
        if token_hint:
            click.secho(f"  💡 {token_hint}", fg="yellow")
            click.echo()
        return

    # ── Diff: unified table replaces the two separate lists ───────────────────
    if show_diff:
        _print_diff_table(tags, pypi_versions, feature_name)
        if token_hint:
            click.secho(f"  💡 {token_hint}", fg="yellow")
            click.echo()
        return

    # ── Forge ─────────────────────────────────────────────────────────────────
    if show_forge:
        click.echo(click.style("\n  Forge tags", fg="cyan"))
        if tags:
            for v in tags:
                click.echo(f"    {v}")
        else:
            click.secho("    (no tags found)", fg="bright_black")

    # ── PyPI ──────────────────────────────────────────────────────────────────
    if show_pypi:
        click.echo(click.style("\n  PyPI releases", fg="cyan"))
        if pypi_versions:
            for v in pypi_versions:
                click.echo(f"    {v}")
        else:
            click.secho("    (not published on PyPI)", fg="bright_black")

    click.echo()
    if show_forge and token_hint:
        click.secho(f"  💡 {token_hint}", fg="yellow")
        click.echo()


# ── --all table ───────────────────────────────────────────────────────────────


def _cmd_all(show_status: bool) -> None:
    features = _load_active_product_features()
    if not features:
        click.secho(
            "❌ No features found. Make sure a product is selected and pyproject.toml exists.",
            fg="red",
        )
        raise SystemExit(1)

    COL_NAME = 38
    COL_DECLARED = 14
    COL_LATEST = 14
    COL_STATUS = 20

    click.echo()
    header = (
        f"  {'Feature':<{COL_NAME}}"
        f"{'Declared':<{COL_DECLARED}}"
        f"{'Latest tag':<{COL_LATEST}}"
        f"{'Status':<{COL_STATUS}}"
    )
    click.echo(click.style(header, bold=True))
    click.echo(
        click.style(
            f"  {'─' * (COL_NAME + COL_DECLARED + COL_LATEST + COL_STATUS)}",
            fg="bright_black",
        )
    )

    hints: list[str] = []
    for entry in features:
        bare = bare_name(entry)
        _, ns_remote, _, _ = compose.parse_feature_identifier(unpinned(entry))
        hint = remote.lookup(ns_remote, bare).account.hint("avoid rate limits")
        if hint and hint not in hints:
            hints.append(hint)
        declared = _declared_version(features, bare)

        # One repo missing from the forge (an unpushed local feature) must
        # not hide the rest of the table: report the row and keep going.
        try:
            tags = _remote_versions(ns_remote, bare, strict=False)
        except remote.RemoteError as e:
            tags = []
            label = "(not on forge)" if e.status == 404 else "unknown"
            color = "bright_black"
        else:
            label, color = _status_label(declared, tags)
        latest_tag = tags[0] if tags else None

        col_name = f"{bare:<{COL_NAME}}"
        col_declared = f"{_declared_label(declared):<{COL_DECLARED}}"
        col_latest = f"{(latest_tag or '(none)'):<{COL_LATEST}}"

        click.echo(
            f"  {col_name}{col_declared}{col_latest}" + click.style(label, fg=color)
        )

    click.echo()
    for hint in hints:
        click.secho(f"  💡 {hint}", fg="yellow")
    if hints:
        click.echo()


cli_command = feature_versions
