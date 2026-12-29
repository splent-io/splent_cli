"""product:validate phase 9 and product:override, the product's templates.

A product's template runs on the framework its image installs. One that
calls a global of a later framework works in development, where the working
copy is mounted, and answers 500 in production: feature_style() on a product
that pins 1.18.2. And a copy of a feature's template goes stale in silence
when the feature changes the original.
"""

import pytest
from click.testing import CliRunner

from splent_cli.commands.product.product_override import product_override
from splent_cli.commands.product.product_validate import product_validate
from splent_cli.services import template_scan

APP = "test_app"
EVENTS = "splent_feature_events"


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", APP)
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    (tmp_path / ".env").write_text(f"SPLENT_APP={APP}\n")
    (tmp_path / APP / "src" / APP / "templates").mkdir(parents=True)
    product(tmp_path, "1.18.2")
    return tmp_path


def product(ws, framework, *features):
    listed = ", ".join(f'"splent-io/{f}"' for f in features)
    runtime = (
        f'[tool.splent.runtime]\nsplent_framework = "{framework}"\n'
        if framework
        else ""
    )
    (ws / APP / "pyproject.toml").write_text(
        f'[project]\nname = "{APP}"\n\n[tool.splent]\nfeatures = [{listed}]\n\n'
        + runtime
    )


def own(ws, path, text):
    target = ws / APP / "src" / APP / "templates" / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def feature(ws, name, templates, version=None):
    root = ws / name
    if version:
        root = ws / ".splent_cache" / "features" / "splent_io" / f"{name}@{version}"
    package = root / "src" / "splent_io" / name
    package.mkdir(parents=True, exist_ok=True)
    (package / "__init__.py").write_text("")
    (root / "pyproject.toml").write_text(f'[project]\nname = "{name}"\n')
    for path, text in templates.items():
        target = package / "templates" / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


def run(command, *args):
    result = CliRunner(mix_stderr=False).invoke(command, list(args))
    return result.exit_code, result.output + (result.stderr or "")


def validate():
    return run(product_validate, "--only", "templates")


def test_a_global_newer_than_the_pinned_framework_is_refused(ws):
    own(ws, "base_template.html", "<head>\n{{ feature_style('theme', 'fonts') }}\n")

    code, out = validate()

    assert code == 2, out
    assert (
        "base_template.html:2 calls feature_style(), which needs "
        "splent_framework 1.28.0, and the product pins 1.18.2"
    ) in out


@pytest.mark.parametrize("pin", ["1.28.0", "==1.28.0", ">=1.28,<2", "~=1.30"])
def test_it_passes_once_the_pin_has_it(ws, pin):
    product(ws, pin)
    own(ws, "base_template.html", "{{ feature_style('theme', 'fonts') }}")

    code, out = validate()

    assert code == 0, out
    assert "1 template can run on" in out


@pytest.mark.parametrize(
    "source",
    [
        "{% if feature_style is defined %}{{ feature_style('a') }}{% endif %}",
        "{% macro icon(n) %}{{ n }}{% endmacro %}{{ icon('x') }}",
        "{% from 'm.html' import pager %}{{ pager(p) }}",
        "{% set menu = other %}{{ menu() }}",
        "{# {{ feature_style('a') }} #}",
        "{{ icon }}",
    ],
)
def test_a_name_of_the_template_or_a_guarded_one_is_fine(ws, source):
    own(ws, "a.html", source)

    code, out = validate()

    assert code == 0, out


def test_without_a_pin_it_says_it_did_not_check(ws):
    product(ws, None)
    own(ws, "a.html", "{{ flashes() }}")

    code, out = validate()

    assert code == 0, out
    assert "pins no splent_framework" in out


def test_a_product_without_templates_passes(ws):
    code, out = validate()

    assert code == 0, out
    assert "no templates of its own" in out


def test_an_unparsable_template_is_named(ws):
    own(ws, "bad.html", "{% if %}")

    code, out = validate()

    assert code == 0, out
    assert "bad.html was not checked" in out


