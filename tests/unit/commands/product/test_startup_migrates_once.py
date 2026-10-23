"""The start of a product migrates once, under a lock (PL-7).

scripts/03_initialize_migrations.sh and 04_handle_migrations.sh both ran
db:upgrade, so every start built the app and migrated twice, and 03 counted
the tables outside any lock to decide whether to seed. Run here for real
against a stub splent that logs what it is asked.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader

TEMPLATES = (
    Path(__file__).resolve().parents[4] / "src" / "splent_cli" / "templates" / "product"
)

# db:upgrade finds the database empty when the test says so, and leaves the
# marker it is given, as the real one does under its lock.
STUB_SPLENT = """#!/bin/bash
echo "$*" >> "$SPLENT_LOG"
if [ "$1" = "db:seed" ]; then
    echo "SPLENT_SEEDING_FRESH_DB=${SPLENT_SEEDING_FRESH_DB:-}" >> "$SPLENT_LOG.env"
fi
if [ "$1" = "db:upgrade" ] && [ "$2" = "--fresh-marker" ] && [ -n "$EMPTY_DB" ]; then
    : > "$3"
fi
exit 0
"""


def _render(name, marker):
    text = (
        Environment(loader=FileSystemLoader(str(TEMPLATES)))
        .get_template(name)
        .render(product_name="test_app")
    )
    return text.replace("/tmp/splent_fresh_db", str(marker))


@pytest.fixture
def start(tmp_path):
    """Run 03 and then 04 as the entrypoint does; the commands they ran."""
    if shutil.which("bash") is None:
        pytest.skip("bash not available")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "splent"
    stub.write_text(STUB_SPLENT)
    stub.chmod(0o755)
    marker = tmp_path / "splent_fresh_db"
    log = tmp_path / "splent.log"

    def run(*, empty_db, seed, stale_marker=False):
        if stale_marker:
            marker.write_text("")
        env = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "SPLENT_LOG": str(log),
            "RUN_DB_SEED": "true" if seed else "false",
        }
        if empty_db:
            env["EMPTY_DB"] = "1"
        for name in (
            "product_03_initialize_migrations.sh.j2",
            "product_04_handle_migrations.sh.j2",
        ):
            script = tmp_path / name.removesuffix(".j2")
            script.write_text(_render(name, marker))
            subprocess.run(["bash", str(script)], env=env, check=True)
        lines = log.read_text().splitlines() if log.exists() else []
        log.unlink(missing_ok=True)
        return lines, marker

    return run


def test_an_existing_database_is_migrated_once_and_not_seeded(start):
    commands, marker = start(empty_db=False, seed=True)

    assert commands == [f"db:upgrade --fresh-marker {marker}"]


def test_an_empty_database_is_migrated_once_then_seeded(start):
    commands, marker = start(empty_db=True, seed=True)

    assert commands == [f"db:upgrade --fresh-marker {marker}", "db:seed -y"]
    assert not marker.exists()


def test_the_seed_says_it_is_the_start_seeding_a_fresh_database(start, tmp_path):
    """db:seed refuses production, in its own container too, unless the
    start says so (FW-8)."""
    start(empty_db=True, seed=True)

    seeded_with = (tmp_path / "splent.log.env").read_text().splitlines()
    assert seeded_with == ["SPLENT_SEEDING_FRESH_DB=1"]


def test_without_run_db_seed_an_empty_database_is_not_seeded(start):
    commands, marker = start(empty_db=True, seed=False)

    assert commands == [f"db:upgrade --fresh-marker {marker}"]
    assert not marker.exists()


def test_a_marker_left_by_a_crashed_start_does_not_seed(start):
    commands, _ = start(empty_db=False, seed=True, stale_marker=True)

    assert "db:seed -y" not in commands


def test_the_scripts_ask_for_no_second_upgrade():
    script = (TEMPLATES / "product_04_handle_migrations.sh.j2").read_text()
    code = [line for line in script.splitlines() if not line.lstrip().startswith("#")]
    assert not any("db:upgrade" in line for line in code)
