"""product:down in production, autodetection, volume prompt and failures.

product:up --prod starts ``<product>_prod`` and the features' ``_prod``
stacks; product:deploy starts ``<product>_deploy``. product:down --prod (and
the autodetection) has to stop both, name what ``--v`` is about to wipe, and
fail when a ``docker compose down`` fails.
"""

from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.product.product_down import product_down

PRODUCT = "test_app"


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


@pytest.fixture
def prod_workspace(tmp_path, monkeypatch):
    """A product with dev, prod and deploy compose files and one feature per list."""
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", PRODUCT)
    monkeypatch.setenv("SPLENT_ENV", "dev")
    monkeypatch.delenv("SPLENT_HOST_PROJECT_DIR", raising=False)

    product = tmp_path / PRODUCT
    docker = product / "docker"
    docker.mkdir(parents=True)
    (product / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n'
        "[tool.splent]\n"
        'features = ["splent_io/splent_feature_redis@v1.0.0"]\n'
        'features_dev = ["splent_io/splent_feature_mailhog@v1.0.0"]\n'
        'features_prod = ["splent_io/splent_feature_nginx@v1.0.0"]\n'
    )
    for name in ("dev", "prod", "deploy"):
        (docker / f"docker-compose.{name}.yml").write_text("services: {}\n")
    (docker / ".env").write_text("A=1\n")
    (docker / ".env.deploy").write_text("A=2\n")

    for feat in ("redis", "mailhog", "nginx"):
        feat_docker = (
            tmp_path
            / ".splent_cache"
            / "features"
            / "splent_io"
            / f"splent_feature_{feat}@v1.0.0"
            / "docker"
        )
        feat_docker.mkdir(parents=True)
        for env in ("dev", "prod"):
            (feat_docker / f"docker-compose.{env}.yml").write_text("services: {}\n")
    return tmp_path


class FakeDocker:
    """Records every docker call; ``running`` maps project -> ``ps -q`` output."""

    def __init__(self, running=None, failing=None):
        self.calls = []
        self.running = running or {}
        self.failing = failing or {}

    def __call__(self, cmd, *args, **kwargs):
        self.calls.append(list(cmd))
        project = cmd[cmd.index("-p") + 1] if "-p" in cmd else None
        if "ps" in cmd:
            return MagicMock(
                returncode=0, stdout=self.running.get(project, ""), stderr=""
            )
        if "down" in cmd:
            return MagicMock(
                returncode=self.failing.get(project, 0), stdout="", stderr=""
            )
        return MagicMock(returncode=0, stdout="", stderr="")

    def downs(self):
        return [c for c in self.calls if "down" in c]

    def down_projects(self):
        return [c[c.index("-p") + 1] for c in self.downs()]


def _invoke(runner, fake, args, input=None):
    with (
        patch("subprocess.run", side_effect=fake),
        patch("splent_cli.utils.proc.shutil.which", return_value="/usr/bin/docker"),
    ):
        return runner.invoke(product_down, args, input=input)


# ---------------------------------------------------------------------------
# P10-01: --v names the target it is about to wipe
# ---------------------------------------------------------------------------


class TestVolumePromptNamesTheTarget:
    def test_v_autodetected_prod_names_the_production_deployment(
        self, runner, prod_workspace
    ):
        fake = FakeDocker(running={"test_app_deploy": "abc123\n"})
        result = _invoke(runner, fake, ["--v"], input="n\n")

        assert result.exit_code == 0
        assert (
            "Remove the volumes of the PRODUCTION deployment test_app_deploy"
            in result.output
        )
        assert "(database, uploads)?" in result.output
        assert fake.downs() == []

    def test_v_dev_names_the_development_stack(self, runner, prod_workspace):
        fake = FakeDocker()
        result = _invoke(runner, fake, ["--dev", "--v"], input="n\n")

        assert result.exit_code == 0
        assert "test_app_dev" in result.output
        assert "PRODUCTION" not in result.output
        assert fake.downs() == []

    def test_v_confirmed_on_prod_removes_volumes(self, runner, prod_workspace):
        fake = FakeDocker()
        result = _invoke(runner, fake, ["--prod", "--v"], input="y\n")

        assert result.exit_code == 0, result.output
        assert fake.downs()
        assert all(c[-1] == "-v" for c in fake.downs())


# ---------------------------------------------------------------------------
# P10-18: the deploy command product-down.md quotes
# ---------------------------------------------------------------------------


