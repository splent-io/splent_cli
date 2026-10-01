"""The CLI's own Compose stack (docker/docker-compose.yml)."""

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
