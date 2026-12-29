"""spl:diff, What changes between two releases of a line, like git diff."""

import click

from splent_cli.services import line_history, line_release


@click.command("spl:diff", short_help="Compare two releases of a line.")
@click.argument("spl_name")
@click.argument("old")
@click.argument("new", required=False)
def spl_diff(spl_name, old, new):
    """Show what changes in SPL_NAME from the release OLD to NEW.

    \b
    Without NEW, it compares with the newest release.

    \b
    Example:
        splent spl:diff wiki_spl 1.0.0 1.3.0
    """
    history = line_history.releases(spl_name)
    before = line_history.find(history, old)
    after = line_history.find(history, new) if new else history[0]
    changed = line_release.changes(before, after)
    click.secho(
        f"{spl_name} {line_history.number(before)}..{line_history.number(after)}",
        bold=True,
    )
    for text, colour in line_history.lines(changed):
        click.secho(text, fg=colour)
    if not changed:
        click.echo("Nothing changes.")
    elif changed.rest:
        for key in ("splent_framework", "splent_cli"):
            was = before.get("runtime", {}).get(key)
            now = after.get("runtime", {}).get(key)
            if was != now:
                click.secho(f"~ {key} {was} -> {now}", fg="yellow")
        was, now = (r.get("model", {}).get("version") for r in (before, after))
        if was != now:
            click.secho(f"~ model {was} -> {now}", fg="yellow")


cli_command = spl_diff
