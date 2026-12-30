import click
from pathlib import Path

from splent_cli.services import context, host_ci
from splent_cli.utils.io_utils import atomic_write, load_toml
from splent_cli.utils.template_drift import (
    CLI_VERSION,
    count_changed_lines,
    file_diff,
    owned_text,
    product_ci_ctx,
    product_groups,
    render_template,
    resolve_product_dir,
    resolve_product_rel,
    validate_workflow,
)
from splent_cli.utils.toml_edit import write_toml


def _record_cli_version(product_path: Path) -> None:
    """Store the CLI whose templates the product now matches.

    product:drift reports it as "generated with CLI vX". Only product:create
    wrote it, so a product brought fully up to date kept naming the CLI it was
    created with. A partial sync (--scripts, --docker...) leaves it alone,
    because the other groups may still be older.
    """
    pyproject = product_path / "pyproject.toml"
    data = load_toml(pyproject, what="pyproject.toml")
    splent = data.setdefault("tool", {}).setdefault("splent", {})
    if splent.get("cli_version") != CLI_VERSION:
        splent["cli_version"] = CLI_VERSION
        write_toml(pyproject, data)


def _waiting_message(ctx: dict, product_name: str, *, again: bool) -> str:
    """Why the ci group was left as it is, and what to run first."""
    from splent_cli.utils.ci_services import (
        fetch_commands,
        joined,
        unresolved_label,
    )

    absent = ctx["ci_unresolved"]
    workflow = Path(validate_workflow(product_name))
    editable = ctx.get("ci_unresolved_editable") or []
    names = [ref.rsplit("/", 1)[-1] for ref in editable]
    note = ""
    if names:
        note = (
            f" {unresolved_label(names)} {'is' if len(names) == 1 else 'are'} "
            "editable, and product:resolve does not fetch an editable feature."
        )
    return (
        f"{unresolved_label(absent)} {'is' if len(absent) == 1 else 'are'} "
        "not in the workspace, so the servers "
        f"{workflow.name} has to run for their tests are not known, and "
        f"{workflow.parent.as_posix()}/ was left as it is.{note} Run {joined(fetch_commands(absent, editable))}, then "
        f"splent product:sync-template {product_name} --ci"
        f"{' again' if again else ''}."
    )


