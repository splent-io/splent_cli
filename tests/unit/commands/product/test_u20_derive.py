"""product:derive: mode guard, pre-flight, port check and the pipeline.

Every pipeline step is replaced by a recorder, so the tests see which steps
ran, in which order and with which arguments, and nothing touches docker.
The port check runs for real against a stubbed ``subprocess.run`` that
answers ``docker compose config`` and ``docker ps``.
"""

import json
import os
from types import SimpleNamespace

import click
import pytest
from click.testing import CliRunner

import splent_cli.commands.product.product_derive as pd
from splent_cli.services import compose


PRODUCT = "test_app"


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", PRODUCT)
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    docker = tmp_path / PRODUCT / "docker"
    docker.mkdir(parents=True)
    (docker.parent / "deploy").mkdir(exist_ok=True)
    (tmp_path / PRODUCT / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n'
        "[tool.splent]\nfeatures = []\n"
    )
    (docker / "docker-compose.dev.yml").write_text("services: {}\n")
    return tmp_path


class Recorder:
    def __init__(self):
        self.calls = []
        self.preflight = []

    def step(self, name, exit_code=None):
        def callback(**kwargs):
            self.calls.append((name, kwargs))
            if exit_code is not None:
                raise SystemExit(exit_code)

        # Named like the real command, which is what derive reports.
        return click.Command(f"product:{name}", callback=callback)

    def names(self):
        return [n for n, _ in self.calls]


STEPS = {
    "product_sync": "resolve",
    "product_env": "env",
    "product_up": "up",
    "product_runc": "run",
    "product_port": "port",
    "product_build": "build",
    "product_deploy": "deploy",
}


@pytest.fixture
def rec(monkeypatch):
    r = Recorder()
    for attr, name in STEPS.items():
        monkeypatch.setattr(pd, attr, r.step(name))

    def fake_preflight(**kwargs):
        r.preflight.append(kwargs)
        return True

    monkeypatch.setattr(pd, "run_preflight", fake_preflight)
    return r


def _no_docker(monkeypatch, *, ports=(), ps_lines=(), seen=None):
    """Answer ``docker compose config`` and ``docker ps`` without docker."""

    def fake_run(cmd, **kwargs):
        if seen is not None:
            seen.append(list(cmd))
        if "config" in cmd:
            config = {
                "services": {"web": {"ports": [{"published": str(p)} for p in ports]}}
            }
            return SimpleNamespace(returncode=0, stdout=json.dumps(config), stderr="")
        if cmd[:2] == ["docker", "ps"]:
            return SimpleNamespace(
                returncode=0, stdout="".join(f"{ln}\n" for ln in ps_lines), stderr=""
            )
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(pd.subprocess, "run", fake_run)


def _ps(cid, name, project, port):
    return f"{cid}\t{name}\t{project}\t0.0.0.0:{port}->{port}/tcp"


class TestGuards:
    def test_no_mode_exits_1(self, ws, rec, runner):
        result = runner.invoke(pd.product_derive, [])

        assert result.exit_code == 1
        assert "you must specify --dev or --prod" in result.output
        assert rec.calls == []
        assert rec.preflight == []

    def test_failed_preflight_runs_no_step(self, ws, rec, runner, monkeypatch):
        monkeypatch.setattr(pd, "run_preflight", lambda **kw: False)
        _no_docker(monkeypatch)

        result = runner.invoke(pd.product_derive, ["--dev"])

        assert result.exit_code == 1
        assert "Pre-flight checks failed" in result.output
        assert rec.calls == []


