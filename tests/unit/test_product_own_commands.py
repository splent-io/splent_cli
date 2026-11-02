"""A product's own commands, ``splent product:<name>``.

A feature contributes commands through a ``commands`` module with a
``cli_commands`` list, and the CLI runs them as ``feature:<short> <name>``.
A product had no such thing: what only it does (uvlhub's migrator of
uvlhub.io) ran as ``python -m`` of its package, outside the CLI and the
app. It declares them now as a feature does, and runs them as
``product:<name>``, in its app's context. The CLI's own product:* win.
"""

import sys
import textwrap

import click
import pytest
from click.testing import CliRunner
from flask import Flask

from splent_cli import cli as cli_module
from splent_cli.services import own_commands, web_container

PRODUCT = "shop_own_cmds"

COMMANDS = '''
import click
from flask import current_app


@click.command("hello")
@click.option("--name", default="world", metavar="NAME")
def hello(name):
    """Say hello from the product."""
    click.echo(f"hello {name} from {current_app.name}")


@click.command("test")
def shadowed():
    """Named like the CLI's product:test."""
    click.echo("the product's test")


cli_commands = [hello, shadowed, "not a command"]
'''


@pytest.fixture
def product(tmp_path, monkeypatch):
    """A test product, ``shop_own_cmds``, whose app builds; write() gives it
    a commands module."""
    src = tmp_path / PRODUCT / "src" / PRODUCT
    src.mkdir(parents=True)
    (src / "__init__.py").write_text("")
    monkeypatch.syspath_prepend(str(src.parent))
    monkeypatch.setenv("SPLENT_APP", PRODUCT)
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setattr(cli_module.SPLENTCLI, "_load_feature_commands", lambda self: {})
    app = Flask(PRODUCT)
    monkeypatch.setattr("splent_cli.utils.dynamic_imports.get_app", lambda: app)
    # One CLI object serves every test: what it found is forgotten.
    for cache in ("_own_cmds_cache", "_feature_cmds_cache"):
        monkeypatch.delattr(cli_module.cli, cache, raising=False)

    def write(text=COMMANDS):
        (src / "commands.py").write_text(textwrap.dedent(text))

    yield write
    for name in [m for m in sys.modules if m.split(".")[0] == PRODUCT]:
        del sys.modules[name]
    if hasattr(cli_module.cli, "_own_cmds_cache"):
        del cli_module.cli._own_cmds_cache


def test_a_product_command_runs_in_its_app(product):
    product()

    result = CliRunner().invoke(cli_module.cli, ["product:hello", "--name", "ada"])

    assert result.exit_code == 0, result.output
    assert result.output.strip() == f"hello ada from {PRODUCT}"


def test_the_clis_own_product_commands_win(product):
    product()

    found = cli_module.cli.load_own_commands()

    assert sorted(found.commands) == ["product:hello"]
    assert found.shadowed == ["product:test"]
    assert found.error is None
    command = cli_module.cli.get_command(None, "product:test")
    assert command is cli_module.cli.commands["product:test"]


def test_asking_for_a_built_in_imports_nothing_of_the_product(product):
    product("raise RuntimeError('imported')\n")

    assert cli_module.cli.get_command(None, "product:list") is not None
    assert not hasattr(cli_module.cli, "_own_cmds_cache")


def test_the_help_lists_them_apart(product):
    product()

    result = CliRunner().invoke(cli_module.cli, ["--help"])

    assert result.exit_code == 0, result.output
    section = result.output.split("Product Commands", 1)[1]
    assert "product:hello" in section
    assert "Say hello from the product." in section


def test_a_name_with_a_colon_of_its_own_is_left_out(monkeypatch):
    monkeypatch.setattr(
        own_commands,
        "declared",
        lambda _: [click.Command("report:export"), click.Command("report-export")],
    )

    found = own_commands.collect("p", set())

    assert list(found.commands) == ["product:report-export"]
    assert found.refused == ["product:report:export"]


def test_a_product_without_commands_has_none(product):
    found = cli_module.cli.load_own_commands()

    assert found == own_commands.NONE
    assert cli_module.cli.get_command(None, "product:hello") is None


def test_a_commands_module_that_fails_is_reported_not_raised(product):
    product("import a_package_nobody_installed\n")

    found = cli_module.cli.load_own_commands()

    assert found.commands == {}
    assert "a_package_nobody_installed" in found.error


def test_product_commands_lists_them(product):
    product()

    result = CliRunner().invoke(cli_module.cli, ["product:commands"])

    assert result.exit_code == 0, result.output
    assert "Product Commands" in result.output
    assert "product:hello" in result.output
    assert "--name NAME" in result.output
    assert "product:test, which is the CLI's own" in result.output


def test_product_commands_says_why_they_are_missing(product):
    product("import a_package_nobody_installed\n")

    result = CliRunner().invoke(cli_module.cli, ["product:commands"])

    assert result.exit_code == 0, result.output
    assert "own commands are not available" in result.output
    assert "a_package_nobody_installed" in result.output


def test_one_the_cli_container_cannot_see_is_delegated(monkeypatch):
    """As a feature's: the app does not build here, the web container has it."""
    monkeypatch.setenv("SPLENT_CONTAINER", "cli")
    monkeypatch.setenv("SPLENT_APP", "hub_app")
    monkeypatch.setattr(cli_module.SPLENTCLI, "_load_feature_commands", lambda self: {})
    monkeypatch.setattr(
        cli_module.SPLENTCLI, "load_own_commands", lambda self: own_commands.NONE
    )
    monkeypatch.setattr(web_container, "running", lambda name: True)
    delegated = []
    monkeypatch.setattr(
        web_container,
        "delegate",
        lambda product, argv: delegated.append((product, argv)) or 0,
    )

    CliRunner().invoke(cli_module.cli, ["product:migrate", "run", "--dry"])

    assert delegated == [("hub_app", ["product:migrate", "run", "--dry"])]
