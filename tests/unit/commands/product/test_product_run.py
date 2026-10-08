"""
Tests for the product:run command.

product_run queries docker containers — we mock subprocess.run to control
what docker ps -q and docker inspect return.
"""

import pytest
from unittest.mock import patch, MagicMock
from click.testing import CliRunner

from splent_cli.commands.product.product_run import product_runc


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


def _ps_result(ids=None):
    """Mock docker compose ps -q result."""
    stdout = "\n".join(ids or [])
    return MagicMock(returncode=0, stdout=stdout, stderr="")


def _inspect_result(mounts=None):
    """Mock docker inspect mounts result."""
    text = " ".join(mounts or [])
    return MagicMock(returncode=0, stdout=text, stderr="")


# ---------------------------------------------------------------------------
# Flag validation
# ---------------------------------------------------------------------------


class TestFlagValidation:
    def test_rejects_both_dev_and_prod(self, runner, product_workspace):
        result = runner.invoke(product_runc, ["--dev", "--prod"])
        assert result.exit_code == 1
        assert "cannot" in result.output.lower() or "same time" in result.output.lower()

    def test_requires_splent_app(self, runner, workspace):
        result = runner.invoke(product_runc, ["--dev"])
        assert result.exit_code == 1
        assert "SPLENT_APP" in result.output


# ---------------------------------------------------------------------------
# No containers running → run locally
# ---------------------------------------------------------------------------


class TestNoContainers:
    def test_runs_locally_when_no_containers(self, runner, product_workspace):
        """Daemon up (docker info returns 0) but no matching containers → run locally."""

        def fake_run(cmd, **kwargs):
            if "ps" in cmd:
                return _ps_result([])  # no containers
            # docker info, docker exec, bash entrypoint, etc. → success
            return MagicMock(returncode=0, stdout="", stderr="")

        with (
            patch("subprocess.run", side_effect=fake_run),
            patch("os.path.isfile", return_value=True),
        ):
            result = runner.invoke(product_runc, ["--dev"])
        assert result.exit_code == 0
        assert "locally" in result.output or "No containers" in result.output


# ---------------------------------------------------------------------------
# Container found → exec entrypoint
# ---------------------------------------------------------------------------


class TestContainerFound:
    def test_execs_in_container_with_workspace_mount(self, runner, product_workspace):
        call_cmds = []

        def fake_run(cmd, **kwargs):
            call_cmds.append(cmd)
            if "ps" in cmd:
                return _ps_result(["abc123"])
            if "inspect" in cmd:
                return _inspect_result(["/workspace"])
            return MagicMock(returncode=0, stdout="", stderr="")

        with (
            patch("subprocess.run", side_effect=fake_run),
            patch("os.path.isfile", return_value=True),
        ):
            result = runner.invoke(product_runc, ["--dev"])

        assert result.exit_code == 0
        exec_calls = [c for c in call_cmds if "exec" in c]
        assert exec_calls, "Expected a docker exec call"
        assert "abc123" in exec_calls[0]

    def test_refuses_a_container_that_is_not_the_web_one(
        self, runner, product_workspace
    ):
        """No /workspace mount and no web service label: the only running
        container is not the web one (it could be the database), so the
        entrypoint is not run in it."""
        call_cmds = []

        def fake_run(cmd, **kwargs):
            call_cmds.append(cmd)
            if "ps" in cmd:
                return _ps_result(["def456"])
            if "inspect" in cmd:
                return _inspect_result(["/other"])  # not /workspace
            return MagicMock(returncode=0, stdout="", stderr="")

        with (
            patch("subprocess.run", side_effect=fake_run),
            patch("os.path.isfile", return_value=True),
        ):
            result = runner.invoke(product_runc, ["--dev"])

        assert result.exit_code == 1
        assert "No web container found" in result.output
        assert not [c for c in call_cmds if "exec" in c and "-lc" in c]

    def test_execs_entrypoint_in_found_container(self, runner, product_workspace):
        call_cmds = []

        def fake_run(cmd, **kwargs):
            call_cmds.append(cmd)
            if "ps" in cmd:
                return _ps_result(["abc123def456"])
            if "inspect" in cmd:
                return _inspect_result(["/workspace"])
            return MagicMock(returncode=0, stdout="", stderr="")

        with (
            patch("subprocess.run", side_effect=fake_run),
            patch("os.path.isfile", return_value=True),
        ):
            result = runner.invoke(product_runc, ["--dev"])

        assert result.exit_code == 0
        exec_calls = [c for c in call_cmds if "exec" in c]
        assert exec_calls, "Expected a docker exec call"


# ---------------------------------------------------------------------------
# Dev server readiness
# ---------------------------------------------------------------------------


class TestDevServerReadiness:
    """The dev entrypoint backgrounds Flask and returns at once. product:run
    used to return with it, so product:derive printed the URL before anything
    listened on it and the first request was refused."""

    def _fake_run(self, call_cmds, probe_codes):
        probes = iter(probe_codes)

        def fake_run(cmd, **kwargs):
            call_cmds.append(cmd)
            if "ps" in cmd:
                return _ps_result(["abc123"])
            if "inspect" in cmd:
                return _inspect_result(["/workspace"])
            if "curl" in cmd:
                return MagicMock(returncode=next(probes), stdout="", stderr="")
            if "tail" in cmd:
                return MagicMock(returncode=0, stdout="Traceback: boom", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        return fake_run

    def test_dev_waits_until_the_server_answers(self, runner, product_workspace):
        call_cmds = []
        with (
            patch("subprocess.run", side_effect=self._fake_run(call_cmds, [7, 7, 0])),
            patch("os.path.isfile", return_value=True),
            patch("splent_cli.commands.product.product_run.time.sleep"),
        ):
            result = runner.invoke(product_runc, ["--dev"])

        assert result.exit_code == 0
        probes = [c for c in call_cmds if "curl" in c]
        assert len(probes) == 3
        assert "abc123" in probes[0]
        assert "http://localhost:5000/" in probes[0]
        assert "did not answer" not in result.output

    def test_dev_shows_the_server_log_when_it_never_answers(
        self, runner, product_workspace
    ):
        call_cmds = []
        clock = iter(range(0, 10_000, 50))
        with (
            patch("subprocess.run", side_effect=self._fake_run(call_cmds, [7] * 100)),
            patch("os.path.isfile", return_value=True),
            patch("splent_cli.commands.product.product_run.time.sleep"),
            patch(
                "splent_cli.commands.product.product_run.time.monotonic",
                side_effect=lambda: next(clock),
            ),
        ):
            result = runner.invoke(product_runc, ["--dev"])

        assert "did not answer" in result.output
        assert "Traceback: boom" in result.output

    def test_prod_does_not_probe_the_dev_server(self, runner, product_workspace):
        call_cmds = []
        with (
            patch("subprocess.run", side_effect=self._fake_run(call_cmds, [7])),
            patch("os.path.isfile", return_value=True),
        ):
            runner.invoke(product_runc, ["--prod"])

        assert not [c for c in call_cmds if "curl" in c]
