# splent_cli/commands/command_create.py

import keyword
import os
import re

import click
from splent_cli.utils.path_utils import PathUtils

# Segments separated by ':', each starting with a letter. Dashes are allowed
# in the Click name (feature:inject-config) and become '_' in the file name
# and the Python identifier.
_NAME_RE = re.compile(r"[a-z][a-z0-9_-]*(:[a-z][a-z0-9_-]*)*")

# Names the generated module already uses; a command function with one of
# these names would shadow the import it relies on.
_RESERVED = {"click", "current_app", "requires_app"}


def _identifier(command_name: str) -> str:
    """The Python identifier (and file stem) for a Click command name."""
    return re.sub(r"[:-]", "_", command_name)


def _validate_name(name: str) -> tuple[str, str]:
    """Return (click name, identifier) or refuse the name."""
    command_name = name.lower()
    command_var = _identifier(command_name)
    if (
        not _NAME_RE.fullmatch(command_name)
        or keyword.iskeyword(command_var)
        or command_var in _RESERVED
    ):
        raise click.ClickException(
            f"Invalid command name '{name}'. Use lowercase letters, digits, "
            "'_' and '-', starting with a letter, with ':' between segments "
            "(for example db:dump-all). Python keywords and the names click, "
            "current_app and requires_app are not allowed."
        )
    return command_name, command_var


@click.command("command:create", short_help="Create a new CLI command skeleton.")
@click.argument("name")
def command_create(name):
    command_name, command_var = _validate_name(name)

    commands_dir = os.path.realpath(PathUtils.get_commands_path())
    if not os.path.isdir(commands_dir):
        raise click.ClickException(f"Commands directory not found: {commands_dir}")
    filename = f"{command_var}.py"
    filepath = os.path.realpath(os.path.join(commands_dir, filename))
    if os.path.dirname(filepath) != commands_dir:
        raise click.ClickException(
            f"Refusing to write {filepath}: it is outside {commands_dir}."
        )

    if os.path.lexists(filepath):
        raise click.ClickException(
            f"The command '{name}' already exists as file {filename}."
        )

    use_flask = click.confirm(
        "Does this command require access to the Flask app context?", default=False
    )

    if use_flask:
        template = f'''import click
from flask import current_app
from splent_cli.utils.decorators import requires_app


@requires_app
@click.command("{command_name}", help="Briefly describe what this command does.")
def {command_var}():
    app = current_app
    # TODO: Implement your command logic here
    pass

cli_command = {command_var}
'''
    else:
        template = f'''import click


@click.command("{command_name}", help="Briefly describe what this command does.")
def {command_var}():
    # TODO: Implement your command logic here
    pass

cli_command = {command_var}
'''

    with open(filepath, "x") as f:
        f.write(template)

    click.echo(click.style(f"✅ Command '{name}' created at: {filepath}", fg="green"))
