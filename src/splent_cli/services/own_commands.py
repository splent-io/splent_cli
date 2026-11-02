"""A product's own CLI commands, ``splent product:<name>``.

A product declares them as a feature does: a ``commands`` module in its
package with a ``cli_commands`` list of Click commands. A feature's become
subcommands of ``feature:<short>``; a product's are commands of their own,
``product:<name>``, since one product is active at a time. Like a
feature's, they are found once the product's app is built, and run in its
context.

The CLI's own ``product:*`` commands win. A product command named like one
of them cannot be reached, and product:commands says so: a CLI that ships a
new built-in never takes a product's command away unnoticed. A name with a
colon of its own would make two, which no command has, so it is left out and
product:commands says so too.
"""

from __future__ import annotations

import importlib
from typing import NamedTuple

import click

PREFIX = "product:"
MODULE = "commands"


class OwnCommands(NamedTuple):
    """What a product contributes: ``commands`` by the name they are run
    with, ``shadowed`` the names a built-in took, ``error`` why its commands
    module could not be imported, None when it could, and ``refused`` the
    names with a colon of their own."""

    commands: dict[str, click.Command]
    shadowed: list[str]
    error: str | None
    refused: list[str] = []


NONE = OwnCommands({}, [], None)


def declared(product: str) -> list[click.Command]:
    """The Click commands ``<product>.commands`` lists in ``cli_commands``.

    [] when the product has no such module. Whatever else importing it
    raises is raised, so the caller can say why its commands are missing.
    """
    name = f"{product}.{MODULE}"
    try:
        module = importlib.import_module(name)
    except ModuleNotFoundError as e:
        if e.name == name:
            return []
        raise
    commands = getattr(module, "cli_commands", None) or ()
    return [command for command in commands if isinstance(command, click.Command)]


def collect(product: str | None, builtin) -> OwnCommands:
    """The commands PRODUCT contributes, each under ``product:<its name>``,
    but for those whose name is in ``builtin`` (the CLI's own)."""
    if not product:
        return NONE
    try:
        commands = declared(product)
    except Exception as e:
        return OwnCommands({}, [], f"{product}.{MODULE}: {e}")
    found, shadowed, refused = {}, [], []
    for command in commands:
        if not command.name:
            continue
        name = PREFIX + command.name
        if ":" in command.name:
            refused.append(name)
            continue
        if name in builtin:
            shadowed.append(name)
            continue
        # Run in the app's context, as a feature's (cli.py).
        command.requires_app = True  # type: ignore[attr-defined]
        found[name] = command
    return OwnCommands(found, shadowed, None, refused)
