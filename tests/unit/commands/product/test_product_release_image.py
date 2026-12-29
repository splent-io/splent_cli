"""
release_docker_image builds the production image once and pushes it to every
registry the product declares.

The release used to run ``docker build <product>/docker`` with no Dockerfile
named, which looks for docker/Dockerfile. Products only ship
Dockerfile.<product>.dev and Dockerfile.<product>.prod, so the image channel
could not have produced an image. It also only knew Docker Hub. The forge's
own registry is now the default, every registry gets the version and the
``stable`` channel tag, and a mirror that fails never stops the release.
"""

import subprocess
from unittest.mock import patch

import click
import pytest

from splent_cli.commands.product import product_build, product_release
from splent_cli.services import image_registry

FORGE_IMAGE = "git.splent.io/splent-io/my_app"


@pytest.fixture
def product_ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_FORGE_HOST", "git.splent.io")
    monkeypatch.setenv("SPLENT_FORGE_USER", "release-bot")
    monkeypatch.setenv("SPLENT_FORGE_TOKEN", "forge-token")
    monkeypatch.setenv("DOCKERHUB_USERNAME", "me")
    monkeypatch.setenv("DOCKERHUB_PASSWORD", "hunter2")
    for var in product_build.FORGE_BUILD_ARG_VARS:
        monkeypatch.delenv(var, raising=False)
    docker = tmp_path / "my_app" / "docker"
    docker.mkdir(parents=True)
    (docker.parent / "deploy").mkdir(exist_ok=True)
    (docker / "Dockerfile.my_app.prod").write_text("FROM scratch\n")
    return tmp_path


def _targets(*mirrors):
    return image_registry.image_targets(
        "my_app", "1.2.3", "splent-io", ("forge",), tuple(mirrors)
    )


def _proc_run(exit_code=None):
    """Behave as splent_cli.utils.proc.run: a failed command with check=True
    raises a ClickException, never a CalledProcessError. exit_code(cmd) says
    how each command ends, 0 when it is None."""

    def run(cmd, *, check=True, **_kw):
        code = (exit_code(cmd) if exit_code else 0) or 0
        if check and code:
            raise click.ClickException(f"'{cmd[0]}' failed (exit {code}).")
        return subprocess.CompletedProcess(cmd, code, "", "")

    return run


def _release(product_ws, targets, exit_code=None):
    docker_dir = str(product_ws / "my_app" / "docker")
    exported = []
    with (
        patch.object(product_release, "require_docker"),
        patch.object(product_release, "run", side_effect=_proc_run(exit_code)) as run,
        patch.object(product_build.subprocess, "run") as build,
        patch.object(
            product_build,
            "export_commit",
            side_effect=lambda repo, dest: exported.append((repo, dest)),
        ),
    ):
        product_release.release_docker_image("my_app", "1.2.3", docker_dir, targets)
    build.exported = exported
    return run, build


def _pushed(run):
    return [
        c.args[0][2] for c in run.call_args_list if c.args[0][:2] == ["docker", "push"]
    ]


