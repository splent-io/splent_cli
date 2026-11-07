"""
Tests for the product:up command.

Pattern: filesystem via product_workspace fixture + mock subprocess.run
to avoid actually running docker compose.
"""

import time

import pytest
from unittest.mock import patch, MagicMock
from click.testing import CliRunner

from splent_cli.commands.product.product_up import product_up


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


@pytest.fixture(autouse=True)
def docker_on_path(monkeypatch):
    """require_docker looks docker up on PATH first; keep these hermetic."""
    monkeypatch.setattr(
        "splent_cli.utils.proc.shutil.which", lambda name: f"/usr/bin/{name}"
    )


def _success_run(*args, **kwargs):
    """Always succeed subprocess.run mock."""
    return MagicMock(returncode=0, stdout="", stderr="")


# ---------------------------------------------------------------------------
# Flag validation
# ---------------------------------------------------------------------------


class TestFlagValidation:
    def test_rejects_both_dev_and_prod(self, runner, product_workspace):
        result = runner.invoke(product_up, ["--dev", "--prod"])
        assert result.exit_code == 1
        assert "both" in result.output.lower()

    def test_no_env_flag_and_no_splent_env(
        self, runner, product_workspace, monkeypatch
    ):
        monkeypatch.delenv("SPLENT_ENV", raising=False)
        result = runner.invoke(product_up, [])
        assert result.exit_code == 1
        assert "No environment specified" in result.output

    def test_requires_splent_app(self, runner, workspace):
        # Mock the docker daemon check so the test exercises the SPLENT_APP
        # guard regardless of whether docker is reachable in the environment.
        with patch("splent_cli.commands.product.product_up.require_docker"):
            result = runner.invoke(product_up, ["--dev"])
        assert result.exit_code == 1
        assert "SPLENT_APP" in result.output


# ---------------------------------------------------------------------------
# Successful startup
# ---------------------------------------------------------------------------


class TestSuccessfulStartup:
    def test_starts_with_dev_flag(self, runner, product_workspace):
        with patch("subprocess.run", side_effect=_success_run):
            result = runner.invoke(product_up, ["--dev"])
        assert result.exit_code == 0
        assert "test_app" in result.output
        assert "✓" in result.output

    def test_starts_with_prod_flag(self, runner, product_workspace):
        with patch("subprocess.run", side_effect=_success_run):
            result = runner.invoke(product_up, ["--prod"])
        assert result.exit_code == 0

    def test_starts_via_splent_env(self, runner, product_workspace):
        with patch("subprocess.run", side_effect=_success_run):
            result = runner.invoke(product_up, [])  # SPLENT_ENV=dev set by fixture
        assert result.exit_code == 0

    def test_docker_compose_called_with_up_flag(self, runner, product_workspace):
        with patch("subprocess.run", side_effect=_success_run) as mock_run:
            runner.invoke(product_up, ["--dev"])

        # Find calls that include "up"
        up_calls = [c for c in mock_run.call_args_list if "up" in c[0][0]]
        assert up_calls, "Expected at least one 'docker compose up' call"
        # Should use -d (detached)
        assert "-d" in up_calls[0][0][0]

    def test_passes_env_specific_compose_file(self, runner, product_workspace):
        with patch("subprocess.run", side_effect=_success_run) as mock_run:
            runner.invoke(product_up, ["--dev"])

        args_used = [arg for call in mock_run.call_args_list for arg in call[0][0]]
        assert any("docker-compose.dev.yml" in a for a in args_used)


# ---------------------------------------------------------------------------
# Features startup
# ---------------------------------------------------------------------------


