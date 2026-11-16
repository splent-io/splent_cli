"""product:select, product:port and product:containers guard their inputs.

* select only accepts a product of the workspace by name (P10-12), and
  context.require_app refuses a SPLENT_APP that is a path.
* port matches the container name exactly and prefers the web service
  (P10-24).
* containers bounds 'docker compose ps' and explains a missing or silent
  docker (P02-18).
"""

import subprocess
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.product import product_port
from splent_cli.commands.product.product_containers import product_docker
from splent_cli.commands.product.product_port import (
    find_app_service,
    get_runtime_ports,
)
from splent_cli.commands.product.product_select import select_app
from splent_cli.services import context


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


def _product(path, splent=True):
    path.mkdir(parents=True)
    body = f'[project]\nname = "{path.name}"\n'
    if splent:
        body += "[tool.splent]\nfeatures = []\n"
    (path / "pyproject.toml").write_text(body)
    return path


# ---------------------------------------------------------------------------
# P10-12: product:select
# ---------------------------------------------------------------------------


class TestSelectValidatesTheName:
    def test_accepts_a_product_of_the_workspace(self, runner, workspace):
        _product(workspace / "my_app")
        result = runner.invoke(select_app, ["my_app"])

        assert result.exit_code == 0, result.output
        assert "SPLENT_APP=my_app" in (workspace / ".env").read_text()

    @pytest.mark.parametrize("name", ["..", ".splent_cache", "../outside", "a/b"])
    def test_select_rejects_paths_outside_workspace(
        self, runner, tmp_path, monkeypatch, name
    ):
        workspace = tmp_path / "ws"
        workspace.mkdir()
        monkeypatch.setenv("WORKING_DIR", str(workspace))
        (workspace / ".splent_cache").mkdir()
        _product(tmp_path / "outside")
        _product(workspace / "a" / "b")
        (workspace / ".env").write_text("SPLENT_APP=keep\n")

        result = runner.invoke(select_app, [name])

        assert result.exit_code == 1
        assert (workspace / ".env").read_text() == "SPLENT_APP=keep\n"

    def test_rejects_an_absolute_path(self, runner, workspace, tmp_path_factory):
        outside = _product(tmp_path_factory.mktemp("elsewhere") / "prod_x")
        (workspace / ".env").write_text("SPLENT_APP=keep\n")

        result = runner.invoke(select_app, [str(outside)])

        assert result.exit_code == 1
        assert (workspace / ".env").read_text() == "SPLENT_APP=keep\n"

    def test_rejects_a_folder_that_is_not_a_product(self, runner, workspace):
        (workspace / "notes").mkdir()
        _product(workspace / "plain", splent=False)

        for name in ("notes", "plain"):
            result = runner.invoke(select_app, [name])
            assert result.exit_code == 1, name
            assert "not a SPLENT product" in (result.output + result.stderr)

    def test_rejects_a_name_with_a_newline(self, runner, workspace):
        result = runner.invoke(select_app, ["my_app\nSPLENT_ENV=prod"])

        assert result.exit_code == 1
        assert (
            not (workspace / ".env").exists()
            or "SPLENT_ENV=prod" not in (workspace / ".env").read_text()
        )


class TestRequireAppRefusesPaths:
    @pytest.mark.parametrize("value", ["../other", "/abs/app", "..", "a/b", "a\\b"])
    def test_rejects_paths(self, monkeypatch, value):
        monkeypatch.setenv("SPLENT_APP", value)
        with pytest.raises(SystemExit) as exc:
            context.require_app()
        assert exc.value.code == 1

    @pytest.mark.parametrize("value", ["my_app", "Legacy-App", "app.v2"])
    def test_keeps_legacy_names(self, monkeypatch, value):
        monkeypatch.setenv("SPLENT_APP", value)
        assert context.require_app() == value


# ---------------------------------------------------------------------------
# P10-24: product:port
# ---------------------------------------------------------------------------


def _docker_ps(monkeypatch, stdout):
    monkeypatch.setattr(
        product_port.subprocess,
        "run",
        lambda *a, **k: MagicMock(returncode=0, stdout=stdout, stderr=""),
    )


