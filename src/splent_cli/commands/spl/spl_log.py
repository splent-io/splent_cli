"""spl:log, The releases of a product line, like git log."""

import click

from splent_cli.services import line_history, line_release


@click.command("spl:log", short_help="Show the releases of a line.")
@click.argument("spl_name")
@click.option("--oneline", is_flag=True, help="One line for each release.")
def spl_log(spl_name, oneline):
    """Show the releases of SPL_NAME, the newest first, and what each changed.

    \b
    + is a feature that is new in the line, - one that left it, and ~ one that
    moved to another version.
    """
    history = line_history.releases(spl_name)
    for release, before in zip(history, [*history[1:], None]):
        number, date = line_history.number(release), release["line"].get("date", "")
        changed = line_release.changes(before, release) if before else None
        if oneline:
            what = (
                f"{len(changed.added)} new, {len(changed.upgrades)} upgraded, "
                f"{len(changed.removed)} gone"
                if changed is not None
                else f"first release, {len(release['features'])} features"
            )
            click.echo(f"{click.style(number, fg='yellow')}  {date}  {what}")
            continue
        click.secho(f"release {number}", fg="yellow")
        if date:
            click.echo(f"Date: {date}")
        click.echo()
        if changed is None:
            click.echo(f"    First release, {len(release['features'])} features")
        else:
            rows = line_history.lines(changed)
            for text, colour in rows:
                click.secho(f"    {text}", fg=colour)
            if not rows:
                click.echo("    The same features, on another framework or model")
        click.echo()


cli_command = spl_log
