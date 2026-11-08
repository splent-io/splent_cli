"""feature:create makes the new feature a git repository of its own.

A release commits the version bump, tags it and pushes both, and its
rehearsal stopped at "not a git repository of its own" for every feature
feature:create had just made. The scaffold is now the first commit on main,
made with the identity git is configured with, and never with one git
guesses from the user and host names.
"""

import subprocess

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature.feature_create import make_feature

NAME = "splent_feature_gitprobe"
_IDENTITY_VARS = (
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
    "EMAIL",
)


def _git(path, *args):
    return subprocess.run(
        ["git", *args], cwd=path, capture_output=True, text=True, check=False
    )


@pytest.fixture
def git_identity(tmp_path_factory, monkeypatch):
    """A global git config of the test's own, so the developer's is not read."""
    home = tmp_path_factory.mktemp("gitconfig")

    def use(config: str):
        path = home / "gitconfig"
        # Run as root in the CLI's container, the CLI gives the new tree to
        # the workspace's owner, and git refuses a repository someone else
        # owns unless told otherwise, as that container's own config does.
        path.write_text("[safe]\n\tdirectory = *\n" + config)
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(path))
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        for var in _IDENTITY_VARS:
            monkeypatch.delenv(var, raising=False)

    return use


def _create(*extra):
    return CliRunner(mix_stderr=False).invoke(
        make_feature, [f"splent-io/{NAME}", *extra]
    )


class TestANewFeatureIsARepository:
    def test_the_scaffold_is_the_first_commit_on_main(self, workspace, git_identity):
        git_identity("[user]\n\tname = Ada Probe\n\temail = ada@example.org\n")

        result = _create()

        feature = workspace / NAME
        assert result.exit_code == 0, result.output
        assert _git(feature, "branch", "--show-current").stdout.strip() == "main"
        log = _git(feature, "log", "--format=%an <%ae>|%s").stdout.strip().splitlines()
        assert log == [
            f"Ada Probe <ada@example.org>|feat: scaffold {NAME} with splent "
            "feature:create"
        ]
        tracked = _git(feature, "ls-files").stdout.splitlines()
        assert "pyproject.toml" in tracked
        assert f"src/splent_io/{NAME}/__init__.py" in tracked
        assert _git(feature, "status", "--porcelain").stdout.strip() == ""
        sha = _git(feature, "rev-parse", "--short", "HEAD").stdout.strip()
        assert f"a repository on main, the scaffold its first commit ({sha})" in (
            result.output
        )

    def test_without_an_identity_it_is_staged_not_committed(
        self, workspace, git_identity
    ):
        git_identity("")

        result = _create()

        feature = workspace / NAME
        assert result.exit_code == 0, result.output
        assert _git(feature, "rev-parse", "--verify", "HEAD").returncode != 0
        assert (
            "pyproject.toml" in _git(feature, "diff", "--cached", "--name-only").stdout
        )
        assert "with the scaffold staged and not committed" in result.output
        assert "git has no user.name and user.email to commit with" in result.output
        assert f"git -C {feature} commit" in result.output


class TestNoRepositoryOfItsOwn:
    def test_inside_a_repository_it_is_left_alone(self, workspace, git_identity):
        git_identity("[user]\n\tname = Ada Probe\n\temail = ada@example.org\n")
        _git(workspace, "init", "-q", "-b", "main")

        result = _create()

        assert result.exit_code == 0, result.output
        assert not (workspace / NAME / ".git").exists()
        top = _git(workspace, "rev-parse", "--show-toplevel").stdout.strip()
        assert f"inside the repository at {top}" in result.output
        assert _git(workspace, "log", "-1").returncode != 0  # nothing committed

    def test_no_git_skips_it(self, workspace, git_identity):
        git_identity("[user]\n\tname = Ada Probe\n\temail = ada@example.org\n")

        result = _create("--no-git")

        assert result.exit_code == 0, result.output
        assert not (workspace / NAME / ".git").exists()
        assert "repository" not in result.output
