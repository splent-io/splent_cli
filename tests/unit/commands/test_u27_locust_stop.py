"""splent product:locust --stop stops only the Locust process splent product:locust started.

The command used to run ``sh -c "pkill -f 'locust' || true"``: the
``|| true`` made every run report "Locust stopped.", the broad pattern also
matched the dev reloader of a product whose name contains "locust", and
procps pkill could match its own parent shell. pkill now runs directly with
the bootstrap's name, and its return code says what happened.
"""

import pytest
from click.testing import CliRunner

from splent_cli.commands.product import product_locust as mod


class Done:
    def __init__(self, returncode, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


@pytest.fixture
def product(workspace, monkeypatch):
    monkeypatch.setenv("SPLENT_APP", "test_app")
    (workspace / "test_app").mkdir()
    return "test_app"


@pytest.fixture
def docker(monkeypatch):
    state = {"calls": [], "rc": 0, "stderr": ""}

    def fake_run(cmd, **kwargs):
        state["calls"].append(list(cmd))
        return Done(state["rc"], "", state["stderr"])

    monkeypatch.setattr(mod, "require_docker", lambda: None)
    monkeypatch.setattr(mod, "_container_running", lambda name: True)
    monkeypatch.setattr(mod, "run", fake_run)
    return state


def test_stop_runs_pkill_directly_with_a_specific_pattern(product, docker):
    result = CliRunner(mix_stderr=False).invoke(mod.product_locust, ["--stop"])

    assert result.exit_code == 0, result.output + result.stderr
    assert docker["calls"] == [
        ["docker", "exec", "test_app_web", "pkill", "-f", "locustfile_bootstrap"]
    ]


def test_stopped_process_is_reported(product, docker):
    docker["rc"] = 0
    result = CliRunner(mix_stderr=False).invoke(mod.product_locust, ["--stop"])

    assert result.exit_code == 0
    assert "Locust stopped." in result.output
    assert "No Locust process was running." not in result.output


def test_nothing_running_is_reported(product, docker):
    """pkill exits 1 when no process matched."""
    docker["rc"] = 1
    result = CliRunner(mix_stderr=False).invoke(mod.product_locust, ["--stop"])

    assert result.exit_code == 0
    assert "No Locust process was running." in result.output
    assert "Locust stopped." not in result.output


def test_pkill_error_is_an_error(product, docker):
    docker["rc"] = 126
    docker["stderr"] = "OCI runtime exec failed"
    result = CliRunner(mix_stderr=False).invoke(mod.product_locust, ["--stop"])

    assert result.exit_code == 1
    assert "Could not stop Locust in 'test_app_web'" in result.stderr
    assert "OCI runtime exec failed" in result.stderr
    assert "Locust stopped." not in result.output


def test_container_down_has_nothing_to_stop(product, docker, monkeypatch):
    monkeypatch.setattr(mod, "_container_running", lambda name: False)
    result = CliRunner(mix_stderr=False).invoke(mod.product_locust, ["--stop"])

    assert result.exit_code == 0
    assert "Container 'test_app_web' is not running; nothing to stop." in (
        result.output
    )
    assert docker["calls"] == []


def test_stop_takes_no_feature(product, docker):
    result = CliRunner(mix_stderr=False).invoke(mod.product_locust, ["x", "--stop"])

    assert result.exit_code == 2
    assert docker["calls"] == []
