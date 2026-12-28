"""The product dev extra carries what feature:test needs inside the dev image.

Dockerfile.dev installs <product>[dev]; the e2e tests a feature scaffolds
import splent_framework.selenium.common, which imports selenium and
webdriver_manager, and 'splent product:locust' needs locust. Nothing else installs
them, so a product scaffolded today must declare all three.
"""

import tomllib
from pathlib import Path

from jinja2 import Environment, FileSystemLoader

import splent_cli

TEMPLATES = Path(splent_cli.__file__).parent / "templates" / "product"


def _rendered_pyproject():
    env = Environment(loader=FileSystemLoader(str(TEMPLATES)))
    text = env.get_template("product_pyproject.toml.j2").render(
        product_name="probe_app", cli_version="1.0.0", spl_name="probe_spl"
    )
    return tomllib.loads(text)


def test_dev_extra_installs_the_test_runtimes():
    dev = _rendered_pyproject()["project"]["optional-dependencies"]["dev"]
    assert "locust" in dev
    assert "selenium" in dev
    assert "webdriver-manager" in dev


def test_a_new_product_enforces_the_content_security_policy():
    """Its [tool.splent.csp] table, empty, says it reviewed what its features
    ask for, so the framework enforces the policy from the first page."""
    assert _rendered_pyproject()["tool"]["splent"]["csp"] == {}


def test_dev_image_installs_the_dev_extra():
    dockerfile = (TEMPLATES / "product_Dockerfile.dev.j2").read_text()
    assert '-e "./${SPLENT_APP_DIR}[dev]"' in dockerfile


# ---------------------------------------------------------------------------
# The deploy env example documents the proxy headers switch (FW-3)
# ---------------------------------------------------------------------------
# The framework no longer believes X-Forwarded-Prefix/Port unless
# SPLENT_TRUSTED_PROXY_HEADERS says the proxy sets them. An app mounted under
# a path behind such a proxy needs the line; nobody else should get it.


def _rendered_prod_env_example():
    env = Environment(loader=FileSystemLoader(str(TEMPLATES)))
    return env.get_template("product_.env.prod.example.j2").render(
        product_name="probe_app"
    )


def test_prod_env_example_shows_the_trusted_proxy_headers_switch():
    lines = _rendered_prod_env_example().splitlines()

    assert "# SPLENT_TRUSTED_PROXY_HEADERS=prefix" in lines


def test_the_switch_stays_off_unless_the_operator_uncomments_it(tmp_path):
    from splent_cli.commands.product.product_build import load_env_file_with_markers

    example = tmp_path / ".env.prod.example"
    example.write_text(_rendered_prod_env_example())

    values, tunable = load_env_file_with_markers(str(example))

    assert "SPLENT_TRUSTED_PROXY_HEADERS" not in values
    assert "SPLENT_TRUSTED_PROXY_HEADERS" not in tunable
    # The comment does not steal the marker of the key that follows it.
    assert "SPLENT_WEB_BIND_HOST" in tunable
