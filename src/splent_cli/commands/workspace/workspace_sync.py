"""
workspace:sync — Update every checkout of the workspace and clone what the
marketplace offers that it does not hold yet.
"""

import os

import click

from splent_cli.services import context
from splent_cli.services import workspace_sync as ws


def _section(title: str) -> None:
    click.echo()
    click.echo(click.style(f"  {title}", bold=True))


@click.command(
    "workspace:sync",
    short_help="Update every checkout and clone what the marketplace offers.",
)
@click.option(
    "--only",
    "only",
    multiple=True,
    type=click.Choice(ws.KINDS),
    help="Limit to these kinds (repeatable). Default: all of them.",
)
@click.option(
    "--org",
    "orgs",
    multiple=True,
    help="Organisation to read product lines and products from (repeatable). "
    "Default: SPLENT_DEFAULT_ORG, else splent-io.",
)
@click.option("--no-clone", is_flag=True, help="Only update what is already here.")
@click.option("--no-pull", is_flag=True, help="Only clone what is missing.")
@click.option(
    "--dry-run",
    is_flag=True,
    help="Fetch and report, without fast-forwarding or cloning anything.",
)
@click.option(
    "--jobs",
    "-j",
    default=8,
    show_default=True,
    type=click.IntRange(1, 32),
    help="Repositories handled at once.",
)
@click.option("--verbose", "-v", is_flag=True, help="List up-to-date checkouts too.")
def workspace_sync(only, orgs, no_clone, no_pull, dry_run, jobs, verbose):
    """
    Bring the whole workspace up to date.

    \b
    1. Every git checkout at the workspace root (framework, CLI, docs,
       features, product lines, products) is fetched and fast-forwarded.
       One with uncommitted changes, local commits, a detached HEAD or no
       upstream is left as it is and reported. The CLI goes last.
       One whose repository the forge no longer has is reported as gone,
       not as a failure, with what to do with its folder.
    2. What the marketplace offers and the workspace lacks is cloned,
       with full history: every feature of the index, the product lines
       of the index, and the products of the organisation.

    \b
    Nothing is merged, rebased, reset or stashed: a checkout that cannot
    fast-forward is yours to sort out.

    \b
    Examples:
      splent workspace:sync                   # everything
      splent workspace:sync --dry-run         # what would change
      splent workspace:sync --no-clone        # only update what is here
      splent workspace:sync --only feature    # features only
    """
    if no_clone and no_pull:
        raise click.UsageError("--no-clone and --no-pull together leave nothing to do.")

    workspace = context.workspace()
    kinds = list(only) or list(ws.KINDS)
    results: list[ws.Result] = []

    click.echo()
    click.echo(click.style("  workspace:sync", bold=True))
    click.echo(click.style(f"  {'─' * 60}", fg="bright_black"))
    click.echo(f"  workspace  {workspace}")
    if dry_run:
        click.secho("  dry run    nothing is fast-forwarded or cloned", fg="cyan")

    def report(result: ws.Result) -> None:
        ws.echo_result(result, verbose=verbose)

    # ── 1. Update ─────────────────────────────────────────────────────
    if not no_pull:
        repos = [(path, ws.kind_of(path)) for path in ws.local_repos(workspace)]
        # Checkouts that are none of the kinds still belong to an update of
        # everything, but not to a run limited with --only.
        repos = [
            (p, k) for p, k in repos if k in kinds or (not only and k == ws.KIND_OTHER)
        ]
        _section(f"Updating {len(repos)} checkout(s)")
        cli = [(p, k) for p, k in repos if ws.is_cli(p)]
        rest = [(p, k) for p, k in repos if not ws.is_cli(p)]

        def update(item):
            path, kind = item
            return ws.update_repo(path, kind, dry_run=dry_run)

        results += ws.in_parallel(update, rest, jobs=jobs, on_result=report)
        # The CLI that is running goes on its own, after everything else.
        results += ws.in_parallel(update, cli, jobs=1, on_result=report)

    # ── 2. Clone ──────────────────────────────────────────────────────
    problems: list[str] = []
    if not no_clone:
        _section("Looking for what the workspace lacks")
        index, origin = ws.load_index(workspace)
        if index is None:
            problems.append(
                f"no marketplace index ({ws.index_url()} unreachable, no cached "
                "copy): features and product lines were not looked for"
            )
        else:
            where = ws.index_url() if origin == "url" else "cached copy"
            click.echo(click.style(f"  index      {where}", fg="bright_black"))

        offered: list[ws.Missing] = []
        if index is not None and ws.KIND_FEATURE in kinds:
            offered += ws.features_from_index(index)
        if ws.KIND_SPL in kinds or ws.KIND_PRODUCT in kinds:
            org_list = list(orgs) or [os.getenv("SPLENT_DEFAULT_ORG", ws.DEFAULT_ORG)]
            for org in org_list:
                click.echo(click.style(f"  org        {org}", fg="bright_black"))
                offered += ws.org_repos(org, index, jobs=jobs, problems=problems)

        missing = ws.missing_repos(workspace, offered, kinds)
        if missing:
            _section(f"Cloning {len(missing)} repository(ies)")

            def clone(item):
                return ws.clone_repo(workspace, item, dry_run=dry_run)

            results += ws.in_parallel(clone, missing, jobs=jobs, on_result=report)
        else:
            click.echo("  nothing missing")

    # ── Summary ───────────────────────────────────────────────────────
    count = {}
    for r in results:
        count[r.outcome] = count.get(r.outcome, 0) + 1
    skipped = sum(n for o, n in count.items() if o in ws.SKIPPED)
    failed = count.get(ws.FAILED, 0)

    _section("Summary")
    parts = []
    if dry_run:
        parts.append(f"{count.get(ws.WOULD_UPDATE, 0)} behind")
        parts.append(f"{count.get(ws.WOULD_CLONE, 0)} missing")
    else:
        parts.append(f"{count.get(ws.UPDATED, 0)} updated")
        parts.append(f"{count.get(ws.CLONED, 0)} cloned")
    parts.append(f"{count.get(ws.CURRENT, 0)} current")
    if count.get(ws.AHEAD):
        parts.append(f"{count[ws.AHEAD]} ahead")
    parts.append(f"{skipped} skipped")
    if count.get(ws.GONE):
        parts.append(f"{count[ws.GONE]} gone")
    parts.append(f"{failed} failed")
    click.echo("  " + ", ".join(parts))

    for problem in problems:
        click.secho(f"  ⚠  {problem}", fg="yellow")

    ws.echo_gone(results)

    reinstall = ws.needs_reinstall(results)
    if reinstall:
        click.echo()
        click.secho(
            f"  {' and '.join(reinstall)} changed dependencies. Reinstall them:",
            fg="yellow",
        )
        click.echo(
            f"    cd {next((workspace / r.name for r in results if ws.is_cli(workspace / r.name)), workspace / ws.CLI_PROJECT)} && uv pip install --system "
            '-e ../splent_framework -e ".[dev,uvl]"'
        )
        click.echo("  or rebuild the CLI container from the host: make setup-rebuild")
    elif any(
        r.outcome == ws.UPDATED and ws.is_cli(workspace / r.name) for r in results
    ):
        click.secho(
            "  The CLI was updated. The next splent command runs the new version.",
            fg="bright_black",
        )
    click.echo()

    if failed:
        raise SystemExit(1)


cli_command = workspace_sync