class TestSkipValidate:
    """A product that needs a change of the line's model could not get past
    the pre-flight, and ran resolve, env, up and run by hand."""

    def test_dev_derives_past_a_failed_preflight_and_says_so(
        self, ws, rec, runner, monkeypatch
    ):
        monkeypatch.setattr(pd, "run_preflight", lambda **kw: False)
        _no_docker(monkeypatch)

        result = runner.invoke(pd.product_derive, ["--dev", "--skip-validate"])

        assert result.exit_code == 0, result.output
        assert "WARNING  --skip-validate" in result.output
        assert "NOT a valid product of its line" in result.output
        assert rec.names() == ["resolve", "env", "env", "up", "run", "port"]

    def test_a_preflight_that_passes_says_nothing_more(
        self, ws, rec, runner, monkeypatch
    ):
        _no_docker(monkeypatch)

        result = runner.invoke(pd.product_derive, ["--dev", "--skip-validate"])

        assert result.exit_code == 0, result.output
        assert "WARNING" not in result.output

    def test_never_for_production(self, ws, rec, runner, monkeypatch):
        _no_docker(monkeypatch)

        result = runner.invoke(pd.product_derive, ["--prod", "--skip-validate"])

        assert result.exit_code == 1
        assert "--skip-validate is for --dev only" in result.output
        assert rec.calls == [] and rec.preflight == []

    def test_port_conflicts_still_stop_it(self, ws, rec, runner, monkeypatch):
        monkeypatch.setattr(pd, "run_preflight", lambda **kw: False)
        monkeypatch.setattr(
            pd,
            "_run_port_check",
            lambda *a, **k: [
                {"port": 5000, "service": "test_app/web", "containers": [("c1", "x")]}
            ],
        )

        result = runner.invoke(
            pd.product_derive, ["--dev", "--skip-validate"], input="n\n"
        )

        assert result.exit_code == 1
        assert rec.calls == []


class TestPreflightMode:
    def test_dev_checks_the_dev_selection_without_readiness(
        self, ws, rec, runner, monkeypatch
    ):
        _no_docker(monkeypatch)

        result = runner.invoke(pd.product_derive, ["--dev"])

        assert result.exit_code == 0, result.output
        assert rec.preflight == [
            {"interactive": True, "build_mode": False, "env": "dev"}
        ]

    def test_prod_runs_the_build_mode_preflight(self, ws, rec, runner, monkeypatch):
        _no_docker(monkeypatch)

        result = runner.invoke(pd.product_derive, ["--prod"])

        assert result.exit_code == 0, result.output
        assert rec.preflight == [
            {"interactive": True, "build_mode": True, "env": "prod"}
        ]


class TestPipeline:
    def test_dev_pipeline_order(self, ws, rec, runner, monkeypatch):
        _no_docker(monkeypatch)

        result = runner.invoke(pd.product_derive, ["--dev"])

        assert result.exit_code == 0, result.output
        assert rec.names() == ["resolve", "env", "env", "up", "run", "port"]
        resolve_kwargs = rec.calls[0][1]
        assert resolve_kwargs["mode"] == "dev"
        assert resolve_kwargs["strict"] is True
        assert rec.calls[1][1]["generate"] is True
        assert rec.calls[2][1]["merge"] is True
        assert "test_app (dev) derived successfully." in result.output

    def test_prod_calls_build_with_skip_preflight(self, ws, rec, runner, monkeypatch):
        _no_docker(monkeypatch)

        result = runner.invoke(pd.product_derive, ["--prod"])

        assert result.exit_code == 0, result.output
        assert rec.names() == ["resolve", "build", "deploy"]
        # The build reads the pinned releases, so they are resolved first,
        # and only the production list.
        assert rec.calls[0][1]["mode"] == "prod"
        assert rec.calls[0][1]["strict"] is True
        assert rec.calls[1][1]["skip_preflight"] is True

    def test_derive_stops_when_resolve_fails(self, ws, rec, runner, monkeypatch):
        _no_docker(monkeypatch)
        monkeypatch.setattr(pd, "product_sync", rec.step("resolve", exit_code=1))

        result = runner.invoke(pd.product_derive, ["--dev"])

        assert result.exit_code == 1
        assert rec.names() == ["resolve"]
        assert "derived successfully" not in result.output
        assert "Derivation stopped: product:resolve failed." in result.output

    def test_derive_stops_when_env_refuses_a_value(self, ws, rec, runner, monkeypatch):
        """product:env raises ClickException for a [tool.splent.config]
        value no environment variable can hold."""
        _no_docker(monkeypatch)

        def refuse(**kwargs):
            rec.calls.append(("env", kwargs))
            raise click.ClickException("HUB_LIMITS ... is a table")

        monkeypatch.setattr(
            pd, "product_env", click.Command("product:env", callback=refuse)
        )

        result = runner.invoke(pd.product_derive, ["--dev"])

        assert result.exit_code == 1
        assert rec.names() == ["resolve", "env"]
        assert "Derivation stopped: product:env failed." in result.output
        assert "HUB_LIMITS ... is a table" in result.stderr

    def test_derive_stops_when_run_fails(self, ws, rec, runner, monkeypatch):
        _no_docker(monkeypatch)
        monkeypatch.setattr(pd, "product_runc", rec.step("run", exit_code=3))

        result = runner.invoke(pd.product_derive, ["--dev"])

        assert result.exit_code == 3
        assert rec.names() == ["resolve", "env", "env", "up", "run"]
        assert "derived successfully" not in result.output
        assert "Derivation stopped: product:run failed." in result.output

    def test_derive_stops_when_build_fails(self, ws, rec, runner, monkeypatch):
        _no_docker(monkeypatch)
        monkeypatch.setattr(pd, "product_build", rec.step("build", exit_code=1))

        result = runner.invoke(pd.product_derive, ["--prod"])

        assert result.exit_code == 1
        assert rec.names() == ["resolve", "build"]
        assert "derived successfully" not in result.output


