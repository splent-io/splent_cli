"""What templates/ui_audit/measure.js finds, in a real browser.

A page with one known fault each. They need a Selenium grid, so they run in a
product's web container, which has one, and are skipped everywhere else:

    SPLENT_APP=<product> docker exec <product>_web pytest \
        /workspace/splent_cli/tests/integration/test_ui_audit_browser.py
"""

import os
import urllib.parse

import pytest

from splent_cli.services import ui_audit

GRID = os.getenv("SELENIUM_GRID_URL")
pytestmark = pytest.mark.skipif(not GRID, reason="needs a Selenium grid")

CLEAN = (
    "<!doctype html><title>t</title>"
    "<meta name='viewport' content='width=device-width, initial-scale=1'>"
    "<body style='margin:0'>"
)


def logo(color: str) -> str:
    """A picture with transparency around a square of COLOR."""
    svg = (
        "<svg xmlns='http://www.w3.org/2000/svg' width='80' height='80'>"
        f"<rect width='30' height='30' fill='{color}'/></svg>"
    )
    return "data:image/svg+xml," + urllib.parse.quote(svg)


@pytest.fixture(scope="module")
def browser():
    grid = ui_audit.Grid(GRID)
    session = grid.open(390, 844)
    yield grid, session
    grid.close(session)


def measure(browser, body, *, dark=False, ignore=()):
    grid, session = browser
    grid.go(session, "data:text/html," + urllib.parse.quote(CLEAN + body))
    return grid.run(
        session,
        ui_audit.MEASURE.read_text(),
        {
            "dark": dark,
            "ignore": list(ignore),
            "minContrast": ui_audit.MIN_CONTRAST,
            "minImageContrast": ui_audit.MIN_IMAGE_CONTRAST,
        },
    )


def keys(page, kind):
    return [item["key"] for item in page["found"][kind]]


def test_a_clean_page_finds_nothing(browser):
    page = measure(
        browser, "<p style='color:#000;background:#fff'>Plain readable text</p>"
    )
    assert not any(page["found"].values())
    assert page["overflow"] <= 1


def test_a_page_wider_than_the_screen(browser):
    page = measure(browser, "<div class='wide' style='width:900px;height:20px'></div>")
    assert page["overflow"] > 1
    assert keys(page, "beyond") == ["div.wide"]


def test_what_scrolls_inside_a_box_does_not_count(browser):
    page = measure(
        browser,
        "<div style='overflow-x:auto'><div style='width:900px;height:20px'></div></div>",
    )
    assert page["overflow"] <= 1
    assert not keys(page, "beyond")


def test_cut_off_by_its_container(browser):
    page = measure(
        browser,
        "<div class='cut' style='width:50px;overflow:hidden;white-space:nowrap'>"
        "A sentence that does not fit at all</div>",
    )
    assert keys(page, "clipped") == ["div.cut"]


def test_an_ellipsis_says_it_was_cut_on_purpose(browser):
    page = measure(
        browser,
        "<div style='width:50px;overflow:hidden;white-space:nowrap;text-overflow:ellipsis'>"
        "A sentence that does not fit at all</div>",
    )
    assert not keys(page, "clipped")


def test_squeezed_to_one_word_per_line(browser):
    page = measure(
        browser,
        "<div class='narrow' style='width:40px;font-size:14px'>"
        "International conference on software product lines</div>",
    )
    assert keys(page, "crushed") == ["div.narrow"]


def test_what_overflows_its_card(browser):
    page = measure(
        browser,
        "<div class='card' style='width:100px'><div class='in' style='width:200px;height:9px'>"
        "</div></div>",
    )
    assert keys(page, "spill") == ["div.card <- div.in"]


def test_a_control_under_something_else(browser):
    page = measure(
        browser,
        "<a class='under' href='#' style='display:block;width:90px;height:30px'>Go</a>"
        "<div class='over' style='position:fixed;top:0;left:0;width:200px;height:60px;"
        "background:#fff'></div>",
    )
    assert keys(page, "covered") == ["a.under under div.over"]


def test_a_control_in_a_closed_details_is_not_covered(browser):
    page = measure(
        browser,
        "<details><summary>More</summary><a href='#'>Hidden link inside</a></details>"
        "<div style='position:fixed;top:40px;left:0;width:200px;height:60px'></div>",
    )
    assert not keys(page, "covered")


def test_faint_text(browser):
    page = measure(
        browser,
        "<p class='faint' style='color:#bbb;background:#fff'>Faint text here</p>",
    )
    assert keys(page, "contrast") == ["p.faint #bbbbbb on #ffffff 1.92:1"]


def test_large_text_may_be_lighter(browser):
    page = measure(
        browser,
        "<p style='color:#888;background:#fff;font-size:30px'>Big heading text</p>",
    )
    assert not keys(page, "contrast")


def test_opacity_makes_text_fainter(browser):
    page = measure(
        browser, "<p class='o' style='color:#000;opacity:.3'>Almost gone text</p>"
    )
    assert len(keys(page, "contrast")) == 1


def test_a_disabled_control_may_be_faint(browser):
    page = measure(
        browser,
        "<button disabled style='color:#ccc;background:#fff'>Not yet here</button>",
    )
    assert not keys(page, "contrast")


def test_text_over_a_picture_cannot_be_judged(browser):
    page = measure(
        browser,
        "<div style='background:linear-gradient(#000,#fff)'>"
        "<p style='color:#888'>Over a gradient</p></div>",
    )
    assert not keys(page, "contrast")


def test_a_light_box_on_a_dark_page(browser):
    body = "<div class='box' style='width:200px;height:100px;background:#fff'></div>"
    assert keys(measure(browser, body, dark=True), "unthemed") == ["div.box #ffffff"]
    assert not keys(measure(browser, body, dark=False), "unthemed")


def test_a_picture_that_does_not_load(browser):
    page = measure(
        browser,
        "<img class='gone' src='http://localhost:1/x.png' style='width:30px;height:30px'>",
    )
    assert keys(page, "image") == ["img.gone did not load"]


def test_a_logo_that_fades_into_its_background(browser):
    body = f"<div style='background:#111'><img class='logo' width='80' height='80' src=\"{logo('#111')}\"></div>"
    assert any(
        "fades into #111111" in key for key in keys(measure(browser, body), "image")
    )


def test_a_logo_on_a_light_plate_of_its_own_does_not(browser):
    body = (
        "<div style='background:#111'>"
        f"<img width='80' height='80' style='background:#fff' src=\"{logo('#111')}\"></div>"
    )
    assert not keys(measure(browser, body), "image")


def test_what_the_product_ignores_is_not_measured(browser):
    body = "<p class='skip-me' style='color:#ddd;background:#fff'>Faint on purpose</p>"
    assert not keys(measure(browser, body, ignore=[".skip-me"]), "contrast")


def test_what_is_clipped_for_screen_readers_is_not_measured(browser):
    page = measure(
        browser,
        "<table><thead style='position:absolute;width:1px;height:1px;overflow:hidden;"
        "clip:rect(0 0 0 0)'><tr><th style='color:#ddd;background:#fff'>Hidden head</th></tr>"
        "</thead></table>",
    )
    assert not keys(page, "clipped")
    assert not keys(page, "contrast")


def test_a_long_value_in_a_field_is_not_cut_off(browser):
    page = measure(
        browser,
        "<input style='width:60px' value='A value much longer than the field that holds it'>",
    )
    assert not keys(page, "clipped")
