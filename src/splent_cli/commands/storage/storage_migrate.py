"""splent storage:migrate, the features' files of before into their folders.

A product kept its files in two shared drawers, static/uploads and
protected_uploads, where each feature built its own path. Each feature now
has a folder of its own under the product's storage
(splent_framework.storage), and says in init_feature where its files were.
This moves them, once: what moved is gone from where it was, so a second
run finds nothing, and nothing already in a feature's folder is
overwritten. The product's start runs it before serving.
"""

import click
from flask import current_app

from splent_cli.services import context


@click.command(
    "storage:migrate",
    short_help="Move the features' files of before into their own folders.",
)
@click.option("--dry-run", is_flag=True, help="Say what would move, move nothing.")
@context.requires_product
def storage_migrate(dry_run):
    from splent_framework.storage import migrate_storage, storage_root

    app = current_app._get_current_object()
    reports = migrate_storage(app, dry_run=dry_run)
    moved = sum(report["moved"] for report in reports)
    for report in reports:
        if report["moved"] or report["kept"]:
            line = f"  {report['feature']:16} {report['moved']} from {report['source']}"
            if report["kept"]:
                line += f", {len(report['kept'])} already in its folder"
            click.echo(line)
    verb = "would move" if dry_run else "moved"
    click.echo(f"  storage {storage_root(app)}: {moved} {verb}.")


storage_migrate.requires_app = True

cli_commands = [storage_migrate]
