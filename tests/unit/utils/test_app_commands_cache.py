"""The help lists the commands of the product's app from what was kept,
until something it was read from changes."""

import sys
import types

import pytest

from splent_cli.utils import app_commands_cache as cache

LISTING = {"feature": {"feature:mail": ["Subcommands: check", False]}, "own": {}}


@pytest.fixture
def package(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    root = tmp_path / "shop_pkg"
    root.mkdir()
    (root / "__init__.py").write_text("")
    (root / "commands.py").write_text("cli_commands = []\n")
    (root / "helpers.py").write_text("")
    init = types.ModuleType("shop_pkg")
    init.__file__ = str(root / "__init__.py")
    helpers = types.ModuleType("shop_pkg.helpers")
    helpers.__file__ = str(root / "helpers.py")
    monkeypatch.setitem(sys.modules, "shop_pkg", init)
    monkeypatch.setitem(sys.modules, "shop_pkg.helpers", helpers)
    return root


def test_what_was_kept_is_read_back(package):
    cache.write("shop", ["k"], ["shop_pkg"], LISTING)
    assert cache.read("shop", ["k"]) == LISTING


def test_another_key_reads_nothing(package):
    cache.write("shop", ["k"], ["shop_pkg"], LISTING)
    assert cache.read("shop", ["other"]) is None


@pytest.mark.parametrize("touched", ["helpers.py", "new_module.py"])
def test_a_change_to_the_sources_reads_nothing(package, touched):
    cache.write("shop", ["k"], ["shop_pkg"], LISTING)
    (package / touched).write_text("x = 1\n")
    assert cache.read("shop", ["k"]) is None


def test_the_sources_hold_the_folder_and_its_imported_modules(package):
    found = cache.sources(["shop_pkg", "not_imported"])
    assert str(package.resolve()) in found
    assert str((package / "helpers.py").resolve()) in found
