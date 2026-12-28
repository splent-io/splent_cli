import click

from splent_cli.services import remote


def _forge_section(acct: remote.Account) -> None:
    click.echo()
    click.secho(f"  {acct.token_var}", fg="cyan", bold=True)
    if acct.is_default:
        click.echo("  Used by: feature:release, feature:versions, feature:upgrade,")
        click.echo("           marketplace:search, check:forge")
    else:
        click.echo(f"  Used to read private features on {acct.name}")
    click.echo()
    click.echo("  How to get it:")
    click.echo(f"    1. Open {acct.token_page}")
    click.echo("    2. Generate a new token")
    click.echo(f"    3. Enable scopes {', '.join(acct.token_scopes)}")
    click.echo("    4. Copy the token (shown only once)")
    click.echo()
    click.secho("  Add to your .env:", fg="bright_black")
    click.echo(f"    {acct.user_var}=<your {acct.host} username>")
    click.echo(f"    {acct.token_var}={acct.token_example}")


@click.command(
    "env:tokens",
    short_help="Print setup instructions for the forge and PyPI tokens.",
)
def env_tokens():
    """
    Show instructions for obtaining and configuring the tokens required
    by splent feature:release, check:forge and check:pypi.
    """
    click.echo()
    click.secho("  Required tokens for SPLENT", bold=True)
    click.echo(click.style(f"  {'─' * 56}", fg="bright_black"))

    # ── Forge ─────────────────────────────────────────────────────────
    # One section per host the features live on, each with its own variables.
    for acct in remote.accounts():
        _forge_section(acct)

    # ── PyPI ──────────────────────────────────────────────────────────
    click.echo()
    click.echo(click.style(f"  {'─' * 56}", fg="bright_black"))
    click.echo()
    click.secho("  TWINE_USERNAME + TWINE_PASSWORD", fg="cyan", bold=True)
    click.echo("  Used by: feature:release, check:pypi")
    click.echo()
    click.echo("  How to get it:")
    click.echo("    1. Go to pypi.org → Account settings → API tokens")
    click.echo("    2. Add API token")
    click.echo("    3. Scope: 'Entire account' or limit to a specific project")
    click.echo("    4. Copy the token (shown only once)")
    click.echo()
    click.secho("  Add to your .env:", fg="bright_black")
    click.echo("    TWINE_USERNAME=__token__")
    click.echo("    TWINE_PASSWORD=pypi-xxxxxxxxxxxxxxxxxxxxxxxxxxxx")
    click.echo()
    click.secho(
        "  Note: TWINE_USERNAME is always the literal string __token__,",
        fg="bright_black",
    )
    click.secho(
        "        not your PyPI username.",
        fg="bright_black",
    )

    # ── Verify ────────────────────────────────────────────────────────
    click.echo()
    click.echo(click.style(f"  {'─' * 56}", fg="bright_black"))
    click.echo()
    # The CLI loads the workspace .env on every run (load_dotenv in cli.py),
    # so there is nothing to reload. A variable already exported in the shell
    # wins over the file, though, which is the one way an edit goes unseen.
    click.secho("  The CLI reads .env on every run, nothing to reload.", bold=True)
    click.secho(
        "  (A variable exported in your shell takes precedence over .env.)",
        fg="bright_black",
    )
    click.echo()
    click.secho("  Then verify:", bold=True)
    click.echo("    splent check:forge")
    click.echo("    splent check:pypi")
    click.echo()


cli_command = env_tokens
