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


class _Done:
    def __init__(self, returncode):
        self.returncode = returncode


def _module_with_selenium_test(product, name):
    tests = product / "src" / "test_app" / "modules" / name / "tests"
    tests.mkdir(parents=True)
    path = tests / "test_selenium.py"
    path.write_text("")
    return str(path)


def test_every_module_file_is_run(product, monkeypatch):
    """One python process per file: python a.py b.py would run only a.py."""
    paths = {
        _module_with_selenium_test(product, "auth"),
        _module_with_selenium_test(product, "notes"),
    }
    calls = []
    monkeypatch.setattr(
        mod, "run", lambda cmd, **kwargs: calls.append(list(cmd)) or _Done(0)
    )
    result = CliRunner(mix_stderr=False).invoke(mod.selenium, [])

    assert result.exit_code == 0, result.output + result.stderr
    assert sorted(calls) == sorted(["python", p] for p in paths)


def test_a_failure_still_runs_the_rest_and_exits_1(product, monkeypatch):
    failing = _module_with_selenium_test(product, "auth")
    passing = _module_with_selenium_test(product, "notes")
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return _Done(1 if cmd[-1] == failing else 0)

    monkeypatch.setattr(mod, "run", fake_run)
    result = CliRunner(mix_stderr=False).invoke(mod.selenium, [])

    assert result.exit_code == 1
    assert ["python", passing] in calls
    assert ["python", failing] in calls
    assert "Selenium tests failed" in result.output
    assert failing in result.output


def test_named_module_runs_only_its_file(product, monkeypatch):
    auth = _module_with_selenium_test(product, "auth")
    _module_with_selenium_test(product, "notes")
    calls = []
    monkeypatch.setattr(
        mod, "run", lambda cmd, **kwargs: calls.append(list(cmd)) or _Done(0)
    )
    result = CliRunner(mix_stderr=False).invoke(mod.selenium, ["auth"])

    assert result.exit_code == 0, result.output + result.stderr
    assert calls == [["python", auth]]
