"""A release of the framework or the CLI refreshes pip's record of the
checkout in the running containers that install it.

After a framework release the web container still said 1.18.2 until someone
ran pip install -e by hand, and pip resolves a feature's
splent_framework>=X against that record.
"""

import subprocess
from unittest.mock import patch

from click.testing import CliRunner

from splent_cli.commands.release import release_core
from splent_cli.services import editable_refresh, release
from splent_cli.utils import feature_utils


def _done(cmd, stdout="", returncode=0):
    return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr="")


class FakeDocker:
    """docker ps, pip show and pip install, as the containers answer them."""

    def __init__(self, containers, editable, failing=()):
        self.containers = containers
        self.editable = editable  # container -> editable location
        self.failing = set(failing)
        self.calls = []

    def __call__(self, cmd, **kwargs):
        self.calls.append(cmd)
        if cmd[:2] == ["docker", "ps"]:
            return _done(cmd, "\n".join(self.containers) + "\n")
        container = cmd[cmd.index("root") + 1] if "-u" in cmd else cmd[2]
        if "show" in cmd:
            where = self.editable.get(container)
            if where is None:
                return _done(cmd, "Name: splent_framework\nVersion: 1.26.0\n")
            return _done(
                cmd,
                "Name: splent_framework\nVersion: 1.18.2\n"
                f"Editable project location: {where}\n",
            )
        if "install" in cmd:
            return _done(cmd, returncode=1 if container in self.failing else 0)
        return _done(cmd)


def _installs(fake):
    return [c for c in fake.calls if "install" in c]


def test_only_containers_running_the_checkout_are_refreshed(monkeypatch):
    monkeypatch.delenv("SPLENT_CONTAINER", raising=False)
    fake = FakeDocker(
        ["uvlhub_splent_web", "filehub_splent_web", "uvlhub_splent_db"],
        {"uvlhub_splent_web": "/workspace/splent_framework"},
    )
    monkeypatch.setattr(editable_refresh, "run", fake)
    given_back = []
    monkeypatch.setattr(
        feature_utils,
        "_give_back_to_workspace_owner",
        lambda container, path: given_back.append((container, path)),
    )

    refreshed = editable_refresh.refresh_editable_installs("splent_framework", "1.27.0")

    assert refreshed == ["uvlhub_splent_web"]
    (install,) = _installs(fake)
    assert install[:5] == ["docker", "exec", "-u", "root", "uvlhub_splent_web"]
    assert "--no-deps" in install and "--no-build-isolation" in install
    assert install[-2:] == ["-e", "/workspace/splent_framework"]
    # Nothing is asked of a database container.
    assert not any("uvlhub_splent_db" in c for c in fake.calls)
    # What pip wrote into the checkout goes back to the workspace's owner.
    assert given_back == [("uvlhub_splent_web", "/workspace/splent_framework")]


def test_the_cli_container_is_refreshed_by_its_hostname(monkeypatch):
    monkeypatch.setenv("SPLENT_CONTAINER", "cli")
    monkeypatch.setattr(editable_refresh.socket, "gethostname", lambda: "6fd9e7d4020b")
    fake = FakeDocker([], {"6fd9e7d4020b": "/workspace/splent_cli"})
    monkeypatch.setattr(editable_refresh, "run", fake)
    monkeypatch.setattr(feature_utils, "_give_back_to_workspace_owner", lambda *a: None)

    refreshed = editable_refresh.refresh_editable_installs("splent_cli", "1.45.0")

    assert refreshed == ["the CLI's container"]
    assert _installs(fake)[0][4] == "6fd9e7d4020b"


def test_a_failed_refresh_says_how_to_do_it_and_never_fails(monkeypatch, capsys):
    monkeypatch.delenv("SPLENT_CONTAINER", raising=False)
    fake = FakeDocker(
        ["uvlhub_splent_web"],
        {"uvlhub_splent_web": "/workspace/splent_framework"},
        failing=["uvlhub_splent_web"],
    )
    monkeypatch.setattr(editable_refresh, "run", fake)

    assert editable_refresh.refresh_editable_installs("splent_framework", "1") == []
    out = capsys.readouterr().out
    assert "docker exec -u root uvlhub_splent_web pip install" in out


def test_no_docker_is_no_refresh(monkeypatch):
    def missing(cmd, **kwargs):
        raise editable_refresh.click.ClickException("'docker' is not installed")

    monkeypatch.setattr(editable_refresh, "run", missing)
    assert editable_refresh.refresh_editable_installs("splent_framework", "1") == []


def test_release_framework_refreshes_after_the_pipeline(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    with (
        patch.object(release, "resolve_channels", return_value=["forge"]),
        patch.object(release, "confirm_single_channel"),
        patch.object(release, "run_release_pipeline") as pipeline,
        patch.object(editable_refresh, "refresh_editable_installs") as refresh,
    ):
        result = CliRunner().invoke(release_core.release_framework, ["1.27.0"])

    assert result.exit_code == 0, result.output
    pipeline.assert_called_once()
    refresh.assert_called_once_with("splent_framework", "1.27.0")


def test_a_refused_release_refreshes_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    with (
        patch.object(release, "resolve_channels", return_value=["forge"]),
        patch.object(release, "confirm_single_channel"),
        patch.object(release, "run_release_pipeline", side_effect=SystemExit(1)),
        patch.object(editable_refresh, "refresh_editable_installs") as refresh,
    ):
        result = CliRunner().invoke(release_core.release_cli, ["1.45.0"])

    assert result.exit_code == 1
    refresh.assert_not_called()
