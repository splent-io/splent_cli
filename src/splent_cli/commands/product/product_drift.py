import click
from pathlib import Path

from splent_cli.services import context
from splent_cli.utils.template_drift import (
    CLI_VERSION,
    GROUP_LABELS,
    count_changed_lines,
    file_diff,
    owned_text,
    print_diff_lines,
    get_stored_cli_version,
    product_ci_ctx,
    product_groups,
    render_template,
    resolve_product_dir,
    resolve_product_rel,
    validate_workflow,
)


def _fetch(ctx: dict) -> str:
    """The commands that bring in the features splent-validate.yml waits for."""
    from splent_cli.utils.ci_services import fetch_commands, joined

    return joined(
        fetch_commands(
            ctx.get("ci_unresolved") or [], ctx.get("ci_unresolved_editable") or []
        )
    )


def _not_compared(product_path: Path, ctx: dict) -> bool:
    """splent-validate.yml is there, but its test job depends on features
    that are not here to read."""
    return (
        bool(ctx.get("ci_unresolved"))
        and (product_path / validate_workflow(product_path.name)).exists()
    )


def _check_group(
    product_path: Path,
    group_name: str,
    files: dict,
    ctx: dict,
    product_name: str,
    verbose: bool,
) -> bool:
    """Print drift status for one group. Returns True if any file changed."""
    label = GROUP_LABELS[group_name]
    rows = []
    for rel_tpl, tpl_name in files.items():
        rel_path = resolve_product_rel(rel_tpl, product_name)
        abs_path = product_path / rel_path
        if not abs_path.exists():
            # A file a newer CLI added; product:sync-template creates it.
            rows.append((rel_path, "missing"))
            continue
        if rel_path == validate_workflow(product_name) and _not_compared(
            product_path, ctx
        ):
            rows.append((rel_path, "unresolved"))
            continue
        expected = owned_text(abs_path, render_template(tpl_name, ctx))
        diff = file_diff(abs_path, expected)
        rows.append((rel_path, diff))

    click.echo()
    click.echo(
        click.style(f"  {label}", bold=True)
        + click.style("  [SPLENT-owned, safe to update]", fg="bright_black")
    )
    any_changed = False
    for rel_path, diff in rows:
        filename = Path(rel_path).name
        if diff is None:
            status = click.style("✔  up to date", fg="green")
        elif diff == "missing":
            status = click.style("⚠  missing", fg="yellow")
            any_changed = True
            diff = None
        elif diff == "unresolved":
            status = click.style(f"⚠  run {_fetch(ctx)} to compare", fg="yellow")
            diff = None
        else:
            n = count_changed_lines(diff)
            status = click.style(f"⚠  {n} line(s) changed", fg="yellow")
            any_changed = True
        click.echo(f"    {filename:<50} {status}")
        if verbose and diff is not None:
            print_diff_lines(diff)

    return any_changed


@click.command(
    "product:drift",
    short_help="Show template drift for SPLENT-owned product files.",
)
@click.argument("product_name", required=False)
@click.option(
    "--verbose",
    "-v",
    is_flag=True,
    help="Show full unified diff for changed files.",
)
@click.option(
    "--check",
    is_flag=True,
    help="Exit 1 when a file drifted or could not be compared, for CI.",
)
def product_drift(product_name, verbose, check):
    """
    Compare SPLENT-owned files in a product against the current templates.
    Does not modify any files.

    \b
    Examples:
        splent product:drift myapp
        splent product:drift myapp --verbose
        splent product:drift myapp --check
    """
    workspace = context.workspace()
    if not product_name:
        product_name = context.require_app()

    # Only a product directly under the workspace, never a path that leaves
    # it or a repository (framework, feature, docs) that is not a product.
    product_path = resolve_product_dir(workspace, product_name)

    stored_ver = get_stored_cli_version(product_path / "pyproject.toml")
    ver_note = (
        f"generated with CLI v{stored_ver}"
        if stored_ver
        else "generated with unknown CLI version"
    )

    click.echo()
    click.echo(
        click.style(
            f"  Drift report for {product_name}"
            f"   ({ver_note}, current CLI v{CLI_VERSION})",
            bold=True,
        )
    )
    click.echo(click.style(f"  {'─' * 72}", fg="bright_black"))

    ctx = product_ci_ctx(product_name)
    any_drift = False

    for group_name, files in product_groups(product_name).items():
        changed = _check_group(
            product_path, group_name, files, ctx, product_name, verbose
        )
        if changed:
            any_drift = True

    click.echo()
    # A file that was not compared is not up to date either, so the report
    # says so instead of all clear.
    not_compared = _not_compared(product_path, ctx)
    if any_drift:
        click.secho(
            "  Run 'splent product:sync-template' to apply changes.",
            fg="yellow",
        )
    elif not_compared:
        click.secho("  The other SPLENT-owned files are up to date.", fg="green")
    else:
        click.secho("  ✅ All SPLENT-owned files are up to date.", fg="green")
    if not_compared:
        from splent_cli.utils.ci_services import unresolved_label

        absent = ctx["ci_unresolved"]
        click.secho(
            f"  {Path(validate_workflow(product_name)).name} was not compared, because "
            f"{unresolved_label(absent)} {'is' if len(absent) == 1 else 'are'} "
            f"not in the workspace. Run {_fetch(ctx)}, then splent "
            f"product:drift {product_name} again.",
            fg="yellow",
        )
    click.echo()
    if check and (any_drift or not_compared):
        raise SystemExit(1)


cli_command = product_drift
