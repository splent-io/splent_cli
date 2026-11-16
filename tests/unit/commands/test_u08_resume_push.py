"""release:resume puts on origin/main only the commit the tag describes.

Before, it pushed HEAD to main whenever that was a fast-forward, so the WIP
commits an operator made after a half-failed release landed on the shared
branch, and a divergence was only a warning: the tag was pushed anyway onto a
commit no remote branch contains.

These tests use real git repositories (a bare origin and a clone) so the
pushes can be read back. The channels themselves are mocked.
"""

import os
import subprocess
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.release.release_resume import release_resume
from splent_cli.services import release, release_gate


def _git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def git_env(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for var in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{var}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{var}_EMAIL", "test@example.com")


@pytest.fixture
def repo(tmp_path, monkeypatch, git_env):
    """origin/main at A, the release commit B tagged v0.2.1 locally only."""
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin))

    feature = tmp_path / "splent_feature_demo"
    (feature / "src" / "splent_io" / "splent_feature_demo").mkdir(parents=True)
    (feature / "src" / "splent_io" / "splent_feature_demo" / "__init__.py").write_text(
        ""
    )
    _git(feature, "init", "-b", "main")
    _git(feature, "remote", "add", "origin", str(origin))
    (feature / "pyproject.toml").write_text(
        '[project]\nname = "splent_feature_demo"\nversion = "0.2.0"\n'
        "[tool.splent.contract]\n"
    )
    _git(feature, "add", "-A")
    _git(feature, "commit", "-m", "A")
    _git(feature, "push", "origin", "main")

    (feature / "pyproject.toml").write_text(
        '[project]\nname = "splent_feature_demo"\nversion = "0.2.1"\n'
        "[tool.splent.contract]\n"
    )
    _git(feature, "commit", "-am", "B release")
    return {
        "origin": origin,
        "feature": feature,
        "b": _git(feature, "rev-parse", "HEAD"),
    }


def _report(*, pypi_published=True):
    """The tag is not on the forge yet; PyPI already has the version by default."""
    return release_gate.GateReport(
        statuses=[
            release_gate.ChannelStatus(
                release_gate.FORGE,
                ok=True,
                tag_exists=False,
                already_published=False,
            ),
            release_gate.ChannelStatus(
                release_gate.PYPI, ok=True, already_published=pypi_published
            ),
        ]
    )


def _invoke(args, input_text=None, *, pypi_published=True):
    with (
        patch.object(
            release, "get_repo_from_path", return_value="org/splent_feature_demo"
        ),
        patch.object(
            release_gate,
            "run_gate",
            return_value=_report(pypi_published=pypi_published),
        ),
        patch.object(release, "create_forge_release", return_value=None) as gh,
        patch.object(release, "build_and_upload_pypi") as pypi,
        patch("splent_cli.commands.clear.clear_build.clean_build_artifacts"),
        patch(
            "splent_cli.commands.feature.feature_release.create_versioned_snapshot"
        ) as snapshot,
        patch("splent_cli.services.index_refresh.request_rebuild"),
    ):
        result = CliRunner(mix_stderr=False).invoke(
            release_resume, args, input=input_text
        )
    return result, {"gh": gh, "pypi": pypi, "snapshot": snapshot}


def _remote_main(origin):
    return _git(origin, "rev-parse", "refs/heads/main")


def _remote_tags(origin):
    return _git(origin, "tag").split()


