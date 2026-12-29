import click
from pathlib import Path

from splent_cli.utils.feature_package import code_namespace
from splent_cli.services import context
from splent_cli.utils.template_drift import (
    feature_files,
    count_changed_lines,
    feature_ctx,
    file_diff,
    render_template,
    resolve_feature_rel,
)
from splent_cli.commands.feature.feature_drift import (
    is_snapshot,
    writable_feature_dir,
)
from splent_cli.utils.feature_resolution import resolve_feature_ref


@click.command(
    "feature:sync-template",
    short_help="Apply template updates to SPLENT-owned feature scaffold files.",
)
@click.argument("feature_identifier")
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show what would change without writing any files.",
)
@click.option("--yes", is_flag=True, help="Skip confirmation prompt.")
@context.requires_product
def feature_sync_template(feature_identifier, dry_run, yes):
    """
    Update SPLENT-owned scaffold files in a feature to match the current
    templates. Only touches: webpack.config.js, MANIFEST.in, .gitignore,
    or, for a feature with frontend/, MANIFEST.in, .gitignore and
    frontend/.npmrc.
    Never touches developer-owned source files (routes, models, services…).
    Works on the editable copy at the workspace root. A pinned snapshot in
    .splent_cache is never modified: run feature:unlock first.

    \b
    FEATURE_IDENTIFIER is a short name (auth), a package name
    (splent_feature_auth), or either one under a namespace (splent-io/auth).

    \b
    Examples:
        splent feature:sync-template auth
        splent feature:sync-template splent_feature_auth --dry-run
        splent feature:sync-template splent_feature_auth --yes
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

    # A versioned snapshot is shared by every product that pins it and must
    # stay what was released, so it is never rewritten.
    if is_snapshot(cache_path):
        click.secho(
            f"  {cache_path.name} is a pinned snapshot in .splent_cache, "
            "which is never modified.",
            fg="red",
        )
        click.echo(
            f"  Run 'splent feature:unlock {feature_name}' to get an editable "
            "copy at the workspace root, then sync that copy."
        )
        raise SystemExit(1)

    # Second guard: whatever the resolver returned, write only to a feature
    # copy at the workspace root or in .splent_cache/features, and never
    # through a symlink into a snapshot.
    if not writable_feature_dir(cache_path, workspace):
        click.secho(
            f"  Refusing to write to {cache_path}: it is not an editable "
            "feature copy at the workspace root or in .splent_cache.",
            fg="red",
        )
        raise SystemExit(1)

    files, extra = feature_files(cache_path)
    # The template writes the package the code has, a fork's included.
    org_safe = code_namespace(cache_path, feature_name, org_safe)
    ctx = feature_ctx(org_safe, feature_name, **extra)

    # Collect changed files
    changes: dict[str, tuple[Path, str, int]] = {}
    for rel_tpl, tpl_name in files.items():
        rel_path = resolve_feature_rel(rel_tpl, org_safe, feature_name)
        abs_path = cache_path / rel_path
        expected = render_template(tpl_name, ctx)
        diff = file_diff(abs_path, expected)
        if diff is not None:
            n = count_changed_lines(diff)
            changes[rel_path] = (abs_path, expected, n)

    if not changes:
        click.echo()
        click.secho("  ✅ All SPLENT-owned files are already up to date.", fg="green")
        click.echo()
        return

    click.echo()
    click.echo(click.style(f"  Files to update ({len(changes)}):\n", fg="cyan"))
    for rel_path, (_, _, n) in changes.items():
        click.echo(f"    {rel_path}  ({n} line(s) changed)")
    click.echo()

    if dry_run:
        click.secho("  (dry-run, no files written)", fg="bright_black")
        click.echo()
        return

    if not yes and not click.confirm("  Proceed with update?"):
        click.echo("  ❎ Cancelled.")
        raise SystemExit(0)

    click.echo()
    failed = 0
    for rel_path, (abs_path, expected, _) in changes.items():
        try:
            abs_path.write_text(expected, encoding="utf-8")
        except OSError as e:
            failed += 1
            click.secho(f"  Could not write {rel_path}: {e.strerror or e}", fg="red")
            continue
        click.secho(f"  ✔  {rel_path}", fg="green")

    if failed:
        click.echo()
        click.secho(f"  {failed} file(s) were not updated.", fg="red")
        click.echo()
        raise SystemExit(1)

    click.echo()
    click.secho("  Done.", fg="cyan")
    click.echo()


cli_command = feature_sync_template
