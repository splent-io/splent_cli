"""
product:up: which env file the product stack reads, when SPLENT_ENV is
persisted, what counts as a usable setup, and the health wait.

Hermetic: docker is mocked at ``subprocess.run`` and the PATH lookup the
daemon check does is patched, so these run on a machine without docker.
"""

import json
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.product import product_up as up_mod
from splent_cli.commands.product.product_up import product_up
from splent_cli.services import compose

FEATURE = "splent_io/splent_feature_redis@v1.0.0"


@pytest.fixture(autouse=True)
def docker_on_path(monkeypatch):
    """require_docker looks docker up on PATH before probing the daemon."""
    monkeypatch.setattr(
        "splent_cli.utils.proc.shutil.which", lambda name: f"/usr/bin/{name}"
    )
    monkeypatch.setattr(compose, "_PIN_FALLBACK_WARNED", set())


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


@pytest.fixture
def ws(tmp_path, monkeypatch):
    """test_app declared with the current [tool.splent] lists."""
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    monkeypatch.setenv("SPLENT_ENV", "dev")
    docker = tmp_path / "test_app" / "docker"
    docker.mkdir(parents=True)
    (docker.parent / "deploy").mkdir(exist_ok=True)
    (tmp_path / "test_app" / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n'
        "[tool.splent]\nfeatures = []\n"
    )
    (docker / "docker-compose.dev.yml").write_text("services: {}\n")
    (docker / "docker-compose.prod.yml").write_text("services: {}\n")
    (docker / ".env").write_text("FOO=1\nSPLENT_ENV=dev\n")
    return tmp_path


def _declare_feature(ws, compose_text="services:\n  redis:\n    image: redis\n"):
    (ws / "test_app" / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n'
        f'[tool.splent]\nfeatures = ["{FEATURE}"]\n'
    )
    docker = ws / ".splent_cache" / "features" / FEATURE / "docker"
    docker.mkdir(parents=True)
    (docker.parent / "deploy").mkdir(exist_ok=True)
    for env in ("dev", "prod"):
        (docker / f"docker-compose.{env}.yml").write_text(compose_text)
    return docker


def _ups(mock_run):
    return [c[0][0] for c in mock_run.call_args_list if "up" in c[0][0]]


def _project(cmd):
    return cmd[cmd.index("-p") + 1]


def _ok(*args, **kwargs):
    return MagicMock(returncode=0, stdout="", stderr="")


# ---------------------------------------------------------------------------
# P10-02: the product stack reads the env file of its environment
# ---------------------------------------------------------------------------


class TestProductStackEnvFile:
    def test_prod_product_stack_reads_env_deploy(self, runner, ws):
        deploy = ws / "test_app" / "docker" / ".env.deploy"
        deploy.write_text("SPLENT_DB_BIND_HOST=127.0.0.1\n")

        with patch("subprocess.run", side_effect=_ok) as run:
            result = runner.invoke(product_up, ["--prod"])

        assert result.exit_code == 0, result.output
        product = [c for c in _ups(run) if _project(c) == "test_app_prod"]
        assert product
        assert product[0][product[0].index("--env-file") + 1] == str(deploy)

    def test_prod_without_env_deploy_warns_before_starting(self, runner, ws):
        with patch("subprocess.run", side_effect=_ok) as run:
            result = runner.invoke(product_up, ["--prod"])

        assert result.exit_code == 0
        assert "deploy/.env does not exist" in result.output
        assert "splent product:env --merge --prod" in result.output
        assert "--env-file" not in _ups(run)[-1]

    def test_dev_product_stack_reads_docker_env(self, runner, ws):
        with patch("subprocess.run", side_effect=_ok) as run:
            runner.invoke(product_up, ["--dev"])

        cmd = _ups(run)[-1]
        assert _project(cmd) == "test_app_dev"
        assert cmd[cmd.index("--env-file") + 1] == str(
            ws / "test_app" / "docker" / ".env"
        )


# ---------------------------------------------------------------------------
# P10-10: nothing to start is an error, and so is an unknown environment
# ---------------------------------------------------------------------------


