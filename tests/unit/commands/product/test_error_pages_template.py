"""The product's error pages link only what product:create ships.

They linked /static/img/icons/icon-250x250.png, which no product has, so
every error page also produced a 404 in the log and a broken icon in the tab.
They now link favicon.svg, the icon the scaffold ships and base_template.html
already uses. No 403.html is scaffolded: without one the framework draws
the 403 inside the product's base_template.html, so the account keeps its
sidebar, and a 403.html would hide that page.
"""

import re
from pathlib import Path

import pytest
from click.testing import CliRunner

import splent_cli

# Imported at module level: importing the command loads the workspace .env,
# and doing it inside the fixture would select a product after the workspace
# fixture cleared SPLENT_APP.
from splent_cli.commands.product.product_create import make_product
from tests.conftest import make_spl_working_copy

TEMPLATES = Path(splent_cli.__file__).parent / "templates" / "product"
PAGES = ["400", "401", "404", "500"]
STATIC_REF = re.compile(
    r"""url_for\(\s*["']static["']\s*,\s*filename\s*=\s*["']([^"']+)["']"""
)


@pytest.fixture
def scaffold(workspace):
    make_spl_working_copy(workspace, "demo_spl", "features\n  Root\n")
    result = CliRunner(mix_stderr=False).invoke(
        make_product, ["probe_app", "--spl", "demo_spl"]
    )
    assert result.exit_code == 0, result.output + result.stderr
    return workspace / "probe_app" / "src" / "probe_app"


@pytest.mark.parametrize("code", PAGES)
def test_every_static_file_a_page_links_is_scaffolded(scaffold, code):
    text = (TEMPLATES / f"product_{code}.html").read_text()
    refs = STATIC_REF.findall(text)
    assert "favicon.svg" in refs
    for ref in refs:
        assert (scaffold / "static" / ref).is_file(), f"{code}.html links {ref}"


def test_no_product_template_links_the_missing_icon():
    for path in TEMPLATES.iterdir():
        if path.is_file():
            assert "icon-250x250" not in path.read_text(errors="replace"), path.name


def test_product_create_leaves_the_403_to_the_framework(scaffold):
    for code in ("400", "401"):
        assert (scaffold / "templates" / f"{code}.html").is_file()
    assert not (scaffold / "templates" / "403.html").exists()
    assert not (TEMPLATES / "product_403.html").exists()


@pytest.mark.parametrize("code", PAGES)
def test_each_page_renders_in_a_flask_app(scaffold, code):
    flask = pytest.importorskip("flask")
    app = flask.Flask(
        "probe_app",
        template_folder=str(TEMPLATES),
        static_folder=str(scaffold / "static"),
    )
    app.jinja_env.globals["_"] = lambda s, **kw: s
    app.jinja_env.globals["SPLENT_APP"] = "probe_app"
    with app.test_request_context("/"):
        html = flask.render_template(f"product_{code}.html")
    assert f">{code}</h1>" in html
    assert 'href="/static/favicon.svg"' in html
    assert "· probe_app</title>" in html
