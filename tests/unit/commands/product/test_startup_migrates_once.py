"""The start of a product migrates once, under a lock (PL-7).

scripts/03_initialize_migrations.sh and 04_handle_migrations.sh both ran
db:upgrade, so every start built the app and migrated twice, and 03 counted
the tables outside any lock to decide whether to seed. Production is never
seeded. Run here for real against a stub splent that logs what it is asked,
and a stub python3 that says whether that CLI has the lock.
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
if [ "$1" = "db:upgrade" ] && [ "$2" = "--fresh-marker" ] && [ -n "$EMPTY_DB" ]; then
    : > "$3"
fi
exit 0
"""

# 03 asks python3 whether the installed CLI has splent_cli.utils.migration_lock.
STUB_PYTHON = """#!/bin/bash
case "$*" in
    *migration_lock*) [ -z "$OLD_CLI" ] ;;
    *) exit 2 ;;
esac
"""

# The table count 03 makes itself with a CLI older than the lock.
STUB_MARIADB = """#!/bin/bash
echo "mariadb" >> "$SPLENT_LOG"
if [ -n "$EMPTY_DB" ]; then echo 0; else echo 7; fi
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
    for name, body in (
        ("splent", STUB_SPLENT),
        ("python3", STUB_PYTHON),
        ("mariadb", STUB_MARIADB),
    ):
        stub = bin_dir / name
        stub.write_text(body)
        stub.chmod(0o755)
    marker = tmp_path / "splent_fresh_db"
    log = tmp_path / "splent.log"

    def run(*, empty_db, seed, stale_marker=False, splent_env="dev", old_cli=False):
        if stale_marker:
            marker.write_text("")
        env = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "SPLENT_LOG": str(log),
            "RUN_DB_SEED": "true" if seed else "false",
            "SPLENT_ENV": splent_env,
        }
        if empty_db:
            env["EMPTY_DB"] = "1"
        if old_cli:
            env["OLD_CLI"] = "1"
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


@pytest.mark.parametrize("splent_env", ["prod", " Production "])
def test_production_is_not_seeded_even_with_run_db_seed(start, splent_env):
    """The seeders write demo data, and db:seed refuses production."""
    commands, marker = start(empty_db=True, seed=True, splent_env=splent_env)

    assert commands == [f"db:upgrade --fresh-marker {marker}"]
    assert not marker.exists()


class TestACliOlderThanTheScript:
    """The image runs the CLI [tool.splent.runtime] pins, which may not know
    --fresh-marker yet, and the start stopped on it."""

    def test_it_migrates_once_without_the_option(self, start):
        commands, _ = start(empty_db=False, seed=True, old_cli=True)

        assert commands == ["mariadb", "db:upgrade"]

    def test_an_empty_database_is_still_seeded(self, start):
        commands, marker = start(empty_db=True, seed=True, old_cli=True)

        assert commands == ["mariadb", "db:upgrade", "db:seed -y"]
        assert not marker.exists()

    def test_the_module_it_asks_for_is_the_lock(self):
        import importlib.util

        script = (TEMPLATES / "product_03_initialize_migrations.sh.j2").read_text()
        assert "splent_cli.utils.migration_lock" in script
        assert importlib.util.find_spec("splent_cli.utils.migration_lock")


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
