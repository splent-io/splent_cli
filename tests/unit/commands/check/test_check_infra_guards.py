"""
Tests for check:infra — diagnostic safety guards plus core happy paths.

check:infra is a *diagnostic*: it must never crash with a traceback, no matter
what the docker boundary or the on-disk config throws at it. All subprocess.run
calls are mocked — no real Docker / daemon / network required.

check_infra does ``import subprocess`` directly, so the boundary to patch is
``splent_cli.commands.check.check_infra.subprocess.run``.
"""

import json
import subprocess

import pytest
from unittest.mock import patch
from click.testing import CliRunner

from splent_cli.commands.check.check_infra import (
    check_infra,
    _run,
    _parse_compose_ports,
    _parse_compose_services,
)


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


def _make_product(tmp_path, monkeypatch, *, features=None, with_compose=True):
    """Create a minimal workspace with a product pyproject (+ optional compose)
    and point the context env vars at it. Returns the product dir Path."""
    prod = tmp_path / "test_app"
    (prod / "docker").mkdir(parents=True)

    feats = features or []
    feats_toml = ", ".join(f'"{f}"' for f in feats)
    (prod / "pyproject.toml").write_text(f"[tool.splent]\nfeatures = [{feats_toml}]\n")
    if with_compose:
        (prod / "docker" / "docker-compose.yml").write_text("services: {}\n")

    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    return prod


def _no_traceback(text):
    assert "Traceback" not in text
    assert "CalledProcessError" not in text
    assert "TimeoutExpired" not in text


# ---------------------------------------------------------------------------
# HARDENED: the diagnostic must never crash on a broken docker boundary
# ---------------------------------------------------------------------------


class TestDockerMissingNeverCrashes:
    def test_docker_binary_missing_does_not_traceback(
        self, tmp_path, monkeypatch, runner
    ):
        """docker not installed (FileNotFoundError) must be absorbed: the
        command completes cleanly with no traceback, never propagating the
        FileNotFoundError out of the diagnostic."""
        _make_product(tmp_path, monkeypatch)
        with patch(
            "splent_cli.commands.check.check_infra.subprocess.run",
            side_effect=FileNotFoundError,
        ):
            result = runner.invoke(check_infra, [])

        # Did not blow up with an unhandled exception.
        assert not isinstance(result.exception, FileNotFoundError)
        _no_traceback(result.output)
        _no_traceback(result.stderr)
        # It still produced its structured report rather than dying early.
        assert "Infrastructure check" in result.stdout

    def test_docker_daemon_error_does_not_traceback(
        self, tmp_path, monkeypatch, runner
    ):
        """Daemon down: docker exits non-zero with an error on stderr. The
        diagnostic treats it as 'nothing queryable' and never crashes."""
        _make_product(tmp_path, monkeypatch)

        def daemon_down(cmd, **kwargs):
            return subprocess.CompletedProcess(
                cmd,
                returncode=1,
                stdout="",
                stderr="Cannot connect to the Docker daemon at unix:///var/run/docker.sock",
            )

        with patch(
            "splent_cli.commands.check.check_infra.subprocess.run",
            side_effect=daemon_down,
        ):
            result = runner.invoke(check_infra, [])

        assert result.exception is None or isinstance(result.exception, SystemExit)
        _no_traceback(result.output)
        _no_traceback(result.stderr)
        assert "Infrastructure check" in result.stdout

    def test_docker_timeout_does_not_traceback(self, tmp_path, monkeypatch, runner):
        """A hung daemon (TimeoutExpired) is absorbed, not surfaced as a crash."""
        _make_product(tmp_path, monkeypatch)
        with patch(
            "splent_cli.commands.check.check_infra.subprocess.run",
            side_effect=subprocess.TimeoutExpired("docker", 30),
        ):
            result = runner.invoke(check_infra, [])

        assert not isinstance(result.exception, subprocess.TimeoutExpired)
        _no_traceback(result.output)
        _no_traceback(result.stderr)


# ---------------------------------------------------------------------------
# HARDENED: malformed / missing pyproject yields a clean FAIL naming the file
# ---------------------------------------------------------------------------


