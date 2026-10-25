"""A second product for one command, without touching the selection.

The workspace .env selects one product for every command, agent and release
gate. SPLENT_APP in a command's environment overrides it for that command
alone (context.active_app), so working on another product never needs
product:select:

    SPLENT_APP=other_app splent product:validate

These pin that the commands that read the product read the override, that
the ones that go into a web container go into the overridden product's, that
the CLI's own container stays on the selected product's network, and that the
selection in the workspace .env stays as it was.
"""

import json
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from splent_cli import cli as cli_module
from splent_cli.commands.feature import feature_test
from splent_cli.services import context, web_container

SELECTED = "selected_app"
OTHER = "other_app"
ENV = f"WORKING_DIR=/workspace\nSPLENT_APP={SELECTED}\n"


def _product(workspace, name, splent_env="dev"):
    product = workspace / name
    (product / "docker").mkdir(parents=True)
    (product / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\nversion = "1.0.0"\n\n'
        "[tool.splent]\nfeatures = []\n"
    )
    (product / "docker" / ".env").write_text(
        f"SPLENT_APP={name}\nSPLENT_ENV={splent_env}\n"
    )


@pytest.fixture
def overridden(workspace, monkeypatch):
    """SELECTED is the workspace's selection, OTHER this command's."""
    _product(workspace, SELECTED)
    _product(workspace, OTHER)
    (workspace / ".env").write_text(ENV)
    monkeypatch.setenv("SPLENT_APP", OTHER)
    monkeypatch.setenv("SPLENT_CONTAINER", "cli")
    return workspace


def _selection_untouched(workspace):
    assert (workspace / ".env").read_text() == ENV
    assert context.selected_app() == SELECTED


# ---------------------------------------------------------------------------
# What reads the product reads the override
# ---------------------------------------------------------------------------


def _readers(workspace):
    from splent_cli.commands.database import db_upgrade
    from splent_cli.commands.uvl.uvl_utils import read_splent_app
    from splent_cli.utils import ci_workflow

    return {
        "require_app": context.require_app,
        # product:validate, the preflight of derive and build, product:missing
        "read_splent_app": lambda: read_splent_app(str(workspace)),
        "db:upgrade": lambda: db_upgrade._resolve_product()[1],
        "the forge workflows": ci_workflow._product,
    }


@pytest.mark.parametrize(
    "reader",
    ["require_app", "read_splent_app", "db:upgrade", "the forge workflows"],
)
def test_every_reader_reads_the_override(overridden, reader):
    assert _readers(overridden)[reader]() == OTHER
    _selection_untouched(overridden)


def test_without_an_override_they_read_the_selection(overridden, monkeypatch):
    monkeypatch.delenv("SPLENT_APP")
    for name, read in _readers(overridden).items():
        assert read() == SELECTED, name


def test_product_list_marks_the_override_active(overridden):
    from splent_cli.commands.product.product_list import product_list

    result = CliRunner().invoke(product_list, [])

    assert result.exit_code == 0, result.output
    marked = [line for line in result.output.splitlines() if "◀ active" in line]
    assert len(marked) == 1 and OTHER in marked[0]


