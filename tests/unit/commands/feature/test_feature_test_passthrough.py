"""feature:test hands the caller's pytest settings to the web container."""

import pytest

from splent_cli.commands.feature import feature_test


def test_pytest_addopts_reaches_the_container(monkeypatch):
    calls = []

    class Done:
        returncode = 0

    monkeypatch.setattr(feature_test.context, "require_app", lambda: "app")
    monkeypatch.setattr(feature_test, "_container_running", lambda name: True)
    monkeypatch.setattr(feature_test, "run", lambda cmd, **k: calls.append(cmd) or Done)
    monkeypatch.setenv("PYTEST_ADDOPTS", "-p no:cacheprovider")
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")

    with pytest.raises(SystemExit):
        feature_test._delegate_to_web_container(["splent_feature_notes"])

    cmd = calls[0]
    assert "PYTEST_ADDOPTS=-p no:cacheprovider" in cmd
    assert "PYTHONDONTWRITEBYTECODE=1" in cmd
    assert cmd.index("PYTEST_ADDOPTS=-p no:cacheprovider") < cmd.index("app_web")


def test_nothing_extra_is_passed_when_unset(monkeypatch):
    calls = []

    class Done:
        returncode = 0

    monkeypatch.setattr(feature_test.context, "require_app", lambda: "app")
    monkeypatch.setattr(feature_test, "_container_running", lambda name: True)
    monkeypatch.setattr(feature_test, "run", lambda cmd, **k: calls.append(cmd) or Done)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)

    with pytest.raises(SystemExit):
        feature_test._delegate_to_web_container([])

    assert not any("PYTEST_ADDOPTS" in part for part in calls[0])
