"""What is done to the database is done to that of every instance."""

import sys
from types import SimpleNamespace

import click
import pytest

from splent_cli.utils.instances import in_each_instance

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
