"""
splent lint: target resolution, check versus --fix argv and the exit code
contract linter.md quotes for CI.

The cli target is the workspace source splent_cli/src/splent_cli. Without
that checkout it must be skipped, never resolved to the installed package,
or `splent lint --fix` would rewrite the running CLI.
"""

import os
import subprocess

import pytest
from click.testing import CliRunner

from splent_cli.commands import lint as lint_mod


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "my_app")
    return tmp_path


@pytest.fixture
def ruff(monkeypatch):
    """Stub ruff: record every call and answer with a configurable return code."""
    state = {"calls": [], "rc": 0}

    def fake_run(cmd, **kwargs):
        state["calls"].append(list(cmd))
        return subprocess.CompletedProcess(cmd, state["rc"], stdout="", stderr="")

    monkeypatch.setattr(lint_mod, "require_tool", lambda *a, **k: None)
    monkeypatch.setattr(lint_mod, "run", fake_run)
    return state


def _mk(path):
    path.mkdir(parents=True)
    return path


def _cli_src(ws):
    return _mk(ws / "splent_cli" / "src" / "splent_cli")


def _targets_of(calls):
    return [c[-1] for c in calls]


class TestCliTargetStaysInWorkspace:
    def test_cli_target_skipped_without_workspace_checkout(self, ws, ruff):
        result = CliRunner().invoke(lint_mod.linter, ["--fix", "--target", "cli"])

        assert result.exit_code == 1
        assert "No valid target directories found." in result.output
        assert ruff["calls"] == []

    def test_resolve_never_leaves_the_workspace(self, ws):
        dirs = lint_mod._resolve_directories(())
        for d in dirs:
            assert os.path.realpath(d).startswith(os.path.realpath(str(ws)))
        assert dirs == []

    def test_cli_target_uses_workspace_checkout_when_present(self, ws, ruff):
        cli_src = _cli_src(ws)
        result = CliRunner().invoke(lint_mod.linter, ["--target", "cli"])

        assert result.exit_code == 0, result.output
        assert set(_targets_of(ruff["calls"])) == {str(cli_src)}


class TestCommands:
    def test_check_mode_argv(self, ws, ruff):
        cli_src = _cli_src(ws)
        result = CliRunner().invoke(lint_mod.linter, ["--target", "cli"])

        assert result.exit_code == 0, result.output
        assert ruff["calls"] == [
            ["ruff", "check", str(cli_src)],
            ["ruff", "format", "--check", str(cli_src)],
        ]
        assert "All checks passed." in result.output

    def test_fix_mode_argv(self, ws, ruff):
        cli_src = _cli_src(ws)
        result = CliRunner().invoke(lint_mod.linter, ["--fix", "--target", "cli"])

        assert result.exit_code == 0, result.output
        assert ruff["calls"] == [
            ["ruff", "check", "--fix", str(cli_src)],
            ["ruff", "format", str(cli_src)],
        ]

    def test_failure_exits_2(self, ws, ruff):
        _cli_src(ws)
        ruff["rc"] = 1
        result = CliRunner().invoke(lint_mod.linter, ["--target", "cli"])

        assert result.exit_code == 2
        assert "Some checks failed." in result.output


class TestTargets:
    def test_framework_and_app_paths(self, ws, ruff):
        fw = _mk(ws / "splent_framework" / "src" / "splent_framework")
        app = _mk(ws / "my_app" / "src" / "my_app")
        result = CliRunner().invoke(
            lint_mod.linter, ["--target", "framework", "--target", "app"]
        )

        assert result.exit_code == 0, result.output
        assert set(_targets_of(ruff["calls"])) == {str(fw), str(app)}

    def test_features_target_only_lints_editable_features(self, ws, ruff):
        good = _mk(ws / "splent_feature_notes")
        (good / "pyproject.toml").write_text(
            "[project]\nname='x'\n\n[tool.splent.contract]\n"
        )
        (good / "src" / "splent_io" / "splent_feature_notes").mkdir(parents=True)
        _mk(ws / "splent_feature_nopyproject")
        _mk(ws / "other_dir")
        (_mk(ws / "real_target") / "pyproject.toml").write_text("")
        os.symlink(ws / "real_target", ws / "splent_feature_link")

        result = CliRunner().invoke(lint_mod.linter, ["--target", "features"])

        assert result.exit_code == 0, result.output
        assert set(_targets_of(ruff["calls"])) == {str(good)}


class TestLayers:
    def test_a_route_that_queries_fails_the_run(self, ws, ruff):
        package = ws / "splent_feature_notes/src/splent_io/splent_feature_notes"
        _mk(package)
        (ws / "splent_feature_notes" / "pyproject.toml").write_text(
            "[project]\nname='x'\n\n[tool.splent.contract]\n"
        )
        routes = package / "routes.py"
        routes.write_text("notes = db.session.get(Note, 1)\n")
        run = ["--target", "features"]
        result = CliRunner().invoke(lint_mod.linter, run)
        assert result.exit_code == 2
        assert "routes.py:1  a route that uses the database session" in result.output
        routes.write_text("note = notes.get_by_id(1)\n")
        assert CliRunner().invoke(lint_mod.linter, run).exit_code == 0
