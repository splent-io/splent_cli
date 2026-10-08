"""product:clean, product:run and product:shell report what really happened.

* clean only invokes subcommands with options that exist, no longer runs
  db:reset after the database volume is gone, and points at a command that
  brings the app back (P10-04, D02-12).
* run fails when the entrypoint fails or the dev server never answers, and
  picks the web container, not the first one listed (P10-05).
* shell --cmd keeps the user's command and exit code; the sh fallback is for
  the interactive shell only (P10-07).
"""

from unittest.mock import MagicMock, patch

import click
import pytest
from click.testing import CliRunner

from splent_cli.commands.product.product_clean import product_clean
from splent_cli.commands.product.product_run import product_runc
from splent_cli.commands.product.product_shell import product_shell


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


def _ok(*args, **kwargs):
    return MagicMock(returncode=0, stdout="", stderr="")


def _docker_on_path():
    return patch("splent_cli.utils.proc.shutil.which", return_value="/usr/bin/docker")


# ---------------------------------------------------------------------------
# product:clean
# ---------------------------------------------------------------------------


def _splent_calls(mock_run):
    return [
        list(c.args[0])
        for c in mock_run.call_args_list
        if isinstance(c.args[0], (list, tuple)) and c.args[0][:1] == ["splent"]
    ]


class TestCleanSubcommands:
    def test_every_splent_subcommand_parses(self, runner, product_workspace):
        from splent_cli.cli import cli

        with (
            patch("splent_cli.utils.proc.subprocess.run", side_effect=_ok) as mock_run,
            _docker_on_path(),
        ):
            result = runner.invoke(product_clean, ["--dev", "--yes"])

        assert result.exit_code == 0, result.output
        calls = _splent_calls(mock_run)
        assert calls
        root = click.Context(cli)
        for argv in calls:
            command = cli.get_command(root, argv[1])
            assert command is not None, argv
            # Raises click.UsageError on an option the command does not have.
            command.make_context(argv[1], argv[2:], parent=root)

    def test_db_reset_is_not_called(self, runner, product_workspace):
        with (
            patch("splent_cli.utils.proc.subprocess.run", side_effect=_ok) as mock_run,
            _docker_on_path(),
        ):
            result = runner.invoke(product_clean, ["--dev", "--yes"])

        assert result.exit_code == 0, result.output
        assert not [c for c in _splent_calls(mock_run) if "db:reset" in c]
        assert "regenerate migrations" not in result.output

    def test_subcommands_get_the_selected_environment(
        self, runner, product_workspace, monkeypatch
    ):
        monkeypatch.setenv("SPLENT_ENV", "dev")
        with (
            patch("splent_cli.utils.proc.subprocess.run", side_effect=_ok) as mock_run,
            _docker_on_path(),
        ):
            result = runner.invoke(product_clean, ["--prod", "--yes"])

        assert result.exit_code == 0, result.output
        splent = [
            c
            for c in mock_run.call_args_list
            if isinstance(c.args[0], (list, tuple)) and c.args[0][:1] == ["splent"]
        ]
        assert splent
        for call in splent:
            assert call.kwargs["env"]["SPLENT_ENV"] == "prod"

    def test_dev_hint_brings_the_app_back(self, runner, product_workspace):
        with (
            patch("splent_cli.utils.proc.subprocess.run", side_effect=_ok),
            _docker_on_path(),
        ):
            result = runner.invoke(product_clean, ["--dev", "--yes"])

        assert "splent product:derive --dev" in result.output
        assert "Run 'splent product:up' to start fresh" not in result.output

    def test_prod_hint_brings_the_app_back(self, runner, product_workspace):
        with (
            patch("splent_cli.utils.proc.subprocess.run", side_effect=_ok),
            _docker_on_path(),
        ):
            result = runner.invoke(product_clean, ["--prod", "--yes"])

        assert "splent product:up --prod" in result.output
        assert "splent product:run --prod" in result.output

    def test_a_failed_step_is_not_reported_as_fully_cleaned(
        self, runner, product_workspace
    ):
        def fail_uploads(cmd, **kwargs):
            if "clear:uploads" in cmd:
                return MagicMock(returncode=1, stdout="", stderr="")
            return _ok()

        with (
            patch("splent_cli.utils.proc.subprocess.run", side_effect=fail_uploads),
            _docker_on_path(),
        ):
            result = runner.invoke(product_clean, ["--dev", "--yes"])

        assert result.exit_code == 1
        assert "(dev) fully cleaned" not in result.output
        assert "was not fully cleaned" in result.output


# ---------------------------------------------------------------------------
# product:run
# ---------------------------------------------------------------------------


class FakeRunDocker:
    """``ps -q`` lists ``ids``; ``labels`` maps id -> compose service."""

    def __init__(self, ids, labels, exec_rc=0, curl_rcs=(0,), local_rc=0):
        self.calls = []
        self.ids = ids
        self.labels = labels
        self.exec_rc = exec_rc
        self.curl_rcs = iter(curl_rcs)
        self.local_rc = local_rc

    def __call__(self, cmd, *args, **kwargs):
        self.calls.append(list(cmd))
        if "ps" in cmd:
            return MagicMock(returncode=0, stdout="\n".join(self.ids), stderr="")
        if "inspect" in cmd:
            cid = cmd[-1]
            if "com.docker.compose.service" in " ".join(cmd):
                return MagicMock(returncode=0, stdout=self.labels.get(cid, ""))
            return MagicMock(returncode=0, stdout="")
        if "curl" in cmd:
            return MagicMock(returncode=next(self.curl_rcs), stdout="", stderr="")
        if "tail" in cmd:
            return MagicMock(returncode=0, stdout="boom", stderr="")
        if cmd[:2] == ["docker", "exec"] and "-lc" in cmd:
            return MagicMock(returncode=self.exec_rc, stdout="", stderr="")
        if cmd[:1] == ["bash"]:
            return MagicMock(returncode=self.local_rc, stdout="", stderr="")
        return _ok()

    def entrypoint_execs(self):
        return [c for c in self.calls if c[:2] == ["docker", "exec"] and "-lc" in c]


