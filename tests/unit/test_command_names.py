"""A command's name has one colon, ``product:ui-audit`` and never
``product:ui:audit``, and a command has one name.

Two commands' worth of colons reads as a tree of subcommands the CLI does not
have, and a second name, hidden or not, is one more to learn and to document.
"""

import click
import pytest

from splent_cli.utils.command_loader import load_commands

#: Names the CLI had, and the command that does it now.
GONE = {
    "cache:orphans": "cache:prune",
    "check:deps": "product:validate",
    "check:github": "check:forge",
    "coverage": "feature:test",
    "env:show": "env:list",
    "export:puml": "product:diagram",
    "feature:delete": "cache:clear",
    "feature:frontend:init": "feature:frontend-init",
    "feature:hook:add": "feature:hook-add",
    "feature:hook:remove": "feature:hook-remove",
    "feature:search": "marketplace:search",
    "locust": "product:locust",
    "locust:stop": "product:locust",
    "product:auto-require": "product:missing",
    "product:frontend:audit": "product:frontend-audit",
    "product:test-matrix": "spl:test",
    "selenium": "feature:test",
    "spl:compare": "product:compare",
    "tokens:setup": "env:tokens",
}


@pytest.fixture(scope="module")
def commands():
    group = click.Group()
    load_commands(group)
    return group.commands


def test_no_command_has_two_colons(commands):
    assert [name for name in commands if name.count(":") > 1] == []


@pytest.mark.parametrize(("old", "new"), GONE.items())
def test_a_command_has_one_name(commands, old, new):
    assert old not in commands
    assert new in commands


def test_no_two_commands_do_the_same(commands):
    callbacks = [command.callback for command in commands.values()]
    assert len(callbacks) == len(set(callbacks))


def test_no_command_is_hidden(commands):
    assert [name for name, command in commands.items() if command.hidden] == []
