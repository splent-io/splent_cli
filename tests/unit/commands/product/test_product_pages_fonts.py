"""No page product:create writes loads a font from a third party.

base_template.html stopped asking Google Fonts for Inter, and the error
pages kept asking, which an enforced Content-Security-Policy refuses.
"""

from pathlib import Path

import pytest

TEMPLATES = (
    Path(__file__).resolve().parents[4] / "src" / "splent_cli" / "templates" / "product"
)
PAGES = sorted(TEMPLATES.glob("product_*.html"))


def test_the_pages_are_there():
    assert {p.name for p in PAGES} >= {
        "product_base_template.html",
        "product_400.html",
        "product_401.html",
        "product_404.html",
        "product_500.html",
    }


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
@pytest.mark.parametrize("host", ["fonts.googleapis.com", "fonts.gstatic.com"])
def test_no_page_loads_a_font_from_a_third_party(page, host):
    assert host not in page.read_text()
