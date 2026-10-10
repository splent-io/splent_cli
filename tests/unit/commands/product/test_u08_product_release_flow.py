"""product:release as a command, not only its helpers.

* the editable-feature guard runs before anything reads credentials or
  the forge
* --no-docker drops the docker channel, warns, and the resume hint it
  leaves keeps the image withheld
* the Docker hook only builds when the docker channel is on
* --product names the product that is tested, published and resumed,
  whatever product is selected
"""

from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.product import product_release as mod
from splent_cli.commands.product.product_release import product_release
from splent_cli.services import release, release_gate


def _product(ws, name, features):
    product = ws / name
    product.mkdir()
    (product / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\nversion = "1.0.0"\n\n[tool.splent]\n'
        "features = [" + ", ".join(f'"{f}"' for f in features) + "]\n"
    )
    return product


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "my_app")
    monkeypatch.setenv("DOCKERHUB_USERNAME", "me")
    _product(tmp_path, "my_app", ["splent-io/splent_feature_auth@v1.0.0"])
    _product(tmp_path, "other_app", ["splent-io/splent_feature_auth@v1.0.0"])
    _product(tmp_path, "editable_app", ["splent-io/splent_feature_auth"])
    # The hook is called after the command returns, so the stand-in for the
    # image build has to outlive the invocation.
    monkeypatch.setattr(mod, "release_docker_image", MagicMock())
    # Validation, PyPI and git are the guard's own tests' business.
    monkeypatch.setattr(mod, "_guard_deployable", MagicMock())
    monkeypatch.setattr(mod, "write_release_artifacts", MagicMock())
    return tmp_path


def _invoke(args, *, input_text=""):
    with (
        patch.object(release, "get_repo_from_path", return_value="org/my_app") as repo,
        patch.object(release, "validate_release_env") as creds,
        patch.object(release, "run_release_pipeline") as pipeline,
        patch.object(release, "semver_wizard", return_value="1.0.1") as wizard,
    ):
        result = CliRunner(mix_stderr=False).invoke(
            product_release, args, input=input_text
        )
    return result, {
        "repo": repo,
        "creds": creds,
        "pipeline": pipeline,
        "wizard": wizard,
        "docker": mod.release_docker_image,
    }


class TestGuardOrder:
    def test_editable_feature_refused_before_credentials(self, ws):
        result, mocks = _invoke(["1.0.1", "--product", "editable_app"])

        assert result.exit_code == 1
        assert "features are editable" in result.output
        mocks["repo"].assert_not_called()
        mocks["creds"].assert_not_called()
        mocks["pipeline"].assert_not_called()


class TestDeployableGuard:
    def test_a_product_that_would_not_deploy_is_refused_before_credentials(
        self, ws, monkeypatch
    ):
        monkeypatch.setattr(
            mod, "_guard_deployable", MagicMock(side_effect=SystemExit(1))
        )

        result, mocks = _invoke(["1.0.1"])

        assert result.exit_code == 1
        mocks["creds"].assert_not_called()
        mocks["pipeline"].assert_not_called()

    def test_the_release_commit_carries_the_deploy_bundle(self, ws, monkeypatch):
        written = MagicMock()
        monkeypatch.setattr(mod, "write_release_artifacts", written)

        result, mocks = _invoke(["1.0.1"])

        assert result.exit_code == 0, result.output
        hook = mocks["pipeline"].call_args.kwargs["pre_commit_hook"]
        hook(str(ws / "my_app"), "1.0.1")
        written.assert_called_once()
        assert written.call_args.args[1:] == ("my_app", str(ws / "my_app"))


