"""splent locust resolves a feature's locustfile from the product directory.

Features of a composed product live at
<workspace>/<product>/features/<namespace>/<feature>[@<version>], usually as
symlinks into the working copy or the cache snapshot. The command used to
glob from the workspace root, so a feature argument never matched anything.
"""

import pytest
from click.testing import CliRunner

from splent_cli.commands import locust as mod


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


class TestLocustCommand:
    @pytest.fixture
    def docker(self, monkeypatch):
        calls = []

        class Done:
            def __init__(self, returncode):
                self.returncode = returncode
                self.stdout = ""

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            # The pgrep probe says nothing is running; everything else succeeds.
            return Done(1 if "pgrep" in " ".join(cmd) else 0)

        monkeypatch.setattr(mod, "require_docker", lambda: None)
        monkeypatch.setattr(mod, "_container_running", lambda name: True)
        monkeypatch.setattr(mod, "_locust_installed", lambda name: True)
        monkeypatch.setattr(mod, "run", fake_run)
        return calls

    def test_feature_argument_narrows_discovery_to_the_product(
        self, workspace, product, docker
    ):
        _make_feature(workspace, product, "splent_feature_x@v1.0.0")
        runner = CliRunner(mix_stderr=False)
        result = runner.invoke(mod.locust, ["splent_feature_x"])

        assert result.exit_code == 0, result.output + result.stderr
        exec_cmd = docker[-1]
        env_value = next(
            a for a in exec_cmd if str(a).startswith("SPLENT_LOCUSTFILES=")
        )
        assert (
            "test_app/features/*/splent_feature_x@*/tests/load/locustfile.py"
            in env_value
        )
        assert "Locust is running" in result.output

    def test_missing_locustfile_is_a_clean_error(self, workspace, product, docker):
        runner = CliRunner(mix_stderr=False)
        result = runner.invoke(mod.locust, ["splent_feature_x"])

        assert result.exit_code == 1
        assert "No locustfile found for feature 'splent_feature_x' in test_app" in (
            result.output + result.stderr
        )
        assert not any("SPLENT_LOCUSTFILES=" in str(a) for c in docker for a in c)

    def test_no_argument_keeps_framework_discovery(self, workspace, product, docker):
        runner = CliRunner(mix_stderr=False)
        result = runner.invoke(mod.locust, [])

        assert result.exit_code == 0, result.output + result.stderr
        assert not any("SPLENT_LOCUSTFILES=" in str(a) for c in docker for a in c)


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
