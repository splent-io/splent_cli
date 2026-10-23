"""product:test runs the product's own tests too, after its features'.

A product may ship tests of its own under <product>/tests, such as the
check that every URL it promises to keep is still served. Neither
product:test nor the CI's test job ran them: both ran only feature:test, so
a set of pins that broke a promised URL passed every check the product had.
"""

import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from splent_cli.commands.feature import feature_test
from splent_cli.commands.product import product_test
from tests.conftest import link_pinned_feature


def _product(workspace, name, features=("splent-io/splent_feature_auth",), tests=()):
    root = workspace / name
    (root / "docker").mkdir(parents=True)
    listed = ", ".join(f'"{f}"' for f in features)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\nversion = "1.0.0"\n'
        f"[tool.splent]\nfeatures = [{listed}]\n"
    )
    for rel in tests:
        path = root / "tests" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("def test_x():\n    pass\n")
    return root


@pytest.fixture
def ws(workspace, monkeypatch):
    """A host workspace where no web container answers printenv."""
    monkeypatch.setenv("SPLENT_CONTAINER", "cli")
    monkeypatch.setattr(
        feature_test.subprocess,
        "run",
        lambda cmd, **k: SimpleNamespace(returncode=1, stdout="", stderr=""),
    )
    return workspace


@pytest.fixture
def launches(monkeypatch):
    """Record every subprocess product:test starts; codes come from rcs.

    rcs maps the command product:test starts (feature:test or product:test)
    to its exit code.
    """
    calls = []
    rcs = {}

    def fake_run(cmd, **kwargs):
        calls.append((kwargs["env"]["SPLENT_APP"], cmd[3:], kwargs))
        return SimpleNamespace(returncode=rcs.get(cmd[3], 0))

    monkeypatch.setattr(product_test, "run", fake_run)
    return SimpleNamespace(calls=calls, rcs=rcs)


class TestTheRun:
    def test_the_own_tests_run_after_the_features(self, runner, ws, launches):
        _product(ws, "app_a", tests=("test_frozen_urls.py",))

        result = runner.invoke(product_test.product_test, ["--product", "app_a"])

        assert result.exit_code == 0, result.output
        assert [(p, cmd) for p, cmd, _ in launches.calls] == [
            ("app_a", ["feature:test"]),
            ("app_a", ["product:test", "--own-tests"]),
        ]
        cmd = launches.calls[1][2]
        assert cmd["check"] is False
        assert "its own tests (1 file(s) in tests/)" in result.output
        assert "All 1 product(s) passed." in result.output

    def test_they_run_with_the_same_interpreter(self, runner, ws, monkeypatch):
        _product(ws, "app_a", tests=("test_a.py",))
        seen = []
        monkeypatch.setattr(
            product_test,
            "run",
            lambda cmd, **k: seen.append(cmd) or SimpleNamespace(returncode=0),
        )

        runner.invoke(product_test.product_test, ["--product", "app_a", "-v"])

        assert seen[1] == [
            sys.executable,
            "-m",
            "splent_cli",
            "product:test",
            "--own-tests",
            "-v",
        ]

    def test_a_product_without_tests_runs_its_features_alone(
        self, runner, ws, launches
    ):
        _product(ws, "app_a")
        (ws / "app_a" / "tests").mkdir()
        (ws / "app_a" / "tests" / "conftest.py").write_text("")

        result = runner.invoke(product_test.product_test, ["--product", "app_a"])

        assert result.exit_code == 0, result.output
        assert [cmd for _, cmd, _ in launches.calls] == [["feature:test"]]
        assert "own tests" not in result.output

    def test_a_failing_own_test_fails_the_product(self, runner, ws, launches):
        _product(ws, "app_a", tests=("test_a.py",))
        _product(ws, "app_b", tests=("test_b.py",))
        launches.rcs["product:test"] = 1

        result = runner.invoke(
            product_test.product_test, ["--product", "app_a", "--product", "app_b"]
        )

        assert result.exit_code == 1
        assert "2/2 product(s) failed: app_a, app_b" in result.output
        # A failure in one product's own tests does not stop the next product.
        assert [p for p, _, _ in launches.calls] == ["app_a", "app_a", "app_b", "app_b"]

    def test_failing_features_still_let_the_own_tests_run(self, runner, ws, launches):
        _product(ws, "app_a", tests=("test_a.py",))
        launches.rcs["feature:test"] = 1

        result = runner.invoke(product_test.product_test, ["--product", "app_a"])

        assert result.exit_code == 1
        assert [cmd[0] for _, cmd, _ in launches.calls] == [
            "feature:test",
            "product:test",
        ]

    def test_a_level_flag_leaves_them_out_and_says_so(self, runner, ws, launches):
        _product(ws, "app_a", tests=("test_a.py",))

        result = runner.invoke(
            product_test.product_test, ["--product", "app_a", "--unit"]
        )

        assert result.exit_code == 0, result.output
        assert [cmd for _, cmd, _ in launches.calls] == [["feature:test", "--unit"]]
        assert "app_a's own tests (tests/) run only without a level flag" in (
            result.output
        )

    def test_a_product_without_features_still_runs_them(self, runner, ws, launches):
        _product(ws, "app_a", features=(), tests=("test_a.py",))

        result = runner.invoke(product_test.product_test, ["--product", "app_a"])

        assert result.exit_code == 0, result.output
        assert "no features declared" in result.output
        assert [cmd for _, cmd, _ in launches.calls] == [
            ["product:test", "--own-tests"]
        ]


