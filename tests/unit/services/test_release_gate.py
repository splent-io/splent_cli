"""Tests for the pre-release lint+tests gate in services/release.py.

The gate must (1) run lint then tests for the released entity, (2) abort on
either failure, (3) be skippable, and, most importantly, (4) run BEFORE any
irreversible step (version bump / commit / tag push / PyPI upload) so a failure
leaves the repo and remotes untouched.

The channel gate (services/release_gate.py) is mocked here: it runs even earlier
in the pipeline and has its own tests in test_release_channel_gate.py. No test
in this file is allowed to touch the network.
"""

import os
import shutil
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from splent_cli.services import release, release_gate


def _cp(returncode):
    return SimpleNamespace(returncode=returncode, stdout="", stderr="")


def _passing_gate():
    """A GateReport where both channels accept the release."""
    return release_gate.GateReport(
        statuses=[
            release_gate.ChannelStatus(release_gate.FORGE, ok=True, summary="ready"),
            release_gate.ChannelStatus(release_gate.PYPI, ok=True, summary="ready"),
        ]
    )


class TestRunPreReleaseChecks:
    def test_passes_when_lint_and_tests_ok(self):
        with (
            patch.object(release, "_lint_path", return_value=True),
            patch.object(release, "_test_entity", return_value=True),
        ):
            release.run_pre_release_checks("cli", "splent_cli", "/x")

    def test_aborts_when_lint_fails_and_skips_tests(self):
        with (
            patch.object(release, "_lint_path", return_value=False),
            patch.object(release, "_test_entity", return_value=True) as tests,
        ):
            with pytest.raises(SystemExit):
                release.run_pre_release_checks("cli", "splent_cli", "/x")
            tests.assert_not_called()

    def test_aborts_when_tests_fail(self):
        with (
            patch.object(release, "_lint_path", return_value=True),
            patch.object(release, "_test_entity", return_value=False),
        ):
            with pytest.raises(SystemExit):
                release.run_pre_release_checks("feature", "ns/f", "/x")


class TestTestEntityDispatch:
    def test_cli_runs_pytest_in_package_dir(self):
        with (
            patch.object(release, "_pytest_workers", return_value=[]),
            patch.object(release, "run", return_value=_cp(0)) as r,
        ):
            assert release._test_entity("cli", "splent_cli", "/pkg") is True
        cmd = r.call_args[0][0]
        assert cmd[1:] == ["-m", "pytest", "tests", "-q"]
        assert r.call_args[1]["cwd"] == "/pkg"

    def test_the_suite_spreads_over_processes_with_xdist(self):
        with (
            patch.object(release, "_pytest_workers", return_value=["-n", "4"]),
            patch.object(release, "run", return_value=_cp(0)) as r,
        ):
            release._test_entity("framework", "splent_framework", "/fw")
        assert r.call_args[0][0][-2:] == ["-n", "4"]

    def test_without_xdist_there_are_no_workers(self, monkeypatch):
        monkeypatch.setattr(release.importlib.util, "find_spec", lambda name: None)
        assert release._pytest_workers() == []

    def test_with_xdist_the_workers_follow_the_jobs(self, monkeypatch):
        monkeypatch.setattr(release.importlib.util, "find_spec", lambda name: object())
        monkeypatch.setenv("SPLENT_TEST_JOBS", "3")
        assert release._pytest_workers() == ["-n", "3"]
        monkeypatch.setenv("SPLENT_TEST_JOBS", "1")
        assert release._pytest_workers() == []

    def test_framework_runs_pytest_in_package_dir(self):
        with patch.object(release, "run", return_value=_cp(0)) as r:
            release._test_entity("framework", "splent_framework", "/fw")
        assert r.call_args[1]["cwd"] == "/fw"

    def test_feature_runs_feature_test_with_bare_name(self):
        with patch.object(release, "run", return_value=_cp(0)) as r:
            release._test_entity("feature", "splent_io/splent_feature_auth", "/x")
        cmd = r.call_args[0][0]
        assert cmd[1:] == [
            "-m",
            "splent_cli",
            "feature:test",
            "splent_feature_auth",
        ]

    def test_product_runs_product_test(self):
        with patch.object(release, "run", return_value=_cp(0)) as r:
            release._test_entity("product", "myapp", "/x")
        assert r.call_args[0][0][1:] == [
            "-m",
            "splent_cli",
            "product:test",
            "--product",
            "myapp",
        ]

    def test_nonzero_returncode_is_failure(self):
        with patch.object(release, "run", return_value=_cp(1)):
            assert release._test_entity("cli", "x", "/p") is False


