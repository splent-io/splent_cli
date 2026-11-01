"""The start of a product migrates once, under a lock (PL-7).

scripts/03_initialize_migrations.sh and 04_handle_migrations.sh both ran
db:upgrade, so every start built the app and migrated twice, and 03 counted
the tables outside any lock to decide whether to seed. Production is never
seeded. Run here for real against a stub splent that logs what it is asked,
and a stub python3 that says whether that CLI has the lock.

A deploy agent that migrates in a step of its own (autodeploy's one-off
container) needs the web container's start to leave the schema alone, or
to refuse to serve on one that is behind: SPLENT_MIGRATE_ON_START.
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
# --help says whether the CLI has the command; a CLI older than the storage
# has no storage:migrate.
if [ "$2" = "--help" ]; then
    [ "$1" = "storage:migrate" ] && [ -n "$OLD_CLI" ] && exit 2
    exit 0
fi
echo "$*" >> "$SPLENT_LOG"
if [ "$1" = "db:upgrade" ] && [ "$2" = "--fresh-marker" ] && [ -n "$EMPTY_DB" ]; then
    : > "$3"
fi
if [ "$1" = "db:status" ] && [ -n "$SCHEMA_BEHIND" ]; then
    exit 1
fi
exit 0
"""

# 03 asks python3 whether the installed CLI has splent_cli.utils.migration_lock,
# and, to check the schema, whether its db:status has --check.
STUB_PYTHON = """#!/bin/bash
case "$*" in
    *migration_lock*) [ -z "$OLD_CLI" ] ;;
    *db_status*) [ -z "$OLD_CLI" ] ;;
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

    def run(
        *,
        empty_db,
        seed,
        stale_marker=False,
        splent_env="dev",
        old_cli=False,
        migrate=None,
        schema_behind=False,
        refused=False,
    ):
        if stale_marker:
            marker.write_text("")
        env = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "SPLENT_LOG": str(log),
            "RUN_DB_SEED": "true" if seed else "false",
            "SPLENT_ENV": splent_env,
        }
        env.pop("SPLENT_MIGRATE_ON_START", None)
        if empty_db:
            env["EMPTY_DB"] = "1"
        if old_cli:
            env["OLD_CLI"] = "1"
        if migrate is not None:
            env["SPLENT_MIGRATE_ON_START"] = migrate
        if schema_behind:
            env["SCHEMA_BEHIND"] = "1"
        for name in (
            "product_03_initialize_migrations.sh.j2",
            "product_04_handle_migrations.sh.j2",
        ):
            script = tmp_path / name.removesuffix(".j2")
            script.write_text(_render(name, marker))
            # The entrypoint stops at the first script that fails.
            done = subprocess.run(["bash", str(script)], env=env, capture_output=True)
            if done.returncode:
                assert refused, done.stdout.decode() + done.stderr.decode()
                break
        else:
            assert not refused, "the start went on"
        lines = log.read_text().splitlines() if log.exists() else []
        log.unlink(missing_ok=True)
        # storage:migrate runs on every start that reaches it, whatever the
        # database (test_the_storage_is_migrated_on_every_start); the cases
        # here are about the database.
        storage = [line for line in lines if line == "storage:migrate"]
        lines = [line for line in lines if line != "storage:migrate"]
        run.storage = storage
        return lines, marker

    run.storage = []
    return run


def test_the_storage_is_migrated_on_every_start(start):
    """What the features kept in the shared folders of before moves into
    their own folders of the storage: the start asks for it every time,
    and on every start but the first it finds nothing."""
    start(empty_db=False, seed=False)
    assert start.storage == ["storage:migrate"]
    start(empty_db=True, seed=True)
    assert start.storage == ["storage:migrate"]


def test_a_cli_before_the_storage_is_not_asked_to_migrate_it(start):
    """An image pinned to a CLI without storage:migrate starts all the same."""
    start(empty_db=False, seed=False, old_cli=True)
    assert start.storage == []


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


class TestADeployAgentMigrates:
    """SPLENT_MIGRATE_ON_START (PL-7): the agent ran db:upgrade before it
    started the container, so the start migrates nothing."""

    @pytest.mark.parametrize("migrate", ["upgrade", "", "true"])
    def test_upgrade_is_the_default(self, start, migrate):
        commands, marker = start(empty_db=False, seed=False, migrate=migrate)

        assert commands == [f"db:upgrade --fresh-marker {marker}"]

    def test_check_migrates_nothing_and_starts_at_head(self, start):
        commands, _ = start(empty_db=True, seed=True, migrate="check")

        assert commands == ["db:status --check"]

    def test_check_refuses_a_schema_behind_its_code(self, start):
        commands, _ = start(
            empty_db=False,
            seed=False,
            migrate=" Check ",
            schema_behind=True,
            refused=True,
        )

        assert commands == ["db:status --check"]

    def test_check_with_a_cli_that_cannot_tell_refuses(self, start):
        commands, _ = start(
            empty_db=False, seed=False, migrate="check", old_cli=True, refused=True
        )

        assert commands == []

    def test_off_migrates_and_checks_nothing(self, start):
        commands, _ = start(empty_db=True, seed=True, migrate="off")

        assert commands == []

    def test_a_word_it_does_not_know_refuses(self, start):
        commands, _ = start(
            empty_db=False, seed=False, migrate="sometimes", refused=True
        )

        assert commands == []

    def test_the_cli_it_asks_has_db_status_check(self):
        from splent_cli.commands.database.db_status import db_status

        script = (TEMPLATES / "product_03_initialize_migrations.sh.j2").read_text()
        assert "db_status.params" in script
        assert any(p.name == "check" for p in db_status.params)