class TestPyprojectGuards:
    def test_malformed_pyproject_is_clean_fail_naming_it(
        self, tmp_path, monkeypatch, runner
    ):
        """Invalid TOML in pyproject must produce a clean error that names the
        file (not a raw TOMLDecodeError traceback) and a non-zero exit."""
        prod = _make_product(tmp_path, monkeypatch)
        (prod / "pyproject.toml").write_text("this is = = not valid toml [[[\n")

        # docker is irrelevant here; keep it from doing anything real.
        with patch(
            "splent_cli.commands.check.check_infra.subprocess.run",
            side_effect=FileNotFoundError,
        ):
            result = runner.invoke(check_infra, [])

        assert result.exit_code != 0
        _no_traceback(result.output)
        _no_traceback(result.stderr)
        # The clean ClickException prints to stderr (mix_stderr=False) and
        # must name the offending file.
        combined = result.stdout + result.stderr
        assert "pyproject.toml" in combined
        assert "TOML" in combined or "valid" in combined.lower()

    def test_missing_pyproject_is_clean_fail(self, tmp_path, monkeypatch, runner):
        """No pyproject at all → clean FAIL message, non-zero exit, no crash."""
        prod = _make_product(tmp_path, monkeypatch)
        (prod / "pyproject.toml").unlink()

        with patch(
            "splent_cli.commands.check.check_infra.subprocess.run",
            side_effect=FileNotFoundError,
        ):
            result = runner.invoke(check_infra, [])

        assert result.exit_code != 0
        _no_traceback(result.output)
        _no_traceback(result.stderr)
        assert "pyproject.toml not found" in result.stdout


# ---------------------------------------------------------------------------
# HARDENED: parsing helpers tolerate a broken docker boundary
# ---------------------------------------------------------------------------


class TestRunHelperGuards:
    def test_run_maps_missing_tool_to_nonzero(self):
        with patch(
            "splent_cli.commands.check.check_infra.subprocess.run",
            side_effect=FileNotFoundError,
        ):
            res = _run(["docker", "ps"])
        assert res.returncode != 0
        assert "not found" in res.stderr

    def test_run_maps_timeout_to_nonzero(self):
        with patch(
            "splent_cli.commands.check.check_infra.subprocess.run",
            side_effect=subprocess.TimeoutExpired("docker", 30),
        ):
            res = _run(["docker", "ps"])
        assert res.returncode != 0
        assert "timed out" in res.stderr


class TestParseHelpersTolerateBadInput:
    def test_parse_ports_returns_empty_when_docker_fails(self):
        with patch(
            "splent_cli.commands.check.check_infra.subprocess.run",
            side_effect=FileNotFoundError,
        ):
            assert _parse_compose_ports("any.yml") == []

    def test_parse_ports_returns_empty_on_malformed_json(self):
        with patch(
            "splent_cli.commands.check.check_infra.subprocess.run",
            return_value=subprocess.CompletedProcess(
                [], 0, stdout="{ not valid json", stderr=""
            ),
        ):
            assert _parse_compose_ports("any.yml") == []

    def test_parse_services_returns_empty_on_malformed_json(self):
        with patch(
            "splent_cli.commands.check.check_infra.subprocess.run",
            return_value=subprocess.CompletedProcess(
                [], 0, stdout="<<<not json>>>", stderr=""
            ),
        ):
            assert _parse_compose_services("any.yml") == []


# ---------------------------------------------------------------------------
# Core happy paths
# ---------------------------------------------------------------------------


