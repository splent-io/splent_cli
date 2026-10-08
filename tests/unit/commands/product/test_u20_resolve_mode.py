"""product:resolve resolves the list of the mode it is told, and says when it fails.

* The mode comes from ``--dev`` / ``--prod`` and otherwise from SPLENT_ENV,
  ``dev`` when that is unset. Reading SPLENT_ENV with no default treated a
  first derive (no docker/.env yet, so no SPLENT_ENV) as "base list only" and
  deleted the features_dev links as stale; a SPLENT_ENV=prod left behind by a
  deploy did the same.
* A clone that fails or an editable feature that is missing is counted. The
  summary says how many were synced out of how many, every feature that could
  be linked still is, and ``--strict`` (what product:derive passes) exits 1.

The tests clear SPLENT_ENV themselves: the suite's conftest sets it to dev,
which hid the first problem.
"""

import os

import click
import pytest
from click.testing import CliRunner
from unittest.mock import patch

from splent_cli.commands.product.product_resolve import product_sync


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    (tmp_path / "test_app").mkdir()
    return tmp_path


def _pyproject(ws, *, features=(), dev=(), prod=()):
    def arr(items):
        return "[" + ", ".join(f'"{i}"' for i in items) + "]"

    (ws / "test_app" / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n'
        "[tool.splent]\n"
        f"features = {arr(features)}\n"
        f"features_dev = {arr(dev)}\n"
        f"features_prod = {arr(prod)}\n"
    )


def _editable(ws, name):
    (ws / name).mkdir()


def _link(ws, name):
    return ws / "test_app" / "features" / "splent_io" / name


class TestModeSelection:
    def test_unset_splent_env_resolves_the_dev_list(self, ws, runner):
        _pyproject(
            ws,
            features=["splent-io/splent_feature_base"],
            dev=["splent-io/splent_feature_devonly"],
        )
        _editable(ws, "splent_feature_base")
        _editable(ws, "splent_feature_devonly")
        # A previous dev resolve left the dev-only link in place.
        _link(ws, "splent_feature_devonly").parent.mkdir(parents=True)
        os.symlink(
            os.path.relpath(ws / "splent_feature_devonly", _link(ws, "x").parent),
            _link(ws, "splent_feature_devonly"),
        )

        result = runner.invoke(product_sync, [])

        assert result.exit_code == 0, result.output
        assert os.path.islink(_link(ws, "splent_feature_devonly"))
        assert os.path.islink(_link(ws, "splent_feature_base"))
        assert "stale symlink" not in result.output

    def test_dev_flag_wins_over_splent_env_prod(self, ws, runner, monkeypatch):
        monkeypatch.setenv("SPLENT_ENV", "prod")
        _pyproject(
            ws,
            features=["splent-io/splent_feature_base"],
            dev=["splent-io/splent_feature_devonly"],
            prod=["splent-io/splent_feature_prodonly"],
        )
        for n in ("base", "devonly", "prodonly"):
            _editable(ws, f"splent_feature_{n}")

        result = runner.invoke(product_sync, ["--dev"])

        assert result.exit_code == 0, result.output
        assert os.path.islink(_link(ws, "splent_feature_devonly"))
        assert not os.path.lexists(_link(ws, "splent_feature_prodonly"))

    def test_prod_flag_resolves_the_prod_list(self, ws, runner):
        _pyproject(
            ws,
            features=["splent-io/splent_feature_base"],
            dev=["splent-io/splent_feature_devonly"],
            prod=["splent-io/splent_feature_prodonly"],
        )
        for n in ("base", "devonly", "prodonly"):
            _editable(ws, f"splent_feature_{n}")

        result = runner.invoke(product_sync, ["--prod"])

        assert result.exit_code == 0, result.output
        assert os.path.islink(_link(ws, "splent_feature_prodonly"))
        assert not os.path.lexists(_link(ws, "splent_feature_devonly"))

    def test_splent_env_still_picks_the_list_without_a_flag(
        self, ws, runner, monkeypatch
    ):
        monkeypatch.setenv("SPLENT_ENV", "prod")
        _pyproject(
            ws,
            features=["splent-io/splent_feature_base"],
            prod=["splent-io/splent_feature_prodonly"],
        )
        _editable(ws, "splent_feature_base")
        _editable(ws, "splent_feature_prodonly")

        result = runner.invoke(product_sync, [])

        assert result.exit_code == 0, result.output
        assert os.path.islink(_link(ws, "splent_feature_prodonly"))


def _failing_clone():
    @click.command("feature:clone")
    @click.argument("full_name")
    def fake_clone(full_name):
        raise SystemExit(1)

    return fake_clone


class TestFailuresAreCounted:
    def _setup(self, ws):
        _pyproject(
            ws,
            features=[
                "splent-io/splent_feature_ok",
                "splent-io/splent_feature_gone",
                "splent-io/splent_feature_remote@v1.0.0",
            ],
        )
        _editable(ws, "splent_feature_ok")

    def test_failures_are_reported_and_strict_exits_1(self, ws, runner):
        self._setup(ws)

        with patch(
            "splent_cli.commands.product.product_resolve.feature_clone",
            _failing_clone(),
        ):
            result = runner.invoke(product_sync, ["--strict"])

        assert result.exit_code == 1, result.output
        assert "1 of 3 features synced, 2 failed." in result.output
        assert "Synced 3 features" not in result.output
        # What could be linked still was.
        assert os.path.islink(_link(ws, "splent_feature_ok"))

    def test_without_strict_the_summary_still_says_so(self, ws, runner):
        self._setup(ws)

        with patch(
            "splent_cli.commands.product.product_resolve.feature_clone",
            _failing_clone(),
        ):
            result = runner.invoke(product_sync, [])

        assert result.exit_code == 0, result.output
        assert "1 of 3 features synced, 2 failed." in result.output

    def test_ctx_invoke_without_strict_does_not_exit(self, ws, runner):
        """product:restart and feature:unlock invoke it this way."""
        self._setup(ws)

        @click.command()
        @click.pass_context
        def caller(ctx):
            ctx.invoke(product_sync, force=False)
            click.echo("caller continued")

        with patch(
            "splent_cli.commands.product.product_resolve.feature_clone",
            _failing_clone(),
        ):
            result = runner.invoke(caller, [])

        assert result.exit_code == 0, result.output
        assert "caller continued" in result.output

    def test_all_synced_keeps_the_success_line(self, ws, runner):
        _pyproject(ws, features=["splent-io/splent_feature_ok"])
        _editable(ws, "splent_feature_ok")

        result = runner.invoke(product_sync, ["--strict"])

        assert result.exit_code == 0, result.output
        assert "Synced 1 features." in result.output
