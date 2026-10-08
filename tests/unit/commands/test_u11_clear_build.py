"""clear:build and clean_build_artifacts.

clear:build asks first and then cleans the whole workspace
(context.workspace(), i.e. $WORKING_DIR). clean_build_artifacts removes
dist/ and build/ at the root only, and *.egg-info, .pytest_cache,
__pycache__ and stray .pyc files recursively. It never follows a symlinked
directory out of the tree it was given.
"""

import os
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.clear import clear_build as mod
from splent_cli.commands.clear.clear_build import clean_build_artifacts, clear_cache


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


def _tree(root: Path) -> dict[str, Path]:
    paths = {
        "dist": root / "dist" / "pkg.whl",
        "build": root / "build" / "lib" / "x.py",
        "egg": root / "pkg" / "src" / "pkg.egg-info" / "PKG-INFO",
        "pytest_cache": root / "pkg" / ".pytest_cache" / "v" / "x",
        "pycache": root / "pkg" / "src" / "pkg" / "__pycache__" / "m.cpython-313.pyc",
        "stray_pyc": root / "pkg" / "src" / "pkg" / "old.pyc",
        "nested_dist": root / "pkg" / "dist" / "pkg.whl",
        "nested_build": root / "pkg" / "build" / "x.py",
        "source": root / "pkg" / "src" / "pkg" / "m.py",
    }
    for p in paths.values():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")
    return paths


class TestCleanBuildArtifacts:
    def test_removes_documented_paths_and_counts(self, tmp_path, capsys):
        paths = _tree(tmp_path)
        (tmp_path / "other" / "__pycache__").mkdir(parents=True)

        clean_build_artifacts(tmp_path)

        assert not (tmp_path / "dist").exists()
        assert not (tmp_path / "build").exists()
        assert not paths["egg"].parent.exists()
        assert not (tmp_path / "pkg" / ".pytest_cache").exists()
        assert not paths["pycache"].parent.exists()
        assert not paths["stray_pyc"].exists()
        assert paths["source"].exists()
        assert "2 __pycache__ dirs removed" in capsys.readouterr().out

    def test_keeps_nested_dist_and_build(self, tmp_path):
        paths = _tree(tmp_path)

        clean_build_artifacts(tmp_path)

        assert paths["nested_dist"].exists()
        assert paths["nested_build"].exists()

    def test_quiet_mode_prints_nothing(self, tmp_path, capsys):
        _tree(tmp_path)

        clean_build_artifacts(tmp_path, quiet=True)

        assert capsys.readouterr().out == ""

    def test_does_not_follow_symlinked_directories(self, tmp_path):
        """A product's features/ entries are symlinks; the walk stays in the tree."""
        root = tmp_path / "ws"
        outside = tmp_path / "outside"
        cache = outside / "pkg" / "__pycache__"
        cache.mkdir(parents=True)
        (cache / "m.pyc").write_text("x")
        (outside / "pkg" / "kept.pyc").write_text("x")
        (root / "app" / "features").mkdir(parents=True)
        os.symlink(outside, root / "app" / "features" / "linked")

        clean_build_artifacts(root)

        assert (cache / "m.pyc").exists()
        assert (outside / "pkg" / "kept.pyc").exists()

    def test_symlinked_pycache_is_not_emptied(self, tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "precious.txt").write_text("keep")
        root = tmp_path / "ws"
        (root / "pkg").mkdir(parents=True)
        os.symlink(outside, root / "pkg" / "__pycache__")

        clean_build_artifacts(root, quiet=True)

        assert (outside / "precious.txt").exists()


class TestClearBuildCommand:
    def test_declining_deletes_nothing(self, runner, tmp_path, monkeypatch):
        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        paths = _tree(tmp_path)

        result = runner.invoke(clear_cache, [], input="n\n")

        assert result.exit_code == 0
        assert "Cancelled" in result.output
        assert all(p.exists() for p in paths.values())

    def test_walks_the_whole_workspace(self, runner, tmp_path, monkeypatch):
        """The root is context.workspace(), so venvs and .splent_cache are walked."""
        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        with patch.object(mod, "clean_build_artifacts") as cba:
            result = runner.invoke(clear_cache, [], input="y\n")

        assert result.exit_code == 0, result.output
        cba.assert_called_once_with(Path(str(tmp_path)))

    def test_cleans_cache_and_venv_bytecode_in_workspace(
        self, runner, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        cached = tmp_path / ".splent_cache" / "features" / "x" / "__pycache__"
        venv = tmp_path / ".venv" / "lib" / "pkg" / "__pycache__"
        for d in (cached, venv):
            d.mkdir(parents=True)
            (d / "m.pyc").write_text("x")

        result = runner.invoke(clear_cache, [], input="y\n")

        assert result.exit_code == 0, result.output
        assert not cached.exists()
        assert not venv.exists()
        assert "2 __pycache__ dirs removed" in result.output

    def test_missing_workspace_exits_1(self, runner, tmp_path, monkeypatch):
        monkeypatch.setenv("WORKING_DIR", str(tmp_path / "nope"))

        result = runner.invoke(clear_cache, [], input="y\n")

        assert result.exit_code == 1
        assert "Workspace not found" in result.output
