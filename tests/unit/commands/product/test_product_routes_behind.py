"""product:routes says what each screen is behind."""

import pytest
from click.testing import CliRunner
from flask import Flask
from flask_login import login_required
from splent_framework.blueprints.base_blueprint import BaseBlueprint
from splent_framework.decorators.decorators import role_required
from splent_framework.middleware import middleware

from splent_cli.commands.product.product_routes import behind, product_routes


@middleware
def token_page(call_next):
    return call_next()


def screen():
    return "ok"


@pytest.mark.parametrize(
    "view, names",
    [
        (screen, []),
        (None, []),
        (login_required(screen), ["login_required"]),
        (role_required("staff", "admin")(screen), ["role_required(staff, admin)"]),
        (token_page(screen), ["token_page"]),
        (
            token_page(role_required("admin")(screen)),
            ["token_page", "role_required(admin)"],
        ),
    ],
)
def test_the_decorators_come_in_the_order_they_run(view, names):
    assert behind(view) == names


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "shop_app")
    monkeypatch.setenv("SPLENT_ENV", "dev")
    notes = BaseBlueprint("notes", __name__)
    panel = notes.group("/admin/notes", token_page, role_required("admin"))
    panel.route("", endpoint="admin")(screen)
    notes.route("/notes")(screen)
    app = Flask(__name__)
    app.register_blueprint(notes)
    monkeypatch.setattr("splent_cli.utils.dynamic_imports.get_app", lambda: app)

    def invoke(*args):
        result = CliRunner().invoke(product_routes, args)
        assert result.exit_code == 0, result.output
        return result.output.splitlines()

    return invoke


def line(lines, path):
    return next(found for found in lines if f" {path} " in f"{found} ")


@pytest.mark.parametrize("args", [(), ("--group",)])
def test_what_a_group_puts_shows_on_its_screens(run, args):
    lines = run(*args)
    guarded = line(lines, "/admin/notes")
    assert guarded.endswith("token_page > role_required(admin)")
    assert "role_required" not in line(lines, "/notes")