class TestPipelineGateOrdering:
    """The gate runs before any irreversible step, and --skip-checks bypasses."""

    def test_gate_failure_blocks_all_state_changes(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n")
        with (
            patch.object(release, "validate_release_env"),
            patch.object(release, "get_repo_from_path", return_value="org/repo"),
            patch.object(release_gate, "run_gate", return_value=_passing_gate()),
            patch.object(
                release,
                "run_pre_release_checks",
                side_effect=SystemExit(1),
            ) as gate,
            patch.object(release, "update_version") as upd,
            patch.object(release, "commit_locally") as commit,
            patch.object(release, "create_and_push_tag") as tag,
            patch.object(release, "build_and_upload_pypi") as pypi,
        ):
            with pytest.raises(SystemExit):
                release.run_release_pipeline("x", str(tmp_path), "1.0.0", kind="cli")
            gate.assert_called_once()
            upd.assert_not_called()
            commit.assert_not_called()
            tag.assert_not_called()
            pypi.assert_not_called()

    def test_skip_checks_bypasses_gate(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n")
        with (
            patch.object(release, "validate_release_env"),
            patch.object(release, "get_repo_from_path", return_value="org/repo"),
            patch.object(release_gate, "run_gate", return_value=_passing_gate()),
            patch.object(release, "run_pre_release_checks") as gate,
            patch.object(release, "update_version") as upd,
            patch.object(release, "commit_locally"),
            patch.object(release, "push_main"),
            patch.object(release, "create_and_push_tag"),
            patch.object(release, "create_forge_release", return_value=None),
            patch.object(release, "build_and_upload_pypi"),
            patch("splent_cli.commands.clear.clear_build.clean_build_artifacts"),
        ):
            release.run_release_pipeline(
                "x", str(tmp_path), "1.0.0", kind="cli", skip_checks=True
            )
            gate.assert_not_called()
            upd.assert_called_once()


class TestLintPathReal:
    """Real ruff invocation (ruff is a dev dependency)."""

    @pytest.fixture(autouse=True)
    def _ruff_on_path(self, monkeypatch):
        # ruff is installed in the environment running the tests, but
        # _lint_path shells out and resolves it through PATH, which does not
        # necessarily include that environment's bin directory.
        bindir = os.path.dirname(sys.executable)
        monkeypatch.setenv("PATH", bindir + os.pathsep + os.environ.get("PATH", ""))
        if shutil.which("ruff") is None:
            pytest.skip("ruff not installed in the test environment")

    def test_clean_file_passes(self, tmp_path):
        (tmp_path / "ok.py").write_text("x = 1\nprint(x)\n")
        assert release._lint_path(str(tmp_path)) is True

    def test_unformatted_file_fails(self, tmp_path):
        # Bad import order + formatting ruff will object to.
        (tmp_path / "bad.py").write_text("import os,sys\nx=1\n")
        assert release._lint_path(str(tmp_path)) is False


class TestTheFeatureGateInANeutralApp:
    """SD-12: a product's own templates and settings no longer gate a feature.

    feature:test goes to a neutral app by itself for a feature the product
    does not declare. With --neutral the gate is the neutral app's run even
    for one it declares, and the product's run follows as a check that
    never blocks.
    """

    @staticmethod
    def _runs(*codes):
        calls = []
        results = iter(codes)

        def run(cmd, **kwargs):
            calls.append(cmd[3:])
            return _cp(next(results))

        return calls, run

    def test_without_neutral_the_gate_is_one_run(self):
        calls, run = self._runs(0)
        with (
            patch.object(release, "run", side_effect=run),
            patch.object(release, "_declaring_product", return_value=None),
        ):
            assert release._test_entity("feature", "ns/splent_feature_x", "/x")
        assert calls == [["feature:test", "splent_feature_x"]]

    def test_the_product_tests_the_working_copy_being_released(self):
        """Not the version it pins: that one is released already."""
        calls, run = self._runs(0)
        with (
            patch.object(release, "run", side_effect=run),
            patch.object(release, "_declaring_product", return_value="shop"),
        ):
            assert release._test_entity("feature", "ns/splent_feature_x", "/x")
        assert calls == [
            ["feature:test", "splent_feature_x", "--with", "splent_feature_x"]
        ]

    def test_neutral_gates_on_the_neutral_app_then_checks_the_product(self, capsys):
        calls, run = self._runs(0, 0)
        with (
            patch.object(release, "run", side_effect=run),
            patch.object(release, "_declaring_product", return_value="shop"),
        ):
            assert release._test_entity(
                "feature", "ns/splent_feature_x", "/x", neutral=True
            )
        assert calls == [
            ["feature:test", "splent_feature_x", "--neutral"],
            ["feature:test", "splent_feature_x", "--with", "splent_feature_x"],
        ]
        assert "tests in shop OK" in capsys.readouterr().out

    def test_a_product_that_fails_them_does_not_block(self, capsys):
        calls, run = self._runs(0, 1)
        with (
            patch.object(release, "run", side_effect=run),
            patch.object(release, "_declaring_product", return_value="shop"),
        ):
            assert release._test_entity(
                "feature", "ns/splent_feature_x", "/x", neutral=True
            )
        out = capsys.readouterr().out
        assert "pass in the neutral app and fail in shop" in out
        assert "The release goes on" in out

    def test_a_failure_in_the_neutral_app_blocks_and_skips_the_product(self):
        calls, run = self._runs(1)
        with (
            patch.object(release, "run", side_effect=run),
            patch.object(release, "_declaring_product", return_value="shop"),
        ):
            assert not release._test_entity(
                "feature", "ns/splent_feature_x", "/x", neutral=True
            )
        assert calls == [["feature:test", "splent_feature_x", "--neutral"]]

    def test_a_product_that_does_not_declare_it_has_nothing_to_check(self):
        calls, run = self._runs(0)
        with (
            patch.object(release, "run", side_effect=run),
            patch.object(release, "_declaring_product", return_value=None),
        ):
            assert release._test_entity(
                "feature", "ns/splent_feature_x", "/x", neutral=True
            )
        assert len(calls) == 1

    def test_the_checks_pass_neutral_to_the_tests(self):
        with (
            patch.object(release, "_lint_path", return_value=True),
            patch.object(release, "_test_entity", return_value=True) as tests,
        ):
            release.run_pre_release_checks("feature", "ns/f", "/x", neutral=True)
        assert tests.call_args.kwargs == {"neutral": True, "ui_audit": True}

    def test_no_product_selected_declares_nothing(self, monkeypatch):
        monkeypatch.delenv("SPLENT_APP", raising=False)
        from splent_cli.commands.feature import feature_test

        monkeypatch.setattr(
            feature_test.context,
            "require_app",
            lambda: (_ for _ in ()).throw(SystemExit(1)),
        )
        assert release._declaring_product("splent_feature_x") is None