class TestHappyPaths:
    def test_clean_config_all_pass(self, tmp_path, monkeypatch, runner):
        """A single product compose with one unique published port and no
        conflicts passes with exit 0."""
        _make_product(tmp_path, monkeypatch)
        cfg = json.dumps(
            {"services": {"web": {"ports": [{"published": "8000", "target": 80}]}}}
        )

        def fake_run(cmd, **kwargs):
            if "config" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout=cfg, stderr="")
            # docker ps / network ls etc. -> empty success
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with patch(
            "splent_cli.commands.check.check_infra.subprocess.run",
            side_effect=fake_run,
        ):
            result = runner.invoke(check_infra, [])

        assert result.exit_code == 0
        _no_traceback(result.output)
        assert "checks passed" in result.stdout
        assert "[FAIL]" not in result.stdout

    def test_port_conflict_across_features_is_fail(self, tmp_path, monkeypatch, runner):
        """Same published port declared by a feature and the product is a
        real conflict → [FAIL] naming the port and a non-zero exit."""
        _make_product(tmp_path, monkeypatch, features=["splent_io/feat_a"])
        # Editable feature at workspace root with its own compose file.
        feat_docker = tmp_path / "feat_a" / "docker"
        feat_docker.mkdir(parents=True)
        (feat_docker / "docker-compose.yml").write_text("services: {}\n")

        cfg = json.dumps(
            {"services": {"web": {"ports": [{"published": "8080", "target": 80}]}}}
        )

        def fake_run(cmd, **kwargs):
            if "config" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout=cfg, stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with patch(
            "splent_cli.commands.check.check_infra.subprocess.run",
            side_effect=fake_run,
        ):
            result = runner.invoke(check_infra, [])

        assert result.exit_code != 0
        _no_traceback(result.output)
        assert "[FAIL]" in result.stdout
        assert "8080" in result.stdout
        assert "feat_a/web" in result.stdout
        assert "test_app/web" in result.stdout


# ---------------------------------------------------------------------------
# Unreadable files and failed docker queries are never a green report
# ---------------------------------------------------------------------------


def _section_run(configs=None, *, ps=None, networks=None, config_error=None):
    """A fake ``subprocess.run`` that answers per docker command.

    ``configs`` maps a substring of the compose file path to the dict that
    ``docker compose config`` returns for it; ``config_error`` maps one to the
    stderr of a failed read. ``ps`` and ``networks`` are the stdout of
    ``docker ps`` and ``docker network ls``, or an exception / ``(rc, stderr)``
    tuple to make that query fail.
    """
    configs = configs or {}
    config_error = config_error or {}

    def _answer(cmd, value):
        if isinstance(value, BaseException):
            raise value
        if isinstance(value, tuple):
            return subprocess.CompletedProcess(
                cmd, value[0], stdout="", stderr=value[1]
            )
        return subprocess.CompletedProcess(cmd, 0, stdout=value or "", stderr="")

    def fake_run(cmd, **kwargs):
        if "config" in cmd:
            path = cmd[cmd.index("-f") + 1]
            for key, err in config_error.items():
                if key in path:
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=err)
            for key, cfg in configs.items():
                if key in path:
                    return subprocess.CompletedProcess(
                        cmd, 0, stdout=json.dumps(cfg), stderr=""
                    )
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"services": {}}), stderr=""
            )
        if cmd[:2] == ["docker", "ps"]:
            return _answer(cmd, ps)
        if cmd[:3] == ["docker", "network", "ls"]:
            return _answer(cmd, networks)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    return fake_run


def _invoke(runner, fake_run):
    with patch(
        "splent_cli.commands.check.check_infra.subprocess.run",
        side_effect=fake_run,
    ):
        return runner.invoke(check_infra, [])


def _with_feature(tmp_path, name="feat_a", compose="services: {}\n"):
    feat_docker = tmp_path / name / "docker"
    feat_docker.mkdir(parents=True)
    (feat_docker / "docker-compose.yml").write_text(compose)
    return feat_docker


