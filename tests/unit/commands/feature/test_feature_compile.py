"""
Tests for feature_compile command helpers.

Focus: _is_product_container() and the container/direct branching in
_compile_in_container(). Full integration (docker exec) is not testable
in unit tests — those paths require a running container.
"""

import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

import splent_cli
from splent_cli.commands.feature.feature_compile import (
    _feature_ref,
    _is_product_container,
    _compile_in_container,
    feature_compile,
)


# ---------------------------------------------------------------------------
# _is_product_container
# ---------------------------------------------------------------------------


class TestIsInsideContainer:
    def test_returns_true_in_product_container(self, monkeypatch):
        monkeypatch.delenv("SPLENT_CONTAINER", raising=False)
        with patch(
            "splent_cli.commands.feature.feature_compile.os.path.exists",
            return_value=True,
        ):
            assert _is_product_container() is True

    def test_returns_false_in_cli_container(self, monkeypatch):
        monkeypatch.setenv("SPLENT_CONTAINER", "cli")
        with patch(
            "splent_cli.commands.feature.feature_compile.os.path.exists",
            return_value=True,
        ):
            assert _is_product_container() is False

    def test_returns_false_when_not_in_docker(self, monkeypatch):
        monkeypatch.delenv("SPLENT_CONTAINER", raising=False)
        with patch(
            "splent_cli.commands.feature.feature_compile.os.path.exists",
            return_value=False,
        ):
            assert _is_product_container() is False


# ---------------------------------------------------------------------------
# _compile_in_container — direct mode (no container_id)
# ---------------------------------------------------------------------------


class TestCompileInContainerDirect:
    """When container_id is None the command runs webpack directly."""

    def _call(self, watch=False, production=False, extra_patch=None):
        with (
            patch(
                "splent_cli.commands.feature.feature_compile.os.path.exists",
                return_value=True,
            ),
            patch("subprocess.run") as mock_run,
            patch("subprocess.Popen") as mock_popen,
        ):
            _compile_in_container(
                container_id=None,
                feature="splent_io/splent_feature_auth",
                watch=watch,
                production=production,
                workspace="/workspace",
                product="my_app",
            )
            return mock_run, mock_popen

    def test_uses_bash_directly_not_docker_exec(self):
        mock_run, _ = self._call()
        cmd = mock_run.call_args[0][0]
        assert "docker" not in cmd
        assert cmd[0] == "bash"

    def test_watch_mode_uses_popen(self):
        _, mock_popen = self._call(watch=True)
        mock_popen.assert_called_once()
        cmd = mock_popen.call_args[0][0]
        assert "docker" not in cmd

    def test_webpack_watch_flag_added_in_dev_mode(self):
        _, mock_popen = self._call(watch=True, production=False)
        cmd = mock_popen.call_args[0][0]
        shell_cmd = cmd[2]
        assert "--watch" in shell_cmd

    def test_a_watcher_stops_the_one_before(self):
        _, mock_popen = self._call(watch=True, production=False)
        shell_cmd = mock_popen.call_args[0][0][2]
        assert "setsid" in shell_cmd
        assert 'kill -TERM -- "-$old"' in shell_cmd

    def test_webpack_watch_flag_not_added_in_production(self):
        _, mock_popen = self._call(watch=True, production=True)
        cmd = mock_popen.call_args[0][0]
        shell_cmd = cmd[2]
        assert "--watch" not in shell_cmd


# ---------------------------------------------------------------------------
# _compile_in_container — docker exec mode (container_id present)
# ---------------------------------------------------------------------------


class TestCompileInContainerViaDocker:
    def test_uses_docker_exec_when_container_id_given(self):
        with (
            patch(
                "splent_cli.commands.feature.feature_compile.os.path.exists",
                return_value=True,
            ),
            patch("subprocess.run") as mock_run,
        ):
            _compile_in_container(
                container_id="abc123",
                feature="splent_io/splent_feature_auth",
                watch=False,
                production=False,
                workspace="/workspace",
                product="my_app",
            )
        cmd = mock_run.call_args[0][0]
        assert cmd[0] == "docker"
        assert "exec" in cmd
        assert "abc123" in cmd

    def test_skips_when_no_webpack_config(self):
        with (
            patch(
                "splent_cli.commands.feature.feature_compile.os.path.exists",
                return_value=False,
            ),
            patch("subprocess.run") as mock_run,
        ):
            _compile_in_container(
                container_id="abc123",
                feature="splent_io/splent_feature_auth",
                watch=False,
                production=False,
                workspace="/workspace",
                product="my_app",
            )
        mock_run.assert_not_called()


# ---------------------------------------------------------------------------
# A webpack failure is a failed command (P08-10)
# ---------------------------------------------------------------------------
# The production Dockerfile runs `splent feature:compile && ...`; exiting 0
# after a webpack error let product:build and product:release ship an image
# without the feature's bundles.

_FC = "splent_cli.commands.feature.feature_compile"