@click.command(
    "product:sync-template",
    short_help="Apply template updates to SPLENT-owned product files.",
)
@click.argument("product_name", required=False)
@click.option(
    "--scripts",
    "only_scripts",
    is_flag=True,
    help="Update only scripts/.",
)
@click.option(
    "--entrypoints",
    "only_entrypoints",
    is_flag=True,
    help="Update only entrypoints/.",
)
@click.option(
    "--docker",
    "only_docker",
    is_flag=True,
    help="Update only docker/ files.",
)
@click.option(
    "--ci",
    "only_ci",
    is_flag=True,
    help="Update only the CI files, for the host the product lives on.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show what would change without writing any files.",
)
@click.option("--yes", is_flag=True, help="Skip confirmation prompt.")
def product_sync_template(
    product_name,
    only_scripts,
    only_entrypoints,
    only_docker,
    only_ci,
    dry_run,
    yes,
):
    """
    Update SPLENT-owned files in a product to match the current templates.
    Never touches developer-owned files (config.py, errors.py, src/, templates/).
    The env examples keep what the product wrote and only gain the variables
    they lack.

    \b
    Examples:
        splent product:sync-template myapp
        splent product:sync-template myapp --scripts
        splent product:sync-template myapp --docker
        splent product:sync-template myapp --ci
        splent product:sync-template myapp --dry-run
        splent product:sync-template myapp --yes
    """
    workspace = context.workspace()
    if not product_name:
        product_name = context.require_app()

    # Only a product directly under the workspace, never a path that leaves
    # it or a repository (framework, feature, docs) that is not a product.
    product_path = resolve_product_dir(workspace, product_name)

    # Select which groups to process
    filter_active = only_scripts or only_entrypoints or only_docker or only_ci
    groups = product_groups(product_name)
    groups_to_run: dict[str, dict] = {}
    if not filter_active or only_scripts:
        groups_to_run["scripts"] = groups["scripts"]
    if not filter_active or only_entrypoints:
        groups_to_run["entrypoints"] = groups["entrypoints"]
    if not filter_active or only_docker:
        groups_to_run["docker"] = groups["docker"]
    if not filter_active or only_ci:
        groups_to_run["ci"] = groups["ci"]

    ctx = product_ci_ctx(product_name)

    # The test job runs the servers of the features' compose files. With a
    # feature not fetched yet they cannot be read, and writing the workflow
    # anyway left its tests out for good, with a yellow line nobody acted on.
    # The ci group waits, and the others are synced all the same.
    waiting = None
    if "ci" in groups_to_run and ctx.get("ci_unresolved"):
        del groups_to_run["ci"]
        waiting = _waiting_message(ctx, product_name, again=only_ci)
        if not groups_to_run:
            raise click.ClickException(waiting)

    # Why the workflow has no test job, runs it without a server a feature
    # needs, or with a CLI that leaves the product's own tests out. Said on
    # every run, also when the file is up to date.
    if "ci" in groups_to_run and ctx.get("ci_messages"):
        click.echo()
        for line in ctx["ci_messages"]:
            click.secho(f"  {line}", fg="yellow")

    # Collect all changed files
    changes: dict[str, tuple[Path, str, int]] = {}
    for files in groups_to_run.values():
        for rel_tpl, tpl_name in files.items():
            rel_path = resolve_product_rel(rel_tpl, product_name)
            abs_path = product_path / rel_path
            expected = owned_text(abs_path, render_template(tpl_name, ctx))
            if not abs_path.exists():
                # Every file in these groups is SPLENT-owned, so one missing
                # is one a newer CLI added. Skipping it left older products
                # without it for good.
                changes[rel_path] = (abs_path, expected, None)
                continue
            diff = file_diff(abs_path, expected)
            if diff is not None:
                n = count_changed_lines(diff)
                changes[rel_path] = (abs_path, expected, n)

    if not changes:
        if not filter_active and not dry_run and waiting is None:
            _record_cli_version(product_path)
        click.echo()
        if waiting is None:
            click.secho(
                "  ✅ All SPLENT-owned files are already up to date.", fg="green"
            )
            click.echo()
            return
        click.secho(
            "  The other SPLENT-owned files are already up to date.", fg="green"
        )
        click.echo()
        raise click.ClickException(waiting)

    click.echo()
    click.echo(click.style(f"  Files to update ({len(changes)}):\n", fg="cyan"))
    for rel_path, (_, _, n) in changes.items():
        detail = "new file" if n is None else f"{n} line(s) changed"
        click.echo(f"    {rel_path}  ({detail})")
    click.echo()

    if dry_run:
        click.secho("  (dry-run, no files written)", fg="bright_black")
        click.echo()
        if waiting is not None:
            raise click.ClickException(waiting)
        return

    if not yes and not click.confirm("  Proceed with update?"):
        click.echo("  ❎ Cancelled.")
        raise SystemExit(0)

    click.echo()
    for rel_path, (abs_path, expected, _) in changes.items():
        # Atomic: an interrupted run never leaves a half-written script.
        atomic_write(abs_path, expected)
        click.secho(f"  ✔  {rel_path}", fg="green")
    if "ci" in groups_to_run and (note := host_ci.connect(product_path)):
        click.echo(f"  {note}")
    if not filter_active and waiting is None:
        _record_cli_version(product_path)

    click.echo()
    click.secho("  Done.", fg="cyan")
    click.echo()
    if waiting is not None:
        raise click.ClickException(waiting)


cli_command = product_sync_template