class TestUnreadableComposeAndDocker:
    def test_unreadable_compose_file_is_a_fail_not_a_green_report(
        self, tmp_path, monkeypatch, runner
    ):
        """A compose file compose cannot read is one FAIL naming the file and
        compose's error, not a skipped file and 'All checks passed'."""
        _make_product(tmp_path, monkeypatch, features=["splent_io/feat_a"])
        _with_feature(tmp_path)
        port = {"services": {"redis": {"ports": [{"published": "6379"}]}}}
        result = _invoke(
            runner,
            _section_run(
                {"test_app": port},
                config_error={
                    "feat_a": "required variable FEAT_A_HOST_PORT is missing a value"
                },
            ),
        )

        assert result.exit_code == 1
        _no_traceback(result.output)
        out = result.stdout
        cf = str(tmp_path / "feat_a" / "docker" / "docker-compose.yml")
        expected = (
            f"[FAIL] feat_a: docker compose could not read {cf}: "
            "required variable FEAT_A_HOST_PORT is missing a value"
        )
        assert expected in out
        # Reported once, not once per section that reads compose files.
        assert out.count("docker compose could not read") == 1
        assert "checks passed" not in out

    def test_nothing_read_never_says_no_port_conflicts(
        self, tmp_path, monkeypatch, runner
    ):
        """docker missing: every compose file is unreadable, so no section may
        claim it found nothing wrong in files it never read."""
        _make_product(tmp_path, monkeypatch)
        with patch(
            "splent_cli.commands.check.check_infra.subprocess.run",
            side_effect=FileNotFoundError,
        ):
            result = runner.invoke(check_infra, [])

        assert result.exit_code == 1
        out = result.stdout
        assert "docker compose could not read" in out
        assert "command not found" in out
        assert "No port conflicts" not in out
        assert "No conflicts with running containers" not in out
        assert "No service name collisions" not in out
        assert "No volume name conflicts" not in out
        assert "checks passed" not in out

    def test_failed_docker_ps_is_a_warning_not_ok(self, tmp_path, monkeypatch, runner):
        _make_product(tmp_path, monkeypatch)
        cfg = {"services": {"web": {"ports": [{"published": "8000"}]}}}
        result = _invoke(
            runner,
            _section_run(
                {"test_app": cfg},
                ps=(1, "Cannot connect to the Docker daemon"),
            ),
        )
        out = result.stdout
        assert result.exit_code == 0
        assert (
            "[WARN] Could not query docker for running containers: "
            "Cannot connect to the Docker daemon"
        ) in out
        assert "No conflicts with running containers" not in out

    def test_failed_network_ls_is_a_warning_not_a_missing_network(
        self, tmp_path, monkeypatch, runner
    ):
        _make_product(tmp_path, monkeypatch)
        cfg = {
            "services": {},
            "networks": {"default": {"external": True, "name": "test_app_net"}},
        }
        result = _invoke(
            runner,
            _section_run({"test_app": cfg}, networks=(1, "permission denied")),
        )
        out = result.stdout
        assert result.exit_code == 0
        assert ("[WARN] Could not query docker for networks: permission denied") in out
        assert "does not exist" not in out


# ---------------------------------------------------------------------------
# Every section, pinned at command level
# ---------------------------------------------------------------------------