class TestPortCheck:
    def test_own_dev_project_is_not_a_conflict(self, ws, rec, runner, monkeypatch):
        own = compose.project_name(PRODUCT, "dev")
        _no_docker(
            monkeypatch, ports=[5000], ps_lines=[_ps("c1", "test_app_web", own, 5000)]
        )

        result = runner.invoke(pd.product_derive, ["--dev"])

        assert result.exit_code == 0, result.output
        assert "ports    no conflicts detected" in result.output

    def test_declined_conflict_aborts(self, ws, rec, runner, monkeypatch):
        _no_docker(
            monkeypatch,
            ports=[5000],
            ps_lines=[_ps("c9", "other_app_web", "other_app_dev", 5000)],
        )

        result = runner.invoke(pd.product_derive, ["--dev"], input="n\n")

        assert result.exit_code == 1
        assert "other_app_web" in result.output
        assert "cannot proceed with conflicts unresolved" in result.output
        assert rec.calls == []

    def test_prod_own_deployment_is_not_a_conflict(self, ws, rec, runner, monkeypatch):
        docker = ws / PRODUCT / "docker"
        (docker.parent / "deploy" / "docker-compose.yml").write_text("services: {}\n")
        (docker.parent / "deploy" / ".env").write_text("WEB_PORT=8080\n")
        own = compose.deploy_project_name(PRODUCT)
        seen = []
        _no_docker(
            monkeypatch,
            ports=[8080],
            ps_lines=[_ps("c1", "test_app_web_deploy", own, 8080)],
            seen=seen,
        )

        result = runner.invoke(pd.product_derive, ["--prod"], input="n\n")

        assert result.exit_code == 0, result.output
        assert "ports    no conflicts detected" in result.output
        config = next(c for c in seen if "config" in c)
        # The ports are the ones .env.deploy publishes.
        assert config[config.index("--env-file") + 1] == str(
            docker.parent / "deploy" / ".env"
        )

    def test_prod_foreign_container_is_a_conflict(self, ws, rec, runner, monkeypatch):
        docker = ws / PRODUCT / "docker"
        (docker.parent / "deploy" / "docker-compose.yml").write_text("services: {}\n")
        _no_docker(
            monkeypatch,
            ports=[8080],
            ps_lines=[_ps("c2", "other_web_deploy", "other_deploy", 8080)],
        )

        result = runner.invoke(pd.product_derive, ["--prod"], input="n\n")

        assert result.exit_code == 1
        assert "other_web_deploy" in result.output
        assert rec.calls == []


class TestDeriveResolvesTheDevList:
    """derive --dev resolves features_dev whatever SPLENT_ENV says."""

    @pytest.mark.parametrize("splent_env", [None, "prod"])
    def test_features_dev_link_survives(self, ws, rec, runner, monkeypatch, splent_env):
        from splent_cli.commands.product.product_resolve import product_sync

        if splent_env:
            monkeypatch.setenv("SPLENT_ENV", splent_env)
        # The real product:resolve, with editable features only (no clone).
        monkeypatch.setattr(pd, "product_sync", product_sync)
        (ws / PRODUCT / "pyproject.toml").write_text(
            '[project]\nname = "test_app"\nversion = "1.0.0"\n'
            "[tool.splent]\n"
            'features = ["splent-io/splent_feature_base"]\n'
            'features_dev = ["splent-io/splent_feature_devonly"]\n'
        )
        (ws / "splent_feature_base").mkdir()
        (ws / "splent_feature_devonly").mkdir()
        _no_docker(monkeypatch)

        result = runner.invoke(pd.product_derive, ["--dev"])

        assert result.exit_code == 0, result.output
        link = ws / PRODUCT / "features" / "splent_io" / "splent_feature_devonly"
        assert os.path.islink(link)
