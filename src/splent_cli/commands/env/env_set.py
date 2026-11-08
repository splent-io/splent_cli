import re

import click
import splent_cli
from splent_cli.services import context, remote
from splent_cli.utils.io_utils import atomic_write


# -------------------------
# UTILS
# -------------------------


def _env_path():
    return context.workspace() / ".env"


# A definition line: optional indentation, an optional "export " prefix (the
# CLI's loader, python-dotenv, and the container shell both accept it) and a
# shell-style variable name before the "=".
_DEFINITION = re.compile(r"^(\s*)(export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")


def _defined_key(line: str):
    """The variable a .env line defines, or None for comments and other lines."""
    if line.lstrip().startswith("#"):
        return None
    match = _DEFINITION.match(line)
    return match.group(3) if match else None


def load_env():
    """Return dict with all key=value from .env."""
    env_file = _env_path()
    if not env_file.exists():
        return {}
    data = {}
    for line in env_file.read_text().splitlines():
        key = _defined_key(line)
        if key is not None:
            data[key] = line.split("=", 1)[1].strip()
    return data


def _validate_env_value(value: str, label: str) -> str:
    """Strip whitespace and reject values containing newlines."""
    value = value.strip()
    if "\n" in value or "\r" in value:
        raise click.ClickException(f"{label} must not contain newlines.")
    return value


def write_env(env: dict):
    """Write dict back to .env.

    The file holds every credential of the workspace, so it is replaced
    atomically (a failed write leaves the previous file whole) and keeps its
    mode and owner. A write error is reported, not raised as a traceback.
    """
    lines = [f"{k}={v}" for k, v in env.items()]
    path = _env_path()
    try:
        atomic_write(path, "\n".join(lines) + "\n")
    except OSError as e:
        raise click.ClickException(
            f"Could not write {path} ({e.strerror or e}). The previous file is unchanged."
        )


def update_env(values: dict, remove=()) -> list:
    """Set ``values`` and drop the ``remove`` keys in one write.

    The file is edited line by line, not regenerated: comments, blank lines,
    the order of the variables and every line this call does not touch stay
    exactly as they were. A variable already defined is updated where it is,
    keeping an "export " prefix, and any later duplicate definition of it is
    dropped so only one value remains. Variables not yet defined are appended.

    Returns the keys of ``remove`` that were actually present.
    """
    path = _env_path()
    lines = path.read_text().splitlines() if path.exists() else []
    to_remove = set(remove)
    present = set()
    written = set()
    out = []
    for line in lines:
        key = _defined_key(line)
        if key is None:
            out.append(line)
            continue
        if key in to_remove:
            present.add(key)
            continue
        if key in values:
            if key in written:
                continue
            match = _DEFINITION.match(line)
            out.append(f"{match.group(1)}{match.group(2) or ''}{key}={values[key]}")
            written.add(key)
            continue
        out.append(line)
    out.extend(f"{key}={value}" for key, value in values.items() if key not in written)
    try:
        atomic_write(path, "\n".join(out) + "\n")
    except OSError as e:
        raise click.ClickException(
            f"Could not write {path} ({e.strerror or e}). The previous file is unchanged."
        )
    return [key for key in remove if key in present]


def set_var(key: str, value: str):
    """Helper to update a single key in .env."""
    update_env({key: value})


def remind_source():
    click.secho("\n💡 Remember to reload environment variables:", fg="blue")
    click.secho("   source .env\n")


# -------------------------
# INTERNAL HANDLERS (reusables)
# -------------------------


def _pick_account(host: str | None) -> remote.Account:
    """The account to configure: *host*'s, the only one, or the one chosen."""
    if host:
        return remote.account_for_host(host)
    accounts = remote.accounts()
    if len(accounts) == 1:
        return accounts[0]
    hosts = [a.host for a in accounts]
    chosen = click.prompt(
        "Which host", type=click.Choice(hosts), default=hosts[0], show_choices=True
    )
    return accounts[hosts.index(chosen)]


def set_forge_interactive(host: str | None = None):
    """Ask for the user and token of one host and store them under the
    variables that host reads."""
    acct = _pick_account(host)
    host = acct.host
    user = click.prompt(f"{host} username", type=str)
    token = click.prompt(f"{host} access token", hide_input=True)

    user = _validate_env_value(user, f"{host} username")
    token = _validate_env_value(token, f"{host} token")

    # A value left in a variable read first would keep the old credentials
    # in use, so it goes.
    shadowing = acct.shadowing_vars
    removed = update_env({acct.user_var: user, acct.token_var: token}, remove=shadowing)

    click.secho(f"✔ {host} configuration updated.", fg="green")
    if removed:
        click.secho(
            f"Removed {' and '.join(removed)} from .env. On {host} "
            f"{'they' if len(removed) > 1 else 'it'} would take precedence over "
            f"{acct.user_var} and {acct.token_var} and keep the old credentials in use.",
            fg="yellow",
        )
    # SHELL_ENV is the environment before load_dotenv, so a value that only
    # came from .env (and is now removed) does not count as exported.
    exported = [k for k in shadowing if splent_cli.SHELL_ENV.get(k)]
    if exported:
        click.secho(
            f"This shell still exports {' and '.join(exported)}. Run "
            f"`unset {' '.join(exported)}` or open a new shell.",
            fg="yellow",
        )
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

    update_env({"TWINE_USERNAME": username, "TWINE_PASSWORD": token})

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


_HOST_OPTION = click.option(
    "--host",
    default=None,
    metavar="HOST",
    help="The host to configure. Asked when the product uses more than one.",
)


@env_set_group.command("forge")
@_HOST_OPTION
def env_set_forge(host):
    """Set the user and token of a host features live on."""
    set_forge_interactive(host)


@env_set_group.command("github", hidden=True)
@_HOST_OPTION
def env_set_forge_alias(host):
    """Alias of `env:set forge`."""
    set_forge_interactive(host)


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
            set_forge_interactive()
        elif choice == 2:
            set_pypi_interactive()
        elif choice == 3:
            click.echo("Leaving wizard.")
            break
        else:
            click.secho("Invalid option. Try again.", fg="red")


# The group alone. The loader's fallback registers every command it finds in
# a module, and found the subcommands too, so `splent forge`, `splent pypi`
# and `splent github` existed as top-level copies of env:set's.
cli_command = env_set_group
