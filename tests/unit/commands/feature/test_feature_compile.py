"""
Tests for feature_compile command helpers.

Focus: _is_product_container() and the container/direct branching in
_compile_in_container(). Full integration (docker exec) is not testable
in unit tests — those paths require a running container.
"""

from pathlib import Path
from unittest.mock import MagicMock, patch

from click.testing import CliRunner

import splent_cli
from splent_cli.commands.feature.feature_compile import (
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


def _direct(returncode, feature="splent_io/splent_feature_auth"):
    with (
        patch(f"{_FC}.os.path.exists", return_value=True),
        patch(
            "splent_cli.utils.proc.subprocess.run",
            return_value=MagicMock(returncode=returncode, stdout="", stderr=""),
        ),
    ):
        return _compile_in_container(
            container_id=None,
            feature=feature,
            watch=False,
            production=True,
            workspace="/workspace",
            product="my_app",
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
        ):
            calls.append((feature, production))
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
        assert [f for f, _ in calls] == self.FEATURES
        assert "splent_feature_auth" in result.stderr
        assert "Traceback" not in result.stderr

    def test_all_compiled_exits_zero(self, monkeypatch, workspace):
        outcomes = dict.fromkeys(self.FEATURES, True)

        result, calls = self._invoke(monkeypatch, outcomes, "--prod")

        assert result.exit_code == 0, result.output
        assert all(production for _, production in calls)


class TestProductionImageCompile:
    def test_the_prod_dockerfile_compiles_in_production_mode(self):
        dockerfile = (
            Path(splent_cli.__file__).parent
            / "templates"
            / "product"
            / "product_Dockerfile.prod.j2"
        ).read_text()

        assert "splent feature:compile --prod" in dockerfile
