"""product:deploy on a host where the product may already be running.

P11-05: the port check counted the product's own <product>_deploy containers
as conflicts, so every redeploy under --ci aborted on a prompt it could not
answer, and it resolved ports without .env.deploy. Under --ci a real
conflict now fails with the list instead of prompting, and a failed
docker stop or rm is reported.

D02-04: deploy marks docker/.env with SPLENT_ENV=prod even on a fresh clone
where docker/.env does not exist yet.

P11-17: the documented sync and secret behaviour (--ci, SECRET_KEY, <SET>).

P11-23: .env.deploy holds secrets and is written 0600.

docker is faked at subprocess.run; nothing runs.
"""

import json
import os
import stat
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.product.product_deploy import product_deploy
from splent_cli.services import compose

APP = "test_app"


@pytest.fixture
def docker_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", APP)
    monkeypatch.delenv("SPLENT_HOST_PROJECT_DIR", raising=False)
    d = tmp_path / APP / "docker"
    d.mkdir(parents=True)
    (d.parent / "deploy").mkdir(exist_ok=True)
    (d.parent / "deploy" / ".env.example").write_text("FLASK_APP=app\nWEB_PORT=8080\n")
    (d / ".env").write_text("SPLENT_ENV=dev\n")
    (d.parent / "deploy" / "docker-compose.yml").write_text(
        f"services:\n  {APP}_web_deploy:\n    image: test\n"
        '    ports:\n      - "${WEB_PORT}:5000"\n'
    )
    return d


class FakeDocker:
    """Answers the docker commands product:deploy runs."""

    def __init__(self, running=(), stop_rc=0, rm_rc=0):
        # running: [(id, name, project, host_port)]
        self.running = list(running)
        self.stop_rc = stop_rc
        self.rm_rc = rm_rc
        self.calls = []

    def __call__(self, cmd, *a, **kw):
        self.calls.append(list(cmd))
        if cmd[:2] == ["docker", "compose"] and "config" in cmd:
            config = {
                "services": {
                    f"{APP}_web_deploy": {
                        "ports": [{"published": "8080", "target": 5000}]
                    }
                }
            }
            return MagicMock(returncode=0, stdout=json.dumps(config), stderr="")
        if cmd[:2] == ["docker", "ps"] and "-a" not in cmd:
            lines = [
                f"{cid}\t{name}\t{project}\t0.0.0.0:{port}->5000/tcp"
                for cid, name, project, port in self.running
            ]
            return MagicMock(returncode=0, stdout="\n".join(lines), stderr="")
        if cmd[:2] == ["docker", "stop"]:
            return MagicMock(returncode=self.stop_rc, stdout="", stderr="no stop")
        if cmd[:2] == ["docker", "rm"]:
            return MagicMock(returncode=self.rm_rc, stdout="", stderr="no rm")
        if "exec" in cmd:
            return MagicMock(returncode=0, stdout="200", stderr="")
        return MagicMock(returncode=0, stdout="", stderr="")

    def ran(self, *prefix):
        return [c for c in self.calls if c[: len(prefix)] == list(prefix)]

    def compose_up(self):
        return [c for c in self.calls if "up" in c and c[:2] == ["docker", "compose"]]


def deploy(fake, args=(), input=None):
    with (
        patch("splent_cli.commands.product.product_deploy.require_docker"),
        patch(
            "splent_cli.commands.product.product_deploy.subprocess.run",
            side_effect=fake,
        ),
    ):
        return CliRunner(mix_stderr=False).invoke(
            product_deploy, list(args), input=input
        )


# ── P11-05 ───────────────────────────────────────────────────────────────────


def test_redeploy_ignores_own_deploy_project(docker_dir):
    fake = FakeDocker(
        running=[
            ("abc123", f"{APP}_web_deploy", compose.deploy_project_name(APP), 8080)
        ]
    )
    result = deploy(fake, ["--ci"])
    assert result.exit_code == 0, result.output + result.stderr
    assert "conflict" not in result.output
    assert not fake.ran("docker", "stop")
    assert fake.compose_up()


def test_port_check_reads_env_deploy(docker_dir):
    fake = FakeDocker()
    result = deploy(fake, ["--ci"])
    assert result.exit_code == 0, result.output
    config_calls = [c for c in fake.calls if "config" in c]
    assert config_calls
    cmd = config_calls[0]
    assert cmd[cmd.index("--env-file") + 1] == str(
        docker_dir.parent / "deploy" / ".env"
    )


def test_ci_with_real_conflict_fails_without_prompt(docker_dir):
    fake = FakeDocker(running=[("wp1", "wordpress", "wordpress", 8080)])
    result = deploy(fake, ["--ci"])
    assert result.exit_code == 1
    assert "wordpress" in result.output
    assert "Stop and remove" not in result.output
    assert "Aborted" not in result.output + result.stderr
    assert "Cannot proceed with conflicts unresolved." in result.output
    assert not fake.ran("docker", "stop")
    assert not fake.compose_up()
    assert (docker_dir / ".env").read_text() == "SPLENT_ENV=dev\n"


def test_interactive_conflict_still_asks_and_stops_foreign_container(docker_dir):
    fake = FakeDocker(running=[("wp1", "wordpress", "wordpress", 8080)])
    result = deploy(fake, [], input="y\n")
    assert result.exit_code == 0, result.output
    assert fake.ran("docker", "stop", "wp1")
    assert fake.ran("docker", "rm", "wp1")