class TestPortExactMatch:
    def test_exact_container_name_is_matched(self, monkeypatch):
        _docker_ps(
            monkeypatch,
            "test_app_web_deploy 0.0.0.0:80->5000/tcp\n"
            "test_app_web 0.0.0.0:5591->5000/tcp\n",
        )
        assert get_runtime_ports("test_app_web") == ("5591", "5000")

    def test_a_longer_name_alone_is_not_a_match(self, monkeypatch):
        _docker_ps(monkeypatch, "test_app_web_deploy 0.0.0.0:80->5000/tcp\n")
        with pytest.raises(Exception, match="not running"):
            get_runtime_ports("test_app_web")

    def test_find_app_service_prefers_the_web_service(self):
        services = {"services": {"test_app_db": {}, "test_app_web": {}}}
        assert find_app_service("test_app", services)[0] == "test_app_web"

    def test_find_app_service_prefers_the_deploy_web_service(self):
        services = {"services": {"test_app_db_deploy": {}, "test_app_web_deploy": {}}}
        assert find_app_service("test_app", services)[0] == "test_app_web_deploy"

    def test_find_app_service_still_falls_back_to_a_match(self):
        services = {"services": {"redis": {}, "test_app_app": {}}}
        assert find_app_service("test_app", services)[0] == "test_app_app"

    def test_product_port_command_prints_url(
        self, runner, product_workspace, monkeypatch
    ):
        docker = product_workspace / "test_app" / "docker"
        (docker / ".env").write_text("SPLENT_ENV=dev\n")
        (docker / "docker-compose.dev.yml").write_text(
            "services:\n  test_app_db: {}\n  test_app_web: {}\n"
        )
        _docker_ps(
            monkeypatch,
            "test_app_web_deploy 0.0.0.0:80->5000/tcp\n"
            "test_app_db 0.0.0.0:3306->3306/tcp\n"
            "test_app_web 0.0.0.0:5591->5000/tcp\n",
        )
        result = runner.invoke(product_port.product_port, [])

        assert result.exit_code == 0, result.output
        assert "http://localhost:5591" in result.output


# ---------------------------------------------------------------------------
# P02-18: product:containers
# ---------------------------------------------------------------------------


def _containers_with(compose_ps):
    def fake(cmd, *a, **k):
        if cmd[:2] == ["docker", "info"]:
            return MagicMock(returncode=0, stdout="", stderr="")
        return compose_ps(cmd, *a, **k)

    return fake


class TestContainersBoundsDocker:
    def test_compose_ps_has_a_timeout(self, runner, product_workspace):
        seen = []

        def ps(cmd, *a, **k):
            seen.append(k.get("timeout"))
            return MagicMock(returncode=0, stdout="", stderr="")

        with (
            patch("subprocess.run", side_effect=_containers_with(ps)),
            patch("splent_cli.utils.proc.shutil.which", return_value="/x/docker"),
        ):
            result = runner.invoke(product_docker, ["--dev"])

        assert result.exit_code == 0, result.output
        assert seen and all(t == 30 for t in seen)

    def test_docker_that_does_not_answer_is_reported(self, runner, product_workspace):
        def ps(cmd, *a, **k):
            raise subprocess.TimeoutExpired(cmd, 30)

        with (
            patch("subprocess.run", side_effect=_containers_with(ps)),
            patch("splent_cli.utils.proc.shutil.which", return_value="/x/docker"),
        ):
            result = runner.invoke(product_docker, ["--dev"])

        assert result.exit_code == 1
        assert "docker did not answer" in (result.output + result.stderr)
        assert "Traceback" not in result.output

    def test_missing_docker_is_reported(self, runner, product_workspace):
        def ps(cmd, *a, **k):
            raise FileNotFoundError("docker")

        with (
            patch("subprocess.run", side_effect=_containers_with(ps)),
            patch("splent_cli.utils.proc.shutil.which", return_value="/x/docker"),
        ):
            result = runner.invoke(product_docker, ["--dev"])

        assert result.exit_code == 1
        assert "docker not found" in (result.output + result.stderr)

    def test_requires_docker_up_front(self, runner, product_workspace):
        with (
            patch("subprocess.run") as mock_run,
            patch("splent_cli.utils.proc.shutil.which", return_value=None),
        ):
            result = runner.invoke(product_docker, ["--dev"])

        assert result.exit_code == 1
        assert mock_run.call_count == 0
