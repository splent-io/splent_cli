"""splent product:backup, the database and the files of a product in one file."""

import os

import click
from flask import current_app

from splent_cli.services import context
from splent_cli.utils import backups
from splent_cli.utils.decorators import requires_db
from splent_cli.utils.instances import instance_places


@requires_db
@click.command(
    "product:backup",
    short_help="Copy the database and the files, of each instance on its own.",
)
@click.argument("folder", type=click.Path(exists=True, file_okay=False))
@click.option(
    "--retention",
    type=click.IntRange(min=0),
    default=0,
    help="Keep only the N latest copies of each one. 0 keeps them all.",
)
@context.requires_product
def product_backup(folder, retention):
    """Write in FOLDER a copy of the product, database and files together.

    \b
    A product with instances gets a file for each. SPLENT_INSTANCE says a
    single one. One that is closed is not copied again while the copy of
    when it closed is there.

    It does not stop the site. When one cannot be copied the others are, and
    the command fails.
    """
    failed = []
    for place in instance_places(current_app, context.require_app()):
        latest = backups.copies(folder, place.name)[:1]
        closed = place.about.get("closed_at")
        said = backups.about(latest[0]) if latest and closed else None
        if said and said.get("closed_at") == closed:
            click.echo(f"  {place.name} is closed and has its copy")
            continue
        try:
            path = backups.write(
                folder, place.name, place.uri, place.storage, place.about
            )
            gone = backups.prune(folder, place.name, retention)
        except (click.ClickException, OSError) as error:
            failed.append(place.name)
            click.secho(f"  ❌ {place.name}: {backups.failure(error)}", fg="red")
            continue
        size = os.path.getsize(path) / 1024
        size = f"{size / 1024:.1f} MB" if size >= 1024 else f"{size:.0f} KB"
        click.secho(f"  {path.name}, {size}", fg="green")
        for one in gone:
            click.secho(f"  {one.name} deleted, out of the {retention} kept", dim=True)
    if failed:
        raise click.ClickException(f"Not copied: {', '.join(failed)}")


cli_command = product_backup
