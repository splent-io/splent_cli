"""The base_template.html product:create writes draws the menu registry.

It drew the menu slots alone, so the entries features register with
register_menu_item never showed in a new product, and it loaded Inter from
Google Fonts on every page.
"""

from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Flask

TEMPLATE = (
    Path(__file__).resolve().parents[4]
    / "src"
    / "splent_cli"
    / "templates"
    / "product"
    / "product_base_template.html"
)


def _entry(key, label, url, **extra):
    return {
        "key": key,
        "label": label,
        "url": url,
        "icon": extra.get("icon"),
        "active": extra.get("active", False),
        "aria_current": "page" if extra.get("active") else None,
        "badge": extra.get("badge"),
        "external": extra.get("external", False),
        "section": extra.get("section", "main"),
    }


def _render(
    *,
    signed_in=True,
    sections=(),
    user_sections=(),
    hooks=None,
    menu_slots=None,
    page="",
):
    hooks = hooks or {}
    app = Flask(__name__)
    app.config["SITE_NAME"] = "Demo hub"
    if menu_slots is not None:
        app.jinja_env.globals["menu_slot"] = lambda name: [
            (lambda html=html: html) for html in menu_slots.get(name, [])
        ]
    app.jinja_env.globals.update(
        SPLENT_APP="demo_app",
        flashes=lambda: "",
        get_template_hooks=lambda name: [
            (lambda html=html: html) for html in hooks.get(name, [])
        ],
        menu_sections=lambda: list(sections),
        user_menu_sections=lambda: list(user_sections),
        current_user=SimpleNamespace(
            is_authenticated=signed_in, is_anonymous=not signed_in, email="a@b.c"
        ),
    )
    with app.test_request_context("/"):
        shell = app.jinja_env.from_string(TEMPLATE.read_text())
        source = "{% extends shell %}" + page
        return app.jinja_env.from_string(source).render(shell=shell)


MAIN = {
    "key": "main",
    "label": "Menu",
    "entries": [
        _entry("explore", "Explore", "/explore", icon="search", active=True),
        _entry("docs", "Docs", "https://docs.example", external=True, badge=3),
    ],
}


def test_the_registry_entries_are_drawn():
    html = _render(sections=[MAIN])

    assert '<li class="sidebar-header">Menu</li>' in html
    assert 'class="sidebar-item active"' in html
    assert 'href="/explore" aria-current="page"' in html
    assert 'data-feather="search"' in html
    assert 'target="_blank" rel="noopener"' in html
    assert '<span class="badge bg-primary ms-1">3</span>' in html


def test_the_registry_or_the_slots_never_both():
    """A feature in its first minor registers its entries and still fills
    its slot: drawing both showed each of them twice."""
    html = _render(
        sections=[MAIN],
        hooks={"layout.authenticated_sidebar": ["<li>legacy entry</li>"]},
    )

    assert "Explore" in html
    assert "legacy entry" not in html


def test_next_to_the_registry_the_menu_slots_draw_the_features_without_entries():
    """menu_slot answers the callbacks of the features that register no
    entry: a link a feature adds through the slot shows after the registry."""
    html = _render(
        sections=[MAIN],
        menu_slots={"layout.sidebar.authenticated.items": ["<li>Notes</li>"]},
    )

    assert html.index("Explore") < html.index("<li>Notes</li>")


def test_a_visitor_gets_the_anonymous_menu_slot_next_to_the_registry():
    html = _render(
        signed_in=False,
        sections=[MAIN],
        menu_slots={
            "layout.anonymous_sidebar": ["<li>Sign up</li>"],
            "layout.sidebar.authenticated.items": ["<li>Notes</li>"],
        },
    )

    assert "<li>Sign up</li>" in html
    assert "<li>Notes</li>" not in html


def test_the_widget_slots_of_an_application_shell_are_open():
    html = _render(
        sections=[MAIN],
        user_sections=[
            {"key": "account", "label": "", "entries": [_entry("p", "Profile", "/p")]}
        ],
        hooks={
            "layout.header.menu": ["<form>search</form>"],
            "layout.navbar.items": ["<a>download all</a>"],
            "layout.navbar.user": ["<div>who</div>"],
        },
    )

    assert "<form>search</form>" in html
    assert "<a>download all</a>" in html
    assert html.index("<div>who</div>") < html.index('href="/p"')


def test_the_title_names_the_page_then_the_site():
    html = _render(sections=[MAIN])
    assert "<title>Demo hub</title>" in html


def test_without_the_registry_the_slots_get_their_headings():
    html = _render(
        signed_in=False,
        hooks={"layout.anonymous_sidebar": ["<li>Log in</li>"]},
    )

    assert '<li class="sidebar-header">Get started</li>' in html
    assert "<li>Log in</li>" in html


