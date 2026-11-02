"""A command's name has one colon: ``product:ui-audit``, never ``product:ui:audit``.

Two commands' worth of colons reads as a tree of subcommands the CLI does not
have, and the name is typed by hand. The four commands published with two keep
those names as hidden aliases, because the CI workflows products have already
versioned call them. No other may be added.
"""

import click
import pytest

from splent_cli.utils.command_loader import load_commands, old_name

OLD_NAMES = {
    "feature:frontend:init": "feature:frontend-init",
    "feature:hook:add": "feature:hook-add",
    "feature:hook:remove": "feature:hook-remove",
    "product:frontend:audit": "product:frontend-audit",
}


@pytest.fixture(scope="module")
def commands():
    group = click.Group()
    load_commands(group)
    return group.commands


def test_commands_were_loaded(commands):
    assert "product:test" in commands


def test_no_command_has_two_colons(commands):
    two = {name for name in commands if name.count(":") > 1}
    assert two == set(OLD_NAMES), (
        "A command's name has one colon, with hyphens after it, as in "
        f"product:ui-audit. Rename: {sorted(two - set(OLD_NAMES))}"
    )


@pytest.mark.parametrize(("old", "new"), OLD_NAMES.items())
def test_an_old_name_does_what_the_new_one_does(commands, old, new):
    assert commands[old].callback is commands[new].callback
    assert commands[old].params is commands[new].params


@pytest.mark.parametrize(("old", "new"), OLD_NAMES.items())
def test_only_the_new_name_is_in_the_help(commands, old, new):
    assert commands[old].hidden
    assert not commands[new].hidden


def test_an_old_name_leaves_the_command_as_it_was():
    command = click.Command("a:new-name", help="Does it.")

    alias = old_name("a:old:name", command)

    assert (alias.name, alias.hidden, alias.help) == ("a:old:name", True, "Does it.")
    assert (command.name, command.hidden) == ("a:new-name", False)
