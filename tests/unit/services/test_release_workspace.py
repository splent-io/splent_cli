"""Tests for releasing what HEAD holds while the checkout is in development mode.

Real git, with the CLI's own run stubbed, since what matters is what the
temporary workspace holds and where the checkout ends up:

  * the release sees HEAD, never the checkout's editable features or anything
    else uncommitted
  * the checkout ends where a release run in it would have, development
    pyproject.toml kept, also when the release stopped halfway
  * when it cannot move, it is left exactly as it was
  * nothing of the temporary workspace stays behind
"""

import os
import subprocess
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.product.product_release import product_release
from splent_cli.commands.release.release_resume import release_resume
from splent_cli.services import release_workspace

PINNED = (
    '[project]\nname = "app"\nversion = "1.0.0"\n\n'
    '[tool.splent]\nfeatures = [\n    "org/one@v1.0.0",\n    "org/two@v2.0.0",\n]\n'
)
EDITABLE = (
    '[project]\nname = "app"\nversion = "1.0.0"\n\n'
    '[tool.splent]\nfeatures = [\n    "org/one",\n    "org/two@v2.0.0",\n]\n'
)


def _git(path, *args):
    return subprocess.run(
        ["git", *args], cwd=path, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    (tmp_path / ".splent_cache").mkdir()
    (tmp_path / "splent_spl_line").mkdir()
    (tmp_path / "splent_feature_stale").mkdir()
    product = tmp_path / "app"
    product.mkdir()
    _git(product, "init", "-q", "-b", "main")
    _git(product, "config", "user.email", "t@example.org")
    _git(product, "config", "user.name", "t")
    (product / "pyproject.toml").write_text(PINNED)
    (product / "deploy.txt").write_text("old")
    _git(product, "add", ".")
    _git(product, "commit", "-q", "-m", "first")
    (product / "pyproject.toml").write_text(EDITABLE)
    return tmp_path


def _releasing(*, code=0, commit=True, seen=None):
    """A stand-in for the CLI: resolves, then makes the release commit."""

    def run(args, env):
        if args[0] == "product:resolve":
            return 0
        temporary = env["WORKING_DIR"]
        tree = os.path.join(temporary, env["SPLENT_APP"])
        if seen is not None:
            seen.update(
                args=args,
                entries=sorted(os.listdir(temporary)),
                pyproject=open(os.path.join(tree, "pyproject.toml")).read(),
                files=sorted(os.listdir(tree)),
                temporary=temporary,
            )
        if commit:
            bumped = PINNED.replace('version = "1.0.0"', 'version = "1.0.1"')
            with open(os.path.join(tree, "pyproject.toml"), "w") as f:
                f.write(bumped)
            with open(os.path.join(tree, "deploy.txt"), "w") as f:
                f.write("new")
            _git(tree, "add", "-u")
            _git(tree, "commit", "-q", "-m", "release")
        return code

    return patch.object(release_workspace, "_splent", side_effect=run)


def _run(workspace, argv=("product:release", "1.0.1")):
    return release_workspace.run_from_head(
        "app", str(workspace / "app"), str(workspace), list(argv)
    )


class TestDevelopmentMode:
    def test_editable_here_and_pinned_at_head(self, workspace):
        assert release_workspace.in_development_mode(str(workspace / "app"))

    def test_a_pinned_checkout_is_not(self, workspace):
        (workspace / "app" / "pyproject.toml").write_text(PINNED)
        assert not release_workspace.in_development_mode(str(workspace / "app"))

    def test_editable_at_head_too_is_for_the_guard_to_refuse(self, workspace):
        product = workspace / "app"
        _git(product, "add", "pyproject.toml")
        _git(product, "commit", "-q", "-m", "unpinned")
        assert not release_workspace.in_development_mode(str(product))


class TestFromHead:
    def test_the_release_sees_head_and_what_it_needs(self, workspace):
        (workspace / "app" / "note.txt").write_text("mine")
        (workspace / "app" / "deploy.txt").write_text("mine")
        seen = {}
        with _releasing(seen=seen):
            assert _run(workspace) == 0

        assert seen["args"] == ["product:release", "1.0.1"]
        assert seen["pyproject"] == PINNED
        assert "note.txt" not in seen["files"]
        assert seen["entries"] == [".splent_cache", "app", "splent_spl_line"]

    def test_a_line_under_another_folder_name_is_seen_too(self, workspace):
        line = workspace / "line-repo"
        line.mkdir()
        (line / "metadata.toml").write_text('[spl]\nname = "line_spl"\n')
        seen = {}
        with _releasing(seen=seen):
            assert _run(workspace) == 0

        assert "line-repo" in seen["entries"]

    def test_the_checkout_moves_forward_with_its_pyproject(self, workspace):
        with _releasing():
            assert _run(workspace) == 0

        product = workspace / "app"
        assert _git(product, "log", "-1", "--format=%s") == "release"
        text = (product / "pyproject.toml").read_text()
        assert '"org/one",' in text
        assert 'version = "1.0.1"' in text
        assert (product / "deploy.txt").read_text() == "new"
        assert _git(product, "status", "--porcelain").split() == ["M", "pyproject.toml"]

    def test_a_stop_after_the_commit_still_moves_it_so_resume_can_go_on(
        self, workspace
    ):
        with _releasing(code=1):
            assert _run(workspace) == 1

        product = workspace / "app"
        assert _git(product, "log", "-1", "--format=%s") == "release"
        assert 'version = "1.0.1"' in (product / "pyproject.toml").read_text()

    def test_a_stop_before_the_commit_changes_nothing(self, workspace):
        before = _git(workspace / "app", "rev-parse", "HEAD")
        with _releasing(code=1, commit=False):
            assert _run(workspace) == 1

        product = workspace / "app"
        assert _git(product, "rev-parse", "HEAD") == before
        assert (product / "pyproject.toml").read_text() == EDITABLE

    def test_a_file_in_the_way_leaves_the_checkout_as_it_was(self, workspace):
        product = workspace / "app"
        (product / "deploy.txt").write_text("mine")
        before = _git(product, "rev-parse", "HEAD")
        with _releasing():
            assert _run(workspace) == 0

        assert _git(product, "rev-parse", "HEAD") == before
        assert (product / "pyproject.toml").read_text() == EDITABLE
        assert (product / "deploy.txt").read_text() == "mine"

    def test_a_pyproject_that_does_not_merge_leaves_it_as_it_was(self, workspace):
        product = workspace / "app"
        mine = EDITABLE.replace('version = "1.0.0"', 'version = "9.9.9"')
        (product / "pyproject.toml").write_text(mine)
        before = _git(product, "rev-parse", "HEAD")
        with _releasing():
            assert _run(workspace) == 0

        assert _git(product, "rev-parse", "HEAD") == before
        assert (product / "pyproject.toml").read_text() == mine

    def test_a_failed_resolve_runs_nothing_else(self, workspace):
        with patch.object(release_workspace, "_splent", return_value=3) as run:
            assert _run(workspace) == 3
        assert run.call_count == 1

    def test_nothing_stays_behind(self, workspace):
        seen = {}
        with _releasing(seen=seen):
            _run(workspace)
        assert not os.path.exists(seen["temporary"])
        listed = _git(workspace / "app", "worktree", "list")
        assert len(listed.splitlines()) == 1

    def test_nothing_stays_behind_when_it_breaks(self, workspace):
        seen = {}

        def boom(args, env):
            seen["temporary"] = env["WORKING_DIR"]
            raise KeyboardInterrupt

        with patch.object(release_workspace, "_splent", side_effect=boom):
            with pytest.raises(KeyboardInterrupt):
                _run(workspace)
        assert not os.path.exists(seen["temporary"])
        assert len(_git(workspace / "app", "worktree", "list").splitlines()) == 1


class TestSettingsLeftOut:
    def test_the_pins_do_not_count(self, workspace):
        assert release_workspace.settings_left_out(str(workspace / "app")) == []

    def test_a_setting_only_the_checkout_has_is_named(self, workspace):
        product = workspace / "app"
        (product / "pyproject.toml").write_text(
            EDITABLE + '\n[tool.splent.config]\nSEARCH_PAGE = "false"\n'
        )
        assert release_workspace.settings_left_out(str(product)) == [
            "tool.splent.config"
        ]

    def test_a_key_added_to_a_table_head_has_is_named_by_itself(self, workspace):
        product = workspace / "app"
        table = '\n[tool.splent.config]\nSITE_NAME = "x"\n'
        (product / "pyproject.toml").write_text(PINNED + table)
        _git(product, "add", "pyproject.toml")
        _git(product, "commit", "-q", "-m", "a setting")
        (product / "pyproject.toml").write_text(
            EDITABLE + table + 'SEARCH_PAGE = "false"\n'
        )
        assert release_workspace.settings_left_out(str(product)) == [
            "tool.splent.config.SEARCH_PAGE"
        ]

    def test_a_changed_value_is_named(self, workspace):
        product = workspace / "app"
        (product / "pyproject.toml").write_text(
            EDITABLE.replace('version = "1.0.0"', 'version = "9.9.9"')
        )
        assert release_workspace.settings_left_out(str(product)) == ["project.version"]

    def test_the_release_says_so_and_goes_on(self, workspace, capsys):
        product = workspace / "app"
        (product / "pyproject.toml").write_text(
            EDITABLE + '\n[tool.splent.config]\nSEARCH_PAGE = "false"\n'
        )
        with _releasing():
            assert _run(workspace) == 0
        out = capsys.readouterr().out
        assert "WARNING" in out and "tool.splent.config" in out


class TestCommands:
    def test_product_release_runs_from_head_in_development_mode(self, workspace):
        with (
            patch.object(release_workspace, "run_from_head", return_value=0) as run,
            patch(
                "splent_cli.commands.product.product_release._guard_all_features_pinned"
            ) as guard,
        ):
            result = CliRunner(mix_stderr=False).invoke(
                product_release, ["1.0.1", "--product", "app"]
            )
        assert result.exit_code == 0, result.stderr
        run.assert_called_once()
        assert run.call_args.args[:3] == (
            "app",
            str(workspace / "app"),
            str(workspace),
        )
        guard.assert_not_called()

    def test_an_exit_code_is_passed_on(self, workspace):
        with patch.object(release_workspace, "run_from_head", return_value=7):
            result = CliRunner(mix_stderr=False).invoke(
                product_release, ["1.0.1", "--product", "app"]
            )
        assert result.exit_code == 7

    def test_a_pinned_checkout_releases_in_place(self, workspace):
        (workspace / "app" / "pyproject.toml").write_text(PINNED)
        with (
            patch.object(release_workspace, "run_from_head") as run,
            patch(
                "splent_cli.commands.product.product_release._guard_all_features_pinned",
                side_effect=SystemExit(9),
            ),
        ):
            result = CliRunner(mix_stderr=False).invoke(
                product_release, ["1.0.1", "--product", "app"]
            )
        assert result.exit_code == 9
        run.assert_not_called()

    def test_release_resume_runs_from_head_in_development_mode(
        self, workspace, monkeypatch
    ):
        monkeypatch.setenv("SPLENT_APP", "app")
        with patch.object(release_workspace, "run_from_head", return_value=0) as run:
            result = CliRunner(mix_stderr=False).invoke(
                release_resume, ["product:app", "--yes"]
            )
        assert result.exit_code == 0, result.stderr
        run.assert_called_once()