class TestOnlyTheTaggedCommitReachesMain:
    def test_resume_pushes_only_the_tagged_commit_to_main(self, repo):
        feature = repo["feature"]
        _git(feature, "tag", "-a", "v0.2.1", "-m", "Release v0.2.1")
        # The operator went on working after the half-failed release.
        _git(feature, "checkout", "-b", "wip")
        (feature / "wip.txt").write_text("not meant for main\n")
        _git(feature, "add", "-A")
        _git(feature, "commit", "-m", "WIP C not meant for main")

        result, mocks = _invoke(["splent_feature_demo", "--yes"])

        assert result.exit_code == 0, result.output
        assert _remote_main(repo["origin"]) == repo["b"]
        assert "v0.2.1" in _remote_tags(repo["origin"])
        mocks["gh"].assert_called_once()

    def test_the_main_push_is_listed_before_the_confirmation(self, repo):
        feature = repo["feature"]
        _git(feature, "tag", "-a", "v0.2.1", "-m", "Release v0.2.1")

        result, _ = _invoke(["splent_feature_demo"], input_text="n\n")

        missing = result.output.split("Missing", 1)[1]
        assert f"push {repo['b'][:12]} to origin/main" in missing
        # Declining published nothing.
        assert _remote_main(repo["origin"]) != repo["b"]
        assert _remote_tags(repo["origin"]) == []

    def test_main_already_holding_the_tag_is_left_alone(self, repo):
        feature = repo["feature"]
        _git(feature, "tag", "-a", "v0.2.1", "-m", "Release v0.2.1")
        _git(feature, "push", "origin", "main")

        result, _ = _invoke(["splent_feature_demo", "--yes"])

        assert result.exit_code == 0, result.output
        assert "to origin/main" not in result.output
        assert "v0.2.1" in _remote_tags(repo["origin"])

    def test_without_a_tag_the_tag_and_main_both_take_head(self, repo):
        """The tag will be created at HEAD, so pushing HEAD is consistent."""
        result, _ = _invoke(["splent_feature_demo", "--yes"])

        assert result.exit_code == 0, result.output
        assert _remote_main(repo["origin"]) == repo["b"]
        assert "v0.2.1" in _remote_tags(repo["origin"])
        assert _git(repo["origin"], "rev-list", "-n", "1", "v0.2.1") == repo["b"]


class TestDivergedMainStopsTheForgeHalf:
    @pytest.fixture
    def diverged(self, repo, tmp_path_factory):
        """Someone else pushed to main after the release commit was made,
        from a clone of their own, outside this workspace."""
        other = tmp_path_factory.mktemp("someone_else") / "other"
        _git(repo["origin"], "clone", str(repo["origin"]), str(other))
        (other / "other.txt").write_text("x\n")
        _git(other, "add", "-A")
        _git(other, "commit", "-m", "X from someone else")
        _git(other, "push", "origin", "main")
        return _git(other, "rev-parse", "HEAD")

    def test_resume_does_not_push_tag_on_diverged_main(self, repo, diverged):
        _git(repo["feature"], "tag", "-a", "v0.2.1", "-m", "Release v0.2.1")

        result, mocks = _invoke(["splent_feature_demo", "--yes"])

        assert result.exit_code == 1
        assert _remote_main(repo["origin"]) == diverged
        assert _remote_tags(repo["origin"]) == []
        mocks["gh"].assert_not_called()
        mocks["snapshot"].assert_not_called()
        assert "diverged" in result.output
        # Nothing is offered or attempted on main, and forge is reported once.
        assert "to origin/main" not in result.output
        assert "could not push" not in result.output
        assert "still incomplete on forge." in result.output

    def test_no_tag_is_created_on_a_diverged_head(self, repo, diverged):
        result, mocks = _invoke(["splent_feature_demo", "--yes"])

        assert result.exit_code == 1
        assert _remote_tags(repo["origin"]) == []
        assert _git(repo["feature"], "tag") == ""
        mocks["gh"].assert_not_called()
        assert "to origin/main" not in result.output
        assert "still incomplete on forge." in result.output

    def test_no_package_is_built_from_a_head_that_will_not_be_tagged(
        self, repo, diverged
    ):
        """No local tag, PyPI pending: once main is reconciled the tag lands on
        another commit, so an upload from HEAD now would never match it."""
        result, mocks = _invoke(["splent_feature_demo", "--yes"], pypi_published=False)

        assert result.exit_code == 1
        mocks["pypi"].assert_not_called()
        mocks["gh"].assert_not_called()
        assert _git(repo["feature"], "tag") == ""
        assert _remote_tags(repo["origin"]) == []
        assert "still incomplete on forge, pypi." in result.output

    def test_a_local_tag_still_uploads_from_the_tag(self, repo, diverged):
        """With the tag fixed, the package is the tag's whatever main does."""
        _git(repo["feature"], "tag", "-a", "v0.2.1", "-m", "Release v0.2.1")

        result, mocks = _invoke(["splent_feature_demo", "--yes"], pypi_published=False)

        assert result.exit_code == 1
        mocks["pypi"].assert_called_once()
        assert _remote_tags(repo["origin"]) == []
        assert "still incomplete on forge." in result.output


