"""
release_docker_image builds the production image the way product:build does.

The release used to run ``docker build <product>/docker`` with no Dockerfile
named, which looks for docker/Dockerfile. Products only ship
Dockerfile.<product>.dev and Dockerfile.<product>.prod, so the Docker Hub
channel could not have produced an image.
"""

from unittest.mock import patch

import pytest

from splent_cli.commands.product import product_build, product_release


@pytest.fixture
def product_ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("DOCKERHUB_USERNAME", "me")
    monkeypatch.setenv("DOCKERHUB_PASSWORD", "hunter2")
    for var in product_build.FORGE_BUILD_ARG_VARS:
        monkeypatch.delenv(var, raising=False)
    docker = tmp_path / "my_app" / "docker"
    docker.mkdir(parents=True)
    (docker / "Dockerfile.my_app.prod").write_text("FROM scratch\n")
    return tmp_path


class TestReleaseDockerImage:
    def test_builds_the_prod_dockerfile_with_the_workspace_as_context(self, product_ws):
        docker_dir = str(product_ws / "my_app" / "docker")
        with (
            patch.object(product_release, "require_docker"),
            patch.object(product_release, "run") as run,
            patch.object(product_build.subprocess, "run") as build,
        ):
            product_release.release_docker_image("my_app", "1.2.3", docker_dir)

        cmd = build.call_args.args[0]
        assert cmd[:2] == ["docker", "build"]
        assert cmd[cmd.index("-f") + 1] == str(
            product_ws / "my_app" / "docker" / "Dockerfile.my_app.prod"
        )
        assert cmd[-1] == str(product_ws)
        tags = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-t"]
        assert tags == ["me/my_app:1.2.3", "me/my_app:latest"]

        pushed = [
            c.args[0] for c in run.call_args_list if c.args[0][:2] == ["docker", "push"]
        ]
        assert pushed == [
            ["docker", "push", "me/my_app:1.2.3"],
            ["docker", "push", "me/my_app:latest"],
        ]

    def test_a_missing_prod_dockerfile_stops_before_logging_in(self, product_ws):
        docker_dir = product_ws / "my_app" / "docker"
        (docker_dir / "Dockerfile.my_app.prod").unlink()
        with (
            patch.object(product_release, "require_docker"),
            patch.object(product_release, "run") as run,
            patch.object(product_build.subprocess, "run") as build,
            pytest.raises(SystemExit) as exc,
        ):
            product_release.release_docker_image("my_app", "1.2.3", str(docker_dir))

        assert exc.value.code == 1
        run.assert_not_called()
        build.assert_not_called()

    def test_a_failed_build_does_not_push(self, product_ws):
        import subprocess

        docker_dir = str(product_ws / "my_app" / "docker")
        with (
            patch.object(product_release, "require_docker"),
            patch.object(product_release, "run") as run,
            patch.object(
                product_build.subprocess,
                "run",
                side_effect=subprocess.CalledProcessError(1, ["docker", "build"]),
            ),
            pytest.raises(SystemExit) as exc,
        ):
            product_release.release_docker_image("my_app", "1.2.3", docker_dir)

        assert exc.value.code == 1
        assert all(c.args[0][:2] != ["docker", "push"] for c in run.call_args_list)