def test_a_copy_that_says_nothing_is_a_warning(ws):
    feature(ws, EVENTS, {"events/detail.html": "one"})
    product(ws, "1.45.0", EVENTS)
    own(ws, "events/detail.html", "mine")

    code, out = validate()

    assert code == 0, out
    assert "events/detail.html replaces the one of events" in out


def test_override_records_the_version_and_validate_sees_the_change(ws):
    feature(ws, EVENTS, {"events/detail.html": "one\n"}, "v1.0.0")
    feature(ws, EVENTS, {"events/detail.html": "two\n"}, "v1.1.0")
    product(ws, "1.45.0", f"{EVENTS}@v1.0.0")

    code, out = run(product_override, "events/detail.html")
    assert code == 0, out
    copy = ws / APP / "src" / APP / "templates" / "events" / "detail.html"
    text = copy.read_text(encoding="utf-8")
    assert template_scan.read_header(text)[0] == f"{EVENTS}@v1.0.0"
    assert template_scan.without_header(text) == "one\n"

    code, out = validate()
    assert code == 0, out
    assert "⚠️" not in out

    copy.write_text(text + "mine\n", encoding="utf-8")
    product(ws, "1.45.0", f"{EVENTS}@v1.1.0")
    code, out = validate()
    assert code == 0, out
    assert f"copied from {EVENTS}@v1.0.0, and events has changed it since" in out

    code, out = run(product_override, "events/detail.html", "--reviewed")
    assert code == 0, out
    text = copy.read_text(encoding="utf-8")
    assert template_scan.read_header(text)[0] == f"{EVENTS}@v1.1.0"
    assert template_scan.without_header(text) == "one\nmine\n"
    code, out = validate()
    assert "changed it since" not in out


def test_the_header_draws_nothing_and_keeps_extends_first():
    from jinja2 import DictLoader, Environment

    env = Environment(
        loader=DictLoader(
            {
                "b.html": "<!doctype html>{% block c %}{% endblock %}",
                "a.html": template_scan.header("x@v1", "o")
                + "{% extends 'b.html' %}{% block c %}hi{% endblock %}",
                "d.html": template_scan.header("x@v1", "o") + "<!doctype html>",
            }
        )
    )
    assert env.get_template("a.html").render() == "<!doctype html>hi"
    assert env.get_template("d.html").render() == "<!doctype html>"


def test_the_digest_ignores_line_endings():
    assert template_scan.digest("a\r\nb") == template_scan.digest("a\nb")


def test_override_refuses_to_replace_a_copy(ws):
    feature(ws, EVENTS, {"events/detail.html": "one"})
    product(ws, "1.45.0", EVENTS)
    mine = own(ws, "events/detail.html", "mine")

    code, out = run(product_override, "events/detail.html")

    assert code == 1
    assert "--reviewed" in out
    assert mine.read_text() == "mine"


@pytest.mark.parametrize("path", ["events/no.html", "../../secret"])
def test_override_refuses_a_path_no_feature_ships(ws, path):
    feature(ws, EVENTS, {"events/detail.html": "one"})
    product(ws, "1.45.0", EVENTS)

    code, _ = run(product_override, path)

    assert code == 1


def test_override_asks_which_feature(ws):
    other = "splent_feature_other"
    feature(ws, EVENTS, {"shared.html": "one"})
    feature(ws, other, {"shared.html": "two"})
    product(ws, "1.45.0", EVENTS, other)

    code, out = run(product_override, "shared.html")
    assert code == 1
    assert "--feature" in out

    code, out = run(product_override, "shared.html", "--feature", "other")
    assert code == 0, out


def test_the_table_matches_the_framework():
    """Every global of the framework is in the table, at a release that is out."""
    manager = pytest.importorskip("splent_framework.managers.jinja_manager")
    import inspect
    import re

    names = set(re.findall(r'globals\["(\w+)"\]', inspect.getsource(manager)))
    # The first tagged release already had it.
    assert names - {"get_template_hooks"} == set(template_scan.GLOBALS_SINCE)
