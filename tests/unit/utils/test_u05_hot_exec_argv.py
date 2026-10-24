"""hot_reinstall and hot_uninstall run docker exec with an argv list.

Names used to be interpolated into ``bash -c`` strings, so a space or a
``;`` in a feature name ran something else in the web container.
"""

import subprocess

import pytest

from splent_cli.utils import feature_utils


@pytest.fixture
def calls(monkeypatch):
    from splent_cli.services import compose

    monkeypatch.setattr(compose, "resolve_file", lambda *a, **k: "/p/docker/dev.yml")
    monkeypatch.setattr(compose, "project_name", lambda *a, **k: "proj_dev")
    monkeypatch.setattr(compose, "find_main_container", lambda *a, **k: "cid123")
    recorded = []

    def fake_run(cmd, *args, **kwargs):
        recorded.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("splent_cli.utils.proc.subprocess.run", fake_run)
    return recorded


def _no_shell(cmds):
    for cmd in cmds:
        assert isinstance(cmd, list)
        assert "bash" not in cmd and "sh" not in cmd and "-c" not in cmd


def test_hot_uninstall_passes_the_name_as_one_argument(calls):
    feature_utils.hot_uninstall("/ws/my_app", "splent_feature_x; touch /tmp/pwned")

    _no_shell(calls)
    assert calls[0] == [
        "docker",
        "exec",
        "cid123",
        "pip",
        "uninstall",
        "-y",
        "-q",
        "splent_feature_x; touch /tmp/pwned",
    ]
    assert calls[1] == [
        "docker",
        "exec",
        "cid123",
        "touch",
        "/workspace/my_app/src/my_app/__init__.py",
    ]


def test_hot_reinstall_passes_the_path_as_one_argument(calls, monkeypatch):
    from types import SimpleNamespace

    from splent_cli.services import context

    owner = SimpleNamespace(st_uid=1000, st_gid=1000)
    monkeypatch.setattr(
        context, "workspace_in_reach", lambda: SimpleNamespace(stat=lambda: owner)
    )

    feature_utils.hot_reinstall(
        "/ws/my_app", "/workspace/splent_feature_x && id", "splent_feature_x"
    )

    _no_shell(calls)
    assert calls[0] == [
        "docker",
        "exec",
        "cid123",
        "pip",
        "install",
        "--no-cache-dir",
        "--root-user-action=ignore",
        "-q",
        "-e",
        "/workspace/splent_feature_x && id",
    ]
    # What pip wrote there goes back to the workspace's owner.
    assert calls[1][3:6] == ["find", "-H", "/workspace/splent_feature_x && id"]
    assert calls[2][-2:] == ["touch", "/workspace/my_app/src/my_app/__init__.py"]