def test_the_test_files_are_the_ones_pytest_collects(workspace):
    root = _product(
        workspace,
        "app_a",
        tests=("test_a.py", "api/urls_test.py", "conftest.py", "helpers.py"),
    )

    found = product_test.own_test_files(root)

    assert [p.relative_to(root / "tests").as_posix() for p in found] == [
        "api/urls_test.py",
        "test_a.py",
    ]


def test_no_tests_folder_means_no_own_tests(workspace):
    assert product_test.own_test_files(_product(workspace, "app_a")) == []


# ---------------------------------------------------------------------------
# --own-tests: where and how the product's own tests run
# ---------------------------------------------------------------------------


def test_from_the_cli_they_run_in_the_web_container(runner, ws, monkeypatch):
    monkeypatch.setenv("SPLENT_APP", "app_a")
    seen = []
    monkeypatch.setattr(
        feature_test,
        "run_tests_in_web_container",
        lambda product, argv: seen.append((product, argv)) or 3,
    )
    monkeypatch.setattr(
        feature_test,
        "_validate_testing_environment",
        lambda: pytest.fail("the guard runs in the container, not here"),
    )

    result = runner.invoke(product_test.product_test, ["--own-tests", "-v"])

    assert result.exit_code == 3
    assert seen == [("app_a", ["product:test", "--own-tests", "-v"])]


def test_product_names_whose_tests_run(runner, ws, monkeypatch):
    """--own-tests ran the active product's tests even when --product named
    another, in that other product's container."""
    monkeypatch.setenv("SPLENT_APP", "app_a")
    seen = []
    monkeypatch.setattr(
        feature_test,
        "run_tests_in_web_container",
        lambda product, argv: seen.append((product, argv)) or 0,
    )

    result = runner.invoke(
        product_test.product_test, ["--product", "app_b", "--own-tests"]
    )

    assert result.exit_code == 0, result.output
    assert seen == [("app_b", ["product:test", "--own-tests"])]


def test_own_tests_take_one_product_at_most(runner, ws, monkeypatch):
    monkeypatch.setattr(
        feature_test,
        "run_tests_in_web_container",
        lambda product, argv: pytest.fail("ran the tests of one of them"),
    )

    result = runner.invoke(
        product_test.product_test,
        ["--product", "app_a", "--product", "app_b", "--own-tests"],
    )

    assert result.exit_code == 1
    assert "--own-tests runs one product's tests" in result.output


def test_the_web_container_not_running_fails_without_an_exec(
    workspace, monkeypatch, capsys
):
    calls = []
    monkeypatch.setattr(feature_test, "_container_running", lambda name: False)
    monkeypatch.setattr(feature_test, "run", lambda cmd, **k: calls.append(cmd))

    rc = feature_test.run_tests_in_web_container("app_a", ["product:test"])

    assert rc == 1
    assert calls == []
    assert "app_a_web is not running" in capsys.readouterr().out


@pytest.fixture
def in_the_container(workspace, monkeypatch):
    """The product's web container: shop pins auth, its tests are there."""
    monkeypatch.setenv("SPLENT_CONTAINER", "product")
    monkeypatch.setenv("SPLENT_APP", "shop")
    # The web container has the product's package on PYTHONPATH.
    monkeypatch.setenv("PYTHONPATH", str(workspace / "shop" / "src"))
    monkeypatch.setenv(
        "SPLENT_FEATURE_SOURCES", "splent_feature_auth=/workspace/splent_feature_auth"
    )
    _product(workspace, "shop", tests=("test_frozen_urls.py",))
    cached = workspace / ".splent_cache/features/splent_io/splent_feature_auth@v1.20.0"
    (cached / "src" / "splent_io" / "splent_feature_auth").mkdir(parents=True)
    link = link_pinned_feature(workspace, "shop", "splent_feature_auth@v1.20.0")
    steps = []
    monkeypatch.setattr(
        feature_test, "_validate_testing_environment", lambda: steps.append("guard")
    )
    monkeypatch.setattr(
        feature_test,
        "get_features_from_pyproject",
        lambda: ["splent_io/splent_feature_auth@v1.20.0"],
    )
    return SimpleNamespace(workspace=workspace, link=link, steps=steps)