class TestFeaturesStartup:
    def test_no_features_still_starts_product(self, runner, product_workspace):
        with patch("subprocess.run", side_effect=_success_run):
            result = runner.invoke(product_up, ["--dev"])
        assert result.exit_code == 0

    def test_features_started_before_product(self, runner, product_workspace, tmp_path):
        """Features must start first (dependency ordering)."""
        # Add a feature to pyproject.toml
        pyproject = tmp_path / "test_app" / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "test_app"\nversion = "1.0.0"\n'
            "[project.optional-dependencies]\n"
            'features = ["splent_io/splent_feature_auth@v1.0.0"]\n'
        )
        # Create feature cache docker dir
        feat_docker = (
            tmp_path
            / ".splent_cache"
            / "features"
            / "splent_io"
            / "splent_feature_auth@v1.0.0"
            / "docker"
        )
        feat_docker.mkdir(parents=True)
        (feat_docker / "docker-compose.dev.yml").write_text("services: {}")

        call_order = []

        def track_run(cmd, **kwargs):
            if "up" in cmd:
                call_order.append(cmd)
            return MagicMock(returncode=0)

        with patch("subprocess.run", side_effect=track_run):
            result = runner.invoke(product_up, ["--dev"])

        assert result.exit_code == 0
        # Feature docker dir appears before product docker dir in calls
        if len(call_order) >= 2:
            first_project = call_order[0][call_order[0].index("-p") + 1]
            last_project = call_order[-1][call_order[-1].index("-p") + 1]
            assert "auth" in first_project  # feature first
            assert "test_app" in last_project  # product last


# ---------------------------------------------------------------------------
# A feature's stack belongs to the product that started it
# ---------------------------------------------------------------------------


def _declare_docker_feature(tmp_path):
    """Give test_app one pinned feature that contributes a Docker stack."""
    pyproject = tmp_path / "test_app" / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n'
        "[project.optional-dependencies]\n"
        'features = ["splent_io/splent_feature_auth@v1.0.0"]\n'
    )
    feat_docker = (
        tmp_path
        / ".splent_cache"
        / "features"
        / "splent_io"
        / "splent_feature_auth@v1.0.0"
        / "docker"
    )
    feat_docker.mkdir(parents=True)
    (feat_docker / "docker-compose.dev.yml").write_text("services: {}")
    return feat_docker


def _feature_up_call(mock_run):
    """The 'docker compose up' argv that started the feature's own stack."""
    for call in mock_run.call_args_list:
        cmd = call[0][0]
        if "up" in cmd and any(".splent_cache" in str(a) for a in cmd):
            return cmd
    raise AssertionError("no 'docker compose up' call for the feature stack")


class TestFeatureStackNaming:
    def test_feature_project_name_carries_the_product(
        self, runner, product_workspace, tmp_path
    ):
        """Two products pinning one feature version must not share a stack."""
        _declare_docker_feature(tmp_path)

        with patch("subprocess.run", side_effect=_success_run) as mock_run:
            result = runner.invoke(product_up, ["--dev"])

        assert result.exit_code == 0
        cmd = _feature_up_call(mock_run)
        project = cmd[cmd.index("-p") + 1]
        assert project == "test_app_splent_io_splent_feature_auth_dev"

    def test_product_stack_keeps_its_own_name(
        self, runner, product_workspace, tmp_path
    ):
        _declare_docker_feature(tmp_path)

        with patch("subprocess.run", side_effect=_success_run) as mock_run:
            runner.invoke(product_up, ["--dev"])

        product_calls = [
            c[0][0]
            for c in mock_run.call_args_list
            if "up" in c[0][0] and not any(".splent_cache" in str(a) for a in c[0][0])
        ]
        assert product_calls
        cmd = product_calls[-1]
        assert cmd[cmd.index("-p") + 1] == "test_app_dev"

    def test_feature_stack_reads_the_product_env_file(
        self, runner, product_workspace, tmp_path
    ):
        """The offset host port only exists in the product's docker/.env."""
        _declare_docker_feature(tmp_path)
        product_env = tmp_path / "test_app" / "docker" / ".env"
        product_env.write_text("AUTH_HOST_PORT=9604\n")

        with patch("subprocess.run", side_effect=_success_run) as mock_run:
            runner.invoke(product_up, ["--dev"])

        cmd = _feature_up_call(mock_run)
        assert cmd[cmd.index("--env-file") + 1] == str(product_env)

    def test_env_file_omitted_when_the_product_has_none(
        self, runner, product_workspace, tmp_path
    ):
        """A product that never ran product:env still gets a usable command."""
        _declare_docker_feature(tmp_path)

        with patch("subprocess.run", side_effect=_success_run) as mock_run:
            runner.invoke(product_up, ["--dev"])

        assert "--env-file" not in _feature_up_call(mock_run)


# ---------------------------------------------------------------------------
# Missing pyproject.toml (lines 47-48)
# ---------------------------------------------------------------------------


