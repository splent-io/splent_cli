import click

from splent_cli.utils import forge


@click.command(
    "tokens:setup",
    short_help="Print setup instructions for the git forge and PyPI tokens.",
)
def tokens():
    """
    Show instructions for obtaining and configuring the tokens required
    by splent feature:release, check:forge and check:pypi.
    """
    click.echo()
    click.secho("  Required tokens for SPLENT", bold=True)
    click.echo(click.style(f"  {'─' * 56}", fg="bright_black"))

    # ── Forge ─────────────────────────────────────────────────────────
    # The variable to set, the settings path and the scopes all depend on the
    # forge this workspace points at, so the section is written from forge
    # instead of from a github.com literal.
    click.echo()
    click.secho(f"  {forge.token_env_name()}", fg="cyan", bold=True)
    click.echo("  Used by: feature:release, feature:versions, feature:upgrade,")
    click.echo("           feature:search, check:forge")
    click.echo()
    click.echo("  How to get it:")
    if forge.is_github():
        click.echo("    1. Go to github.com → Settings → Developer settings")
        click.echo("       → Personal access tokens → Tokens (classic)")
        click.echo("    2. Generate new token (classic)")
        click.echo("    3. Enable scope: repo  (full control of private repos)")
        click.echo("    4. Copy the token (shown only once)")
        click.echo()
        click.secho("  Add to your .env:", fg="bright_black")
        click.echo("    GITHUB_USER=<your github.com username>")
        click.echo(f"    {forge.token_env_name()}=ghp_xxxxxxxxxxxxxxxxxxxxxxxxxxxx")
    else:
        # Forgejo and Gitea keep tokens under Applications, and their scopes are
        # per resource instead of GitHub's single 'repo'. Releasing a feature
        # writes to a repository and, for an org-owned one, to the org itself.
        click.echo(f"    1. Go to {forge.host()} → Settings → Applications")
        click.echo("       → Access Tokens")
        click.echo("    2. Generate new token")
        click.echo(
            "    3. Enable scopes: write:repository, write:organization and "
            "write:package (product images go to the forge registry)"
        )
        click.echo("    4. Copy the token (shown only once)")
        click.echo()
        click.secho("  Add to your .env:", fg="bright_black")
        # check:forge refuses to go on without it, whatever the forge.
        click.echo(f"    {forge.user_env_name()}=<your {forge.host()} username>")
        click.echo(
            f"    {forge.token_env_name()}=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
        )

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


cli_command = tokens