class TestRefusedMainPush:
    def test_a_refused_main_push_leaves_the_tag_unpushed(self, repo):
        hook = repo["origin"] / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\necho 'main is protected' >&2\nexit 1\n")
        hook.chmod(0o755)
        _git(repo["feature"], "tag", "-a", "v0.2.1", "-m", "Release v0.2.1")

        result, mocks = _invoke(["splent_feature_demo", "--yes"])

        assert result.exit_code == 1
        assert _remote_tags(repo["origin"]) == []
        mocks["gh"].assert_not_called()
        mocks["snapshot"].assert_not_called()
        assert "could not push" in result.output
        assert "still incomplete on forge" in result.output


class TestGitNeverWaitsForAnswer:
    """The main push sits between the quota wait and the irreversible upload,
    so it must not hang on a prompt or a dead remote, and git's errors must
    not be translated."""

    def _spy(self, monkeypatch, *, fail_on=None):
        real_run = subprocess.run
        calls = []

        def run(cmd, *args, **kwargs):
            if isinstance(cmd, list) and cmd[:2] in (
                ["git", "push"],
                ["git", "fetch"],
            ):
                calls.append((cmd, kwargs))
                if fail_on and fail_on(cmd):
                    raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))
            return real_run(cmd, *args, **kwargs)

        monkeypatch.setattr(
            "splent_cli.commands.release.release_resume.subprocess.run", run
        )
        return calls

    def test_network_git_calls_are_non_interactive_and_bounded(self, repo, monkeypatch):
        _git(repo["feature"], "tag", "-a", "v0.2.1", "-m", "Release v0.2.1")
        calls = self._spy(monkeypatch)

        result, _ = _invoke(["splent_feature_demo", "--yes"])

        assert result.exit_code == 0, result.output
        seen = {tuple(cmd[:3]) for cmd, _ in calls}
        assert ("git", "fetch", "origin") in seen
        assert ("git", "push", "origin") in seen
        # fetch, push of main, push of the tag
        assert len(calls) == 3
        for _cmd, kwargs in calls:
            assert kwargs["timeout"] == release.GIT_NETWORK_TIMEOUT
            assert kwargs["env"]["GIT_TERMINAL_PROMPT"] == "0"
            assert kwargs["env"]["LC_ALL"] == "C"

    def test_a_main_push_that_times_out_leaves_the_tag_unpushed(
        self, repo, monkeypatch
    ):
        _git(repo["feature"], "tag", "-a", "v0.2.1", "-m", "Release v0.2.1")
        self._spy(
            monkeypatch,
            fail_on=lambda cmd: cmd[:2] == ["git", "push"]
            and cmd[-1].endswith(":refs/heads/main"),
        )

        result, mocks = _invoke(["splent_feature_demo", "--yes"])

        assert result.exit_code == 1
        assert _remote_tags(repo["origin"]) == []
        mocks["gh"].assert_not_called()
        mocks["snapshot"].assert_not_called()
        assert "did not answer within" in result.output
        assert "still incomplete on forge." in result.output

    def test_a_fetch_that_times_out_publishes_nothing_on_the_forge(
        self, repo, monkeypatch
    ):
        _git(repo["feature"], "tag", "-a", "v0.2.1", "-m", "Release v0.2.1")
        self._spy(monkeypatch, fail_on=lambda cmd: cmd[:2] == ["git", "fetch"])

        result, mocks = _invoke(["splent_feature_demo", "--yes"])

        assert result.exit_code == 1
        assert _remote_tags(repo["origin"]) == []
        assert _remote_main(repo["origin"]) != repo["b"]
        mocks["gh"].assert_not_called()
        assert "did not answer 'git fetch'" in result.output