class TestUnusableSetup:
    def test_unknown_splent_env_exits_1(self, runner, ws, monkeypatch):
        monkeypatch.setenv("SPLENT_ENV", "staging")
        with patch("subprocess.run", side_effect=_ok) as run:
            result = runner.invoke(product_up, [])

        assert result.exit_code == 1
        assert "staging" in result.output
        assert _ups(run) == []
        assert "SPLENT_ENV=dev" in (ws / "test_app" / "docker" / ".env").read_text()

    def test_missing_product_compose_exits_1(self, runner, ws):
        for f in ("docker-compose.dev.yml", "docker-compose.prod.yml"):
            (ws / "test_app" / "docker" / f).unlink()

        with patch("subprocess.run", side_effect=_ok) as run:
            result = runner.invoke(product_up, ["--prod"])

        assert result.exit_code == 1
        assert "No Docker Compose file" in result.output
        assert _ups(run) == []
        assert "SPLENT_ENV=dev" in (ws / "test_app" / "docker" / ".env").read_text()

    def test_a_feature_without_compose_is_still_skipped(self, runner, ws):
        (ws / "test_app" / "pyproject.toml").write_text(
            '[project]\nname = "test_app"\nversion = "1.0.0"\n'
            '[tool.splent]\nfeatures = ["splent_io/splent_feature_auth@v1.0.0"]\n'
        )
        with patch("subprocess.run", side_effect=_ok) as run:
            result = runner.invoke(product_up, ["--dev"])

        assert result.exit_code == 0
        assert [_project(c) for c in _ups(run)] == ["test_app_dev"]


# ---------------------------------------------------------------------------
# P10-13: SPLENT_ENV is persisted only right before the product starts
# ---------------------------------------------------------------------------


class TestSplentEnvPersistence:
    def test_a_failed_prod_up_does_not_mark_the_product_deployed(self, runner, ws):
        _declare_feature(ws)

        def run(cmd, **kwargs):
            if "up" in cmd:
                return MagicMock(returncode=1, stdout="", stderr="boom")
            return _ok()

        with patch("subprocess.run", side_effect=run):
            result = runner.invoke(product_up, ["--prod"])

        assert result.exit_code == 1
        assert "SPLENT_ENV=dev" in (ws / "test_app" / "docker" / ".env").read_text()

    def test_missing_pyproject_does_not_mark_the_product(self, runner, ws):
        (ws / "test_app" / "pyproject.toml").unlink()
        with patch("subprocess.run", side_effect=_ok):
            result = runner.invoke(product_up, ["--prod"])

        assert result.exit_code == 1
        assert "SPLENT_ENV=dev" in (ws / "test_app" / "docker" / ".env").read_text()

    def test_written_after_the_features_and_before_the_product(self, runner, ws):
        _declare_feature(ws)
        env_file = ws / "test_app" / "docker" / ".env"
        seen = {}

        def run(cmd, **kwargs):
            if "up" in cmd:
                seen[_project(cmd)] = "SPLENT_ENV=prod" in env_file.read_text()
            return _ok()

        with patch("subprocess.run", side_effect=run):
            result = runner.invoke(product_up, ["--prod"])

        assert result.exit_code == 0, result.output
        assert seen == {
            "test_app_splent_io_splent_feature_redis_prod": False,
            "test_app_prod": True,
        }


class TestSyncSplentEnv:
    def test_prod_is_rewritten_to_dev(self, tmp_path):
        env = tmp_path / "docker" / ".env"
        env.parent.mkdir()
        env.write_text("A=1\nSPLENT_ENV=prod\nB=2\n")

        up_mod._sync_splent_env(str(tmp_path), "dev")

        assert env.read_text() == "A=1\nSPLENT_ENV=dev\nB=2\n"

    def test_the_key_is_added_when_missing(self, tmp_path):
        env = tmp_path / "docker" / ".env"
        env.parent.mkdir()
        env.write_text("A=1\n")

        up_mod._sync_splent_env(str(tmp_path), "prod")

        assert env.read_text() == "A=1\nSPLENT_ENV=prod\n"

    def test_no_file_is_left_alone(self, tmp_path):
        up_mod._sync_splent_env(str(tmp_path), "dev")
        assert not (tmp_path / "docker" / ".env").exists()

    def test_a_failed_write_keeps_the_old_file(self, tmp_path):
        """The file holds secrets: a full disk must not leave it empty."""
        env = tmp_path / "docker" / ".env"
        env.parent.mkdir()
        env.write_text("SECRET_KEY=s3cr3t\nSPLENT_ENV=prod\n")

        def full_disk(fd, *args, **kwargs):
            raise OSError(28, "No space left on device")

        with patch("os.fsync", side_effect=full_disk):
            with pytest.raises(OSError):
                up_mod._sync_splent_env(str(tmp_path), "dev")

        assert env.read_text() == "SECRET_KEY=s3cr3t\nSPLENT_ENV=prod\n"
        assert [p.name for p in env.parent.iterdir()] == [".env"]


