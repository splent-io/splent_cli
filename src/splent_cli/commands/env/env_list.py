import click
from dotenv import dotenv_values
from pathlib import Path

import splent_cli
from splent_cli.services import context, remote
from splent_cli.utils.redact import redact

_CATEGORIES = [
    (remote.is_credential_var, "Forge credentials"),
    ("SPLENT_", "SPLENT"),
    ("PYPI_", "PyPI"),
    ("DB_", "Database"),
    ("REDIS_", "Redis"),
    ("MAIL_", "Mail"),
    ("AWS_", "AWS"),
    ("CELERY_", "Celery"),
]


def _categorise(keys: list[str]) -> dict[str, list[str]]:
    buckets: dict[str, list[str]] = {}
    assigned: set[str] = set()
    for match, label in _CATEGORIES:
        test = match if callable(match) else (lambda k, p=match: k.startswith(p))
        group = [k for k in keys if k not in assigned and test(k)]
        if group:
            buckets[label] = group
            assigned.update(group)
    rest = [k for k in keys if k not in assigned]
    if rest:
        buckets["Other"] = rest
    return buckets


def _read_env_file(path: Path) -> dict[str, str]:
    """The file as load_dotenv reads it (export prefix, quotes, comments)."""
    return {k: v for k, v in dotenv_values(path).items() if v is not None}


@click.command(
    "env:list",
    short_help="List all variables in the workspace .env file (grouped, with masking).",
)
@click.argument("filter", required=False, metavar="FILTER")
@click.option(
    "--keys-only", is_flag=True, help="Print only variable names, one per line."
)
@click.option("--no-mask", is_flag=True, help="Show sensitive values in plain text.")
@click.option(
    "--unset",
    is_flag=True,
    help="Show only variables the shell has NOT exported.",
)
def env_list(filter, keys_only, no_mask, unset):
    """
    List variables defined in /workspace/.env.

    \b
    Optionally filter by a prefix or substring:
        splent env:list GITHUB
        splent env:list DB_

    Sensitive keys (TOKEN, SECRET, PASSWORD, KEY…) and passwords inside
    URIs are masked by default. Use --no-mask to reveal plain values.
    """
    env_file = context.workspace() / ".env"

    if not env_file.exists():
        click.secho(f"❌ No .env file found at {env_file}.", fg="red")
        raise SystemExit(1)

    data = _read_env_file(env_file)

    if not data:
        click.secho("ℹ️  .env file is empty.", fg="yellow")
        return

    # Apply filter
    if filter:
        data = {k: v for k, v in data.items() if filter.upper() in k.upper()}
        if not data:
            click.secho(f"ℹ️  No variables matching '{filter}'.", fg="yellow")
            return

    # What the shell exported, taken before the CLI loaded this very file into
    # os.environ. Compared against os.environ every key would look set.
    shell_env = splent_cli.SHELL_ENV

    # Apply --unset filter
    if unset:
        data = {k: v for k, v in data.items() if not shell_env.get(k)}
        if not data:
            click.secho(
                "✅ All variables are set in the current environment.", fg="green"
            )
            return

    # --keys-only: simple list for scripting
    if keys_only:
        for k in sorted(data):
            click.echo(k)
        return

    # Grouped output
    buckets = _categorise(list(data.keys()))
    total = len(data)

    click.echo()
    for label, keys in buckets.items():
        click.secho(f"  {label}", fg="cyan", bold=True)
        col = max(len(k) for k in keys) + 2
        for k in sorted(keys):
            v = data[k]
            display = v if no_mask else redact(k, v)
            in_env = shell_env.get(k)
            if in_env is None:
                indicator = click.style("·", fg="yellow")  # defined in file, not in env
            elif in_env == v:
                indicator = click.style("✔", fg="green")  # loaded and matches
            else:
                indicator = click.style("≠", fg="yellow")  # loaded but differs
            click.echo(f"    {indicator} {k:<{col}} {display}")
            if in_env and in_env != v:
                shown = in_env if no_mask else redact(k, in_env)
                click.secho(f"      in the shell, {shown}", fg="yellow")
        click.echo()

    note = f"  {total} variable(s) in {env_file}"
    if not no_mask:
        note += "  (sensitive values masked)"
    click.secho(note, fg="bright_black")
    click.echo()


cli_command = env_list