class TestMissingPyproject:
    def test_exits_when_pyproject_missing(self, runner, tmp_path, monkeypatch):
        """Product docker dir exists but pyproject.toml is absent → exit 1."""
        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        monkeypatch.setenv("SPLENT_APP", "test_app")
        monkeypatch.setenv("SPLENT_ENV", "dev")

        docker_dir = tmp_path / "test_app" / "docker"
        docker_dir.mkdir(parents=True)
        (docker_dir / "docker-compose.dev.yml").write_text("services: {}")
        # Intentionally no pyproject.toml

        # Mock the docker daemon check so the test exercises the pyproject
        # guard regardless of whether docker is reachable in the environment.
        with patch("splent_cli.commands.product.product_up.require_docker"):
            result = runner.invoke(product_up, ["--dev"])
        assert result.exit_code == 1
        assert "pyproject.toml" in result.output


# ---------------------------------------------------------------------------
# Missing compose file for a component
# ---------------------------------------------------------------------------


class TestMissingComposeFile:
    def test_warns_but_continues_on_missing_file(
        self, runner, product_workspace, tmp_path, monkeypatch
    ):
        """A missing docker-compose file shows a warning, doesn't crash."""
        # Add a feature with NO docker dir in cache
        pyproject = tmp_path / "test_app" / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "test_app"\nversion = "1.0.0"\n'
            "[project.optional-dependencies]\n"
            'features = ["splent_io/splent_feature_missing@v1.0.0"]\n'
        )

        with patch("subprocess.run", side_effect=_success_run):
            result = runner.invoke(product_up, ["--dev"])

        # Should still exit OK and launch the product itself
        assert result.exit_code == 0


# ---------------------------------------------------------------------------
# Stacks start together unless one depends on another
# ---------------------------------------------------------------------------


def _feature_stacks(tmp_path, names, uvl_constraints=()):
    """test_app with one pinned feature per name, each with a Docker stack."""
    entries = [f"splent_io/splent_feature_{n}@v1.0.0" for n in names]
    pyproject = tmp_path / "test_app" / "pyproject.toml"
    text = (
        '[project]\nname = "test_app"\nversion = "1.0.0"\n'
        "[project.optional-dependencies]\n"
        f"features = {entries!r}\n".replace("'", '"')
    )
    if uvl_constraints:
        text += '[tool.splent]\nspl = "app_spl"\n'
        spl = tmp_path / "splent_spl_app"
        spl.mkdir()
        features = "".join(
            f"\t\t\t{n} {{package 'splent_feature_{n}'}}\n" for n in names
        )
        constraints = "".join(f"\t{a} => {b}\n" for a, b in uvl_constraints)
        (spl / "app_spl.uvl").write_text(
            f"features\n\tapp\n\t\toptional\n{features}constraints\n{constraints}"
        )
        (spl / "metadata.toml").write_text(
            '[spl]\nname = "app_spl"\n[spl.uvl]\nfile = "app_spl.uvl"\n'
        )
    pyproject.write_text(text)
    for n in names:
        docker = (
            tmp_path
            / ".splent_cache"
            / "features"
            / "splent_io"
            / f"splent_feature_{n}@v1.0.0"
            / "docker"
        )
        docker.mkdir(parents=True)
        (docker / "docker-compose.dev.yml").write_text("services: {}")


def _timed_run(log):
    """subprocess.run that records when each stack's 'up' starts and ends."""

    def run(cmd, **kwargs):
        if "up" in cmd:
            project = cmd[cmd.index("-p") + 1]
            log.append(("start", project, time.monotonic()))
            time.sleep(0.2)
            log.append(("end", project, time.monotonic()))
        return MagicMock(returncode=0, stdout="", stderr="")

    return run


def _span(log, needle):
    start = next(t for kind, p, t in log if kind == "start" and needle in p)
    end = next(t for kind, p, t in log if kind == "end" and needle in p)
    return start, end


