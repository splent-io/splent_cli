import os

import click

from splent_cli.services import compose, registry
from splent_cli.utils import forge
from splent_cli.utils.feature_utils import (
    FEATURE_LIST_KEYS,
    load_product_features,
    load_product_pyproject,
    read_feature_list,
)


# ── Source fetchers ───────────────────────────────────────────────────────────


def _github_versions(
    org: str, repo: str, token: str | None, *, strict: bool = True
) -> list[str]:
    """Return all tag names from the forge repo, newest first.

    A rate limit is a warning and ``[]``. Any other failure exits 1, or with
    ``strict=False`` raises the RegistryError for the caller to report.
    """
    try:
        return registry.list_tags(org, repo, token)
    except registry.RegistryError as e:
        if e.rate_limited or e.status in (403, 429):
            hint = "" if token else f" Set {forge.token_env_name()} to raise the limit."
            click.secho(
                f"⚠️  Forge API rate limit or access denied (HTTP {e.status}).{hint}",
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


def _versions_behind(declared: str, gh_versions: list[str]) -> int:
    """Return how many positions ahead of declared the latest tag is (0 = up to date)."""
    norm_declared = _strip_v(declared)
    norm_list = [_strip_v(v) for v in gh_versions]
    if norm_declared not in norm_list:
        return -1
    return norm_list.index(norm_declared)


def _declared_label(declared) -> str:
    """Text for the Declared column."""
    if declared is NOT_DECLARED:
        return "(not declared)"
    return declared or "(editable)"


def _status_label(declared, gh_versions: list[str]) -> tuple[str, str]:
    """Return (label, color) for the status column."""
    if declared is NOT_DECLARED:
        return "not declared", "bright_black"
    if declared is None:
        return "(editable)", "bright_black"
    if not gh_versions:
        return "unknown", "bright_black"
    behind = _versions_behind(declared, gh_versions)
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
        bare = entry.split("@")[0].split("/")[-1]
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


def _print_diff_table(
    gh_versions: list[str], pypi_versions: list[str], package: str
) -> None:
    """Unified version sync table with arrows and colours."""
    gh_norm = {_strip_v(v): v for v in gh_versions}
    pypi_norm = {_strip_v(v): v for v in pypi_versions}

    all_norm = sorted(
        gh_norm.keys() | pypi_norm.keys(),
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
        in_gh = v in gh_norm
        in_pypi = v in pypi_norm

        # For versions only on GitHub, verify against per-version endpoint
        # to avoid false positives from CDN lag after a fresh release.
        if in_gh and not in_pypi:
            in_pypi_live = _pypi_version_exists(package, v)
            cdn_lag = in_pypi_live
        else:
            in_pypi_live = in_pypi
            cdn_lag = False

        display_ver = click.style(
            f"  {gh_norm.get(v, pypi_norm.get(v, v)):<{COL_VER}}",
            fg="bright_white",
        )

        if in_gh and in_pypi_live:
            gh_col = click.style(f"  {'✔  tagged':<{COL_SRC}}", fg="green")
            arrow = click.style("  ↔  ", fg="green", bold=True)
            pypi_label = "✔  published"
            if cdn_lag:
                pypi_label += " *"
            pypi_col = click.style(f"{pypi_label:<{COL_SRC}}", fg="green")
        elif in_gh:
            all_in_sync = False
            gh_col = click.style(f"  {'✔  tagged':<{COL_SRC}}", fg="green")
            arrow = click.style("  →  ", fg="yellow", bold=True)
            pypi_col = click.style(f"{'✗  not published':<{COL_SRC}}", fg="red")
        else:
            all_in_sync = False
            gh_col = click.style(f"  {'✗  no tag':<{COL_SRC}}", fg="red")
            arrow = click.style("  ←  ", fg="yellow", bold=True)
            pypi_col = click.style(f"{'✔  published':<{COL_SRC}}", fg="magenta")

        click.echo(display_ver + gh_col + arrow + pypi_col)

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
    "--github",
    "only_github",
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
    only_github,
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
    token = registry.github_token()

    if show_all:
        if feature_identifier:
            raise click.UsageError("Cannot pass a feature name with --all.")
        _cmd_all(token, show_status)
        return

    if not feature_identifier:
        raise click.UsageError(
            "Missing argument '<feature_name>'. Use --all to check all features."
        )

    _, namespace_github, _, feature_name = compose.parse_feature_identifier(
        feature_identifier
    )
    feature_name = feature_name.split("@")[0]

    show_github = not only_pypi
    show_pypi = not only_github

    click.echo()
    click.echo(
        click.style(f"  Versions for {namespace_github}/{feature_name}", bold=True)
    )
    click.echo(click.style(f"  {'─' * 50}", fg="bright_black"))

    gh_versions = (
        _github_versions(namespace_github, feature_name, token)
        if (show_github or show_diff or show_status)
        else []
    )
    pypi_versions = _pypi_versions(feature_name) if (show_pypi or show_diff) else []

    # ── Latest ────────────────────────────────────────────────────────────────
    if show_latest:
        latest_gh = gh_versions[0] if gh_versions else "(none)"
        latest_pypi = pypi_versions[0] if pypi_versions else "(none)"
        click.echo()
        if show_github or (not only_github and not only_pypi):
            click.echo(f"  {'Forge:':10} {click.style(latest_gh, fg='cyan')}")
        if show_pypi or (not only_github and not only_pypi):
            click.echo(f"  {'PyPI:':10} {click.style(latest_pypi, fg='cyan')}")
        click.echo()
        return

    # ── Status ────────────────────────────────────────────────────────────────
    if show_status:
        features = _load_active_product_features(all_lists=True)
        declared = _declared_version(features, feature_name)
        latest_gh = gh_versions[0] if gh_versions else None
        label, color = _status_label(declared, gh_versions)
        click.echo()
        click.echo(
            f"  {'Declared:':12} {click.style(_declared_label(declared), fg='bright_white')}"
        )
        click.echo(
            f"  {'Latest (GH):':12} {click.style(latest_gh or '(none)', fg='cyan')}"
        )
        click.echo(f"  {'Status:':12} {click.style(label, fg=color)}")
        click.echo()
        if not token:
            click.secho(
                f"  💡 Set {forge.token_env_name()} to avoid rate limits.", fg="yellow"
            )
            click.echo()
        return

    # ── Diff: unified table replaces the two separate lists ───────────────────
    if show_diff:
        _print_diff_table(gh_versions, pypi_versions, feature_name)
        if not token:
            click.secho(
                f"  💡 Set {forge.token_env_name()} to avoid rate limits.", fg="yellow"
            )
            click.echo()
        return

    # ── GitHub ────────────────────────────────────────────────────────────────
    if show_github:
        click.echo(click.style("\n  Forge tags", fg="cyan"))
        if gh_versions:
            for v in gh_versions:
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
    if show_github and not token:
        click.secho(
            f"  💡 Set {forge.token_env_name()} to avoid rate limits.", fg="yellow"
        )
        click.echo()


# ── --all table ───────────────────────────────────────────────────────────────


def _cmd_all(token: str | None, show_status: bool) -> None:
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
        f"{'Latest (GH)':<{COL_LATEST}}"
        f"{'Status':<{COL_STATUS}}"
    )
    click.echo(click.style(header, bold=True))
    click.echo(
        click.style(
            f"  {'─' * (COL_NAME + COL_DECLARED + COL_LATEST + COL_STATUS)}",
            fg="bright_black",
        )
    )

    for entry in features:
        bare = entry.split("@")[0].split("/")[-1]
        _, ns_gh, _, _ = compose.parse_feature_identifier(entry.split("@")[0])
        declared = _declared_version(features, bare)

        # One repo missing from the forge (an unpushed local feature) must
        # not hide the rest of the table: report the row and keep going.
        try:
            gh_versions = _github_versions(ns_gh, bare, token, strict=False)
        except registry.RegistryError as e:
            gh_versions = []
            label = "(not on forge)" if e.status == 404 else "unknown"
            color = "bright_black"
        else:
            label, color = _status_label(declared, gh_versions)
        latest_gh = gh_versions[0] if gh_versions else None

        col_name = f"{bare:<{COL_NAME}}"
        col_declared = f"{_declared_label(declared):<{COL_DECLARED}}"
        col_latest = f"{(latest_gh or '(none)'):<{COL_LATEST}}"

        click.echo(
            f"  {col_name}{col_declared}{col_latest}" + click.style(label, fg=color)
        )

    click.echo()
    if not token:
        click.secho(
            f"  💡 Set {forge.token_env_name()} to avoid rate limits.", fg="yellow"
        )
        click.echo()


cli_command = feature_versions
