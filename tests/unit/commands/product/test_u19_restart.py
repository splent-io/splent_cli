"""product:restart follows the flag and keeps production running.

* The installed features are compared with the list of the environment the
  flag selected, not with whatever SPLENT_ENV the shell exports (P10-11).
* --prod restarts the web container. Killing gunicorn ended PID 1 of the
  production container, which then stopped (P10-08).
"""

from unittest.mock import MagicMock, patch

import click
import pytest
from click.testing import CliRunner

from splent_cli.commands.product import product_restart as restart_mod
from splent_cli.commands.product.product_restart import (
    _declared_features,
    product_restart,
)

PRODUCT = "test_app"


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


@click.command("product:sync")
@click.option("--force", is_flag=True)
def _noop_sync(force):  # pragma: no cover - body never matters
    return None


@pytest.fixture
def env_lists_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", PRODUCT)
    product = tmp_path / PRODUCT
    docker = product / "docker"
    docker.mkdir(parents=True)
    (product / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n'
        "[tool.splent]\n"
        'features = ["splent_io/splent_feature_auth@v1.0.0"]\n'
        'features_dev = ["splent_io/splent_feature_debug@v1.0.0"]\n'
        'features_prod = ["splent_io/splent_feature_sentry@v1.0.0"]\n'
    )
    (docker / "docker-compose.dev.yml").write_text("services: {}\n")
    (docker / "docker-compose.prod.yml").write_text("services: {}\n")
    return tmp_path


class FakeDocker:
    def __init__(self, deploy_id="", restart_rc=0):
        self.calls = []
        self.deploy_id = deploy_id
        self.restart_rc = restart_rc

    def __call__(self, cmd, *args, **kwargs):
        self.calls.append(list(cmd))
        if cmd[:2] == ["docker", "ps"]:
            return MagicMock(returncode=0, stdout=self.deploy_id, stderr="")
        if cmd[:2] == ["docker", "restart"]:
            return MagicMock(returncode=self.restart_rc, stdout="", stderr="boom")
        if "pip" in cmd and "list" in cmd:
            return MagicMock(returncode=0, stdout="[]", stderr="")
        if cmd[:2] == ["docker", "inspect"]:
            return MagicMock(returncode=0, stdout="running 0 0", stderr="")
        if any("curl" in part for part in cmd):
            # The restarted app answers its start probe.
            return MagicMock(returncode=0, stdout="200", stderr="")
        return MagicMock(returncode=0, stdout="", stderr="")

    def joined(self):
        return [" ".join(c) for c in self.calls]


def _invoke(runner, fake, args, container="cid1"):
    with (
        patch("subprocess.run", side_effect=fake),
        patch("splent_cli.utils.proc.shutil.which", return_value="/usr/bin/docker"),
        patch.object(
            restart_mod.compose, "find_main_container", return_value=container
        ),
        patch("splent_cli.commands.product.product_resolve.product_sync", _noop_sync),
    ):
        return runner.invoke(product_restart, args)


# ---------------------------------------------------------------------------
# P10-11
# ---------------------------------------------------------------------------


class TestDeclaredFeaturesFollowTheFlag:
    def test_declared_features_follow_the_flag(self, env_lists_workspace, monkeypatch):
        monkeypatch.setenv("SPLENT_ENV", "dev")
        names = [
            f["name"]
            for f in _declared_features(str(env_lists_workspace), PRODUCT, "prod")
        ]
        assert "splent_feature_sentry" in names
        assert "splent_feature_debug" not in names

    def test_dev_flag_installs_the_dev_list_under_splent_env_prod(
        self, runner, env_lists_workspace, monkeypatch
    ):
        monkeypatch.setenv("SPLENT_ENV", "prod")
        fake = FakeDocker()
        with patch.object(restart_mod, "_install_features", return_value=0) as install:
            result = _invoke(runner, fake, ["--dev"])

        assert result.exit_code == 0, result.output
        names = [name for name, _, _ in install.call_args.args[1]]
        assert "splent_feature_debug" in names
        assert "splent_feature_sentry" not in names


# ---------------------------------------------------------------------------
# P10-08
# ---------------------------------------------------------------------------


class TestProdRestart:
    def test_prod_restart_does_not_pkill_gunicorn(self, runner, env_lists_workspace):
        fake = FakeDocker()
        result = _invoke(runner, fake, ["--prod"])

        assert result.exit_code == 0, result.output
        assert ["docker", "restart", "cid1"] in fake.calls
        assert not [c for c in fake.joined() if "pkill" in c]
        assert not [c for c in fake.calls if c[:3] == ["docker", "exec", "-d"]]
        # The image carries its features: nothing is pip-installed in prod.
        assert not [c for c in fake.calls if "pip" in c]

    def test_prod_full_also_restarts_the_container(self, runner, env_lists_workspace):
        fake = FakeDocker()
        result = _invoke(runner, fake, ["--prod", "--full"])

        assert result.exit_code == 0, result.output
        assert ["docker", "restart", "cid1"] in fake.calls
        assert not [c for c in fake.joined() if "pkill" in c]

    def test_prod_falls_back_to_the_deployment_web_container(
        self, runner, env_lists_workspace
    ):
        fake = FakeDocker(deploy_id="dep1\n")
        result = _invoke(runner, fake, ["--prod"], container=None)

        assert result.exit_code == 0, result.output
        lookups = [c for c in fake.calls if c[:2] == ["docker", "ps"]]
        assert lookups and "name=^test_app_web_deploy$" in lookups[0]
        assert ["docker", "restart", "dep1"] in fake.calls

    def test_prod_restart_failure_exits_1(self, runner, env_lists_workspace):
        fake = FakeDocker(restart_rc=1)
        result = _invoke(runner, fake, ["--prod"])

        assert result.exit_code == 1
        assert "done." not in result.output
        assert "Failed to restart" in result.output

    def test_prod_without_any_container_exits_1(self, runner, env_lists_workspace):
        fake = FakeDocker()
        result = _invoke(runner, fake, ["--prod"], container=None)

        assert result.exit_code == 1
        assert not [c for c in fake.calls if c[:2] == ["docker", "restart"]]


class TestDevRestart:
    def test_dev_pkill_patterns_cannot_match_their_own_shell(
        self, runner, env_lists_workspace, monkeypatch
    ):
        """'pkill -f "flask run"' also matched the 'bash -c' running it, which
        then died before killing watchmedo."""
        monkeypatch.setenv("SPLENT_ENV", "dev")
        fake = FakeDocker()
        with patch.object(restart_mod, "_detect_changes", return_value=[]):
            result = _invoke(runner, fake, ["--dev"])

        assert result.exit_code == 0, result.output
        kill = [c for c in fake.calls if any("pkill" in a for a in c)]
        assert kill
        script = kill[0][-1]
        assert "pkill -f '[f]lask run'" in script
        assert "pkill -f '[w]atchmedo'" in script
        assert "flask run" not in script.replace("[f]lask run", "")
