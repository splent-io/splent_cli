"""A feature that brings the shell of the pages replaces the template's.

Every product of a line with such a feature failed product:validate as soon
as it was created, because Bootstrap came twice.
"""

import shutil

import pytest
from click.testing import CliRunner

from splent_cli.commands.product.product_create import app_package_files
from splent_cli.commands.product.product_resolve import product_sync
from splent_cli.utils.frontend_check import product_shell
from splent_cli.utils.path_utils import PathUtils

SHELL = ("base_template.html", "400.html", "401.html")


@pytest.fixture
def product(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "my_app")
    root = tmp_path / "my_app"
    for path, template in app_package_files("my_app")[1].items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(
            f"{PathUtils.get_splent_cli_templates_dir()}/{template}", root / path
        )
    (root / "pyproject.toml").write_text(
        '[project]\nname = "my_app"\nversion = "1.0.0"\n'
        '[tool.splent]\nfeatures = ["splent-io/splent_feature_look"]\n'
    )
    return root


def _feature(product, *pages):
    folder = (
        product.parent
        / "splent_feature_look/src/splent_io/splent_feature_look/templates"
    )
    folder.mkdir(parents=True)
    for page in pages:
        (folder / page).write_text("theirs")


def _resolve():
    result = CliRunner().invoke(product_sync, [])
    assert result.exit_code == 0, result.output
    return result.output


def test_the_shell_of_the_feature_is_the_only_one(product):
    _feature(product, *SHELL)
    assert product_shell(product).provides
    assert "brings the shell" in _resolve()
    assert not list((product / "src/my_app/templates").iterdir())
    assert product_shell(product).provides == {}
    assert (product / "src/my_app/static/css/own.css").is_file()
    assert "brings the shell" not in _resolve()


def test_a_page_the_feature_does_not_have_stays(product):
    _feature(product, "base_template.html")
    _resolve()
    left = {p.name for p in (product / "src/my_app/templates").iterdir()}
    assert left == {"400.html", "401.html"}


def test_a_shell_somebody_changed_stays(product):
    _feature(product, *SHELL)
    base = product / "src/my_app/templates/base_template.html"
    base.write_text(base.read_text() + "<!-- mine -->")
    assert "brings the shell" not in _resolve()
    assert (product / "src/my_app/static/js/app.js").is_file()


def test_other_features_change_nothing(product):
    _feature(product, "404.html", "public_base.html")
    assert "brings the shell" not in _resolve()
    assert (product / "src/my_app/templates/base_template.html").is_file()