# ---------------------------------------------------------------------------
# P10-20: health wait, its timeout, and --build
# ---------------------------------------------------------------------------


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def _ps(*health):
    lines = [json.dumps({"Name": f"c{i}", "Health": h}) for i, h in enumerate(health)]
    return MagicMock(returncode=0, stdout="\n".join(lines), stderr="")


class TestHealthWait:
    def test_returns_once_every_container_is_healthy(self, tmp_path):
        clock = _Clock()
        answers = iter([_ps("starting", ""), _ps("healthy", "")])

        def run(cmd, **kwargs):
            if cmd[:2] == ["docker", "inspect"]:
                return MagicMock(returncode=0, stdout="null", stderr="")
            return next(answers)

        with (
            patch.object(up_mod, "time", clock),
            patch("subprocess.run", side_effect=run),
        ):
            assert up_mod._wait_for_healthy(["docker", "compose"], str(tmp_path))
        assert clock.now == 1000.0 + up_mod.HEALTH_POLL_INTERVAL

    def test_a_starting_container_that_passes_its_check_is_ready(self, tmp_path):
        """Docker would say healthy only at its next interval."""
        clock = _Clock()
        calls = []
        check = {"Test": ["CMD-SHELL", "redis-cli ping | grep -q PONG"]}

        def run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[:2] == ["docker", "inspect"]:
                return MagicMock(returncode=0, stdout=json.dumps(check), stderr="")
            if cmd[:2] == ["docker", "exec"]:
                return MagicMock(returncode=0, stdout="", stderr="")
            return _ps("starting")

        with (
            patch.object(up_mod, "time", clock),
            patch("subprocess.run", side_effect=run),
        ):
            assert up_mod._wait_for_healthy(["docker", "compose"], str(tmp_path))
        assert clock.now == 1000.0
        assert ["docker", "exec", "c0", "/bin/sh", "-c", check["Test"][1]] in calls

    def test_a_failing_check_keeps_waiting_and_is_read_once(self, tmp_path):
        clock = _Clock()
        answers = iter([_ps("starting"), _ps("starting"), _ps("healthy")])
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[:2] == ["docker", "inspect"]:
                return MagicMock(
                    returncode=0, stdout='{"Test": ["CMD", "true"]}', stderr=""
                )
            if cmd[:2] == ["docker", "exec"]:
                return MagicMock(returncode=1, stdout="", stderr="")
            return next(answers)

        with (
            patch.object(up_mod, "time", clock),
            patch("subprocess.run", side_effect=run),
        ):
            assert up_mod._wait_for_healthy(["docker", "compose"], str(tmp_path))
        assert sum(c[:2] == ["docker", "inspect"] for c in calls) == 1
        assert ["docker", "exec", "c0", "true"] in calls

    def test_an_unhealthy_container_is_not_probed(self, tmp_path):
        clock = _Clock()
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd)
            return _ps("unhealthy")

        with (
            patch.object(up_mod, "time", clock),
            patch("subprocess.run", side_effect=run),
        ):
            assert not up_mod._wait_for_healthy(["docker", "compose"], str(tmp_path), 2)
        assert all(c[:2] == ["docker", "compose"] for c in calls)

    def test_times_out(self, tmp_path):
        clock = _Clock()
        with (
            patch.object(up_mod, "time", clock),
            patch("subprocess.run", return_value=_ps("unhealthy")),
        ):
            assert (
                up_mod._wait_for_healthy(["docker", "compose"], str(tmp_path), 10)
                is False
            )
        assert clock.now >= 1010.0

    def test_each_poll_is_bounded(self, tmp_path):
        clock = _Clock()
        with (
            patch.object(up_mod, "time", clock),
            patch("subprocess.run", return_value=_ps("healthy")) as run,
        ):
            up_mod._wait_for_healthy(["docker", "compose"], str(tmp_path))
        assert run.call_args.kwargs.get("timeout")

    def test_a_hung_poll_does_not_outlive_the_deadline(self, tmp_path):
        import subprocess

        clock = _Clock()

        def hang(cmd, **kwargs):
            clock.now += kwargs["timeout"]
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

        with (
            patch.object(up_mod, "time", clock),
            patch("subprocess.run", side_effect=hang),
        ):
            assert (
                up_mod._wait_for_healthy(["docker", "compose"], str(tmp_path), 60)
                is False
            )

    def test_product_up_prints_timeout_and_still_starts_the_product(self, runner, ws):
        _declare_feature(
            ws,
            "services:\n  redis:\n    image: redis\n    healthcheck:\n"
            "      test: ['CMD', 'true']\n",
        )
        clock = _Clock()

        def run(cmd, **kwargs):
            if "ps" in cmd and "--format" in cmd:
                return _ps("starting")
            return _ok()

        with (
            patch.object(up_mod, "time", clock),
            patch("subprocess.run", side_effect=run) as mock_run,
        ):
            result = runner.invoke(product_up, ["--dev"])

        assert result.exit_code == 0, result.output
        assert "timeout" in result.output
        assert _project(_ups(mock_run)[-1]) == "test_app_dev"