class TestParallelStacks:
    def test_unrelated_stacks_start_together(self, runner, product_workspace):
        _feature_stacks(product_workspace, ["cache", "mail"])
        log = []
        with patch("subprocess.run", side_effect=_timed_run(log)):
            result = runner.invoke(product_up, ["--dev"])
        assert result.exit_code == 0, result.output
        cache_start, cache_end = _span(log, "splent_feature_cache")
        mail_start, mail_end = _span(log, "splent_feature_mail")
        assert mail_start < cache_end and cache_start < mail_end
        product_start, _ = _span(log, "test_app_dev")
        assert product_start >= max(cache_end, mail_end)

    def test_a_stack_waits_for_the_stack_it_requires(self, runner, product_workspace):
        _feature_stacks(
            product_workspace,
            ["worker", "cache"],
            uvl_constraints=[("worker", "cache")],
        )
        log = []
        with patch("subprocess.run", side_effect=_timed_run(log)):
            result = runner.invoke(product_up, ["--dev"])
        assert result.exit_code == 0, result.output
        _, cache_end = _span(log, "splent_feature_cache")
        worker_start, _ = _span(log, "splent_feature_worker")
        assert worker_start >= cache_end

    def test_the_product_image_builds_while_the_stacks_start(
        self, runner, product_workspace
    ):
        (
            product_workspace / "test_app" / "docker" / "docker-compose.dev.yml"
        ).write_text("services:\n  web:\n    build: .\n")
        _feature_stacks(product_workspace, ["cache"])
        built = []

        class Build:
            def __init__(self, cmd, **kwargs):
                built.append(cmd)

            def wait(self, timeout=None):
                return 0

            def poll(self):
                return 0

        ups = []

        def run(cmd, **kwargs):
            if "up" in cmd:
                ups.append(cmd)
            return MagicMock(returncode=0, stdout="", stderr="")

        with (
            patch("subprocess.Popen", Build),
            patch("subprocess.run", side_effect=run),
        ):
            result = runner.invoke(product_up, ["--dev"])
        assert result.exit_code == 0, result.output
        assert built and built[0][-1] == "build"
        product_up_cmd = ups[-1]
        assert product_up_cmd[product_up_cmd.index("-p") + 1] == "test_app_dev"
        assert "--build" not in product_up_cmd

    def test_a_failed_image_build_fails_the_product(self, runner, product_workspace):
        (
            product_workspace / "test_app" / "docker" / "docker-compose.dev.yml"
        ).write_text("services:\n  web:\n    build: .\n")

        class Build:
            def __init__(self, cmd, stderr=None, **kwargs):
                stderr.write("failed to solve: missing file\n")

            def wait(self, timeout=None):
                return 1

            def poll(self):
                return 1

        with (
            patch("subprocess.Popen", Build),
            patch("subprocess.run", side_effect=_success_run),
        ):
            result = runner.invoke(product_up, ["--dev"])
        assert result.exit_code == 1
        assert "failed to solve" in result.output

    def test_standalone_services_start_while_the_stacks_do(
        self, runner, product_workspace
    ):
        (
            product_workspace / "test_app" / "docker" / "docker-compose.dev.yml"
        ).write_text(
            "services:\n"
            "  db:\n    image: mariadb\n"
            "  web:\n    image: app\n    depends_on: [db]\n"
            "  hub:\n    image: selenium\n    profiles: [test]\n"
        )
        _feature_stacks(product_workspace, ["cache"])
        events = []

        class Early:
            def __init__(self, cmd, **kwargs):
                self.cmd = cmd
                events.append(("popen", cmd))

            def wait(self, timeout=None):
                events.append(("early-done", self.cmd))
                return 0

        def run(cmd, **kwargs):
            if "up" in cmd:
                events.append(("up", cmd))
            return MagicMock(returncode=0, stdout="", stderr="")

        with (
            patch("subprocess.Popen", Early),
            patch("subprocess.run", side_effect=run),
        ):
            result = runner.invoke(product_up, ["--dev"])
        assert result.exit_code == 0, result.output
        kinds = [kind for kind, _ in events]
        early_cmd = events[0][1]
        assert kinds[0] == "popen" and early_cmd[-3:] == ["up", "-d", "db"]
        # The feature stack started after it, the product's own 'up' after
        # the early one finished.
        feature_up = kinds.index("up")
        assert "splent_feature_cache" in " ".join(events[feature_up][1])
        assert kinds.index("early-done") < len(kinds) - 1
        assert kinds[-1] == "up" and "test_app_dev" in events[-1][1]

    def test_no_early_start_without_standalone_services(
        self, runner, product_workspace
    ):
        (
            product_workspace / "test_app" / "docker" / "docker-compose.dev.yml"
        ).write_text("services:\n  web:\n    image: app\n    depends_on: [db]\n")
        with (
            patch("subprocess.Popen") as popen,
            patch("subprocess.run", side_effect=_success_run),
        ):
            result = runner.invoke(product_up, ["--dev"])
        assert result.exit_code == 0, result.output
        popen.assert_not_called()