def _invoke_run(runner, fake, args):
    clock = iter(range(0, 100_000, 50))
    with (
        patch("subprocess.run", side_effect=fake),
        patch("os.path.isfile", return_value=True),
        _docker_on_path(),
        patch("splent_cli.commands.product.product_run.time.sleep"),
        patch(
            "splent_cli.commands.product.product_run.time.monotonic",
            side_effect=lambda: next(clock),
        ),
    ):
        return runner.invoke(product_runc, args)


class TestRunExitCodes:
    def test_entrypoint_failure_exits_nonzero(self, runner, product_workspace):
        fake = FakeRunDocker(["web1"], {"web1": "test_app_web"}, exec_rc=3)
        result = _invoke_run(runner, fake, ["--dev"])

        assert result.exit_code == 3
        assert "Entrypoint failed (exit 3)" in result.output
        # No 120 s wait for a server whose entrypoint already failed.
        assert not [c for c in fake.calls if "curl" in c]

    def test_entrypoint_failure_in_prod_exits_nonzero(self, runner, product_workspace):
        fake = FakeRunDocker(["web1"], {"web1": "test_app_web_deploy"}, exec_rc=2)
        result = _invoke_run(runner, fake, ["--prod"])

        assert result.exit_code == 2

    def test_run_exits_1_when_dev_server_never_answers(self, runner, product_workspace):
        fake = FakeRunDocker(["web1"], {"web1": "test_app_web"}, curl_rcs=[7] * 500)
        result = _invoke_run(runner, fake, ["--dev"])

        assert result.exit_code == 1
        assert "did not answer" in result.output
        assert "boom" in result.output

    def test_local_fallback_failure_exits_nonzero(self, runner, product_workspace):
        fake = FakeRunDocker([], {}, local_rc=4)
        result = _invoke_run(runner, fake, ["--dev"])

        assert result.exit_code == 4
        assert "Entrypoint failed (exit 4)" in result.output

    def test_the_web_container_is_picked_not_the_first(self, runner, product_workspace):
        fake = FakeRunDocker(
            ["db1", "web1"], {"db1": "test_app_db", "web1": "test_app_web"}
        )
        result = _invoke_run(runner, fake, ["--dev"])

        assert result.exit_code == 0, result.output
        execs = fake.entrypoint_execs()
        assert execs and "web1" in execs[0]
        assert "db1" not in execs[0]

    def test_no_web_container_among_running_ones_is_an_error(
        self, runner, product_workspace
    ):
        fake = FakeRunDocker(["db1"], {"db1": "test_app_db"})
        result = _invoke_run(runner, fake, ["--dev"])

        assert result.exit_code == 1
        assert fake.entrypoint_execs() == []
        # It must not fall back to running the entrypoint on the host either.
        assert not [c for c in fake.calls if c[:1] == ["bash"]]


# ---------------------------------------------------------------------------
# product:shell
# ---------------------------------------------------------------------------


def _invoke_shell(runner, rcs, args):
    """Run product:shell with docker exec returning ``rcs`` in turn."""
    codes = iter(rcs)
    calls = []

    def fake(cmd, *a, **k):
        calls.append(list(cmd))
        if "info" in cmd:
            return _ok()
        if "exec" in cmd:
            return MagicMock(returncode=next(codes), stdout="", stderr="")
        return _ok()

    with (
        patch("subprocess.run", side_effect=fake),
        _docker_on_path(),
        patch(
            "splent_cli.commands.product.product_shell.compose.find_main_container",
            return_value="cid1",
        ),
    ):
        result = runner.invoke(product_shell, args)
    return result, [c for c in calls if "exec" in c]


class TestShellExitCodes:
    def test_cmd_failure_propagates_and_never_falls_back(
        self, runner, product_workspace
    ):
        result, execs = _invoke_shell(runner, [127, 0], ["--dev", "--cmd", "nope"])

        assert result.exit_code == 127
        assert len(execs) == 1
        assert execs[0][-3:] == ["sh", "-c", "nope"]

    def test_cmd_exit_code_is_propagated(self, runner, product_workspace):
        result, execs = _invoke_shell(runner, [3], ["--dev", "--cmd", "false"])

        assert result.exit_code == 3

    def test_cmd_success_exits_0(self, runner, product_workspace):
        result, _ = _invoke_shell(runner, [0], ["--dev", "--cmd", "true"])

        assert result.exit_code == 0

    def test_interactive_falls_back_to_sh_on_127(self, runner, product_workspace):
        result, execs = _invoke_shell(runner, [127, 0], ["--dev"])

        assert result.exit_code == 0
        assert [c[-1] for c in execs] == ["bash", "sh"]

    def test_service_cmd_failure_propagates(self, runner, product_workspace):
        result, execs = _invoke_shell(
            runner, [5, 0], ["--dev", "--service", "web", "--cmd", "false"]
        )

        assert result.exit_code == 5
        assert len(execs) == 1

    def test_service_falls_back_to_sh_on_126(self, runner, product_workspace):
        result, execs = _invoke_shell(runner, [126, 0], ["--dev", "--service", "web"])

        assert result.exit_code == 0
        assert [c[-1] for c in execs] == ["bash", "sh"]
