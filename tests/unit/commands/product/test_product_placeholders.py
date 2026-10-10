"""__PRODUCT__ in a feature's value resolves the same in every production file.

product:env --merge --prod replaced the plain name only, so a feature that
points at ``__PRODUCT___web`` (its product's web container) got the
development container's name in .env.deploy.
"""

import pytest

from splent_cli.commands.product.product_build import resolve_product_placeholders


@pytest.mark.parametrize(
    "value, prod, expected",
    [
        ("http://__PRODUCT___web:5000", True, "http://shop_web_deploy:5000"),
        ("http://__PRODUCT___web:5000", False, "http://shop_web:5000"),
        ("__PRODUCT___db_deploy", True, "shop_db_deploy"),
        ("http://__PRODUCT___autodeploy:8080", True, "http://shop_autodeploy:8080"),
        ("plain", True, "plain"),
    ],
)
def test_the_placeholders(value, prod, expected):
    assert resolve_product_placeholders(value, "shop", prod=prod) == expected