def test_the_account_menu_comes_from_the_registry():
    user = [
        {"key": "account", "label": "", "entries": [_entry("p", "Profile", "/p")]},
        {"key": "x", "label": "", "entries": [_entry("o", "Log out", "/logout")]},
    ]
    html = _render(
        user_sections=user,
        hooks={"layout.navbar.authenticated": ["<div>legacy menu</div>"]},
    )

    assert '<a class="dropdown-item" href="/p">' in html
    assert html.count('class="dropdown-divider"') == 1
    assert "legacy menu" not in html


def test_without_registry_entries_the_feature_draws_the_account_menu():
    html = _render(hooks={"layout.navbar.authenticated": ["<div>legacy menu</div>"]})

    assert "legacy menu" in html


@pytest.mark.parametrize("host", ["fonts.googleapis.com", "fonts.gstatic.com"])
def test_no_font_comes_from_a_third_party(host):
    assert host not in TEMPLATE.read_text()


def test_a_page_names_itself_before_the_site():
    from jinja2 import DictLoader

    app = Flask(__name__)
    app.config["SITE_NAME"] = "Demo hub"
    app.jinja_loader = DictLoader(
        {
            "base_template.html": TEMPLATE.read_text(),
            "page.html": "{% extends 'base_template.html' %}"
            "{% block title %}Datasets{% endblock %}",
            "by_variable.html": "{% extends 'base_template.html' %}",
        }
    )
    app.jinja_env.globals.update(
        SPLENT_APP="demo_app",
        flashes=lambda: "",
        get_template_hooks=lambda name: [],
        current_user=SimpleNamespace(
            is_authenticated=False, is_anonymous=True, email=""
        ),
    )
    from flask import render_template

    with app.test_request_context("/"):
        named = render_template("page.html")
        by_variable = render_template("by_variable.html", title="Files")

    assert "<title>Datasets · Demo hub</title>" in named
    assert "<title>Files · Demo hub</title>" in by_variable


def test_a_page_keeps_the_variables_its_view_passed():
    """The shell's own top-level names never reach a page's blocks.

    It set ``sections`` to the menu registry, so a panel listing its own
    ``sections`` iterated the menu's dicts and failed on ``s.id``.
    """
    from flask import render_template
    from jinja2 import DictLoader

    app = Flask(__name__)
    app.config["SITE_NAME"] = "Demo hub"
    app.jinja_loader = DictLoader(
        {
            "base_template.html": TEMPLATE.read_text(),
            "list.html": "{% extends 'base_template.html' %}{% block content %}"
            "{% for s in sections %}[{{ s.id }}]{% endfor %}"
            "{{ signed_in }}|{{ who }}|{{ page_title }}|{{ navbar_items }}"
            "{% endblock %}",
        }
    )
    app.jinja_env.globals.update(
        SPLENT_APP="demo_app",
        flashes=lambda: "",
        get_template_hooks=lambda name: [],
        menu_sections=lambda: [MAIN],
        user_menu_sections=lambda: [],
        current_user=SimpleNamespace(
            is_authenticated=True, is_anonymous=False, email="a@b.c"
        ),
    )
    with app.test_request_context("/"):
        html = render_template(
            "list.html",
            sections=[SimpleNamespace(id=7)],
            signed_in="view-signed-in",
            who="view-who",
            page_title="view-title",
            navbar_items="view-items",
        )

    assert "[7]" in html
    assert "view-signed-in|view-who|view-title|view-items" in html


def test_a_page_names_its_one_address_and_its_description():
    html = _render(
        page="{% set canonical_url = 'https://hub.example/doi/1/' %}"
        "{% set meta_description = 'Rain in \"Jerez\"' %}"
    )

    assert '<link rel="canonical" href="https://hub.example/doi/1/">' in html
    assert 'content="Rain in &#34;Jerez&#34;"' in html


def test_a_page_that_names_neither_links_no_address():
    html = _render()

    assert 'rel="canonical"' not in html
    assert "App generated with SPLENT" in html


def test_what_features_register_for_this_shell_is_loaded():
    """A script registered with shell="app" reached no page of a product."""
    source = TEMPLATE.read_text(encoding="utf-8")
    head, body = source.split("</head>")
    for kind, part in (("css", head), ("js", body)):
        call = f'{{{{ render_assets("{kind}", shell="app") }}}}'
        assert call in part
        assert part.index(call) < part.index(
            f'slot("layout.{"head.css" if kind == "css" else "scripts"}") }}}}'
        )
    # The other tests draw it without render_assets, as an older framework does.
    assert source.count("{% if render_assets is defined %}") == 2


@pytest.mark.parametrize(
    ("page", "title"),
    [
        ("{% block title %}Files{% endblock %}", "Files · Demo hub"),
        ("{% block title %}Log in · Demo hub{% endblock %}", "Log in · Demo hub"),
        ("{% block title %}Demo hub{% endblock %}", "Demo hub"),
        ("", "Demo hub"),
    ],
)
def test_the_title_names_the_site_once(page, title):
    assert f"<title>{title}</title>" in _render(page=page)
