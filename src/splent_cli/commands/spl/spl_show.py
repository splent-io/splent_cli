import click

from splent_cli.commands.spl.spl_utils import _resolve_source
from splent_cli.services import context
from splent_cli.utils.uvl_text import readable


@click.command(
    "spl:show",
    short_help="Print the model of a line, to be read.",
)
@click.argument("spl_name")
@click.option("--tree", is_flag=True, help="Only the features, without the rules.")
@click.option(
    "--raw", is_flag=True, help="The file as it is, with comments and packages."
)
@context.requires_detached
def spl_show(spl_name, tree, raw):
    """Print the model of a line, without comments or packages.

    What it prints is UVL too, and nothing else, so it can be copied or sent
    to a file.
    """
    if raw and tree:
        raise click.UsageError("--raw is the whole file, so it takes no --tree.")
    _name, path = _resolve_source(spl_name)
    with open(path, encoding="utf-8") as file:
        text = file.read()
    click.echo(text if raw else readable(text, rules=not tree), nl=False)


cli_command = spl_show