class TestSections:
    def test_missing_external_network_fails_with_create_hint(
        self, tmp_path, monkeypatch, runner
    ):
        _make_product(tmp_path, monkeypatch)
        cfg = {
            "services": {},
            "networks": {
                "splent_network": {"external": True, "name": "test_app_net"},
                "other": {"external": True, "name": "present_net"},
            },
        }
        result = _invoke(
            runner, _section_run({"test_app": cfg}, networks="present_net\n")
        )
        out = result.stdout
        assert result.exit_code == 1
        assert "[OK] Network 'present_net' exists" in out
        assert (
            "[FAIL] External network 'test_app_net' does not exist "
            "(run: docker network create test_app_net)"
        ) in out

    def test_build_without_dockerfile_fails(self, tmp_path, monkeypatch, runner):
        prod = _make_product(tmp_path, monkeypatch)
        (prod / "docker" / "api").mkdir()
        (prod / "docker" / "api" / "Dockerfile").write_text("FROM scratch\n")
        cfg = {
            "services": {
                "api": {"build": {"context": "api"}},
                "web": {"build": {"context": "web", "dockerfile": "Dockerfile.dev"}},
            }
        }
        result = _invoke(runner, _section_run({"test_app": cfg}))
        out = result.stdout
        assert result.exit_code == 1
        assert "[OK] test_app/api: Dockerfile found" in out
        missing = str(prod / "docker" / "web" / "Dockerfile.dev")
        assert f"[FAIL] test_app/web: Dockerfile not found at {missing}" in out

    def test_healthy_dependency_without_healthcheck_fails(
        self, tmp_path, monkeypatch, runner
    ):
        _make_product(tmp_path, monkeypatch)
        cfg = {
            "services": {
                "web": {"depends_on": {"db": {"condition": "service_healthy"}}},
                "db": {},
            }
        }
        result = _invoke(runner, _section_run({"test_app": cfg}))
        assert result.exit_code == 1
        assert (
            "[FAIL] 'web' depends on 'db' being healthy, but 'db' has no healthcheck"
        ) in result.stdout

    def test_duplicate_named_volume_warns_but_passes(
        self, tmp_path, monkeypatch, runner
    ):
        _make_product(tmp_path, monkeypatch, features=["splent_io/feat_a"])
        _with_feature(tmp_path)
        result = _invoke(
            runner,
            _section_run(
                {
                    "feat_a": {"services": {}, "volumes": {"redis_data": {}}},
                    "test_app": {"services": {}, "volumes": {"redis_data": {}}},
                }
            ),
        )
        out = result.stdout
        assert result.exit_code == 0
        assert (
            "[WARN] Volume 'redis_data' declared by multiple features: feat_a, test_app"
        ) in out
        assert "All passed with 1 warning(s)" in out

    def test_container_name_collision_fails(self, tmp_path, monkeypatch, runner):
        _make_product(tmp_path, monkeypatch, features=["splent_io/feat_a"])
        _with_feature(tmp_path)
        named = {"services": {"cache": {"container_name": "cache"}}}
        result = _invoke(runner, _section_run({"feat_a": named, "test_app": named}))
        out = result.stdout
        assert result.exit_code == 1
        assert (
            "[FAIL] Container name 'cache' used by multiple features: feat_a, test_app"
        ) in out
        assert "[WARN] Service 'cache' defined by multiple features" in out

    def test_port_held_by_own_stack_is_not_a_conflict(
        self, tmp_path, monkeypatch, runner
    ):
        _make_product(tmp_path, monkeypatch)
        cfg = {"services": {"web": {"ports": [{"published": "8000"}]}}}
        ps = "abc\ttest_app_web_1\ttest_app_dev\t0.0.0.0:8000->80/tcp\n"
        result = _invoke(runner, _section_run({"test_app": cfg}, ps=ps))
        out = result.stdout
        assert result.exit_code == 0
        assert "[OK] No conflicts with running containers" in out

    def test_port_held_by_another_stack_warns(self, tmp_path, monkeypatch, runner):
        _make_product(tmp_path, monkeypatch)
        cfg = {"services": {"web": {"ports": [{"published": "8000"}]}}}
        ps = "abc\tother_web_1\tother_app_dev\t0.0.0.0:8000->80/tcp\n"
        result = _invoke(runner, _section_run({"test_app": cfg}, ps=ps))
        out = result.stdout
        assert result.exit_code == 0
        assert (
            "[WARN] Port 8000 already in use by running container: other_web_1"
        ) in out

    def test_isolation_findings_reach_the_report(self, tmp_path, monkeypatch, runner):
        _make_product(tmp_path, monkeypatch, features=["splent_io/feat_a"])
        _with_feature(
            tmp_path,
            compose=(
                "services:\n  redis:\n    image: redis\n    ports:\n"
                '      - "6379:6379"\n'
            ),
        )
        result = _invoke(runner, _section_run())
        out = result.stdout
        assert result.exit_code == 1
        assert "[FAIL] feat_a/redis publishes host port 6379 literally." in out
        assert "${FEAT_A_HOST_PORT}" in out


class TestImages:
    """A tag the publisher can move makes two builds of one commit differ."""

    def test_a_floating_image_warns_and_a_pinned_one_passes(
        self, tmp_path, monkeypatch, runner
    ):
        prod = _make_product(tmp_path, monkeypatch)
        (prod / "docker" / "docker-compose.yml").write_text(
            "services:\n"
            "  web:\n"
            "    image: ${SPLENT_IMAGE:-test_app:latest}\n"
            "  db:\n"
            "    image: mariadb:11.4.13@sha256:" + "a" * 64 + "\n"
            "  hub:\n"
            "    image: selenium/hub:latest\n"
        )
        result = _invoke(runner, _section_run({}))
        out = result.stdout
        assert result.exit_code == 0
        assert "[WARN] test_app/hub: selenium/hub:latest (latest)" in out
        assert "test_app/web" not in out
        assert "test_app/db" not in out

    def test_everything_pinned_says_so(self, tmp_path, monkeypatch, runner):
        prod = _make_product(tmp_path, monkeypatch)
        (prod / "docker" / "docker-compose.yml").write_text(
            "services:\n  db:\n    image: redis:7.4.12@sha256:" + "b" * 64 + "\n"
        )
        result = _invoke(runner, _section_run({}))
        assert "[OK] Every image is pinned by digest" in result.stdout
