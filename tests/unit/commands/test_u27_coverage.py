"""splent coverage on legacy modules/ products, and its guards on composed ones.

The command runs pytest-cov on <product>/src/<product>/modules. A product
composed from features has no such directory: the command used to run pytest
on a missing path and blame the tests, and a missing module exited 0, so a CI
step following the docs passed without running anything.
"""

import os

import pytest
from click.testing import CliRunner

from splent_cli.commands import coverage as mod


class Done:
    def __init__(self, returncode):
        self.returncode = returncode


@pytest.fixture
def product(workspace, monkeypatch):
    monkeypatch.setenv("SPLENT_APP", "test_app")
    (workspace / "test_app").mkdir()
    return workspace / "test_app"


@pytest.fixture
def modules_dir(product):
    path = product / "src" / "test_app" / "modules"
    (path / "auth" / "tests").mkdir(parents=True)
    return path


@pytest.fixture
def pytest_run(monkeypatch):
    state = {"calls": [], "rc": 0}

    def fake_run(cmd, **kwargs):
        state["calls"].append(list(cmd))
        return Done(state["rc"])

    monkeypatch.setattr(mod, "run", fake_run)
    return state


def test_composed_product_points_to_feature_test(product, pytest_run):
    result = CliRunner(mix_stderr=False).invoke(mod.coverage, [])

    assert result.exit_code == 1
    assert "test_app has no modules/ directory" in result.stderr
    assert "splent feature:test" in result.stderr
    assert "splent product:test" in result.stderr
    assert "tests may be failing" not in result.output + result.stderr
    assert pytest_run["calls"] == []


def test_composed_product_with_module_argument_gets_the_same_hint(product, pytest_run):
    result = CliRunner(mix_stderr=False).invoke(mod.coverage, ["splent_feature_auth"])

    assert result.exit_code == 1
    assert "splent feature:test" in result.stderr
    assert pytest_run["calls"] == []


def test_missing_module_exits_1(modules_dir, pytest_run):
    result = CliRunner(mix_stderr=False).invoke(mod.coverage, ["nope"])

    assert result.exit_code == 1
    assert "Module 'nope' does not exist." in result.stderr
    assert pytest_run["calls"] == []


def test_all_modules_argv(modules_dir, pytest_run):
    result = CliRunner(mix_stderr=False).invoke(mod.coverage, [])

    assert result.exit_code == 0, result.output + result.stderr
    assert "Running coverage for all modules..." in result.output
    path = str(modules_dir)
    assert pytest_run["calls"] == [
        ["pytest", "--ignore-glob=*selenium*", f"--cov={path}", path]
    ]


def test_named_module_with_html(modules_dir, pytest_run):
    result = CliRunner(mix_stderr=False).invoke(mod.coverage, ["auth", "--html"])

    assert result.exit_code == 0, result.output + result.stderr
    assert "Running coverage for the 'auth' module..." in result.output
    path = os.path.join(str(modules_dir), "auth")
    assert pytest_run["calls"] == [
        [
            "pytest",
            "--ignore-glob=*selenium*",
            f"--cov={path}",
            path,
            "--cov-report",
            "html",
        ]
    ]


def test_failing_tests_exit_1(modules_dir, pytest_run):
    pytest_run["rc"] = 1
    result = CliRunner(mix_stderr=False).invoke(mod.coverage, [])

    assert result.exit_code == 1
    assert "Coverage run failed (tests may be failing)." in result.output


def test_requires_a_product(workspace, pytest_run):
    result = CliRunner(mix_stderr=False).invoke(mod.coverage, [])

    assert result.exit_code == 1
    assert "No product selected" in result.output
    assert pytest_run["calls"] == []
