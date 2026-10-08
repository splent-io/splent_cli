import click
from splent_cli.services import context
from splent_cli.utils import forge


# -------------------------
# UTILS
# -------------------------


def _env_path():
    return context.workspace() / ".env"


def load_env():
    """Return dict with all key=value from .env."""
    env_file = _env_path()
    if not env_file.exists():
        return {}
    data = {}
    for line in env_file.read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            data[k.strip()] = v.strip()
    return data


def _validate_env_value(value: str, label: str) -> str:
    """Strip whitespace and reject values containing newlines."""
    value = value.strip()
    if "\n" in value or "\r" in value:
        raise click.ClickException(f"{label} must not contain newlines.")
    return value


def write_env(env: dict):
    """Write dict back to .env."""
    lines = [f"{k}={v}" for k, v in env.items()]
    _env_path().write_text("\n".join(lines) + "\n")


def set_var(key: str, value: str):
    """Helper to update a single key in .env."""
    env = load_env()
    env[key] = value
    write_env(env)


def remind_source():
    click.secho("\n💡 Remember to reload environment variables:", fg="blue")
    click.secho("   source .env\n")


# -------------------------
# INTERNAL HANDLERS (reusables)
# -------------------------


def set_github_interactive():
    """Ask for the forge user and token and store them under the variables
    this forge reads (SPLENT_FORGE_* on git.splent.io, GITHUB_* on github.com)."""
    host = forge.host()
    user = click.prompt(f"{host} username", type=str)
    token = click.prompt(f"{host} access token", hide_input=True)

    user = _validate_env_value(user, f"{host} username")
    token = _validate_env_value(token, f"{host} token")

    set_var(forge.user_env_name(), user)
    set_var(forge.token_env_name(), token)

    click.secho(f"✔ {host} configuration updated.", fg="green")
    remind_source()


def set_pypi_interactive():
    """Store the PyPI token under the variables twine reads.

    feature:release and check:pypi resolve the upload credentials through
    release_gate.pypi_credentials(), which reads TWINE_USERNAME and
    TWINE_PASSWORD, so those are the names written here.
    """
    username = "__token__"
    token = click.prompt("PyPI token", hide_input=True)

    token = _validate_env_value(token, "PyPI token")

    set_var("TWINE_USERNAME", username)
    set_var("TWINE_PASSWORD", token)

    click.secho(
        "✔ PyPI credentials updated (TWINE_USERNAME, TWINE_PASSWORD).", fg="green"
    )
    remind_source()


# -------------------------
# ROOT COMMAND
# -------------------------


@click.group(
    "env:set",
    short_help="Set workspace credentials interactively",
    invoke_without_command=True,
)
@click.option(
    "--wizard", is_flag=True, help="Run interactive environment setup wizard."
)
@click.pass_context
def env_set_group(ctx, wizard):
    """Store credentials in the workspace .env.

    Subcommands write the git forge user and token (forge) and the PyPI
    token (pypi). The product environment (dev or prod) is not set here,
    product:up and product:deploy write SPLENT_ENV themselves.
    """
    if wizard:
        run_wizard()
        ctx.exit()


# -------------------------
# SUBCOMMANDS (simple wrappers)
# -------------------------


@env_set_group.command("forge")
def env_set_forge():
    """Set the git forge user and token."""
    set_github_interactive()


@env_set_group.command("github", hidden=True)
def env_set_github():
    """Alias of `env:set forge`."""
    set_github_interactive()


@env_set_group.command("pypi")
def env_set_pypi():
    """Set the PyPI token used by feature:release and check:pypi.

    Writes TWINE_USERNAME and TWINE_PASSWORD to the workspace .env.
    """
    set_pypi_interactive()


# -------------------------
# WIZARD
# -------------------------


def run_wizard():
    while True:
        click.echo("\n=== SPLENT ENV CONFIG WIZARD ===")
        click.echo("1. Configure git forge credentials")
        click.echo("2. Configure PyPI token")
        click.echo("3. Exit")
        click.echo("--------------------------------")

        choice = click.prompt("Choose an option", type=int)

        if choice == 1:
            set_github_interactive()
        elif choice == 2:
            set_pypi_interactive()
        elif choice == 3:
            click.echo("Leaving wizard.")
            break
        else:
            click.secho("Invalid option. Try again.", fg="red")
