"""The containers reap their children and leave nothing of root's in the
working copies.

- The CLI's container and the product's web container had a PID 1 that
  never reaps (runuser ... tail, tail), and after two days the CLI's held
  18,000 zombies, its pids limit: docker exec failed with "procReady not
  received" and every release stopped.
- The product's dev server ran as root, so its bytecode, its uploads and
  the session store under /tmp were root's: the next release could not
  rewrite the files, and the tests, run as the workspace's owner, could not
  write a session.
- Flask's reloader restarted the app on any *.py, *.pyc or *.zip written
  under a directory it watches, a zip the app itself wrote in the middle of
  a request included.
"""

import subprocess
from pathlib import Path

import pytest
import yaml

from splent_cli.utils.template_drift import product_ctx, render_template

CLI_ROOT = Path(__file__).resolve().parents[2]
APP = "probe_app"


@pytest.fixture(autouse=True)
def _own_templates(tmp_path, monkeypatch):
    """The templates of the CLI under test: with a WORKING_DIR holding a
    splent_cli checkout, that checkout's are read instead."""
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))


def _render(name: str) -> str:
    return render_template(f"product/{name}", product_ctx(APP))


def test_the_cli_container_has_an_init():
    compose = yaml.safe_load((CLI_ROOT / "docker" / "docker-compose.yml").read_text())
    assert compose["services"]["cli"]["init"] is True


def test_the_products_web_container_has_an_init_and_keeps_bytecode_out():
    compose = yaml.safe_load(_render("product_docker-compose.dev.yml.j2"))
    web = compose["services"][f"{APP}_web"]
    assert web["init"] is True
    assert web["environment"]["PYTHONPYCACHEPREFIX"] == "/tmp/splent-pycache"


@pytest.mark.parametrize(
    "template",
    [
        "product_00_core_requirements_dev.sh.j2",
        "product_00_install_features.sh.j2",
        "product_01_compile_assets.sh.j2",
        "product_05_0_start_app_dev.sh.j2",
    ],
)
def test_the_start_scripts_are_valid_bash(template, tmp_path):
    script = tmp_path / "script.sh"
    script.write_text(_render(template))
    assert subprocess.run(["bash", "-n", str(script)]).returncode == 0


def test_the_app_runs_as_the_workspaces_owner():
    script = _render("product_05_0_start_app_dev.sh.j2")
    assert 'owner_uid="$(stat -c %u /workspace)"' in script
    assert "setpriv --reuid=" in script
    assert '"${as_owner[@]}" watchmedo auto-restart' in script
    # What root left in the product and under /tmp goes back first.
    assert (
        f"for path in /workspace/${{SPLENT_APP_DIR:-{APP}}} /workspace/uploads; do"
        in script
    )
    assert "find /tmp -mindepth 1 -maxdepth 1 -user 0" in script


def test_webpack_runs_as_the_workspaces_owner():
    script = _render("product_01_compile_assets.sh.j2")
    assert '"${as_owner[@]}" splent feature:compile --watch' in script


def test_pip_output_goes_back_to_the_workspaces_owner():
    assert 'for path in "${install_paths[@]}"; do' in _render(
        "product_00_install_features.sh.j2"
    )
    assert "/workspace/splent_framework /workspace/splent_cli" in _render(
        "product_00_core_requirements_dev.sh.j2"
    )


def test_the_reloader_ignores_what_the_app_writes():
    script = _render("product_05_0_start_app_dev.sh.j2")
    exclude = script.split('EXCLUDE="', 1)[1].split('"', 1)[0].split(":")
    for pattern in ("*/instance/*", "*/uploads/*", "*/__pycache__/*"):
        assert pattern in exclude
    assert '--exclude-patterns "$EXCLUDE"' in script


def test_the_reloader_excludes_no_pattern_it_watches():
    # Werkzeug's reloader watches *.py, *.pyc and *.zip; watchdog 4 and later
    # raise when one pattern is both watched and excluded, in the thread that
    # reloads, which then dies at the first change.
    script = _render("product_05_0_start_app_dev.sh.j2")
    exclude = script.split('EXCLUDE="', 1)[1].split('"', 1)[0].split(":")
    assert not {"*.py", "*.pyc", "*.zip"} & set(exclude)


# ── The tests' own database server ───────────────────────────────────


def test_the_tests_have_a_database_server_in_memory():
    compose = yaml.safe_load(_render("product_docker-compose.dev.yml.j2"))
    db_test = compose["services"][f"{APP}_db_test"]

    assert db_test["tmpfs"] == ["/var/lib/mysql"]
    flags = db_test["command"]
    assert "--innodb-flush-log-at-trx-commit=0" in flags
    assert "--skip-log-bin" in flags
    # development's server keeps its data on a volume, durable
    assert "tmpfs" not in compose["services"][f"{APP}_db"]
    web = compose["services"][f"{APP}_web"]
    assert web["depends_on"][f"{APP}_db_test"]["condition"] == "service_healthy"


def test_the_file_that_has_the_tests_server_names_it():
    # product:sync-template updates .env.dev.example and never the compose, so
    # a name in the first one reached products without the server.
    compose = yaml.safe_load(_render("product_docker-compose.dev.yml.j2"))
    named = compose["services"][f"{APP}_web"]["environment"]["MARIADB_TEST_HOSTNAME"]

    assert named in compose["services"]
    assert "MARIADB_TEST_HOSTNAME" not in _render("product_.env.dev.example.j2")


def test_the_test_database_is_created_on_the_tests_server():
    script = _render("product_02_1_db_create_db_test.sh.j2")

    assert 'TEST_HOST="${MARIADB_TEST_HOSTNAME:-$MARIADB_HOSTNAME}"' in script
    assert 'mariadb -h "$TEST_HOST"' in script
    assert '-h "$MARIADB_HOSTNAME"' not in script


def test_the_neutral_app_hands_the_tests_server_on():
    from splent_cli.services import neutral_app

    assert "MARIADB_TEST_HOSTNAME" in neutral_app.DATABASE_KEYS


def test_the_chrome_node_runs_several_browsers_for_the_ui_audit():
    compose = yaml.safe_load(_render("product_docker-compose.dev.yml.j2"))
    env = compose["services"][f"{APP}_selenium_chrome"]["environment"]

    assert env["SE_NODE_MAX_SESSIONS"] == "${SPLENT_BROWSER_SESSIONS:-4}"
    assert env["SE_NODE_OVERRIDE_MAX_SESSIONS"] == "true"
