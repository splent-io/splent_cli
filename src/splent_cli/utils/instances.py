"""The instances of the product (splent_framework.instances): each has a
database of its own, so what is done to the database is done to all."""

import click


def in_each_instance(app, *command: str) -> None:
    """Run the command in every instance. Nothing for a product without
    them, or on a framework from before there were any."""
    try:
        from splent_framework.instances import in_each
    except ImportError:
        return
    failed = in_each(app, *command)
    for name, said in failed.items():
        click.secho(f"  ❌ Instance {name}", fg="red")
        click.echo(said)
    if failed:
        raise click.ClickException(
            f"{command[0]} failed in these instances: {', '.join(failed)}"
        )
