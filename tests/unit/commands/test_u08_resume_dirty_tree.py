"""release:resume never publishes artifacts that differ from the tag.

The PyPI package was built from the working tree whenever HEAD was at the
tag, uncommitted edits included, and the Docker image was always built from
the live workspace, wherever HEAD was. Both are permanent once pushed.

  * a dirty tree is refused whenever the package would be built from it
  * the image is built only when HEAD is at the tag and the tree is clean.
    It cannot come from a worktree of the tag, because the image context is
    the whole workspace, so otherwise the docker channel is reported stuck
"""

from unittest.mock import patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.release.release_resume import release_resume
from splent_cli.services import release, release_gate


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "my_app")
    monkeypatch.setenv("DOCKERHUB_USERNAME", "me")
    product = tmp_path / "my_app"
    product.mkdir()
    (product / "pyproject.toml").write_text(
        '[project]\nname = "my_app"\nversion = "1.0.0"\n\n'
        "[tool.splent]\nfeatures = []\n"
    )
    return tmp_path


def _report(*, pypi_published=True, docker_published=True, release_exists=True):
    return release_gate.GateReport(
        statuses=[
            release_gate.ChannelStatus(
                release_gate.FORGE,
                ok=True,
                tag_exists=True,
                already_published=release_exists,
            ),
            release_gate.ChannelStatus(
                release_gate.PYPI, ok=True, already_published=pypi_published
            ),
            release_gate.ChannelStatus(
                release_gate.DOCKER, ok=True, already_published=docker_published
            ),
        ]
    )


def _invoke(report, *, clean, at_tag, tag=True, args=("product", "--yes")):
    with (
        patch.object(release, "get_repo_from_path", return_value="org/my_app"),
        patch.object(release, "local_tag_exists", return_value=tag),
        patch.object(release, "git_is_clean", return_value=clean),
        patch.object(release, "head_is_at_tag", return_value=at_tag),
        patch.object(release_gate, "run_gate", return_value=report),
        patch.object(release, "create_github_release", return_value=None) as gh,
        patch.object(release, "build_and_upload_pypi") as pypi,
        patch("splent_cli.commands.clear.clear_build.clean_build_artifacts"),
        patch(
            "splent_cli.commands.product.product_release.release_docker_image"
        ) as docker,
        patch("splent_cli.services.index_refresh.request_rebuild"),
        patch("subprocess.run") as sub,
    ):
        sub.return_value.returncode = 0
        result = CliRunner(mix_stderr=False).invoke(release_resume, list(args))
    return result, {"gh": gh, "pypi": pypi, "docker": docker}


class TestDirtyTreeAtTheTag:
    def test_dirty_tree_with_tag_at_head_refuses_the_upload(self, ws):
        result, mocks = _invoke(_report(pypi_published=False), clean=False, at_tag=True)
        assert result.exit_code == 1
        assert "uncommitted changes" in result.output
        mocks["pypi"].assert_not_called()
        mocks["gh"].assert_not_called()

    def test_dirty_tree_with_head_past_the_tag_builds_the_package_from_the_tag(
        self, ws
    ):
        """The worktree of the tag is clean whatever this checkout holds."""
        result, mocks = _invoke(
            _report(pypi_published=False), clean=False, at_tag=False
        )
        assert result.exit_code == 0, result.output
        mocks["pypi"].assert_called_once()

    def test_dirty_tree_is_fine_when_nothing_is_built(self, ws):
        """Only the forge release is missing, no artifact comes from the tree."""
        result, mocks = _invoke(_report(release_exists=False), clean=False, at_tag=True)
        assert result.exit_code == 0, result.output
        mocks["gh"].assert_called_once()


class TestDockerImageMatchesTheTag:
    def test_resume_refuses_docker_when_head_is_past_the_tag(self, ws):
        result, mocks = _invoke(
            _report(docker_published=False, release_exists=False),
            clean=True,
            at_tag=False,
        )
        assert result.exit_code == 1
        mocks["docker"].assert_not_called()
        # The other channels still run.
        mocks["gh"].assert_called_once()
        assert "still incomplete on docker" in result.output
        assert "HEAD is not at v1.0.0" in result.output
        assert "build and push the Docker image" not in result.output

    def test_resume_refuses_docker_on_a_dirty_tree(self, ws):
        result, mocks = _invoke(
            _report(docker_published=False), clean=False, at_tag=True
        )
        assert result.exit_code == 1
        mocks["docker"].assert_not_called()
        assert "still incomplete on docker" in result.output
        assert "uncommitted changes" in result.output

    def test_head_at_the_tag_and_a_clean_tree_build_the_image(self, ws):
        result, mocks = _invoke(
            _report(docker_published=False), clean=True, at_tag=True
        )
        assert result.exit_code == 0, result.output
        mocks["docker"].assert_called_once()

    def test_a_tag_still_to_be_created_at_head_builds_the_image(self, ws):
        """No local tag yet: it will be created at HEAD of this clean tree."""
        report = _report(docker_published=False)
        report.forge.tag_exists = False
        report.forge.already_published = False
        result, mocks = _invoke(report, clean=True, at_tag=False, tag=False)
        assert result.exit_code == 0, result.output
        mocks["docker"].assert_called_once()


class TestTagOnlyOnTheForge:
    """The forge has the tag and this checkout does not (a release made from
    another clone, tags never fetched). Nothing here creates a tag at HEAD,
    so whatever HEAD holds could not be what the tag says."""

    def _report(self):
        report = _report(
            pypi_published=False, docker_published=False, release_exists=False
        )
        report.forge.tag_exists = True
        return report

    def test_nothing_is_built_from_head(self, ws):
        result, mocks = _invoke(self._report(), clean=True, at_tag=False, tag=False)

        assert result.exit_code == 1
        mocks["docker"].assert_not_called()
        mocks["pypi"].assert_not_called()
        assert "still incomplete on pypi, docker." in result.output
        assert "v1.0.0 is on the forge but not in this checkout" in result.output
        assert "git fetch origin tag v1.0.0" in result.output
        assert "build and upload" not in result.output
        assert "build and push the Docker image" not in result.output

    def test_the_forge_release_still_runs(self, ws):
        """The release on the forge only needs the tag the forge already has."""
        result, mocks = _invoke(self._report(), clean=True, at_tag=False, tag=False)

        mocks["gh"].assert_called_once()
        assert "create the release for v1.0.0" in result.output