class TestBuildFlag:
    def test_up_adds_build_when_the_feature_compose_builds(self, runner, ws):
        _declare_feature(ws, "services:\n  redis:\n    build: .\n")
        with patch("subprocess.run", side_effect=_ok) as run:
            result = runner.invoke(product_up, ["--dev"])

        assert result.exit_code == 0
        feature_up = _ups(run)[0]
        assert _project(feature_up) == "test_app_splent_io_splent_feature_redis_dev"
        assert feature_up[-1] == "--build"
        assert "--build" not in _ups(run)[-1]


# ---------------------------------------------------------------------------
# P10-23: a compose file with null services or an empty service body
# ---------------------------------------------------------------------------


class TestNullServices:
    @pytest.mark.parametrize(
        "text",
        ["services:\n", "services:\n  redis:\n", "services:\n  - redis\n"],
    )
    def test_helpers_tolerate_it(self, tmp_path, text):
        docker = tmp_path / "docker"
        docker.mkdir()
        (docker / "docker-compose.dev.yml").write_text(text)

        assert up_mod._has_healthcheck(str(docker), "dev") is False
        assert up_mod._has_build(str(docker), "dev") is False
        assert isinstance(up_mod._get_service_names(str(docker), "dev"), list)

    def test_product_up_does_not_crash_on_it(self, runner, ws):
        _declare_feature(ws, "services:\n  redis:\n")
        with patch("subprocess.run", side_effect=_ok) as run:
            result = runner.invoke(product_up, ["--dev"])

        assert result.exit_code == 0, result.output
        assert len(_ups(run)) == 2


# ---------------------------------------------------------------------------
# P10-03: a pinned feature launches from its pinned copy
# ---------------------------------------------------------------------------


class TestPinnedFeatureCompose:
    def test_the_cached_compose_file_is_used_over_a_checkout(self, runner, ws):
        cached = _declare_feature(ws)
        checkout = ws / "splent_feature_redis" / "docker"
        checkout.mkdir(parents=True)
        (checkout / "docker-compose.dev.yml").write_text(
            "services:\n  redis:\n    image: redis:unreleased\n"
        )

        with patch("subprocess.run", side_effect=_ok) as run:
            result = runner.invoke(product_up, ["--dev"])

        assert result.exit_code == 0
        feature_up = _ups(run)[0]
        assert feature_up[feature_up.index("-f") + 1] == str(
            cached / "docker-compose.dev.yml"
        )
