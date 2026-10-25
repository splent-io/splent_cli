"""Commands that need the product's app run where the app's dependencies are.

Building the app imports what the features declare, which the product's
image installs and the CLI's does not. From the CLI container, db:upgrade,
db:seed and the features' own commands died on the first such import
(uvlhub's identities needs authlib).
"""

import pytest
from click.testing import CliRunner

from splent_cli import cli as cli_module
from splent_cli.services import web_container


@pytest.fixture
def from_the_cli_container(monkeypatch, workspace):
    monkeypatch.setenv("SPLENT_CONTAINER", "cli")
    # The selected product, as product:select leaves it: no override.
    (workspace / ".env").write_text("SPLENT_APP=hub_app\n")
    monkeypatch.setenv("SPLENT_APP", "hub_app")
    # Feature commands are discovered by building the app; nothing to find here.
    monkeypatch.setattr(cli_module.SPLENTCLI, "_load_feature_commands", lambda self: {})
    delegated = []

    def delegate(product, argv):
        delegated.append((product, argv))
        return 7

    monkeypatch.setattr(web_container, "delegate", delegate)
    return delegated


def _app_needs(monkeypatch, module="authlib"):
    """Building the app fails the way it does without a feature's package."""

    def build():
        try:
            raise ModuleNotFoundError(f"No module named '{module}'", name=module)
        except ModuleNotFoundError as e:
            raise RuntimeError(
                "Cannot import splent_io.splent_feature_identities"
            ) from e

    monkeypatch.setattr("splent_cli.utils.dynamic_imports.get_app", build)


def test_an_app_command_runs_in_the_web_container_when_a_package_is_missing_here(
    from_the_cli_container, monkeypatch
):
    monkeypatch.setattr(web_container, "running", lambda name: name == "hub_app_web")
    _app_needs(monkeypatch)

    result = CliRunner().invoke(cli_module.cli, ["db:status"])

    assert from_the_cli_container == [("hub_app", ["db:status"])]
    assert result.exit_code == 7


def test_its_arguments_go_along(from_the_cli_container, monkeypatch):
    monkeypatch.setattr(web_container, "running", lambda name: True)
    _app_needs(monkeypatch)

    CliRunner().invoke(cli_module.cli, ["db:reset", "-y"])

    assert from_the_cli_container == [("hub_app", ["db:reset", "-y"])]


def test_an_app_that_builds_here_runs_here(from_the_cli_container, monkeypatch):
    """db:migrate formats the migrations it writes with the CLI's ruff, which
    the product's image does not have."""
    monkeypatch.setattr(web_container, "running", lambda name: True)
    built = []

    class _App:
        def app_context(self):
            built.append(True)
            raise SystemExit(0)

    monkeypatch.setattr("splent_cli.utils.dynamic_imports.get_app", lambda: _App())

    CliRunner().invoke(cli_module.cli, ["db:status"])

    assert from_the_cli_container == []
    assert built == [True]


def test_a_feature_command_this_container_cannot_see_is_delegated(
    from_the_cli_container, monkeypatch
):
    monkeypatch.setattr(web_container, "running", lambda name: True)

    CliRunner().invoke(cli_module.cli, ["feature:hubcatalog", "rebuild", "--all"])

    assert from_the_cli_container == [
        ("hub_app", ["feature:hubcatalog", "rebuild", "--all"])
    ]


def test_without_the_web_container_a_missing_dependency_says_what_to_do(
    from_the_cli_container, monkeypatch
):
    monkeypatch.setattr(web_container, "running", lambda name: False)
    _app_needs(monkeypatch)

    result = CliRunner().invoke(cli_module.cli, ["db:status"])

    assert from_the_cli_container == []
    assert result.exit_code != 0
    assert "authlib" in result.output
    assert "product:up" in result.output


def test_inside_the_product_container_nothing_is_delegated(
    from_the_cli_container, monkeypatch
):
    monkeypatch.setenv("SPLENT_CONTAINER", "product")
    monkeypatch.setattr(web_container, "running", lambda name: True)
    _app_needs(monkeypatch)

    result = CliRunner().invoke(cli_module.cli, ["db:status"])

    assert from_the_cli_container == []
    assert "authlib" in result.output
