"""splent product:locust resolves a feature's locustfile from the product directory.

Features of a composed product live at
<workspace>/<product>/features/<namespace>/<feature>[@<version>], usually as
symlinks into the working copy or the cache snapshot. The command used to
glob from the workspace root, so a feature argument never matched anything.
"""

import shlex

import pytest
from click.testing import CliRunner

from splent_cli.commands.product import product_locust as mod


def _make_feature(workspace, product, leaf, locustfile="tests/load/locustfile.py"):
    """Link <product>/features/splent_io/<leaf> to a cache snapshot holding a locustfile."""
    snapshot = workspace / ".splent_cache" / "features" / "splent_io" / leaf
    target = snapshot / locustfile
    target.parent.mkdir(parents=True)
    target.write_text("from locust import HttpUser\n")
    link_dir = workspace / product / "features" / "splent_io"
    link_dir.mkdir(parents=True, exist_ok=True)
    (link_dir / leaf).symlink_to(snapshot, target_is_directory=True)
    return snapshot


@pytest.fixture
def product(workspace, monkeypatch):
    monkeypatch.setenv("SPLENT_APP", "test_app")
    (workspace / "test_app").mkdir()
    return "test_app"


class TestFeatureHasLocustfile:
    def test_pinned_symlinked_feature_is_found(self, workspace, product):
        _make_feature(workspace, product, "splent_feature_x@v1.0.0")
        assert mod._feature_has_locustfile(str(workspace / product), "splent_feature_x")

    def test_editable_feature_is_found(self, workspace, product):
        _make_feature(workspace, product, "splent_feature_x")
        assert mod._feature_has_locustfile(str(workspace / product), "splent_feature_x")

    def test_plain_directory_is_found(self, workspace, product):
        target = (
            workspace
            / product
            / "features"
            / "splent_io"
            / "splent_feature_x@v2.0.0"
            / "tests"
            / "load"
            / "locustfile.py"
        )
        target.parent.mkdir(parents=True)
        target.write_text("")
        assert mod._feature_has_locustfile(str(workspace / product), "splent_feature_x")

    def test_feature_without_locustfile_is_not_found(self, workspace, product):
        (workspace / product / "features" / "splent_io" / "splent_feature_x").mkdir(
            parents=True
        )
        assert not mod._feature_has_locustfile(
            str(workspace / product), "splent_feature_x"
        )

    def test_workspace_root_is_not_searched(self, workspace, product):
        """A locustfile at the workspace root (the old lookup) is not the product's."""
        stray = workspace / "features" / "splent_io" / "splent_feature_x" / "tests"
        stray.mkdir(parents=True)
        (stray / "locustfile.py").write_text("")
        assert not mod._feature_has_locustfile(
            str(workspace / product), "splent_feature_x"
        )


class TestPatterns:
    def test_feature_patterns_cover_both_directory_spellings(self):
        patterns = mod._feature_patterns("splent_feature_x")
        assert "features/*/splent_feature_x/tests/load/locustfile.py" in patterns
        assert "features/*/splent_feature_x@*/tests/load/locustfile.py" in patterns

    def test_container_patterns_are_relative_to_the_workspace(self):
        value = mod._container_patterns("test_app", "splent_feature_x")
        for pattern in value.split(","):
            assert pattern.startswith("test_app/")
        assert "test_app/features/*/splent_feature_x@*/tests/load/locustfile.py" in (
            value.split(",")
        )