class TestDeployCommand:
    def test_down_prod_uses_deploy_project_and_env_file(self, runner, prod_workspace):
        docker = prod_workspace / PRODUCT / "docker"
        fake = FakeDocker()
        result = _invoke(runner, fake, ["--prod"])

        assert result.exit_code == 0, result.output
        assert [
            "docker",
            "compose",
            "-p",
            "test_app_deploy",
            "--env-file",
            str(docker / ".env.deploy"),
            "-f",
            str(docker / "docker-compose.deploy.yml"),
            "down",
        ] in fake.downs()

    def test_down_prod_omits_env_file_without_env_deploy(self, runner, prod_workspace):
        docker = prod_workspace / PRODUCT / "docker"
        (docker / ".env.deploy").unlink()
        fake = FakeDocker()
        result = _invoke(runner, fake, ["--prod"])

        assert result.exit_code == 0, result.output
        assert [
            "docker",
            "compose",
            "-p",
            "test_app_deploy",
            "-f",
            str(docker / "docker-compose.deploy.yml"),
            "down",
        ] in fake.downs()

    def test_autodetect_prefers_running_deploy(self, runner, prod_workspace):
        fake = FakeDocker(running={"test_app_deploy": "abc123\n"})
        result = _invoke(runner, fake, [])

        assert result.exit_code == 0, result.output
        projects = fake.down_projects()
        assert "test_app_deploy" in projects
        assert "test_app_dev" not in projects

    def test_autodetect_stops_dev_when_nothing_runs_in_prod(
        self, runner, prod_workspace
    ):
        fake = FakeDocker()
        result = _invoke(runner, fake, [])

        assert result.exit_code == 0, result.output
        projects = fake.down_projects()
        assert "test_app_dev" in projects
        assert "test_app_deploy" not in projects
        assert "test_app_prod" not in projects

    def test_down_prod_without_deploy_file_still_stops_up_prod(
        self, runner, prod_workspace
    ):
        (prod_workspace / PRODUCT / "docker" / "docker-compose.deploy.yml").unlink()
        fake = FakeDocker()
        result = _invoke(runner, fake, ["--prod"])

        assert result.exit_code == 0, result.output
        assert "test_app_prod" in fake.down_projects()
        assert "test_app_deploy" not in fake.down_projects()

    def test_down_prod_with_no_production_stack_warns(self, runner, prod_workspace):
        docker = prod_workspace / PRODUCT / "docker"
        (docker / "docker-compose.deploy.yml").unlink()
        (docker / "docker-compose.prod.yml").unlink()
        fake = FakeDocker()
        result = _invoke(runner, fake, ["--prod"])

        assert result.exit_code == 0
        assert "No production stack" in result.output
        assert fake.downs() == []


# ---------------------------------------------------------------------------
# P10-06 / D02-11: what product:up --prod started is stopped too
# ---------------------------------------------------------------------------


class TestUpProdStacks:
    def test_prod_stops_the_product_up_prod_stacks(self, runner, prod_workspace):
        docker = prod_workspace / PRODUCT / "docker"
        fake = FakeDocker()
        result = _invoke(runner, fake, ["--prod"])

        assert result.exit_code == 0, result.output
        downs = {c[c.index("-p") + 1]: c for c in fake.downs()}
        assert "test_app_prod" in downs
        assert "test_app_splent_io_splent_feature_redis_prod" in downs
        assert "test_app_splent_io_splent_feature_nginx_prod" in downs
        # features_dev is not part of production
        assert "test_app_splent_io_splent_feature_mailhog_prod" not in downs
        for project in (
            "test_app_prod",
            "test_app_splent_io_splent_feature_nginx_prod",
        ):
            cmd = downs[project]
            assert cmd[cmd.index("--env-file") + 1] == str(docker / ".env.deploy")
        # the deployment is stopped first
        assert fake.down_projects()[0] == "test_app_deploy"

    def test_autodetect_finds_a_stack_started_by_up_prod(self, runner, prod_workspace):
        fake = FakeDocker(running={"test_app_prod": "abc123\n"})
        result = _invoke(runner, fake, [])

        assert result.exit_code == 0, result.output
        projects = fake.down_projects()
        assert "test_app_prod" in projects
        assert "test_app_dev" not in projects

    def test_dev_reads_the_dev_feature_list(self, runner, prod_workspace):
        fake = FakeDocker()
        result = _invoke(runner, fake, ["--dev"])

        assert result.exit_code == 0, result.output
        projects = fake.down_projects()
        assert "test_app_splent_io_splent_feature_mailhog_dev" in projects
        assert "test_app_splent_io_splent_feature_nginx_dev" not in projects


# ---------------------------------------------------------------------------
# P10-15: a failing 'docker compose down' is not reported as stopped
# ---------------------------------------------------------------------------


class TestDownFailures:
    def test_down_failure_is_not_reported_as_stopped(self, runner, prod_workspace):
        fake = FakeDocker(failing={"test_app_dev": 3})
        result = _invoke(runner, fake, ["--dev"])

        assert result.exit_code == 1
        assert "test_app: stopped successfully" not in result.output
        assert "exit 3" in result.output
        # the remaining stacks are still stopped
        assert "test_app_splent_io_splent_feature_redis_dev" in fake.down_projects()
        assert "Development environment stopped." not in result.output

    def test_feature_down_failure_exits_1(self, runner, prod_workspace):
        fake = FakeDocker(failing={"test_app_splent_io_splent_feature_redis_dev": 1})
        result = _invoke(runner, fake, ["--dev"])

        assert result.exit_code == 1
        assert "test_app: stopped successfully" in result.output
        assert "test_app_splent_io_splent_feature_mailhog_dev" in fake.down_projects()

    def test_deploy_down_failure_keeps_going_and_exits_1(self, runner, prod_workspace):
        fake = FakeDocker(failing={"test_app_deploy": 1})
        result = _invoke(runner, fake, ["--prod"])

        assert result.exit_code == 1
        assert "Production deployment stopped." not in result.output
        assert "test_app_prod" in fake.down_projects()