class TestRefusedMainPushBuildsNothingFromHead:
    """With no local tag the tag was to be created at HEAD. When main refuses
    HEAD, no tag exists anywhere and the next resume tags wherever HEAD ends
    up, so neither the package nor the image may come from HEAD now."""

    @pytest.fixture
    def product(self, tmp_path, monkeypatch, git_env):
        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        monkeypatch.setenv("SPLENT_APP", "my_app")
        monkeypatch.setenv("DOCKERHUB_USERNAME", "me")
        origin = tmp_path / "origin.git"
        _git(tmp_path, "init", "--bare", "-b", "main", str(origin))
        app = tmp_path / "my_app"
        app.mkdir()
        _git(app, "init", "-b", "main")
        _git(app, "remote", "add", "origin", str(origin))
        (app / "pyproject.toml").write_text(
            '[project]\nname = "my_app"\nversion = "1.0.0"\n\n'
            "[tool.splent]\nfeatures = []\n"
        )
        _git(app, "add", "-A")
        _git(app, "commit", "-m", "A")
        _git(app, "push", "origin", "main")
        (app / "pyproject.toml").write_text(
            '[project]\nname = "my_app"\nversion = "1.0.1"\n\n'
            "[tool.splent]\nfeatures = []\n"
        )
        _git(app, "commit", "-am", "B release")
        hook = origin / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\necho 'main is protected' >&2\nexit 1\n")
        hook.chmod(0o755)
        return {"origin": origin, "app": app}

    def _invoke(self):
        report = release_gate.GateReport(
            statuses=[
                release_gate.ChannelStatus(
                    release_gate.FORGE,
                    ok=True,
                    tag_exists=False,
                    already_published=False,
                ),
                release_gate.ChannelStatus(
                    release_gate.PYPI, ok=True, already_published=False
                ),
                release_gate.ChannelStatus(
                    release_gate.DOCKER, ok=True, already_published=False
                ),
            ]
        )
        with (
            patch.object(release, "get_repo_from_path", return_value="org/my_app"),
            patch.object(release_gate, "run_gate", return_value=report),
            patch.object(release, "create_forge_release", return_value=None) as gh,
            patch.object(release, "build_and_upload_pypi") as pypi,
            patch("splent_cli.commands.clear.clear_build.clean_build_artifacts"),
            patch(
                "splent_cli.commands.product.product_release.release_docker_image"
            ) as docker,
            patch("splent_cli.services.index_refresh.request_rebuild"),
        ):
            result = CliRunner(mix_stderr=False).invoke(
                release_resume, ["product:my_app", "--yes"]
            )
        return result, {"gh": gh, "pypi": pypi, "docker": docker}

    def test_neither_the_image_nor_the_package_is_built(self, product):
        result, mocks = self._invoke()

        assert result.exit_code == 1
        mocks["docker"].assert_not_called()
        mocks["pypi"].assert_not_called()
        mocks["gh"].assert_not_called()
        assert _remote_tags(product["origin"]) == []
        assert _git(product["app"], "tag") == ""
        assert "still incomplete on forge, pypi, docker." in result.output
        assert "there is no v1.0.1 to build it from" in result.output

    def test_the_forge_status_says_what_to_do_next(self, product):
        result, _ = self._invoke()

        assert "could not push" in result.output
        assert (
            "Fix the push to origin/main, then run "
            "'splent release:resume product:my_app' again." in result.output
        )

    def test_a_local_tag_still_uploads_from_the_tag(self, product):
        """With the tag fixed here, the package is the tag's whatever main does."""
        _git(product["app"], "tag", "-a", "v1.0.1", "-m", "Release v1.0.1")

        result, mocks = self._invoke()

        assert result.exit_code == 1
        mocks["pypi"].assert_called_once()
        assert _remote_tags(product["origin"]) == []
        assert "still incomplete on forge." in result.output
