"""The addresses a feature's marked views answer at (utils/front_marks)."""

import textwrap

import click
import pytest

from splent_cli.utils.front_marks import MARKS, front_marks


def marks(tmp_path, **files):
    for name, code in files.items():
        path = tmp_path / (name.replace("__", "/") + ".py")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(code), encoding="utf-8")
    return front_marks(tmp_path)


def test_a_feature_without_marks_needs_nothing(tmp_path):
    assert marks(tmp_path, routes="@bp.route('/a')\ndef a(): ...") == {}


def test_every_address_of_a_view_wherever_its_mark_is(tmp_path):
    code = """
    @front.long_request
    @notes_bp.route("/notes/<int:pk>/publish", methods=["POST"], endpoint="new")
    @notes_bp.post("/notes/sync/<int:pk>")
    @login_required
    def publish(pk): ...

    @notes_bp.route("/notes")
    def index(): ...
    """
    assert marks(tmp_path, routes_edit=code) == {
        "long_request": ["/notes/<int:pk>/publish", "/notes/sync/<int:pk>"]
    }


def test_the_routes_of_a_group_start_with_its_path(tmp_path):
    code = """
    admin = notes_bp.group("/admin/notes/", roles=["admin"])

    @admin.get("/export")
    @long_request
    def export(): ...
    """
    assert marks(tmp_path, routes=code) == {"long_request": ["/admin/notes/export"]}


def test_a_view_registered_from_another_file(tmp_path):
    views = """
    @long_request
    def api_publish(pk): ...

    @guarded_form
    def sign_in(): ...
    """
    table = """
    ROUTES = (
        ("/api/v1/notes/<int:pk>/publish", views.api_publish, ["POST"]),
        ("/api/v1/notes", api_list, ["GET"]),
    )
    app.add_url_rule("/login", "login", view_func=sign_in)
    """
    assert marks(tmp_path, views=views, api__table=table) == {
        "guarded_form": ["/login"],
        "long_request": ["/api/v1/notes/<int:pk>/publish"],
    }


def test_a_marked_view_without_an_address_stops_the_contract(tmp_path):
    code = """
    @bp.route(ADDRESS)
    @long_request
    def publish(): ...
    """
    with pytest.raises(click.ClickException) as error:
        marks(tmp_path, routes=code)
    assert "routes.py:4 publish" in error.value.message


def test_the_tests_of_the_feature_are_not_the_feature(tmp_path):
    code = "@long_request\ndef fake(): ..."
    assert marks(tmp_path, tests__test_front=code) == {}


def test_the_marks_are_the_frameworks():
    front = pytest.importorskip("splent_framework.front")
    assert set(MARKS) == set(front.NEEDS)


def test_the_contract_holds_the_marks_and_only_of_a_feature_that_has_them(tmp_path):
    from splent_cli.commands.feature import feature_contract as fc
    from splent_cli.commands.feature.feature_release import (
        infer_contract,
        write_contract,
    )

    name = "splent_feature_demo"
    src = tmp_path / "src" / "splent_io" / name
    src.mkdir(parents=True)
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        f'[project]\nname = "{name}"\nversion = "0.1.0"\n\n[tool.splent.contract]\n'
    )
    maps = dict.fromkeys(
        ("service_map", "table_map", "signal_map", "slot_map", "blueprint_map"), {}
    )
    (src / "__init__.py").write_text("")

    def write():
        contract = infer_contract(
            str(tmp_path), "splent_io", name, config_map={}, **maps
        )
        write_contract(str(pyproject), contract, name)
        return fc._read_current_contract(pyproject)

    assert write()["front_long_request"] == []
    assert "contract.front]" not in pyproject.read_text()

    (src / "slow.py").write_text(
        '@bp.route("/a/<int:pk>")\n@long_request\ndef slow(pk): ...\n'
    )
    assert write()["front_long_request"] == ["/a/<int:pk>"]
    once = pyproject.read_text()
    write()
    assert pyproject.read_text() == once

    (src / "slow.py").unlink()
    write()
    assert "contract.front]" not in pyproject.read_text()
