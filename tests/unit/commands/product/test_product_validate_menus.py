"""product:validate phase 5, menus.

Every key the product hides or orders in [tool.splent.layout.menu] should
have an entry, or it hides and orders nothing and nobody is told. A key no
feature registers is a warning, and an error with --strict. A key only a
feature of features_dev registers (mailhog, phpmyadmin) has no entry in
production by design, and is said, never counted. A product that names no
key passes without its app being built.
"""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from splent_cli.commands.product.product_validate import product_validate
from splent_cli.utils import menu_keys

pytest.importorskip("splent_framework.nav.menu_registry")

BASE = '"splent-io/splent_feature_auth@v1.0.0"'
DEV = '"splent-io/splent_feature_mailhog@v1.1.0"'


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    (tmp_path / "test_app").mkdir()
    return tmp_path


def _product(ws, menu=""):
    (ws / "test_app" / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\n\n'
        f"[tool.splent]\nfeatures = [{BASE}]\nfeatures_dev = [{DEV}]\n"
        + (f"\n[tool.splent.layout.menu]\n{menu}\n" if menu else "")
    )


class _Boot:
    """What run_report() answers, and the products it was asked for."""

    def __init__(self):
        self.reply = None
        self.container = None
        self.asked = []

    def run_report(self, product, layout, **kwargs):
        self.asked.append((product, layout))
        return self.reply, self.container


@pytest.fixture
def booted(monkeypatch):
    """The app run_report() would build: auth registers login, mailhog
    (features_dev) registers mailhog."""
    boot = _Boot()
    monkeypatch.setattr(menu_keys, "run_report", boot.run_report)
    return boot


def _reply(named, unknown=()):
    owners = {"login": ["splent_feature_auth"], "mailhog": ["splent_feature_mailhog"]}
    return {
        "ok": True,
        "env": "dev",
        "loaded": ["splent_feature_auth", "splent_feature_mailhog"],
        "named": sorted(named),
        "unknown": sorted(unknown),
        "owners": {k: v for k, v in owners.items() if k in named},
    }


def _run(*args):
    result = CliRunner(mix_stderr=False).invoke(
        product_validate, ["--only", "menus", *args]
    )
    return result, result.output + (result.stderr or "")


def test_a_product_that_names_no_key_is_not_booted(ws, booted):
    _product(ws)

    result, out = _run("--strict")

    assert result.exit_code == 0, out
    assert "names no keys" in out
    assert booted.asked == []


def test_keys_with_entries_pass(ws, booted):
    _product(ws, 'hide = ["login"]\norder = { login = 5 }')
    booted.reply = _reply(["login"])

    result, out = _run("--strict")

    assert result.exit_code == 0, out
    assert "Every key [tool.splent.layout.menu] names has an entry (1 key)" in out
    assert booted.asked == [("test_app", {"hide": ["login"], "order": {"login": 5}})]


def test_an_unknown_key_is_a_warning(ws, booted):
    _product(ws, 'hide = ["logn"]')
    booted.reply = _reply(["logn"], unknown=["logn"])

    result, out = _run()

    assert result.exit_code == 0, out
    assert "logn (hide) has no entry" in out
    assert "⚠️" in out
    assert "Product is valid" in out


def test_with_strict_an_unknown_key_fails(ws, booted):
    _product(ws, "order = { logn = 1 }")
    booted.reply = _reply(["logn"], unknown=["logn"])

    result, out = _run("--strict")

    assert result.exit_code == 2, out
    assert "❌ logn (order) has no entry" in out
    assert "Product validation failed" in out


def test_a_key_only_a_dev_feature_registers_is_said_not_counted(ws, booted):
    _product(ws, 'hide = ["mailhog", "login"]')
    booted.reply = _reply(["mailhog", "login"])

    result, out = _run("--strict")

    assert result.exit_code == 0, out
    assert "mailhog has an entry in dev only" in out
    assert "splent_feature_mailhog (features_dev)" in out
    assert "has no entry" not in out


def _built_for_prod(named):
    """The app built without features_dev, which has no local copy here."""
    return {
        "ok": True,
        "env": "prod",
        "loaded": ["splent_feature_auth"],
        "named": sorted(named),
        "unknown": sorted(named),
        "owners": {},
    }


def test_a_key_a_feature_not_read_may_register_warns_as_not_checked(ws, booted):
    _product(ws, 'hide = ["mailhog"]')
    booted.reply = _built_for_prod(["mailhog"])

    result, out = _run()

    assert result.exit_code == 0, out
    assert (
        "mailhog (hide) was not checked: no feature read registers it, and "
        "splent_feature_mailhog has no local copy to read"
    ) in out
    assert "has no entry" not in out
    assert "Product is valid" in out


def test_with_strict_a_key_not_checked_fails(ws, booted):
    _product(ws, 'hide = ["mailhog"]')
    booted.reply = _built_for_prod(["mailhog"])

    result, out = _run("--strict")

    assert result.exit_code == 2, out
    assert "❌ mailhog (hide) was not checked" in out


def test_a_table_the_boot_refuses_fails_without_strict(ws, booted):
    _product(ws, 'hide = "login"')

    result, out = _run()

    assert result.exit_code == 2, out
    assert "[tool.splent.layout.menu]: hide must be a list" in out
    assert booted.asked == []


def test_keys_that_could_not_be_checked_warn(ws, booted):
    _product(ws, 'hide = ["login"]')
    booted.reply = {"ok": False, "error": "x", "missing": "authlib"}

    result, out = _run()

    assert result.exit_code == 0, out
    assert "The menu keys were not checked" in out
    assert "its features need authlib" in out


def test_with_strict_keys_that_could_not_be_checked_fail(ws, booted, monkeypatch):
    _product(ws, 'hide = ["login"]')

    def unavailable(product, layout, **kwargs):
        raise menu_keys.Unavailable("building the app here took longer than 300s")

    monkeypatch.setattr(menu_keys, "run_report", unavailable)

    result, out = _run("--strict")

    assert result.exit_code == 2, out
    assert "❌ The menu keys were not checked, building the app here took" in out


def test_the_container_that_built_the_app_is_said(ws, booted):
    _product(ws, 'hide = ["login"]')
    booted.reply = _reply(["login"])
    booted.container = "test_app_web"

    result, out = _run()

    assert "Checked in test_app_web" in out


def test_only_menus_runs_no_other_phase(ws, booted):
    _product(ws)

    result, out = _run()

    assert "5. Menus" in out
    for phase in ("1. Configuration", "2. Compatibility", "3. Dependencies"):
        assert phase not in out