def _direct(
    returncode, feature="splent_io/splent_feature_auth", release_build=False, seen=None
):
    def _run(cmd, *args, **kwargs):
        if seen is not None:
            seen.append(cmd)
        return MagicMock(returncode=returncode, stdout="", stderr="")

    with (
        patch(f"{_FC}.os.path.exists", return_value=True),
        patch("splent_cli.utils.proc.subprocess.run", side_effect=_run),
    ):
        return _compile_in_container(
            container_id=None,
            feature=feature,
            watch=False,
            production=True,
            workspace="/workspace",
            product="my_app",
            release_build=release_build,
        )


class TestCompileReportsTheOutcome:
    def test_a_webpack_failure_returns_false(self):
        assert _direct(2) is False

    def test_a_successful_compile_returns_true(self):
        assert _direct(0) is True

    def test_a_pinned_feature_is_skipped_not_failed(self):
        assert _direct(2, "splent_io/splent_feature_auth@v1.0.0") is True

    def test_a_feature_without_webpack_is_skipped_not_failed(self):
        with patch(f"{_FC}.os.path.exists", return_value=False):
            assert (
                _compile_in_container(
                    container_id=None,
                    feature="splent_io/splent_feature_auth",
                    watch=False,
                    production=True,
                    workspace="/workspace",
                    product="my_app",
                )
                is True
            )


class TestReleaseBuild:
    """feature:compile --release, the build feature:release ships: webpack
    empties assets/dist first, and a feature it would skip is a failure, so
    the release never goes on with whatever bundle was there."""

    def test_webpack_empties_the_output_directory_first(self):
        seen = []

        assert _direct(0, release_build=True, seen=seen) is True

        shell_cmd = seen[0][2]
        assert "--output-clean" in shell_cmd
        assert "--mode production" in shell_cmd

    def test_a_plain_build_leaves_the_output_directory_as_it_is(self):
        seen = []

        _direct(0, seen=seen)

        assert "--output-clean" not in seen[0][2]

    def test_a_pinned_feature_is_a_failure(self):
        assert (
            _direct(0, "splent_io/splent_feature_auth@v1.0.0", release_build=True)
            is False
        )

    def test_a_feature_without_webpack_is_a_failure(self, capsys):
        with patch(f"{_FC}.os.path.exists", return_value=False):
            assert (
                _compile_in_container(
                    container_id=None,
                    feature="splent_io/splent_feature_auth",
                    watch=False,
                    production=True,
                    workspace="/workspace",
                    product="my_app",
                    release_build=True,
                )
                is False
            )
        assert "no bundle to build" in capsys.readouterr().out

    def test_it_cannot_watch(self):
        result = CliRunner(mix_stderr=False).invoke(
            feature_compile, ["splent_feature_auth", "--release", "--watch"]
        )

        assert result.exit_code == 2
        assert "--watch" in result.stderr


class TestTheFeatureArgument:
    """feature:release runs feature:compile <namespace>/<feature> --release,
    and the prefix went on the whole ref: no webpack config was found in
    splent_feature_splent_io/splent_feature_dataset."""

    @pytest.mark.parametrize(
        "typed, ref",
        [
            ("dataset", "splent_feature_dataset"),
            ("splent_feature_dataset", "splent_feature_dataset"),
            ("splent_io/splent_feature_dataset", "splent_io/splent_feature_dataset"),
            ("splent-io/dataset", "splent-io/splent_feature_dataset"),
        ],
    )
    def test_the_prefix_goes_on_the_features_name(self, typed, ref):
        assert _feature_ref(typed) == ref

    def test_a_namespaced_ref_builds_the_working_copy(self, monkeypatch, workspace):
        """As the release passes it, the bundle of the copy at the workspace
        root is built."""
        monkeypatch.setenv("SPLENT_CONTAINER", "product")
        monkeypatch.setenv("SPLENT_APP", "my_app")
        name = "splent_feature_dataset"
        config = workspace / name / "src" / "splent_io" / name / "assets" / "js"
        config.mkdir(parents=True)
        (config / "webpack.config.js").write_text("module.exports = {};\n")
        seen = []

        def _run(cmd, *args, **kwargs):
            seen.append(cmd)
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch("splent_cli.utils.proc.subprocess.run", side_effect=_run):
            result = CliRunner(mix_stderr=False).invoke(
                feature_compile, [f"splent_io/{name}", "--release"]
            )

        assert result.exit_code == 0, result.output + result.stderr
        shell_cmd = seen[0][2]
        assert f"--config {config / 'webpack.config.js'}" in shell_cmd
        assert "--output-clean" in shell_cmd


