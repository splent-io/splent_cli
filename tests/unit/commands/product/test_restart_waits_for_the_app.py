"""product:restart says done only once the app answers.

It used to launch the start detached and print "done." at once, so an app
that failed to import, a migration that failed in --full, or a production
container that kept exiting all looked like a successful restart.
"""

from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.product import product_restart as restart_mod
from splent_cli.commands.product.product_restart import product_restart

TRACEBACK = (
    " * Restarting with watchdog (inotify)\n"
    "Traceback (most recent call last):\n"
    '  File "/workspace/test_app/src/test_app/__init__.py", line 3\n'
    "ModuleNotFoundError: No module named 'missing'\n"
)


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


@pytest.fixture
def no_sleep(monkeypatch):
    monkeypatch.setattr(restart_mod.time, "sleep", lambda s: None)


def _answers_after(polls, status=200):
    """A probe that gets nothing for ``polls`` calls, then ``status``."""
    calls = {"n": 0}

    def probe(container_id):
        calls["n"] += 1
        return status if calls["n"] > polls else None

    return probe


# ── Development ──────────────────────────────────────────────────────────────


class TestDevWait:
    def test_an_app_that_answers_is_up(self, monkeypatch, no_sleep):
        monkeypatch.setattr(restart_mod, "_http_status", _answers_after(3))
        monkeypatch.setattr(restart_mod, "_written_since", lambda c, s: "")

        assert restart_mod.wait_for_dev_start("cid", {}, timeout=60) == (None, "")

    def test_any_status_counts_in_development(self, monkeypatch, no_sleep):
        """A 500 is the application's own error, which the browser shows."""
        monkeypatch.setattr(restart_mod, "_http_status", lambda c: 500)

        assert restart_mod.wait_for_dev_start("cid", {}, timeout=60) == (None, "")

    def test_a_traceback_after_the_restart_is_a_failed_start(
        self, monkeypatch, no_sleep
    ):
        monkeypatch.setattr(restart_mod, "_http_status", lambda c: None)
        monkeypatch.setattr(restart_mod, "_written_since", lambda c, s: TRACEBACK)

        reason, tail = restart_mod.wait_for_dev_start("cid", {}, timeout=60)

        assert reason == "the app failed to start"
        assert "No module named 'missing'" in tail

    def test_a_repeated_error_is_shown_once(self, monkeypatch, no_sleep):
        """watchmedo starts the broken app again, so the log repeats it."""
        once = (
            "Error: While importing 'test_app', an ImportError was raised:\n\n"
            + TRACEBACK.split("\n", 1)[1]
            + "\nUsage: flask run [OPTIONS]\n"
        )
        monkeypatch.setattr(restart_mod, "_http_status", lambda c: None)
        monkeypatch.setattr(restart_mod, "_written_since", lambda c, s: once * 3)

        _, tail = restart_mod.wait_for_dev_start("cid", {}, timeout=60)

        assert tail.count("No module named 'missing'") == 1
        assert tail.startswith("Error: While importing 'test_app'")

    def test_a_failed_entrypoint_step_is_a_failed_start(self, monkeypatch, no_sleep):
        monkeypatch.setattr(restart_mod, "_http_status", lambda c: None)
        monkeypatch.setattr(
            restart_mod,
            "_written_since",
            lambda c,
            s: "  [04_handle_migrations]\n  FAIL [04_handle_migrations] (rc=1)\n",
        )

        reason, tail = restart_mod.wait_for_dev_start("cid", {}, timeout=60)

        assert reason == "the app failed to start"
        assert "04_handle_migrations" in tail

    def test_an_app_that_never_answers_times_out(self, monkeypatch, no_sleep):
        clock = iter(range(0, 1000, 10))
        monkeypatch.setattr(restart_mod.time, "monotonic", lambda: next(clock))
        monkeypatch.setattr(restart_mod, "_http_status", lambda c: None)
        monkeypatch.setattr(restart_mod, "_written_since", lambda c, s: "")

        reason, _ = restart_mod.wait_for_dev_start("cid", {}, timeout=120)

        assert reason == "the app did not answer within 120 s"


# ── Production ───────────────────────────────────────────────────────────────


def _states(*states):
    """_container_state answering each of ``states`` in turn, then the last."""
    seq = list(states)

    def state(container_id):
        return seq.pop(0) if len(seq) > 1 else seq[0]

    return state


@pytest.fixture
def quiet_logs(monkeypatch):
    monkeypatch.setattr(
        restart_mod.subprocess,
        "run",
        lambda *a, **k: MagicMock(returncode=0, stdout="gunicorn said\n", stderr=""),
    )