class FakeDocker:
    """Stands in for proc.run: answers the docker exec calls splent product:locust makes.

    ``pgrep`` is the sequence of return codes for the process probes (before
    the start and after it); the preflight and the log tail are configurable.
    """

    def __init__(self):
        self.calls = []
        self.pgrep = [1, 0]
        self.preflight = (0, "", "")
        self.tail = ""

    class Done:
        def __init__(self, returncode, stdout="", stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def __call__(self, cmd, **kwargs):
        cmd = list(cmd)
        self.calls.append(cmd)
        if "pgrep" in cmd:
            return self.Done(self.pgrep.pop(0) if self.pgrep else 0)
        if cmd[-1].endswith("--list"):
            return self.Done(*self.preflight)
        if "tail" in cmd:
            return self.Done(0, self.tail)
        return self.Done(0)

    def starts(self):
        return [c for c in self.calls if "-d" in c]

    def preflights(self):
        return [c for c in self.calls if c[-1].endswith("--list")]


class TestLocustCommand:
    @pytest.fixture
    def docker(self, monkeypatch):
        fake = FakeDocker()
        monkeypatch.setattr(mod, "require_docker", lambda: None)
        monkeypatch.setattr(mod, "_container_running", lambda name: True)
        monkeypatch.setattr(mod, "_locust_installed", lambda name: True)
        monkeypatch.setattr(mod, "run", fake)
        monkeypatch.setattr(mod, "START_GRACE_SECONDS", 0)
        return fake

    def _locustfiles(self, docker):
        exec_cmd = docker.starts()[-1]
        return next(a for a in exec_cmd if str(a).startswith("SPLENT_LOCUSTFILES="))

    def test_feature_argument_narrows_discovery_to_the_product(
        self, workspace, product, docker
    ):
        _make_feature(workspace, product, "splent_feature_x@v1.0.0")
        runner = CliRunner(mix_stderr=False)
        result = runner.invoke(mod.product_locust, ["splent_feature_x"])

        assert result.exit_code == 0, result.output + result.stderr
        env_value = self._locustfiles(docker)
        assert (
            "test_app/features/*/splent_feature_x@*/tests/load/locustfile.py"
            in env_value
        )
        assert "Locust is running" in result.output

    def test_real_src_layout_is_found(self, workspace, product, docker):
        """Scaffolded features keep the locustfile under src/<ns>/<feature>."""
        _make_feature(
            workspace,
            product,
            "splent_feature_x@v1.0.0",
            locustfile="src/splent_io/splent_feature_x/tests/load/locustfile.py",
        )
        assert mod._feature_has_locustfile(str(workspace / product), "splent_feature_x")

        runner = CliRunner(mix_stderr=False)
        result = runner.invoke(mod.product_locust, ["splent_feature_x"])

        assert result.exit_code == 0, result.output + result.stderr
        assert (
            "test_app/features/*/splent_feature_x@*/src/*/*/tests/load/locustfile.py"
            in self._locustfiles(docker).split("=", 1)[1].split(",")
        )

    @pytest.mark.parametrize(
        "argument", ["x", "splent_feature_x@v1.0.0", "splent-io/splent_feature_x"]
    )
    def test_short_and_qualified_names_find_the_locustfile(
        self, workspace, product, docker, argument
    ):
        _make_feature(workspace, product, "splent_feature_x@v1.0.0")
        runner = CliRunner(mix_stderr=False)
        result = runner.invoke(mod.product_locust, [argument])

        assert result.exit_code == 0, result.output + result.stderr
        patterns = self._locustfiles(docker).split("=", 1)[1].split(",")
        assert (
            "test_app/features/*/splent_feature_x@*/tests/load/locustfile.py"
            in patterns
        )
        assert all("@v1.0.0" not in p and "splent-io" not in p for p in patterns)

    def test_missing_locustfile_is_a_clean_error(self, workspace, product, docker):
        runner = CliRunner(mix_stderr=False)
        result = runner.invoke(mod.product_locust, ["splent_feature_x"])

        assert result.exit_code == 1
        assert "No locustfile found for feature 'splent_feature_x' in test_app" in (
            result.output + result.stderr
        )
        assert not any("SPLENT_LOCUSTFILES=" in str(a) for c in docker.calls for a in c)

    def test_no_argument_keeps_framework_discovery(self, workspace, product, docker):
        runner = CliRunner(mix_stderr=False)
        result = runner.invoke(mod.product_locust, [])

        assert result.exit_code == 0, result.output + result.stderr
        assert not any("SPLENT_LOCUSTFILES=" in str(a) for c in docker.calls for a in c)

    def test_container_not_running_is_refused(
        self, workspace, product, docker, monkeypatch
    ):
        monkeypatch.setattr(mod, "_container_running", lambda name: False)
        runner = CliRunner(mix_stderr=False)
        result = runner.invoke(mod.product_locust, [])

        assert result.exit_code == 1
        assert (
            "Container 'test_app_web' is not running. Start the product first: "
            "splent product:up"
        ) in result.stderr
        assert docker.calls == []

    def test_locust_not_installed_is_refused(
        self, workspace, product, docker, monkeypatch
    ):
        monkeypatch.setattr(mod, "_locust_installed", lambda name: False)
        runner = CliRunner(mix_stderr=False)
        result = runner.invoke(mod.product_locust, [])

        assert result.exit_code == 1
        assert "locust is not installed in 'test_app_web'" in result.stderr
        assert "docker exec test_app_web pip install locust" in result.stderr
        assert docker.calls == []

    def test_already_running_starts_nothing(self, workspace, product, docker):
        docker.pgrep = [0]
        runner = CliRunner(mix_stderr=False)
        result = runner.invoke(mod.product_locust, [])

        assert result.exit_code == 0, result.output + result.stderr
        assert "Locust is already running in the product container." in result.output
        assert docker.starts() == []
        assert docker.preflights() == []

    def test_probe_matches_only_the_bootstrap_process(self, workspace, product, docker):
        """No sh wrapper and no bare 'locust' pattern that matches other processes."""
        runner = CliRunner(mix_stderr=False)
        runner.invoke(mod.product_locust, [])

        probes = [c for c in docker.calls if "pgrep" in c]
        assert probes
        for probe in probes:
            assert probe == [
                "docker",
                "exec",
                "test_app_web",
                "pgrep",
                "-f",
                "locustfile_bootstrap",
            ]

    def test_exec_command_shape(self, workspace, product, docker):
        runner = CliRunner(mix_stderr=False)
        result = runner.invoke(mod.product_locust, [])

        assert result.exit_code == 0, result.output + result.stderr
        start = docker.starts()[-1]
        assert start[:8] == [
            "docker",
            "exec",
            "-d",
            "-e",
            "WORKING_DIR=/workspace",
            "test_app_web",
            "sh",
            "-c",
        ]
        snippet = start[8]
        assert snippet.startswith("locust -f ")
        assert "splent_framework.bootstraps.locustfile_bootstrap" in snippet
        assert "--web-host 0.0.0.0" in snippet
        assert snippet.endswith(">/tmp/locust.log 2>&1")
        assert (
            "Command: docker exec -d -e WORKING_DIR=/workspace test_app_web sh -c "
            + shlex.quote(snippet)
        ) in result.output

    def test_green_url_when_the_port_is_published(self, workspace, product, docker):
        compose = workspace / product / "docker"
        compose.mkdir()
        (compose / "docker-compose.dev.yml").write_text(
            'services:\n  web:\n    ports:\n      - "8680:8089"\n'
        )
        runner = CliRunner(mix_stderr=False)
        result = runner.invoke(mod.product_locust, [])

        assert result.exit_code == 0, result.output + result.stderr
        assert "Locust is running at http://localhost:8680" in result.output
        assert "Stop it with: splent product:locust --stop" in result.output

    def test_missing_port_warning(self, workspace, product, docker):
        runner = CliRunner(mix_stderr=False)
        result = runner.invoke(mod.product_locust, [])

        assert result.exit_code == 0, result.output + result.stderr
        assert (
            "Locust is running, but test_app/docker/docker-compose.dev.yml does not "
            "publish port 8089"
        ) in result.output

    def test_failed_preflight_is_reported(self, workspace, product, docker):
        """The bootstrap fails at import: nothing is started and the reason is shown."""
        docker.preflight = (
            1,
            "",
            "ValueError: No Locust user classes found.",
        )
        runner = CliRunner(mix_stderr=False)
        result = runner.invoke(mod.product_locust, [])

        assert result.exit_code == 1
        assert "Locust could not load the locustfiles" in result.stderr
        assert "ValueError: No Locust user classes found." in result.stderr
        assert "Locust is running" not in result.output
        assert docker.starts() == []

    def test_process_gone_after_start_prints_the_log(self, workspace, product, docker):
        """Locust died right after the detached start, for example on a busy port."""
        docker.pgrep = [1, 1]
        docker.tail = "OSError: [Errno 98] Address already in use"
        runner = CliRunner(mix_stderr=False)
        result = runner.invoke(mod.product_locust, [])

        assert result.exit_code == 1
        assert "Locust exited right after it started" in result.stderr
        assert "Address already in use" in result.stderr
        assert "Locust is running" not in result.output
        tails = [c for c in docker.calls if "tail" in c]
        assert tails and tails[-1][-1] == "/tmp/locust.log"


class TestLocustHostPort:
    """The URL printed at the end names the host port the compose publishes."""

    def _write_compose(self, tmp_path, ports, name="docker-compose.dev.yml"):
        docker = tmp_path / "docker"
        docker.mkdir(exist_ok=True)
        lines = ["services:", "  web:", "    ports:"] + [
            f'      - "{p}"' for p in ports
        ]
        (docker / name).write_text("\n".join(lines) + "\n")
        return tmp_path

    def test_reads_the_mapping_to_8089(self, tmp_path):
        product_dir = self._write_compose(tmp_path, ["5591:5000", "8680:8089"])
        assert mod._locust_host_port(str(product_dir)) == 8680

    def test_bind_host_prefix_is_ignored(self, tmp_path):
        product_dir = self._write_compose(tmp_path, ["127.0.0.1:8123:8089"])
        assert mod._locust_host_port(str(product_dir)) == 8123

    def test_none_when_nothing_publishes_8089(self, tmp_path):
        product_dir = self._write_compose(tmp_path, ["5591:5000"])
        assert mod._locust_host_port(str(product_dir)) is None

    def test_none_without_a_compose_file(self, tmp_path):
        assert mod._locust_host_port(str(tmp_path)) is None

    def test_long_syntax_mapping(self, tmp_path):
        docker = tmp_path / "docker"
        docker.mkdir()
        (docker / "docker-compose.dev.yml").write_text(
            "services:\n  web:\n    ports:\n      - target: 8089\n        published: 8777\n"
        )
        assert mod._locust_host_port(str(tmp_path)) == 8777