class TestDockerChannel:
    def test_no_docker_drops_the_docker_channel(self, ws):
        result, mocks = _invoke(["1.0.1", "--no-docker"])

        assert result.exit_code == 0, result.output
        assert "no Docker image will be published" in result.output
        kwargs = mocks["pipeline"].call_args.kwargs
        assert release_gate.DOCKER not in kwargs["channels"]
        assert kwargs["require_docker"] is False

        kwargs["post_pypi_hook"]("unused", "1.0.1")
        mocks["docker"].assert_not_called()

    def test_no_docker_resume_hint_keeps_the_image_withheld(self, ws):
        _, mocks = _invoke(["--no-docker"])
        # The pipeline appends the flags of the channels the run leaves out;
        # the wizard prints its target verbatim, so it gets the flag here.
        assert mocks["pipeline"].call_args.kwargs["resume_target"] == "product:my_app"
        assert (
            mocks["wizard"].call_args.kwargs["resume_target"]
            == "product:my_app --no-docker"
        )

    def test_the_wizard_hint_carries_every_left_out_channel(self, ws):
        """The wizard checks only this run's channels for an unfinished
        release, so its hint has to resume exactly those, --no-pypi included."""
        _, mocks = _invoke(["--no-pypi", "--no-docker"], input_text="y\n")
        assert (
            mocks["wizard"].call_args.kwargs["resume_target"]
            == "product:my_app --no-pypi --no-docker"
        )

    def test_the_wizard_hint_has_no_flags_when_every_channel_is_on(self, ws):
        _, mocks = _invoke([])
        assert mocks["wizard"].call_args.kwargs["resume_target"] == "product:my_app"

    def test_the_printed_hint_carries_no_docker_once(self, ws):
        """The real pipeline, stopped right after PyPI accepted the upload."""
        report = release_gate.GateReport(
            statuses=[
                release_gate.ChannelStatus(release_gate.FORGE, ok=True),
                release_gate.ChannelStatus(release_gate.PYPI, ok=True),
            ]
        )
        with (
            patch.object(release, "get_repo_from_path", return_value="org/my_app"),
            patch.object(release, "validate_release_env"),
            patch.object(release_gate, "run_gate", return_value=report),
            patch.object(release_gate, "render"),
            patch.object(release, "update_version"),
            patch.object(release, "commit_locally"),
            patch.object(release, "build_and_upload_pypi"),
            patch("splent_cli.commands.clear.clear_build.clean_build_artifacts"),
            patch.object(release, "push_main", side_effect=SystemExit(1)),
        ):
            result = CliRunner(mix_stderr=False).invoke(
                product_release, ["1.0.1", "--no-docker", "--skip-checks"]
            )

        assert result.exit_code == 1
        hints = [ln for ln in result.output.splitlines() if "release:resume" in ln]
        assert hints
        assert all(
            ln.strip() == "splent release:resume product:my_app --no-docker"
            for ln in hints
        ), hints

    def test_the_docker_hook_builds_when_the_channel_is_on(self, ws):
        result, mocks = _invoke(["1.0.1"])

        assert result.exit_code == 0, result.output
        kwargs = mocks["pipeline"].call_args.kwargs
        assert release_gate.DOCKER in kwargs["channels"]
        assert kwargs["require_docker"] is True
        targets = kwargs["image_targets"]
        assert [(t.registry, t.path, t.mirror) for t in targets] == [
            ("forge", "org/my_app", False)
        ]

        kwargs["post_pypi_hook"]("unused", "1.0.1")
        mocks["docker"].assert_called_once()
        assert mocks["docker"].call_args.args[:2] == ("my_app", "1.0.1")


class TestProductOverride:
    def test_product_override_reaches_the_pipeline_and_the_resume_target(self, ws):
        """SPLENT_APP is my_app; everything must be about other_app."""
        result, mocks = _invoke(["1.0.1", "--product", "other_app"])

        assert result.exit_code == 0, result.output
        call = mocks["pipeline"].call_args
        # name and path are what the pipeline lints and hands to product:test.
        assert call.args[0] == "other_app"
        assert call.args[1] == str(ws / "other_app")
        assert call.kwargs["kind"] == "product"
        assert call.kwargs["resume_target"] == "product:other_app"
        assert [t.path for t in call.kwargs["image_targets"]] == ["org/other_app"]

        call.kwargs["post_pypi_hook"]("unused", "1.0.1")
        assert mocks["docker"].call_args.args[0] == "other_app"

    def test_without_override_the_resume_target_names_the_selected_product(self, ws):
        _, mocks = _invoke(["1.0.1"])
        assert mocks["pipeline"].call_args.kwargs["resume_target"] == "product:my_app"