def test_in_the_container_they_run_against_the_pins(runner, in_the_container):
    ws = in_the_container.workspace
    seen = []

    def fake_run(cmd, **kwargs):
        in_the_container.steps.append("pytest")
        seen.append((cmd, kwargs))
        return SimpleNamespace(returncode=0)

    with patch.object(product_test, "run", side_effect=fake_run):
        result = runner.invoke(product_test.product_test, ["--own-tests"])

    assert result.exit_code == 0, result.output
    assert in_the_container.steps == ["guard", "pytest"]
    cmd, kwargs = seen[0]
    assert cmd[:2] == ["pytest", "tests"]
    assert kwargs["cwd"] == str(ws / "shop")
    env = kwargs["env"]
    assert env["PYTHONPATH"].split(os.pathsep) == [
        str(in_the_container.link / "src"),
        str(ws / "shop" / "src"),
    ]
    # The product's tests check what it pins: no working copy that
    # SPLENT_FEATURE_SOURCES names stands in for a pinned feature.
    assert "SPLENT_FEATURE_SOURCES" not in env


def test_the_products_package_is_importable_where_nothing_put_it(
    runner, in_the_container, monkeypatch
):
    """The CI job stands in for the web container but has no PYTHONPATH,
    and does not install the product: a test that imports the product's
    package passed in the container and failed in CI."""
    ws = in_the_container.workspace
    monkeypatch.delenv("PYTHONPATH")
    seen = []

    with patch.object(
        product_test,
        "run",
        side_effect=lambda cmd, **k: seen.append(k) or SimpleNamespace(returncode=0),
    ):
        result = runner.invoke(product_test.product_test, ["--own-tests"])

    assert result.exit_code == 0, result.output
    assert seen[0]["env"]["PYTHONPATH"].split(os.pathsep) == [
        str(in_the_container.link / "src"),
        str(ws / "shop" / "src"),
    ]


def test_an_editable_feature_comes_from_its_working_copy(
    runner, in_the_container, monkeypatch
):
    """As the app loads it: the product links an editable feature to the
    working copy at the workspace root."""
    ws = in_the_container.workspace
    copy = ws / "splent_feature_generator"
    (copy / "src" / "splent_io" / "splent_feature_generator").mkdir(parents=True)
    linked = ws / "shop" / "features" / "splent_io" / "splent_feature_generator"
    linked.symlink_to(Path("../../..") / "splent_feature_generator")
    monkeypatch.setattr(
        feature_test,
        "get_features_from_pyproject",
        lambda: [
            "splent_io/splent_feature_auth@v1.20.0",
            "splent_io/splent_feature_generator",
        ],
    )
    seen = []

    with patch.object(
        product_test,
        "run",
        side_effect=lambda cmd, **k: seen.append(k) or SimpleNamespace(returncode=0),
    ):
        result = runner.invoke(product_test.product_test, ["--own-tests"])

    assert result.exit_code == 0, result.output
    path = seen[0]["env"]["PYTHONPATH"].split(os.pathsep)
    assert path[1] == str(linked / "src")
    assert Path(path[1]).resolve() == (copy / "src").resolve()


def test_in_the_container_no_tests_collected_passes(runner, in_the_container):
    with patch.object(product_test, "run", return_value=SimpleNamespace(returncode=5)):
        result = runner.invoke(product_test.product_test, ["--own-tests"])

    assert result.exit_code == 0, result.output
    assert "no tests collected in tests/" in result.output


def test_in_the_container_a_failure_is_the_exit_code(runner, in_the_container):
    with patch.object(product_test, "run", return_value=SimpleNamespace(returncode=1)):
        result = runner.invoke(product_test.product_test, ["--own-tests"])

    assert result.exit_code == 1


def test_the_guard_refusing_runs_nothing(runner, in_the_container, monkeypatch):
    def refuse():
        raise SystemExit(1)

    monkeypatch.setattr(feature_test, "_validate_testing_environment", refuse)
    with patch.object(
        product_test, "run", side_effect=lambda *a, **k: pytest.fail("ran pytest")
    ):
        result = runner.invoke(product_test.product_test, ["--own-tests"])

    assert result.exit_code == 1
