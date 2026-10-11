"""clean, restart and containers address the feature stack product:up started (P10-19).

A feature's stack is one instance per product: '-p <product>_<org>_<feature>_<env>'
with the product's merged env file. product:clean runs 'down -v' on it, so
a wrong name would wipe a sibling product's volumes. The feature here is
pinned and only present in .splent_cache, with no workspace checkout.
"""

from unittest.mock import MagicMock, patch

import click
import pytest
from click.testing import CliRunner

from splent_cli.commands.product import product_restart as restart_mod
from splent_cli.commands.product.product_clean import product_clean
from splent_cli.commands.product.product_containers import product_docker
from splent_cli.commands.product.product_restart import product_restart

PRODUCT = "test_app"
FEATURE = "splent_io/splent_feature_redis@v1.0.0"


@click.command("product:sync")
@click.option("--force", is_flag=True)
def _noop_sync(force):  # pragma: no cover - body never matters
    return None


@pytest.fixture
def pinned_feature_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", PRODUCT)
    monkeypatch.setenv("SPLENT_ENV", "dev")
    product = tmp_path / PRODUCT
    docker = product / "docker"
    docker.mkdir(parents=True)
    (product / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n'
        f'[tool.splent]\nfeatures = ["{FEATURE}"]\n'
    )
    for env in ("dev", "prod"):
        (docker / f"docker-compose.{env}.yml").write_text("services: {}\n")
    (docker / ".env").write_text("REDIS_HOST_PORT=6400\n")
    (docker / ".env.deploy").write_text("REDIS_HOST_PORT=6401\n")

    feat_docker = (
        tmp_path
        / ".splent_cache"
        / "features"
        / "splent_io"
        / "splent_feature_redis@v1.0.0"
        / "docker"
    )
    feat_docker.mkdir(parents=True)
    for env in ("dev", "prod"):
        (feat_docker / f"docker-compose.{env}.yml").write_text("services: {}\n")
    return tmp_path


def _ok(*args, **kwargs):
    return MagicMock(returncode=0, stdout="", stderr="")


def _run(command, args):
    calls = []

    def fake(cmd, *a, **k):
        calls.append(list(cmd))
        if cmd[:2] == ["docker", "inspect"]:
            return MagicMock(returncode=0, stdout="running 0 0", stderr="")
        if any("curl" in part for part in cmd):
            # product:restart waits for the app, which answers.
            return MagicMock(returncode=0, stdout="200", stderr="")
        return _ok()

    with (
        patch("subprocess.run", side_effect=fake),
        patch("splent_cli.utils.proc.shutil.which", return_value="/usr/bin/docker"),
        patch.object(restart_mod.compose, "find_main_container", return_value="cid"),
        patch.object(restart_mod, "_detect_changes", return_value=[]),
        patch("splent_cli.commands.product.product_resolve.product_sync", _noop_sync),
    ):
        result = CliRunner(mix_stderr=False).invoke(command, args)
    return result, calls


COMMANDS = {
    "clean": (product_clean, ["--yes"], "down"),
    "restart": (product_restart, [], "restart"),
    "containers": (product_docker, [], "ps"),
}


@pytest.mark.parametrize("env", ["dev", "prod"])
@pytest.mark.parametrize("name", sorted(COMMANDS))
def test_feature_project_name_is_shared_across_commands(
    pinned_feature_workspace, name, env
):
    command, args, verb = COMMANDS[name]
    result, calls = _run(command, args + [f"--{env}"])

    assert result.exit_code == 0, result.output
    project = f"test_app_splent_io_splent_feature_redis_{env}"
    feature_calls = [
        c for c in calls if verb in c and "-p" in c and c[c.index("-p") + 1] == project
    ]
    assert feature_calls, calls
    cmd = feature_calls[0]
    env_file = ".env.deploy" if env == "prod" else ".env"
    expected = str(pinned_feature_workspace / PRODUCT / "docker" / env_file)
    assert cmd[cmd.index("--env-file") + 1] == expected
    assert any(".splent_cache" in part for part in cmd)
    # Never the feature-only project a sibling product could share.
    assert not [
        c
        for c in calls
        if "-p" in c and c[c.index("-p") + 1] == f"splent_io_splent_feature_redis_{env}"
    ]
