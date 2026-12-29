"""spl:blame, Which release brought each feature to its version, like git blame."""

import click

from splent_cli.services import line_history


@click.command("spl:blame", short_help="Say which release brought each version.")
@click.argument("spl_name")
@click.argument("feature", required=False)
@click.option("--at", metavar="VERSION", help="Look from this release back.")
def spl_blame(spl_name, feature, at):
    """Say which release of SPL_NAME brought each feature to the version it has.

    \b
    Name a FEATURE for that one alone. It is where to look first when
    something broke, and spl:diff says what else came with it.

    \b
    Examples:
        splent spl:blame wiki_spl
        splent spl:blame wiki_spl search --at 1.2.0
    """
    history = line_history.releases(spl_name)
    if at:
        history = history[history.index(line_history.find(history, at)) :]
    newest = history[0]["features"]
    if feature and feature not in newest:
        raise click.ClickException(
            f"{spl_name} {line_history.number(history[0])} has no {feature}. "
            f"It has {', '.join(sorted(newest))}."
        )
    brought = line_history.blame(history)
    names = [feature] if feature else sorted(newest)
    widths = (
        max(len(line_history.number(brought[n])) for n in names),
        max(len(n) for n in names),
    )
    for name in names:
        release = brought[name]
        click.echo(
            click.style(line_history.number(release).ljust(widths[0]), fg="yellow")
            + f"  {release['line'].get('date', ''):10}"
            + f"  {name.ljust(widths[1])}  {newest[name]['version']}"
        )


cli_command = spl_blame
