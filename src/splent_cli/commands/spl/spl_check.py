import click

from splent_cli.commands.spl.spl_utils import _resolve_spl
from splent_cli.services import context
from splent_cli.services.model_review import review


def _list(title: str, items: list[str], colour: str, why: str) -> None:
    if not items:
        return
    click.secho(f"  {title} ({len(items)})", fg=colour, bold=True)
    click.echo(f"  {why}")
    for item in items:
        click.echo(f"    {item}")
    click.echo()


@click.command(
    "spl:check",
    short_help="Say what the model of a line rules out, and what it does not.",
)
@click.argument("spl_name")
@context.requires_detached
def spl_check(spl_name):
    """Say which rules of a model matter and which features go with anything.

    It fails when the line has no product, or a feature no product can have.
    The rest is for whoever writes the model to decide.
    """
    name, path = _resolve_spl(spl_name)
    found = review(path)
    rules = len(found.telling) + len(found.idle)

    click.echo()
    click.echo(f"  SPL      : {name}")
    click.echo(f"  Features : {found.features}")
    click.echo(f"  Products : {found.configurations or 0:,}")
    click.echo(f"  Rules    : {rules}, and {len(found.telling)} rule something out")
    click.echo()

    _list("Dead", found.dead, "red", "No product can have them.")
    _list("Never optional", found.always, "yellow", "Every product has them.")
    _list("Rules that matter", found.telling, "green", "Each one rules products out.")
    _list(
        "Rules that rule nothing out",
        found.idle,
        "yellow",
        "Without one of them, the products are the same.",
    )
    _list(
        "Features on their own",
        found.alone,
        "yellow",
        "In no choice and in no rule that matters, so they go with anything.",
    )
    _list("Not checked", found.skipped, "bright_black", "They compare numbers.")

    if not found.configurations:
        raise click.ClickException("No product is valid in this model.")
    if found.dead:
        raise click.ClickException("The model has dead features.")
    click.secho("  The model has products and no dead feature.", fg="green")


cli_command = spl_check
