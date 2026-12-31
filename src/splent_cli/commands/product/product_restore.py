"""splent product:restore, a copy of product:backup back in its place."""

import os

import click
from flask import current_app

from splent_cli.services import context
from splent_cli.utils import backups
from splent_cli.utils.decorators import requires_db
from splent_cli.utils.instances import restoring


@requires_db
@click.command(
    "product:restore",
    short_help="Bring back a copy made with product:backup.",
)
@click.argument("file", type=click.Path(exists=True, dir_okay=False))
@click.option("--as", "name", help="Put it in another instance, a new one or not.")
@click.option("-y", "--yes", is_flag=True, help="Do not ask.")
@context.requires_product
def product_restore(file, name, yes):
    """Put back the database and the files that FILE has.

    \b
    A copy of an instance goes to the instance it was of, which is made if
    it is not there. What there was in its place is copied first, next to
    FILE. The whole of FILE is read before anything changes.
    """
    product = context.require_app()
    about = backups.check(file)
    if about["product"] != product:
        raise click.ClickException(f"{file} is of {about['product']}, not {product}.")
    app = current_app._get_current_object()
    with restoring(app, product, about, name) as place:
        kept = None
        if not backups.is_empty(place.uri):
            if not yes:
                click.confirm(
                    f"What {place.name} has now is replaced by its copy of "
                    f"{about['created_at'][:16].replace('T', ' ')} UTC. Continue?",
                    abort=True,
                )
            folder = os.path.dirname(os.path.abspath(file))
            kept = backups.write(
                folder,
                f"{place.name}_before_restore",
                place.uri,
                place.storage,
                place.about,
            )
            click.echo(f"  What there was is in {kept}")
        place.begin()
        try:
            backups.restore(file, place.uri, place.storage)
            place.upgrade()
        except BaseException as error:
            place.failed(backups.failure(error))
            if kept:
                click.secho(f"  To go back: splent product:restore {kept}", fg="yellow")
            raise
        place.done()
    click.secho(f"  {place.name} is back", fg="green")
    if name and name != about.get("instance"):
        click.echo(
            "  What the site keeps encrypted, such as the second step to sign in, "
            "cannot be read under another name and has to be set again."
        )


cli_command = product_restore
