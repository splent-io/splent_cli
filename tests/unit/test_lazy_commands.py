"""The CLI imports the module of the command it runs, not all of them, and
builds the product's app only when a command needs it."""

import os

import click
import pytest
from click.testing import CliRunner

from splent_cli import cli as cli_module
from splent_cli.utils import command_loader, dynamic_imports


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    return tmp_path / "cache"


def _group():
    return cli_module.SPLENTCLI(name="splent")


def test_the_first_run_loads_everything_and_the_next_only_names(cache):
    first = _group()
    command_loader.install_commands(first)
    assert "db:console" in first.commands
    assert not first.lazy_commands
    assert os.path.isfile(command_loader.index_path(command_loader._commands_root()))

    second = _group()
    command_loader.install_commands(second)
    assert second.commands == {}
    assert second.builtin_names() == set(first.commands)

    command = second._builtin("db:console")
    assert command.name == "db:console"
    assert "db:console" in second.commands
    assert "db:console" not in second.lazy_commands


def test_old_names_resolve_from_the_index(cache):
    command_loader.install_commands(_group())
    group = _group()
    command_loader.install_commands(group)
    alias = group._builtin("feature:hook:add")
    assert alias.name == "feature:hook:add" and alias.hidden


def test_an_edited_command_module_makes_a_new_index(tmp_path, monkeypatch, cache):
    root = tmp_path / "commands"
    root.mkdir()
    module = root / "hello.py"
    module.write_text("x = 1\n")
    monkeypatch.setattr(command_loader, "_commands_root", lambda: str(root))

    key = command_loader._fingerprint(str(root))
    module.write_text("x = 22\n")
    assert command_loader._fingerprint(str(root)) != key


def test_a_module_that_no_longer_imports_falls_back_to_the_full_load(
    cache, monkeypatch
):
    group = _group()
    group.lazy_commands = {"gone:cmd": "splent_cli.commands.does_not_exist"}
    forgotten = []
    monkeypatch.setattr(command_loader, "forget_index", lambda: forgotten.append(1))

    def full_load(g):
        g.add_command(click.Command("gone:cmd"))
        return {"gone:cmd": "x"}, False

    monkeypatch.setattr(command_loader, "load_commands", full_load)

    assert group._builtin("gone:cmd").name == "gone:cmd"
    assert forgotten == [1]
    assert group.lazy_commands == {}


@pytest.fixture
def no_app(monkeypatch):
    built = []

    def load(self):
        built.append(1)
        return {}

    monkeypatch.setattr(cli_module.SPLENTCLI, "_load_feature_commands", load)
    return built


def _indexed_group(cache):
    command_loader.install_commands(_group())
    group = _group()
    command_loader.install_commands(group)
    return group


def test_a_plain_command_does_not_build_the_app(cache, no_app):
    group = _indexed_group(cache)
    assert group.get_command(None, "db:console") is not None
    assert no_app == []


def test_a_cli_feature_command_builds_the_app_only_for_a_declared_feature(
    cache, no_app, monkeypatch
):
    group = _indexed_group(cache)

    monkeypatch.setattr(cli_module, "_declared_feature_names", lambda: {"auth"})
    assert group.get_command(None, "feature:status") is not None
    assert no_app == []

    monkeypatch.setattr(cli_module, "_declared_feature_names", lambda: {"status"})
    group.get_command(None, "feature:status")
    assert no_app == [1]


def test_an_unknown_feature_name_asks_the_app(cache, no_app):
    group = _indexed_group(cache)
    assert group.get_command(None, "feature:mail") is None
    assert no_app == [1]


def test_declared_names_drop_namespace_version_and_prefix(tmp_path, monkeypatch):
    product = tmp_path / "shop"
    product.mkdir()
    (product / "pyproject.toml").write_text(
        "[tool.splent]\n"
        'features = ["splent-io/splent_feature_auth@v1.2.0"]\n'
        'features_dev = ["my_widgets"]\n'
    )
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "shop")
    assert cli_module._declared_feature_names() == {"auth", "my_widgets"}


def test_a_command_that_reaches_services_joins_the_network(monkeypatch):
    joined = []
    monkeypatch.setattr(
        dynamic_imports, "join_the_products_network", lambda: joined.append(1)
    )
    monkeypatch.setattr(cli_module.SPLENTCLI, "_load_feature_commands", lambda s: {})

    group = _group()

    @group.command("db:thing")
    def db_thing():
        click.echo("ran")

    @group.command("plain")
    def plain():
        click.echo("ran")

    db_thing.reaches_product_services = True

    assert CliRunner().invoke(group, ["plain"]).output == "ran\n"
    assert joined == []
    assert CliRunner().invoke(group, ["db:thing"]).output == "ran\n"
    assert joined == [1]


def test_the_help_lists_built_ins_without_importing_them(cache, monkeypatch):
    first = _group()
    command_loader.install_commands(first)
    group = _group()
    command_loader.install_commands(group)
    monkeypatch.setattr(cli_module.SPLENTCLI, "_load_feature_commands", lambda s: {})
    monkeypatch.setattr(cli_module, "_declared_features", lambda: [])

    with click.Context(group) as ctx:
        listed = group.get_help(ctx)

    assert group.commands == {}
    assert first.commands["db:console"].get_short_help_str() in listed
    assert "feature:hook:add " not in listed
