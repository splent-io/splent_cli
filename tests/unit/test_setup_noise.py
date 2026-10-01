"""Noise a new user should not see during make setup and the first derive."""

from pathlib import Path

import yaml

CLI_ROOT = Path(__file__).resolve().parents[2]


def test_cli_stack_has_its_own_project_name():
    """Unnamed, the project was "docker" (the folder holding the file), shared
    with every other stack kept in a docker/ folder on the machine."""
    compose = yaml.safe_load((CLI_ROOT / "docker" / "docker-compose.yml").read_text())
    assert compose.get("name") == "splent_cli"


def test_docker_up_replaces_a_container_left_by_the_old_project():
    makefile = (CLI_ROOT / "makefiles" / "Makefile.setup").read_text()
    docker_up = makefile.split("\ndocker-up:", 1)[1].split("\n\n", 1)[0]
    assert "_drop-legacy-cli" in docker_up


def test_compile_assets_silences_the_npm_upgrade_notice():
    """npm advertised a new major version in the middle of every first derive."""
    script = (
        CLI_ROOT / "src/splent_cli/templates/product/product_01_compile_assets.sh.j2"
    ).read_text()
    assert "--no-update-notifier" in script
