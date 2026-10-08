"""
compose.find_main_container picks the product's web container, or nothing.

In a prod stack no container mounts ``/workspace`` itself, so the old
"first container of the project" fallback handed shell, run and restart the
database container. The web service is named ``<product>_web`` (dev) or
``<product>_web_deploy`` (prod) and Compose labels every container with it.
"""

import subprocess
from unittest.mock import MagicMock, patch

from splent_cli.services import compose

RUN = "splent_cli.services.compose.subprocess.run"


def _fake_docker(containers, calls=None):
    """containers: {cid: (service_label, [mount destinations])}, in ps order."""

    def run(cmd, **kwargs):
        if calls is not None:
            calls.append((cmd, kwargs))
        if "ps" in cmd:
            return MagicMock(returncode=0, stdout="\n".join(containers) + "\n")
        if "inspect" in cmd:
            cid = cmd[-1]
            service, mounts = containers[cid]
            fmt = cmd[cmd.index("-f") + 1]
            if "com.docker.compose.service" in fmt:
                return MagicMock(returncode=0, stdout=f"{service}\n")
            return MagicMock(returncode=0, stdout=" ".join(mounts) + " \n")
        raise AssertionError(f"unexpected call {cmd}")

    return run


class TestSelection:
    def test_prefers_the_web_service_over_the_first_container(self, tmp_path):
        containers = {
            "db1": ("test_app_db_deploy", ["/var/lib/mysql"]),
            "web1": ("test_app_web_deploy", ["/workspace/test_app/uploads"]),
        }
        with patch(RUN, side_effect=_fake_docker(containers)):
            cid = compose.find_main_container(
                "test_app_prod", "docker-compose.prod.yml", str(tmp_path)
            )
        assert cid == "web1"

    def test_dev_web_service_is_found_by_label(self, tmp_path):
        containers = {
            "db1": ("test_app_db", ["/var/lib/mysql"]),
            "web1": ("test_app_web", ["/workspace"]),
        }
        with patch(RUN, side_effect=_fake_docker(containers)):
            cid = compose.find_main_container(
                "test_app_dev", "docker-compose.dev.yml", str(tmp_path)
            )
        assert cid == "web1"

    def test_falls_back_to_the_workspace_mount(self, tmp_path):
        """A product whose web service has another name still works in dev."""
        containers = {
            "db1": ("test_app_db", ["/var/lib/mysql"]),
            "app1": ("app", ["/workspace"]),
        }
        with patch(RUN, side_effect=_fake_docker(containers)):
            cid = compose.find_main_container(
                "test_app_dev", "docker-compose.dev.yml", str(tmp_path)
            )
        assert cid == "app1"

    def test_no_web_service_and_no_mount_is_none(self, tmp_path):
        containers = {
            "db1": ("test_app_db_deploy", ["/var/lib/mysql"]),
            "x1": ("something_else", ["/data"]),
        }
        with patch(RUN, side_effect=_fake_docker(containers)):
            cid = compose.find_main_container(
                "test_app_prod", "docker-compose.prod.yml", str(tmp_path)
            )
        assert cid is None

    def test_another_products_web_label_is_not_ours(self, tmp_path):
        containers = {"w": ("other_app_web", ["/data"])}
        with patch(RUN, side_effect=_fake_docker(containers)):
            assert (
                compose.find_main_container("test_app_dev", "f.yml", str(tmp_path))
                is None
            )


class TestDockerUnavailable:
    def test_missing_docker_binary_is_none(self, tmp_path):
        with patch(RUN, side_effect=FileNotFoundError("docker")):
            assert (
                compose.find_main_container("test_app_dev", "f.yml", str(tmp_path))
                is None
            )

    def test_a_hung_daemon_is_none(self, tmp_path):
        with patch(
            RUN, side_effect=subprocess.TimeoutExpired(["docker", "compose"], 30)
        ):
            assert (
                compose.find_main_container("test_app_dev", "f.yml", str(tmp_path))
                is None
            )

    def test_a_failing_ps_is_none(self, tmp_path):
        with patch(RUN, return_value=MagicMock(returncode=1, stdout="", stderr="x")):
            assert (
                compose.find_main_container("test_app_dev", "f.yml", str(tmp_path))
                is None
            )

    def test_an_inspect_that_hangs_is_skipped(self, tmp_path):
        def run(cmd, **kwargs):
            if "ps" in cmd:
                return MagicMock(returncode=0, stdout="c1\n")
            raise subprocess.TimeoutExpired(cmd, 30)

        with patch(RUN, side_effect=run):
            assert (
                compose.find_main_container("test_app_dev", "f.yml", str(tmp_path))
                is None
            )

    def test_every_probe_is_bounded(self, tmp_path):
        calls = []
        containers = {"c1": ("x", ["/data"]), "c2": ("y", ["/data"])}
        with patch(RUN, side_effect=_fake_docker(containers, calls)):
            compose.find_main_container("test_app_dev", "f.yml", str(tmp_path))
        assert calls
        for _cmd, kwargs in calls:
            assert kwargs.get("timeout"), _cmd


class TestHotReloadWithoutDocker:
    """feature:add/remove call these after writing; no docker must not crash."""

    def _product(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SPLENT_ENV", "dev")
        docker = tmp_path / "test_app" / "docker"
        docker.mkdir(parents=True)
        (docker / "docker-compose.dev.yml").write_text("services: {}\n")
        return str(tmp_path / "test_app")

    def test_hot_reinstall_skips(self, tmp_path, monkeypatch, capsys):
        from splent_cli.utils.feature_utils import hot_reinstall

        product = self._product(tmp_path, monkeypatch)
        with patch("subprocess.run", side_effect=FileNotFoundError("docker")):
            hot_reinstall(product, "/workspace/splent_feature_x", "splent_feature_x")
        assert "skipping" in capsys.readouterr().out

    def test_hot_uninstall_skips(self, tmp_path, monkeypatch, capsys):
        from splent_cli.utils.feature_utils import hot_uninstall

        product = self._product(tmp_path, monkeypatch)
        with patch("subprocess.run", side_effect=FileNotFoundError("docker")):
            hot_uninstall(product, "splent_feature_x")
        assert "skipping" in capsys.readouterr().out
