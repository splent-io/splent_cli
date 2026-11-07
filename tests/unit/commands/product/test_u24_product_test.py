"""product:test runs feature:test once per product and reports the result."""

import sys
from types import SimpleNamespace

import pytest

from splent_cli.commands.feature import feature_test
from splent_cli.commands.product import product_test


def _product(workspace, name, features=("splent-io/splent_feature_auth",), env=None):
    root = workspace / name
    (root / "docker").mkdir(parents=True)
    listed = ", ".join(f'"{f}"' for f in features)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\nversion = "1.0.0"\n'
        f"[tool.splent]\nfeatures = [{listed}]\n"
    )
    if env is not None:
        (root / "docker" / ".env").write_text(env)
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
    """Record every feature:test subprocess; return codes come from rcs."""
    calls = []
    rcs = {}

    def fake_run(cmd, **kwargs):
        product = kwargs["env"]["SPLENT_APP"]
        calls.append((product, cmd, kwargs))
        return SimpleNamespace(returncode=rcs.get(product, 0))

    monkeypatch.setattr(product_test, "run", fake_run)
    return SimpleNamespace(calls=calls, rcs=rcs)


def test_defaults_to_the_active_product(runner, ws, monkeypatch, launches):
    _product(ws, "app_a")
    monkeypatch.setenv("SPLENT_APP", "app_a")

    result = runner.invoke(product_test.product_test, [])

    assert result.exit_code == 0, result.output
    assert [p for p, _, _ in launches.calls] == ["app_a"]
    assert "All 1 product(s) passed." in result.output


def test_no_product_is_refused(runner, ws, launches):
    result = runner.invoke(product_test.product_test, [])

    assert result.exit_code == 1
    assert "No product selected and no --product given" in result.output
    assert launches.calls == []


def test_levels_and_verbose_are_forwarded_with_splent_app(runner, ws, launches):
    _product(ws, "app_a")
    _product(ws, "app_b")

    result = runner.invoke(
        product_test.product_test,
        ["--product", "app_a", "--product", "app_b", "--unit", "--functional", "-v"],
    )

    assert result.exit_code == 0, result.output
    assert [p for p, _, _ in launches.calls] == ["app_a", "app_b"]
    for product, cmd, kwargs in launches.calls:
        assert cmd == [
            sys.executable,
            "-m",
            "splent_cli",
            "feature:test",
            "--unit",
            "--functional",
            "-v",
        ]
        assert kwargs["env"]["SPLENT_APP"] == product
        assert kwargs["check"] is False
    assert "All 2 product(s) passed." in result.output


def test_jobs_are_forwarded_to_feature_test(runner, ws, launches):
    _product(ws, "app_a")

    result = runner.invoke(product_test.product_test, ["--product", "app_a", "-j", "2"])

    assert result.exit_code == 0, result.output
    assert launches.calls[0][1][-2:] == ["-j", "2"]


def test_a_failing_product_is_summarised_and_exits_1(runner, ws, launches):
    for name in ("app_a", "app_b", "app_c"):
        _product(ws, name)
    launches.rcs["app_b"] = 1

    result = runner.invoke(
        product_test.product_test,
        ["--product", "app_a", "--product", "app_b", "--product", "app_c"],
    )

    assert result.exit_code == 1
    assert "1/3 product(s) failed: app_b" in result.output
    assert len(launches.calls) == 3


def test_a_missing_product_counts_as_failed(runner, ws, launches):
    _product(ws, "app_a")

    result = runner.invoke(
        product_test.product_test, ["--product", "app_a", "--product", "ghost"]
    )

    assert result.exit_code == 1
    assert "Product not found: ghost" in result.output
    assert "1/2 product(s) failed: ghost" in result.output
    assert [p for p, _, _ in launches.calls] == ["app_a"]


def test_a_product_without_features_passes_without_launching(runner, ws, launches):
    _product(ws, "empty", features=())

    result = runner.invoke(product_test.product_test, ["--product", "empty"])

    assert result.exit_code == 0, result.output
    assert "no features declared" in result.output
    assert launches.calls == []


# ---------------------------------------------------------------------------
# P06-09: the production guard checks each product of the run
# ---------------------------------------------------------------------------


def test_prod_guard_checks_each_explicit_product(runner, ws, monkeypatch, launches):
    # Detached: nothing is active, and the target is marked prod.
    _product(ws, "app_a", env="SPLENT_ENV=dev\n")
    _product(ws, "prod_app", env='export SPLENT_ENV="prod"\n')

    result = runner.invoke(
        product_test.product_test,
        ["--product", "app_a", "--product", "prod_app", "--unit"],
    )

    assert result.exit_code == 1
    assert "Cannot run tests in production" in result.output
    assert "prod_app" in result.output
    assert launches.calls == []


def test_a_prod_active_product_does_not_block_another_one(
    runner, ws, monkeypatch, launches
):
    _product(ws, "app_a", env="SPLENT_ENV=prod\n")
    _product(ws, "app_b", env="SPLENT_ENV=dev\n")
    monkeypatch.setenv("SPLENT_APP", "app_a")

    result = runner.invoke(product_test.product_test, ["--product", "app_b", "--unit"])

    assert result.exit_code == 0, result.output
    assert [p for p, _, _ in launches.calls] == ["app_b"]
