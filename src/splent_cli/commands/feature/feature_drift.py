import os

import click
from pathlib import Path

from splent_cli.utils.feature_ci import ci_file
from splent_cli.utils.feature_package import code_namespace
from splent_cli.services import context
from splent_cli.utils.feature_resolution import resolve_feature_ref
from splent_cli.utils.template_drift import (
    CLI_VERSION,
    feature_files,
    count_changed_lines,
    feature_ctx,
    file_diff,
    print_diff_lines,
    get_stored_cli_version,
    render_template,
    resolve_feature_rel,
    with_own_rules,
)
from splent_cli.utils.cache_utils import features_cache


def writable_feature_dir(path: Path, workspace: Path) -> bool:
    """True when *path* is a feature copy a command may write to.

    That is a ``splent_feature_*`` directory at the workspace root, or a
    ``<namespace>/<feature>`` directory in .splent_cache/features, once
    symlinks are resolved, and never a ``<name>@<version>`` snapshot.
    """
    try:
        real = path.resolve()
        ws = workspace.resolve()
        cache = (features_cache(workspace)).resolve()
    except (OSError, RuntimeError):
        return False
    from splent_cli.utils.workspace_entities import FEATURE, entity_at

    if real.parent == ws and entity_at(real).kind == FEATURE:
        rel_parts = (real.name,)
    elif real.is_relative_to(cache) and len(real.relative_to(cache).parts) == 2:
        rel_parts = real.relative_to(cache).parts  # <namespace>/<feature>
    else:
        return False
    return not any("@" in part for part in rel_parts)


def is_snapshot(path: Path) -> bool:
    """True for a versioned snapshot directory (``<name>@<version>``)."""
    return "@" in os.path.basename(os.path.normpath(str(path)))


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
    Only scaffold files are checked (webpack.config.js, MANIFEST.in, .gitignore;
    for a feature with frontend/, MANIFEST.in, .gitignore and frontend/.npmrc)
    and the CI file of the host the feature lives on.
    Developer-owned source files are never touched.
    Does not modify any files. Reads the editable copy at the workspace
    root, or else the snapshot the product pins (or the newest one).

    \b
    FEATURE_IDENTIFIER is a short name (auth), a package name
    (splent_feature_auth), either one under a namespace (splent-io/auth),
    or a snapshot (splent-io/auth@v1.2.0).

    \b
    Examples:
        splent feature:drift auth
        splent feature:drift splent_feature_auth --verbose
    """
    workspace = context.workspace()
    result = resolve_feature_ref(feature_identifier, workspace)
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
            "  scaffold files  [SPLENT-owned, safe to update]",
            bold=True,
        )
    )

    files, extra = feature_files(cache_path)
    # The template writes the package the code has, a fork's included.
    org_safe = code_namespace(cache_path, feature_name, org_safe)
    ctx = feature_ctx(org_safe, feature_name, **extra)
    any_drift = False
    expected_files = {
        resolve_feature_rel(rel, org_safe, feature_name): render_template(tpl, ctx)
        for rel, tpl in files.items()
    }
    ci = ci_file(cache_path, feature_name)
    expected_files[ci.rel] = ci.text

    for rel_path, expected in expected_files.items():
        abs_path = cache_path / rel_path
        expected = with_own_rules(abs_path, expected)
        diff = file_diff(abs_path, expected)

        filename = Path(rel_path).name
        if rel_path == ci.rel and not abs_path.is_file():
            status = click.style("⚠  missing", fg="yellow")
            any_drift = True
        elif diff is None:
            status = click.style("✔  up to date", fg="green")
        else:
            n = count_changed_lines(diff)
            status = click.style(f"⚠  {n} line(s) changed", fg="yellow")
            any_drift = True

        click.echo(f"    {filename:<50} {status}")
        if verbose and diff is not None:
            print_diff_lines(diff)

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