class TestProdWait:
    def test_an_app_below_500_is_up(self, monkeypatch, no_sleep):
        monkeypatch.setattr(restart_mod, "_container_state", _states(("running", 0, 0)))
        monkeypatch.setattr(restart_mod, "_http_status", _answers_after(2, 302))

        assert restart_mod.wait_for_prod_start("cid", timeout=60) == (None, "")

    def test_a_container_that_stops_is_a_failed_start(
        self, monkeypatch, no_sleep, quiet_logs
    ):
        monkeypatch.setattr(
            restart_mod,
            "_container_state",
            _states(("running", 0, 0), ("running", 0, 0), ("exited", 3, 0)),
        )
        monkeypatch.setattr(restart_mod, "_http_status", lambda c: None)

        reason, tail = restart_mod.wait_for_prod_start("cid", timeout=60)

        assert reason == "the container stopped (exit code 3)"
        assert "gunicorn said" in tail

    def test_a_container_that_keeps_restarting_is_a_failed_start(
        self, monkeypatch, no_sleep, quiet_logs
    ):
        monkeypatch.setattr(
            restart_mod,
            "_container_state",
            _states(("running", 0, 2), ("restarting", 1, 3)),
        )
        monkeypatch.setattr(restart_mod, "_http_status", lambda c: None)

        reason, _ = restart_mod.wait_for_prod_start("cid", timeout=60)

        assert reason == "the container keeps restarting"

    def test_an_app_that_answers_500_is_not_up(self, monkeypatch, no_sleep, quiet_logs):
        """The image's healthcheck, which autodeploy rolls back on, wants < 500."""
        clock = iter(range(0, 1000, 10))
        monkeypatch.setattr(restart_mod.time, "monotonic", lambda: next(clock))
        monkeypatch.setattr(restart_mod, "_container_state", _states(("running", 0, 0)))
        monkeypatch.setattr(restart_mod, "_http_status", lambda c: 500)

        reason, _ = restart_mod.wait_for_prod_start("cid", timeout=60)

        assert reason == "the app answers HTTP 500"


# ── The command ──────────────────────────────────────────────────────────────


class TestTheCommandSaysWhy:
    def _restart(self, runner, args, wait):
        with (
            patch.object(
                restart_mod.compose, "find_main_container", return_value="cid0123456789"
            ),
            patch.object(restart_mod, "require_docker"),
            patch.object(restart_mod, "_detect_changes", return_value=[]),
            patch(
                "splent_cli.commands.product.product_resolve.product_sync",
                MagicMock(),
            ),
            patch.object(
                restart_mod,
                "run",
                return_value=MagicMock(returncode=0, stdout="", stderr=""),
            ),
            patch.object(
                restart_mod.subprocess,
                "run",
                return_value=MagicMock(returncode=0, stdout="0", stderr=""),
            ),
            patch.object(restart_mod, wait[0], return_value=wait[1]),
        ):
            return runner.invoke(product_restart, args)

    def test_a_dev_app_that_fails_to_start_is_not_done(self, runner, product_workspace):
        result = self._restart(
            runner,
            ["--dev"],
            ("wait_for_dev_start", ("the app failed to start", TRACEBACK.strip())),
        )

        assert result.exit_code == 1
        assert "done." not in result.output
        assert "test_app (dev) did not start, the app failed to start." in (
            result.output
        )
        assert "No module named 'missing'" in result.output
        assert "tail -n 100 /var/log/entrypoint.log" in result.output

    def test_a_full_restart_points_at_the_entrypoint_log(
        self, runner, product_workspace
    ):
        result = self._restart(
            runner,
            ["--dev", "--full"],
            ("wait_for_dev_start", ("the app failed to start", "  FAIL [04]")),
        )

        assert result.exit_code == 1
        assert "/var/log/splent/entrypoint.log" in result.output

    def test_a_prod_container_that_stops_is_not_done(self, runner, product_workspace):
        result = self._restart(
            runner,
            ["--prod"],
            ("wait_for_prod_start", ("the container stopped (exit code 3)", "")),
        )

        assert result.exit_code == 1
        assert "done." not in result.output
        assert "did not start, the container stopped (exit code 3)." in result.output
        assert "docker logs cid012345678" in result.output

    def test_an_app_that_answers_is_done(self, runner, product_workspace):
        result = self._restart(runner, ["--dev"], ("wait_for_dev_start", (None, "")))

        assert result.exit_code == 0, result.output
        assert "done." in result.output


class TestFeatureServices:
    def test_a_service_that_did_not_restart_is_not_done(self, capsys):
        with pytest.raises(SystemExit) as exc:
            restart_mod._finish(["redis"])

        assert exc.value.code == 1
        out = capsys.readouterr().out
        assert "1 feature service(s) did not restart: redis" in out
        assert "done." not in out

    def test_everything_restarted_is_done(self, capsys):
        restart_mod._finish([])

        assert "done." in capsys.readouterr().out


class TestTheEnvFileIsReadFirst:
    def test_an_env_file_bash_cannot_read_stops_before_anything_restarts(
        self, runner, product_workspace
    ):
        calls = []

        def fake(cmd, *a, **k):
            calls.append(list(cmd))
            if any("set -a && ." in part for part in cmd):
                return MagicMock(
                    returncode=2,
                    stdout="",
                    stderr="/workspace/test_app/docker/.env: line 4: syntax error",
                )
            return MagicMock(returncode=0, stdout="", stderr="")

        with (
            patch.object(
                restart_mod.compose, "find_main_container", return_value="cid"
            ),
            patch.object(restart_mod, "require_docker"),
            patch.object(restart_mod, "_detect_changes", return_value=[]),
            patch(
                "splent_cli.commands.product.product_resolve.product_sync",
                MagicMock(),
            ),
            patch.object(restart_mod, "run", side_effect=fake),
            patch.object(restart_mod.subprocess, "run", side_effect=fake),
        ):
            result = runner.invoke(product_restart, ["--dev"])

        assert result.exit_code == 1
        assert "test_app/docker/.env cannot be read by bash" in result.output
        assert "Nothing was restarted." in result.output
        assert "line 4: syntax error" in result.output
        assert "splent product:env --merge --dev" in result.output
        # The running app is left alone.
        assert not [c for c in calls if any("pkill" in part for part in c)]
        assert not [c for c in calls if "-d" in c]
        assert "done." not in result.output
