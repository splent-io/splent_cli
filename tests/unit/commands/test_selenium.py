"""splent selenium on products without a modules/ directory and inside containers."""

from pathlib import Path

import pytest
from click.testing import CliRunner

from splent_cli.commands import selenium as mod


@pytest.fixture
def product(workspace, monkeypatch):
    monkeypatch.setenv("SPLENT_APP", "test_app")
    (workspace / "test_app").mkdir()
    return workspace / "test_app"


def test_composed_product_points_to_feature_test(product):
    """No modules/ directory: say where the e2e tests live and exit 1, no traceback."""
    runner = CliRunner(mix_stderr=False)
    result = runner.invoke(mod.selenium, [])

    assert result.exit_code == 1
    assert "test_app has no modules/ directory" in result.output
    assert "splent feature:test --e2e" in result.output
    assert "Traceback" not in (result.output + result.stderr)
    assert "FileNotFoundError" not in (result.output + result.stderr)


def test_composed_product_with_module_argument_gets_the_same_hint(product):
    runner = CliRunner(mix_stderr=False)
    result = runner.invoke(mod.selenium, ["auth"])

    assert result.exit_code == 1
    assert "splent feature:test --e2e" in result.output


def test_refusal_inside_the_cli_container_exits_1(product, monkeypatch):
    (product / "src" / "test_app" / "modules").mkdir(parents=True)
    monkeypatch.setattr(mod.context, "workspace", lambda: Path("/workspace"))
    runner = CliRunner(mix_stderr=False)
    result = runner.invoke(mod.selenium, [])

    assert result.exit_code == 1
    assert "Docker environment" in result.output


def test_refusal_inside_vagrant_exits_1(product, monkeypatch):
    (product / "src" / "test_app" / "modules").mkdir(parents=True)
    monkeypatch.setattr(mod.context, "workspace", lambda: Path("/vagrant"))
    runner = CliRunner(mix_stderr=False)
    result = runner.invoke(mod.selenium, [])

    assert result.exit_code == 1
    assert "Vagrant environment" in result.output


def test_local_run_without_tests_reports_nothing_to_run(product):
    (product / "src" / "test_app" / "modules").mkdir(parents=True)
    runner = CliRunner(mix_stderr=False)
    result = runner.invoke(mod.selenium, [])

    assert result.exit_code == 0
    assert "No Selenium tests found" in result.output
