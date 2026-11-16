"""product:test-profile runs the tests with the plugin and reports."""

import json
import subprocess

from click.testing import CliRunner

from splent_cli.commands.product import product_test_profile as module
from splent_cli.services import web_container


def _fake_run(calls, writes):
    def run(cmd, env, stdout=None, check=False):
        calls.append((cmd, env))
        out = env["SPLENT_TEST_PROFILE_DIR"]
        import os

        os.makedirs(out, exist_ok=True)
        with open(f"{out}/run-1-{len(calls)}.json", "w") as f:
            json.dump(writes, f)
        return subprocess.CompletedProcess(cmd, 0)

    return run


PROFILE = {
    "tests": [
        {
            "nodeid": "tests/test_a.py::test_login",
            "path": "/w/splent_feature_auth/src/splent_io/splent_feature_auth/tests/test_a.py",
            "setup": 0.1,
            "call": 0.5,
            "teardown": 0.0,
            "outcome": "passed",
            "causes": {"password hashing": 0.34},
            "queries": 12,
        }
    ],
    "fixtures": [
        {"name": "test_client", "scope": "function", "count": 1, "seconds": 0.1}
    ],
    "session": {},
}


def test_the_tests_run_with_the_plugin_and_the_report_says_why(
    product_workspace, monkeypatch
):
    calls = []
    monkeypatch.setattr(web_container, "running", lambda name: True)
    monkeypatch.setattr(module.subprocess, "run", _fake_run(calls, PROFILE))

    result = CliRunner(mix_stderr=False).invoke(module.product_test_profile, [])

    assert result.exit_code == 0, result.output
    cmd, env = calls[0]
    assert cmd[-1] == "feature:test" or "feature:test" in cmd
    assert f"-p {module.PLUGIN}" in env["PYTEST_ADDOPTS"]
    assert "test_profile" in env["SPLENT_TEST_PROFILE_DIR"]
    assert "password hashing" in result.output
    assert "What to do" in result.output
    timings = product_workspace / ".splent_cache" / "test_timings" / "test_app.json"
    assert timings.is_file()


def test_one_feature_and_a_level_narrow_the_run(product_workspace, monkeypatch):
    calls = []
    monkeypatch.setattr(web_container, "running", lambda name: True)
    monkeypatch.setattr(module.subprocess, "run", _fake_run(calls, PROFILE))

    CliRunner(mix_stderr=False).invoke(
        module.product_test_profile, ["--feature", "auth", "--unit", "-j", "3"]
    )

    cmd, _ = calls[0]
    assert cmd[-5:] == ["feature:test", "auth", "--unit", "-j", "3"]
    assert len(calls) == 1  # no own tests with a feature or a level


def test_a_stopped_product_is_said_so(product_workspace, monkeypatch):
    monkeypatch.setattr(web_container, "running", lambda name: False)

    result = CliRunner(mix_stderr=False).invoke(module.product_test_profile, [])

    assert result.exit_code == 1
    assert "not running" in result.output


def test_nothing_measured_is_a_failure_with_the_likely_reason(
    product_workspace, monkeypatch
):
    monkeypatch.setattr(web_container, "running", lambda name: True)
    monkeypatch.setattr(
        module.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1)
    )

    result = CliRunner(mix_stderr=False).invoke(module.product_test_profile, [])

    assert result.exit_code == 1
    assert "Nothing was measured" in result.output


def test_several_features_are_one_run_each(product_workspace, monkeypatch):
    """feature:test takes one feature, so two --feature are two runs."""
    calls = []
    monkeypatch.setattr(web_container, "running", lambda name: True)
    monkeypatch.setattr(module.subprocess, "run", _fake_run(calls, PROFILE))

    CliRunner(mix_stderr=False).invoke(
        module.product_test_profile, ["--feature", "auth", "--feature", "dataset"]
    )

    runs = [cmd[cmd.index("feature:test") :] for cmd, _ in calls]
    assert runs == [["feature:test", "auth"], ["feature:test", "dataset"]]