class TestCompileCommandExitCode:
    FEATURES = ["splent_io/splent_feature_auth", "splent_io/splent_feature_notes"]

    def _invoke(self, monkeypatch, outcomes, *args):
        monkeypatch.setenv("SPLENT_CONTAINER", "product")
        monkeypatch.setenv("SPLENT_APP", "my_app")
        monkeypatch.delenv("FLASK_ENV", raising=False)
        calls = []

        def _fake(
            container_id,
            feature,
            watch,
            production,
            workspace,
            product,
            container_workspace=None,
            release_build=False,
        ):
            calls.append((feature, production, release_build))
            return outcomes[feature]

        with (
            patch(f"{_FC}.get_features_from_pyproject", return_value=self.FEATURES),
            patch(f"{_FC}._compile_in_container", side_effect=_fake),
        ):
            result = CliRunner(mix_stderr=False).invoke(feature_compile, list(args))
        return result, calls

    def test_a_failure_exits_nonzero_after_compiling_the_rest(
        self, monkeypatch, workspace
    ):
        outcomes = {self.FEATURES[0]: False, self.FEATURES[1]: True}

        result, calls = self._invoke(monkeypatch, outcomes, "--prod")

        assert result.exit_code == 1
        # The second feature was still compiled: one report covers them all.
        assert [f for f, _, _ in calls] == self.FEATURES
        assert "splent_feature_auth" in result.stderr
        assert "Traceback" not in result.stderr

    def test_all_compiled_exits_zero(self, monkeypatch, workspace):
        outcomes = dict.fromkeys(self.FEATURES, True)

        result, calls = self._invoke(monkeypatch, outcomes, "--prod")

        assert result.exit_code == 0, result.output
        assert all(production for _, production, _ in calls)

    def test_release_builds_in_production_mode_in_the_development_container(
        self, monkeypatch, workspace
    ):
        """--prod would look for the production stack, which is not up while
        a feature is released from development."""
        monkeypatch.delenv("SPLENT_ENV", raising=False)
        envs = []
        monkeypatch.setattr(
            "splent_cli.commands.feature.feature_compile.webpack_container",
            lambda product, env, ws: envs.append(env) or (None, ws),
        )
        outcomes = dict.fromkeys(self.FEATURES, True)

        result, calls = self._invoke(monkeypatch, outcomes, "--release")

        assert result.exit_code == 0, result.output
        assert envs == ["dev"]
        assert all(production and release for _, production, release in calls)


class TestProductionImageCompile:
    def test_the_prod_dockerfile_verifies_the_bundles_and_compiles_none(self):
        """A feature brings its bundle in its wheel (SD-01): the image checks
        each installed one against docker/frontend.lock.json and builds only
        the product's own frontend, when it has a build script."""
        dockerfile = (
            Path(splent_cli.__file__).parent
            / "templates"
            / "product"
            / "product_Dockerfile.prod.j2"
        ).read_text()

        assert "RUN splent feature:compile --verify" in dockerfile
        assert "feature:compile --prod" not in dockerfile
        assert '"$(npm pkg get scripts.build)" != "{}"' in dockerfile
        assert "npm ci --ignore-scripts" in dockerfile


# ---------------------------------------------------------------------------
# One watcher per bundle, run for real
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="needs /proc")
def test_starting_a_watcher_again_ends_the_whole_group_before(tmp_path):
    """Every product start compiled with --watch again and left the watcher
    before running: npm, its shell and webpack's node, a generation each."""
    import signal
    import subprocess
    import time

    from splent_cli.commands.feature.feature_compile import _one_watcher

    config = str(tmp_path / "webpack.config.js")
    # A stand-in for npm exec webpack: a leader whose command line names
    # webpack, with a child of its own, like npm and node.
    line = _one_watcher(config, str(tmp_path), "sh -c 'sleep 300 & wait; : webpack'")

    def group_alive(pgid, settle=5.0):
        """Whether a process of the group still runs, given up to SETTLE
        seconds to die. A zombie does not count: where PID 1 reaps no
        orphans, as in a CI container, killpg still finds them."""

        def running():
            for entry in os.listdir("/proc"):
                if not entry.isdigit():
                    continue
                try:
                    with open(f"/proc/{entry}/stat") as fh:
                        fields = fh.read().rsplit(")", 1)[1].split()
                except OSError:
                    continue
                if int(fields[2]) == pgid and fields[0] != "Z":
                    return True
            return False

        deadline = time.monotonic() + settle
        while running():
            if time.monotonic() > deadline:
                return True
            time.sleep(0.05)
        return False

    def started():
        process = subprocess.Popen(["bash", "-c", line])
        for _ in range(50):
            time.sleep(0.1)
            folder = f"/tmp/splent-watch-{os.getuid()}"
            files = [f for f in os.listdir(folder)] if os.path.isdir(folder) else []
            pids = [int(open(os.path.join(folder, f)).read()) for f in files]
            if process.pid in pids:
                return process
        raise AssertionError("the watcher never wrote its pidfile")

    first = started()
    second = started()
    try:
        first.wait(timeout=5)
        assert not group_alive(first.pid)
        assert group_alive(second.pid, settle=0)
    finally:
        os.killpg(second.pid, signal.SIGTERM)
        second.wait(timeout=5)