def test_version_reports_the_overridden_product(overridden):
    from splent_cli.commands.version import version

    result = CliRunner().invoke(version, ["--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["product"]["name"] == OTHER


def test_the_production_check_reads_the_overridden_products_env(overridden):
    """feature:test and product:test refuse production. The selected product
    in development must not let the overridden one through."""
    env_file = overridden / OTHER / "docker" / ".env"
    env_file.write_text(f"SPLENT_APP={OTHER}\nSPLENT_ENV=prod\n")

    assert feature_test._is_prod_active() is True


# ---------------------------------------------------------------------------
# What goes into a web container goes into the overridden product's
# ---------------------------------------------------------------------------


def test_an_app_command_runs_in_the_overridden_products_web_container(
    overridden, monkeypatch
):
    """Even where its app builds here: the CLI's container stays on the
    selected product's network, where the other product's database is not."""
    monkeypatch.setattr(cli_module.SPLENTCLI, "_load_feature_commands", lambda self: {})
    looked_for, delegated, built = [], [], []
    monkeypatch.setattr(
        web_container, "running", lambda name: looked_for.append(name) or True
    )
    monkeypatch.setattr(
        web_container,
        "delegate",
        lambda product, argv: delegated.append((product, argv)) or 0,
    )
    monkeypatch.setattr(
        "splent_cli.utils.dynamic_imports.get_app", lambda: built.append(True)
    )

    result = CliRunner().invoke(cli_module.cli, ["db:status"])

    assert looked_for == [f"{OTHER}_web"]
    assert delegated == [(OTHER, ["db:status"])]
    assert built == []
    assert result.exit_code == 0


def test_feature_test_runs_in_the_overridden_products_container(
    overridden, monkeypatch
):
    calls = []
    monkeypatch.setattr(feature_test, "workspace_user", lambda container: [])
    monkeypatch.setattr(feature_test, "_container_running", lambda name: True)
    monkeypatch.setattr(
        feature_test,
        "run",
        lambda cmd, **k: calls.append(cmd) or SimpleNamespace(returncode=0),
    )

    with pytest.raises(SystemExit):
        feature_test._delegate_to_web_container(["auth"])

    (cmd,) = calls
    assert f"{OTHER}_web" in cmd
    assert f"SPLENT_APP={OTHER}" in cmd
    assert f"{SELECTED}_web" not in cmd
    _selection_untouched(overridden)


# ---------------------------------------------------------------------------
# A command's own option wins over both
# ---------------------------------------------------------------------------


def test_product_test_product_option_wins_and_selects_nothing(overridden, monkeypatch):
    from splent_cli.commands.product import product_test

    monkeypatch.setenv("SPLENT_APP", SELECTED)
    ran = []
    monkeypatch.setattr(
        feature_test,
        "run_tests_in_web_container",
        lambda product, argv, env=(): ran.append(product) or 0,
    )

    with pytest.raises(SystemExit):
        product_test._run_own_tests(OTHER, verbose=False)

    assert ran == [OTHER]
    assert context.active_app() == OTHER
    _selection_untouched(overridden)


def test_product_release_takes_its_product_option_with_nothing_selected(
    workspace, monkeypatch
):
    """--product names the product, so the selection does not have to."""
    from splent_cli.commands.product.product_release import product_release

    (workspace / ".env").write_text("WORKING_DIR=/workspace\n")
    monkeypatch.delenv("SPLENT_APP", raising=False)

    named = CliRunner().invoke(product_release, ["--product", "ghost_app"])
    unnamed = CliRunner().invoke(product_release, [])

    # Past the selection, to the product it names.
    assert "pyproject.toml not found in ghost_app" in named.output
    assert "no product specified" in unnamed.output
    assert named.exit_code == unnamed.exit_code == 1


# ---------------------------------------------------------------------------
# The CLI's container stays on the selected product's network
# ---------------------------------------------------------------------------


class TestTheNetworkStaysTheSelections:
    """compose.attach_self_to_network moves the one CLI container every
    command of the workspace shares: onto a product's network, and off every
    other product's. Moved for an override, it took the selected product's
    database away from whatever was running for it, a release gate included.
    """

    def _in_a_container(self, monkeypatch, networks):
        import os
        import subprocess

        real_exists = os.path.exists
        monkeypatch.setattr(
            "os.path.exists", lambda p: p == "/.dockerenv" or real_exists(p)
        )
        calls = []

        def fake(cmd, **kwargs):
            calls.append(cmd)
            if cmd[:2] == ["docker", "inspect"]:
                return subprocess.CompletedProcess([], 0, " ".join(networks), "")
            return subprocess.CompletedProcess([], 0, "", "")

        monkeypatch.setattr("splent_cli.services.compose.subprocess.run", fake)
        return calls

    def test_an_override_moves_nothing(self, overridden, monkeypatch):
        from splent_cli.services import compose

        calls = self._in_a_container(
            monkeypatch, ["splent_network", f"{SELECTED}_network"]
        )

        assert compose.attach_self_to_network(f"{OTHER}_network") is False
        assert calls == []

    def test_the_selected_product_still_moves_it(self, overridden, monkeypatch):
        from splent_cli.services import compose

        monkeypatch.setenv("SPLENT_APP", SELECTED)
        calls = self._in_a_container(monkeypatch, ["splent_network"])

        assert compose.attach_self_to_network(f"{SELECTED}_network") is True
        assert ["docker", "network", "connect", f"{SELECTED}_network"] == calls[-1][:4]

    def test_with_nothing_selected_an_override_moves_it(self, workspace, monkeypatch):
        """There is no selection to keep the network for."""
        from splent_cli.services import compose

        (workspace / ".env").write_text("WORKING_DIR=/workspace\n")
        monkeypatch.setenv("SPLENT_APP", OTHER)
        calls = self._in_a_container(monkeypatch, ["splent_network"])

        assert compose.attach_self_to_network(f"{OTHER}_network") is True
        assert ["docker", "network", "connect", f"{OTHER}_network"] == calls[-1][:4]

    def test_up_creates_the_other_products_network_without_moving(
        self, overridden, monkeypatch
    ):
        """product:up and feature:install create the network the product's
        compose files declare external, as they always did."""
        from splent_cli.services import compose

        calls = self._in_a_container(monkeypatch, [])

        compose.ensure_network(f"{OTHER}_network")

        assert not any(cmd[:3] == ["docker", "network", "connect"] for cmd in calls)
        assert not any(cmd[:3] == ["docker", "network", "disconnect"] for cmd in calls)


@pytest.mark.parametrize(
    "command",
    ["product:routes", "product:config", "product:signals", "product:console"],
)
def test_a_command_that_boots_the_app_runs_in_the_overridden_products_container(
    overridden, monkeypatch, command
):
    """SPLENT_APP=filehub_splent splent product:routes built filehub's app
    in the CLI's container, which lacks its features' packages ("needs
    qrcode"), instead of running in filehub_splent_web."""
    monkeypatch.setattr(cli_module.SPLENTCLI, "_load_feature_commands", lambda self: {})
    delegated, built = [], []
    monkeypatch.setattr(web_container, "running", lambda name: True)
    monkeypatch.setattr(
        web_container,
        "delegate",
        lambda product, argv: delegated.append((product, argv)) or 0,
    )
    monkeypatch.setattr(
        "splent_cli.utils.dynamic_imports.get_app", lambda: built.append(True)
    )

    result = CliRunner().invoke(cli_module.cli, [command])

    assert delegated == [(OTHER, [command])]
    assert built == []
    assert result.exit_code == 0


def test_a_command_that_boots_the_app_builds_the_development_one(monkeypatch):
    from splent_cli.commands.product.product_routes import product_routes

    assert product_routes.requires_app is True
    assert product_routes.boot_env == "dev"
