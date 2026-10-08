import re

import click
from dotenv import dotenv_values

import splent_cli
from splent_cli.services import context
from splent_cli.utils.redact import redact

_VALID_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@click.command(
    "env:show",
    short_help="Compare .env file values against what is loaded in the shell.",
)
def env_show():
    """Check which variables from .env the shell actually exported."""
    env_file = context.workspace() / ".env"

    if not env_file.exists():
        click.secho("⚠️  No .env file found.", fg="red")
        raise SystemExit(1)

    click.echo(f"📄 Reading variables from {env_file}\n")

    # Parsed the way load_dotenv reads it (export prefix, single and double
    # quotes), and compared against the environment the CLI was started with.
    # os.environ is no use here: the CLI has already loaded this very file
    # into it, so every key would look loaded.
    shell_env = splent_cli.SHELL_ENV
    for key, file_value in dotenv_values(env_file).items():
        if file_value is None:
            continue  # a line with no '=' sets nothing
        if not _VALID_KEY.match(key):
            click.secho(f"⚠️  Skipping '{key}', not a valid variable name.", fg="yellow")
            continue

        current_value = shell_env.get(key, "")

        if not current_value:
            click.secho(f"⚠️  {key} not loaded", fg="yellow")
            click.echo(f"   .env: {redact(key, file_value)}")
        elif current_value == file_value:
            click.secho(f"✅ {key} = {redact(key, current_value)}", fg="green")
        else:
            click.secho(f"🟡 {key} loaded but differs", fg="yellow")
            click.echo(f"   shell: {redact(key, current_value)}")
            click.echo(f"   .env : {redact(key, file_value)}")

    click.echo("\n💡 Tip: reload environment variables with:")
    click.secho("   source .env", bold=True)