@pytest.mark.parametrize("stop_rc,rm_rc", [(1, 0), (0, 1)])
def test_failed_stop_or_rm_is_reported(docker_dir, stop_rc, rm_rc):
    fake = FakeDocker(
        running=[("wp1", "wordpress", "wordpress", 8080)],
        stop_rc=stop_rc,
        rm_rc=rm_rc,
    )
    result = deploy(fake, [], input="y\n")
    assert result.exit_code == 1
    assert "Could not remove wordpress" in result.output
    assert not fake.compose_up()


def test_rm_of_a_container_already_gone_is_not_an_error(docker_dir):
    fake = FakeDocker(running=[("wp1", "wordpress", "wordpress", 8080)], rm_rc=1)
    real = fake.__call__

    def run(cmd, *a, **kw):
        done = real(cmd, *a, **kw)
        if cmd[:2] == ["docker", "rm"]:
            done.stderr = "Error response from daemon: No such container: wp1"
        return done

    result = deploy(run, [], input="y\n")
    assert result.exit_code == 0, result.output
    assert fake.compose_up()


# ── D02-04 ───────────────────────────────────────────────────────────────────


def test_deploy_marks_prod_when_product_env_missing(docker_dir):
    (docker_dir / ".env").unlink()
    result = deploy(FakeDocker(), ["--ci"])
    assert result.exit_code == 0, result.output
    assert (docker_dir / ".env").read_text() == "SPLENT_ENV=prod\n"


def test_successful_deploy_marks_dev_env_prod(docker_dir):
    (docker_dir / ".env").write_text("A=1\nSPLENT_ENV=dev\n")
    result = deploy(FakeDocker(), ["--ci"])
    assert result.exit_code == 0, result.output
    assert (docker_dir / ".env").read_text() == "A=1\nSPLENT_ENV=prod\n"


# ── P11-17: <SET>, SECRET_KEY, --ci ──────────────────────────────────────────


def _with_set(docker_dir, keys):
    body = "FLASK_APP=app\nWEB_PORT=8080\n" + "".join(f"{k}=<SET>\n" for k in keys)
    (docker_dir.parent / "deploy" / ".env.example").write_text(body)


def _read(docker_dir):
    from dotenv import dotenv_values

    return dotenv_values(docker_dir.parent / "deploy" / ".env")


def test_ci_reads_set_values_from_environment(docker_dir, monkeypatch):
    _with_set(docker_dir, ["DB_PASSWORD"])
    monkeypatch.setenv("DB_PASSWORD", "from env#1")
    result = deploy(FakeDocker(), ["--ci"])
    assert result.exit_code == 0, result.output
    assert _read(docker_dir)["DB_PASSWORD"] == "from env#1"


def test_ci_lists_missing_variables(docker_dir, monkeypatch):
    _with_set(docker_dir, ["DB_PASSWORD", "MAIL_HOST"])
    monkeypatch.delenv("DB_PASSWORD", raising=False)
    monkeypatch.delenv("MAIL_HOST", raising=False)
    fake = FakeDocker()
    result = deploy(fake, ["--ci"])
    assert result.exit_code == 1
    # A secret is generated, as the interactive deploy would offer. Only what
    # the operator alone knows is missing.
    assert "Missing required variables: MAIL_HOST" in result.output
    assert not fake.compose_up()


def test_ci_generates_a_feature_secret(docker_dir, monkeypatch):
    """autodeploy ships AUTODEPLOY_SECRET as <SET>; --ci used to stop on it."""
    _with_set(docker_dir, ["AUTODEPLOY_SECRET"])
    monkeypatch.delenv("AUTODEPLOY_SECRET", raising=False)
    result = deploy(FakeDocker(), ["--ci"])
    assert result.exit_code == 0, result.output
    assert "AUTODEPLOY_SECRET generated" in result.output
    value = _read(docker_dir)["AUTODEPLOY_SECRET"]
    assert value and value != "<SET>"


def test_secret_key_generated_once_and_kept(docker_dir):
    _with_set(docker_dir, ["SECRET_KEY"])
    first = deploy(FakeDocker(), ["--ci"])
    assert first.exit_code == 0, first.output
    assert "SECRET_KEY generated" in first.output
    key = _read(docker_dir)["SECRET_KEY"]
    assert key and key != "<SET>"

    second = deploy(FakeDocker(), ["--ci"])
    assert second.exit_code == 0, second.output
    assert "SECRET_KEY generated" not in second.output
    assert _read(docker_dir)["SECRET_KEY"] == key


def test_filled_set_value_preserved(docker_dir):
    _with_set(docker_dir, ["DB_PASSWORD"])
    (docker_dir.parent / "deploy" / ".env").write_text(
        'FLASK_APP=stale\nDB_PASSWORD="my pass#1"\n'
    )
    result = deploy(FakeDocker(), ["--ci"])
    assert result.exit_code == 0, result.output
    values = _read(docker_dir)
    assert values["DB_PASSWORD"] == "my pass#1"
    assert values["FLASK_APP"] == "app"


# ── P11-23 ───────────────────────────────────────────────────────────────────


def test_env_deploy_is_private(docker_dir):
    result = deploy(FakeDocker(), ["--ci"])
    assert result.exit_code == 0, result.output
    assert stat.S_IMODE(os.stat(docker_dir.parent / "deploy" / ".env").st_mode) == 0o600


def test_existing_world_readable_env_deploy_is_tightened(docker_dir):
    env_deploy = docker_dir.parent / "deploy" / ".env"
    env_deploy.write_text("FLASK_APP=app\nWEB_PORT=8080\n")
    os.chmod(env_deploy, 0o644)
    result = deploy(FakeDocker(), ["--ci"])
    assert result.exit_code == 0, result.output
    assert stat.S_IMODE(os.stat(env_deploy).st_mode) == 0o600
