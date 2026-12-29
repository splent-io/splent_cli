"""
feature:pull — Update the editable features at the workspace root.

The features-only part of ``workspace:sync``: both fast-forward a checkout
through ``services.workspace_sync.update_repo``, so they agree on what is safe
to update and what is left alone.
"""

from pathlib import Path

import click

from splent_cli.utils.feature_package import answers_to
from splent_cli.services import context
from splent_cli.services import workspace_sync as ws
from splent_cli.utils.feature_utils import (
    editable_feature_dirs,
    get_normalize_feature_name_in_splent_format,
    local_ref,
    normalize_namespace,
)


@click.command(
    "feature:pull",
    short_help="Fast-forward one or all editable features at the workspace root.",
)
@click.argument("feature_ref", required=False)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Fetch and report what is behind, without fast-forwarding.",
)
@click.option(
    "--jobs",
    "-j",
    default=8,
    show_default=True,
    type=click.IntRange(1, 32),
    help="Features handled at once.",
)
@click.option("--verbose", "-v", is_flag=True, help="List up-to-date features too.")
def feature_pull(feature_ref, dry_run, jobs, verbose):
    """
    Fetch the editable features, the checkouts at the workspace root, and
    fast-forward each one that is behind its upstream.

    \b
    With no arguments, every editable feature. With FEATURE_REF
    (e.g. splent_io/splent_feature_auth, or just auth), only that one.

    \b
    A feature with uncommitted changes, local commits the upstream lacks,
    a detached HEAD or no upstream is left as it is and reported. To update
    the framework, the CLI, products and product lines too, and to clone
    what the marketplace offers, use workspace:sync.
    """
    workspace = context.workspace()

    all_features = [
        (ns, name, Path(path)) for ns, name, path in editable_feature_dirs(workspace)
    ]

    if not all_features:
        click.secho("ℹ️  No editable features at the workspace root.", fg="yellow")
        return

    if feature_ref:
        ns_filter = None
        name_filter = local_ref(feature_ref, note=True)
        if "/" in name_filter:
            ns_filter, name_filter = name_filter.split("/", 1)
            ns_filter = normalize_namespace(ns_filter)
        name_filter = get_normalize_feature_name_in_splent_format(name_filter)

        targets = [
            f
            for f in all_features
            if f[1] == name_filter and answers_to(ns_filter, f[0], f[2])
        ]
        if not targets:
            click.secho(
                f"⚠️  No editable copy of '{feature_ref}' at the workspace root.",
                fg="yellow",
            )
            return
    else:
        targets = all_features

    click.secho(f"Pulling {len(targets)} editable feature(s):\n", fg="cyan")

    def update(target):
        _ns, _name, path = target
        return ws.update_repo(path, ws.KIND_FEATURE, dry_run=dry_run)

    results = ws.in_parallel(
        update,
        targets,
        jobs=jobs,
        on_result=lambda r: ws.echo_result(r, verbose=verbose, kind=False),
    )

    count: dict[str, int] = {}
    for r in results:
        count[r.outcome] = count.get(r.outcome, 0) + 1
    skipped = sum(n for o, n in count.items() if o in ws.SKIPPED)
    failed = count.get(ws.FAILED, 0)
    moved = count.get(ws.WOULD_UPDATE if dry_run else ws.UPDATED, 0)

    gone = count.get(ws.GONE, 0)

    click.echo()
    click.secho(
        f"{moved} {'behind' if dry_run else 'updated'}, "
        f"{count.get(ws.CURRENT, 0)} current, {skipped} skipped, "
        f"{f'{gone} gone, ' if gone else ''}{failed} failed.",
        fg="red" if failed else ("yellow" if skipped or gone else "green"),
    )
    ws.echo_gone(results, indent="")

    if failed:
        raise SystemExit(1)


cli_command = feature_pull