class TestReleaseDockerImage:
    def test_builds_the_prod_dockerfile_with_the_product_as_its_only_context(
        self, product_ws
    ):
        run, build = _release(product_ws, _targets())
        cmd = build.call_args.args[0]
        assert cmd[:2] == ["docker", "build"]
        # The commit, exported: what a clone of the release tag holds.
        [(repo, tree)] = build.exported
        assert repo == str(product_ws / "my_app")
        assert cmd[-1] == tree
        assert cmd[cmd.index("-f") + 1] == f"{tree}/docker/Dockerfile.my_app.prod"
        tags = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-t"]
        assert tags == [f"{FORGE_IMAGE}:1.2.3", f"{FORGE_IMAGE}:stable"]
        assert _pushed(run) == [f"{FORGE_IMAGE}:1.2.3", f"{FORGE_IMAGE}:stable"]

    def test_it_logs_into_the_forge_registry_with_the_forge_token(self, product_ws):
        run, _ = _release(product_ws, _targets())
        login = run.call_args_list[0]
        assert login.args[0] == [
            "docker",
            "login",
            "git.splent.io",
            "-u",
            "release-bot",
            "--password-stdin",
        ]
        assert login.kwargs["input"] == "forge-token"

    def test_a_docker_hub_mirror_gets_the_same_build(self, product_ws):
        run, build = _release(product_ws, _targets("dockerhub"))
        cmd = build.call_args.args[0]
        tags = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-t"]
        assert "me/my_app:1.2.3" in tags
        assert "me/my_app:stable" in tags
        assert "me/my_app:latest" in tags
        assert _pushed(run)[-1] == "me/my_app:latest"
        hub_login = [
            c for c in run.call_args_list if c.args[0][:2] == ["docker", "login"]
        ][1]
        assert hub_login.args[0] == ["docker", "login", "-u", "me", "--password-stdin"]

    def test_a_mirror_without_credentials_is_left_out(self, product_ws, monkeypatch):
        monkeypatch.delenv("DOCKERHUB_PASSWORD")
        run, build = _release(product_ws, _targets("dockerhub"))
        cmd = build.call_args.args[0]
        tags = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-t"]
        assert all(not t.startswith("me/") for t in tags)
        assert _pushed(run) == [f"{FORGE_IMAGE}:1.2.3", f"{FORGE_IMAGE}:stable"]

    def test_a_failed_mirror_push_does_not_stop_the_release(self, product_ws):
        def fail_hub(cmd):
            return int(cmd[:2] == ["docker", "push"] and cmd[2].startswith("me/"))

        run, _ = _release(product_ws, _targets("dockerhub"), fail_hub)
        assert f"{FORGE_IMAGE}:stable" in _pushed(run)

    def test_a_mirror_that_refuses_the_login_is_left_out(self, product_ws):
        def refuse_hub(cmd):
            return int(cmd[:2] == ["docker", "login"] and "git.splent.io" not in cmd)

        run, build = _release(product_ws, _targets("dockerhub"), refuse_hub)
        cmd = build.call_args.args[0]
        tags = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-t"]
        assert all(not t.startswith("me/") for t in tags)
        assert _pushed(run) == [f"{FORGE_IMAGE}:1.2.3", f"{FORGE_IMAGE}:stable"]

    def test_a_failed_required_push_stops_the_release(self, product_ws):
        def fail_push(cmd):
            return int(cmd[:2] == ["docker", "push"])

        with pytest.raises(SystemExit) as exc:
            _release(product_ws, _targets(), fail_push)
        assert exc.value.code == 1

    def test_a_required_registry_that_refuses_the_login_stops_everything(
        self, product_ws
    ):
        def refuse(cmd):
            return int(cmd[:2] == ["docker", "login"])

        with pytest.raises(SystemExit) as exc:
            _release(product_ws, _targets(), refuse)
        assert exc.value.code == 1

    def test_a_missing_prod_dockerfile_stops_before_logging_in(self, product_ws):
        docker_dir = product_ws / "my_app" / "docker"
        (docker_dir / "Dockerfile.my_app.prod").unlink()
        with (
            patch.object(product_release, "require_docker"),
            patch.object(product_release, "run") as run,
            patch.object(product_build.subprocess, "run") as build,
            pytest.raises(SystemExit) as exc,
        ):
            product_release.release_docker_image(
                "my_app", "1.2.3", str(docker_dir), _targets()
            )

        assert exc.value.code == 1
        run.assert_not_called()
        build.assert_not_called()

    def test_a_failed_build_does_not_push(self, product_ws):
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
            product_release.release_docker_image(
                "my_app", "1.2.3", docker_dir, _targets()
            )

        assert exc.value.code == 1
        assert all(c.args[0][:2] != ["docker", "push"] for c in run.call_args_list)


class TestDeclaredRegistries:
    def _pyproject(self, tmp_path, body):
        path = tmp_path / "pyproject.toml"
        path.write_text('[project]\nname = "x"\n\n' + body)
        return str(path)

    def test_the_forge_by_default(self, tmp_path):
        assert image_registry.declared_registries(self._pyproject(tmp_path, "")) == (
            ("forge",),
            (),
        )

    def test_a_mirror(self, tmp_path):
        path = self._pyproject(
            tmp_path, '[tool.splent.release]\nmirrors = ["dockerhub"]\n'
        )
        assert image_registry.declared_registries(path) == (("forge",), ("dockerhub",))

    def test_an_unknown_registry_is_refused(self, tmp_path):
        path = self._pyproject(
            tmp_path, '[tool.splent.release]\nregistries = ["quay"]\n'
        )
        with pytest.raises(image_registry.RegistryDeclarationError):
            image_registry.declared_registries(path)

    def test_an_empty_list_is_refused(self, tmp_path):
        path = self._pyproject(tmp_path, "[tool.splent.release]\nregistries = []\n")
        with pytest.raises(image_registry.RegistryDeclarationError):
            image_registry.declared_registries(path)


class TestRegistrySession:
    """Logins and pushes use a docker configuration of their own.

    The macOS keychain refused to store the forge login next to the git
    password it already held for the same host, and an empty credsStore is
    not enough because the client detects the platform helper again.
    """

    def test_every_release_host_bypasses_the_credential_helpers(self):
        import json
        import os

        with product_release.registry_session(["git.splent.io"]) as env:
            config_dir = env["DOCKER_CONFIG"]
            config = json.load(open(os.path.join(config_dir, "config.json")))
            assert config["credHelpers"]["git.splent.io"] == ""
            assert config["credHelpers"]["index.docker.io"] == ""
        assert not os.path.exists(config_dir), "the release tokens do not stay behind"

    def test_login_and_push_run_with_it(self, product_ws):
        run, _ = _release(product_ws, _targets())
        docker_calls = [c for c in run.call_args_list if c.args[0][0] == "docker"]
        assert docker_calls
        assert all("DOCKER_CONFIG" in (c.kwargs.get("env") or {}) for c in docker_calls)


def test_a_failed_login_says_what_docker_said(product_ws, capsys):
    # A registry that cannot be reached was reported as wrong credentials.
    def run(cmd, **_kw):
        said = "WARNING! insecure\ndial tcp: connection refused\n"
        return subprocess.CompletedProcess(cmd, 1, "", said)

    with (
        patch.object(product_release, "require_docker"),
        patch.object(product_release, "run", side_effect=run),
        pytest.raises(SystemExit),
    ):
        product_release.release_docker_image(
            "my_app", "1.2.3", str(product_ws / "my_app" / "docker"), _targets()
        )

    assert "git.splent.io. dial tcp: connection refused" in capsys.readouterr().out
