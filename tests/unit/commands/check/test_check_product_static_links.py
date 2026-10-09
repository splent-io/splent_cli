"""check:product reports product templates that link a static file that is
not there.

The error pages products were scaffolded with linked
static/img/icons/icon-250x250.png, which no scaffold ships. Fixing the
scaffold only helps new products, so the check tells every existing product
which line to change, and how.
"""

import pytest
from click.testing import CliRunner

from splent_cli.commands.check.check_product import check_product
from splent_cli.utils import dynamic_imports

OLD_ICON = (
    '<link rel="icon" type="image/png" '
    "href=\"{{ url_for('static', filename='img/icons/icon-250x250.png') }}\">"
)
FAVICON = (
    '<link rel="icon" type="image/svg+xml" '
    "href=\"{{ url_for('static', filename='favicon.svg') }}\">"
)


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    product = tmp_path / "test_app"
    (product / "docker").mkdir(parents=True)
    (product / "docker" / ".env").write_text("SOME_VAR=1\n")
    (product / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n\n'
        "[tool.splent]\nfeatures = []\n"
    )
    static = product / "src" / "test_app" / "static"
    (static / "css").mkdir(parents=True)
    (static / "css" / "app.css").write_text("")
    (static / "favicon.svg").write_text("<svg/>")
    (product / "src" / "test_app" / "templates").mkdir(parents=True)

    def no_app():
        raise RuntimeError("no app in unit tests")

    monkeypatch.setattr(dynamic_imports, "get_app", no_app)
    return tmp_path


def _template(ws, name, body):
    path = ws / "test_app" / "src" / "test_app" / "templates" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)


def _check():
    return CliRunner().invoke(check_product)


def test_a_missing_icon_is_reported_with_the_line_that_replaces_it(ws):
    _template(
        ws,
        "400.html",
        "<html><head>\n"
        f"  {OLD_ICON}\n"
        "  <link href=\"{{ url_for('static', filename='css/app.css') }}\">\n"
        "</head></html>\n",
    )

    result = _check()

    assert "templates/400.html line 2" in result.output
    assert "img/icons/icon-250x250.png" in result.output
    assert FAVICON in result.output
    # The file that exists is not reported.
    assert "css/app.css" not in result.output


def test_a_missing_file_that_is_not_an_icon_gets_the_generic_advice(ws):
    _template(ws, "pages/about.html", '{{ url_for("static", filename="js/x.js") }}')

    result = _check()

    assert "templates/pages/about.html line 1" in result.output
    assert "js/x.js" in result.output
    assert "src/test_app/static" in result.output
    assert FAVICON not in result.output


def test_links_that_resolve_pass(ws):
    _template(ws, "404.html", FAVICON + "\n")

    result = _check()

    assert "All static links in the product templates resolve" in result.output
    assert "does not exist" not in result.output


def test_a_built_filename_is_not_guessed(ws):
    _template(ws, "x.html", "{{ url_for('static', filename='img/' ~ name) }}\n")

    result = _check()

    assert "does not exist" not in result.output


def test_a_broken_link_is_a_warning_not_a_failure(ws):
    """A broken favicon is worth fixing, not worth failing doctor over."""
    _template(ws, "401.html", OLD_ICON + "\n")

    result = _check()

    assert result.exit_code == 0, result.output
    assert "warning" in result.output


def test_a_product_with_another_favicon_is_pointed_at_it(ws):
    static = ws / "test_app" / "src" / "test_app" / "static"
    (static / "favicon.svg").unlink()
    (static / "favicon.ico").write_bytes(b"\0")
    _template(ws, "400.html", OLD_ICON + "\n")

    result = _check()

    assert (
        '<link rel="icon" type="image/x-icon" '
        "href=\"{{ url_for('static', filename='favicon.ico') }}\">"
    ) in result.output


def test_a_product_with_no_favicon_gets_the_generic_advice(ws):
    (ws / "test_app" / "src" / "test_app" / "static" / "favicon.svg").unlink()
    _template(ws, "400.html", OLD_ICON + "\n")

    result = _check()

    assert "Replace that line" not in result.output
    assert "src/test_app/static" in result.output
