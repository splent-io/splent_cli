"""What is done to the database is done to that of every instance."""

import sys
from types import SimpleNamespace

import click
import pytest

from splent_cli.utils.instances import database_name, in_each_instance, is_front

MODULE = "splent_framework.instances"


def _framework(monkeypatch, failed):
    told = []

    def in_each(app, *command):
        told.append(command)
        return failed

    monkeypatch.setitem(sys.modules, MODULE, SimpleNamespace(in_each=in_each))
    return told


def test_every_one_is_told(monkeypatch):
    told = _framework(monkeypatch, {})
    in_each_instance(None, "db:upgrade", "splent_feature_notes")
    assert told == [("db:upgrade", "splent_feature_notes")]


def test_it_fails_when_one_does_and_says_which(monkeypatch, capsys):
    _framework(monkeypatch, {"2025": "no such table"})
    with pytest.raises(click.ClickException, match="db:upgrade failed.*2025"):
        in_each_instance(None, "db:upgrade")
    assert "no such table" in capsys.readouterr().out


def test_a_framework_without_them(monkeypatch):
    monkeypatch.setitem(sys.modules, MODULE, None)
    in_each_instance(None, "db:upgrade")


def test_the_database_is_that_of_the_instance(monkeypatch):
    monkeypatch.setenv("MARIADB_DATABASE", "app_db")
    monkeypatch.delenv("SPLENT_INSTANCE", raising=False)
    assert database_name() == "app_db"
    monkeypatch.setenv("SPLENT_INSTANCE", "spring-2026")
    assert database_name() == "app_db_spring_2026"
    monkeypatch.setenv("SPLENT_INSTANCE", "../x")
    with pytest.raises(click.ClickException):
        database_name()


@pytest.mark.parametrize("command", ["db_dump", "db_restore", "db_console"])
def test_the_commands_of_the_database_ask_for_it(command):
    import importlib
    import inspect

    module = importlib.import_module(f"splent_cli.commands.database.{command}")
    assert 'getenv("MARIADB_DATABASE")' not in inspect.getsource(module)


def test_the_front_is_the_product_that_only_keeps_the_list():
    def app(**config):
        return SimpleNamespace(config=config)

    assert is_front(app(SPLENT_INSTANCES="true"))
    assert not is_front(app(SPLENT_INSTANCES="true", SPLENT_INSTANCE="2026"))
    assert not is_front(app(SPLENT_INSTANCES="false"))
