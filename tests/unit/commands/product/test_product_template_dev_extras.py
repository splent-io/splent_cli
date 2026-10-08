"""The product dev extra carries what feature:test needs inside the dev image.

Dockerfile.dev installs <product>[dev]; the e2e tests a feature scaffolds
import splent_framework.selenium.common, which imports selenium and
webdriver_manager, and 'splent locust' needs locust. Nothing else installs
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


def test_dev_image_installs_the_dev_extra():
    dockerfile = (TEMPLATES / "product_Dockerfile.dev.j2").read_text()
    assert '-e "./{{ product_name }}[dev]"' in dockerfile
