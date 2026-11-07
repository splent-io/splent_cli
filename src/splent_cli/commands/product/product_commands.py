import click
from flask import current_app

from splent_cli.services import context, own_commands
from splent_cli.utils.decorators import requires_app


def _format_flags(cmd) -> str:
    """Extract flags/options from a Click command as a compact string.

    Shows the type hint after each option (e.g. ``--to EMAIL *``).
    A trailing ``*`` marks required options.
    """
    parts = []
    for param in cmd.params:
        if isinstance(param, click.Option):
            name = max(param.opts, key=len)  # prefer --long over -s
            if param.is_flag:
                parts.append(name)
            else:
                # Use explicit metavar, or derive from type name
                hint = param.metavar or param.type.name.upper()
                req = " *" if param.required else ""
                parts.append(f"{name} {hint}{req}")
    return ", ".join(parts)


def _table(title: str, owner: str, rows) -> None:
    """Print ``rows`` of (owner, invocation, flags, description) under TITLE,
    the owner named once per run of its rows."""
    col_feat = max(max(len(r[0]) for r in rows), len(owner))
    col_cmd = max(max(len(r[1]) for r in rows), len("Command"))
    col_flags = max(max(len(r[2]) for r in rows), len("Flags"))

    click.echo()
    click.secho(f"  {title}", bold=True, fg="cyan")
    click.echo()

    # Header
    click.echo(
        f"  {owner:<{col_feat}}  {'Command':<{col_cmd}}  {'Flags':<{col_flags}}  Description"
    )
    click.echo(f"  {'-' * col_feat}  {'-' * col_cmd}  {'-' * col_flags}  {'-' * 30}")

    # Rows
    prev_feat = None
    for feat, invocation, flags, desc in rows:
        feat_display = feat if feat != prev_feat else ""
        colored_cmd = click.style(invocation, fg="green")
        colored_flags = click.style(flags, fg="yellow") if flags else ""
        # ANSI codes add 9 chars per colored field; pad accordingly
        ansi_cmd = 9 if invocation else 0
        ansi_flags = 9 if flags else 0
        click.echo(
            f"  {feat_display:<{col_feat}}"
            f"  {colored_cmd:<{col_cmd + ansi_cmd}}"
            f"  {colored_flags:<{col_flags + ansi_flags}}"
            f"  {desc}"
        )
        prev_feat = feat


def _own_commands():
    """The product's own commands, against the CLI's built-in names."""
    from splent_cli.cli import cli

    return own_commands.collect(context.active_app(), cli.builtin_names())


@requires_app
@click.command(
    "product:commands",
    short_help="List the CLI commands of the product's features and its own.",
)
@context.requires_product
def product_commands():
    """Show the CLI commands the active product's features register, and the
    product's own (product:<name>, from its commands module)."""
    registry = current_app.extensions.get("splent_feature_commands", {})
    own = _own_commands()
    product = context.active_app() or "product"

    if not (registry or own.commands or own.shadowed or own.refused or own.error):
        click.echo()
        click.secho("  No feature or product commands registered.", fg="yellow")
        click.echo()
        return

    # Build rows: (feature, invocation, flags, description)
    rows = []
    for feature_short, commands in sorted(registry.items()):
        for cmd in sorted(commands, key=lambda c: c.name):
            desc = cmd.get_short_help_str() or "—"
            invocation = f"feature:{feature_short} {cmd.name}"
            rows.append((feature_short, invocation, _format_flags(cmd), desc))
    if rows:
        _table("Feature Commands", "Feature", rows)
        click.echo()
        click.secho(
            f"  {len(rows)} command(s) from {len(registry)} feature(s).", dim=True
        )

    own_rows = [
        (product, name, _format_flags(cmd), cmd.get_short_help_str() or "—")
        for name, cmd in sorted(own.commands.items())
    ]
    if own_rows:
        _table("Product Commands", "Product", own_rows)
        click.echo()
        click.secho(f"  {len(own_rows)} command(s) of {product}'s own.", dim=True)
    for name in own.refused:
        click.secho(
            f"  ⚠ {product} has a command {name}, which cannot be reached: a "
            "command's name has one colon. Use a hyphen.",
            fg="yellow",
        )
    for name in own.shadowed:
        click.secho(
            f"  ⚠ {product} has a command {name}, which is the CLI's own and "
            "wins: rename it to reach it.",
            fg="yellow",
        )
    if own.error:
        click.secho(
            f"  ⚠ {product}'s own commands are not available: {own.error}",
            fg="yellow",
        )
    click.echo()


cli_command = product_commands
