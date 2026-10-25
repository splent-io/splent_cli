"""
Tests for splent_cli.utils.path_utils (the CLI shim over splent_framework PathUtils).

These methods are pure path compositions — no filesystem access, just string joins.
"""

import os
import pytest
from splent_cli.utils.path_utils import PathUtils


@pytest.fixture(autouse=True)
def set_working_dir(monkeypatch):
    monkeypatch.setenv("WORKING_DIR", "/workspace")


class TestGetSplentCliDir:
    def test_is_the_package_that_runs(self, monkeypatch, tmp_path):
        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        import splent_cli

        expected = os.path.dirname(os.path.abspath(splent_cli.__file__))
        assert PathUtils.get_splent_cli_dir() == expected

    def test_a_checkout_under_working_dir_is_not_the_running_cli(
        self, monkeypatch, tmp_path
    ):
        """A CLI installed from PyPI renders its own templates, not those of
        a checkout of another version that sits in the workspace."""
        checkout = tmp_path / "splent_cli" / "src" / "splent_cli"
        (checkout / "templates").mkdir(parents=True)
        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        import splent_cli

        assert PathUtils.get_splent_cli_dir() != str(checkout)
        assert PathUtils.get_splent_cli_templates_dir() == os.path.join(
            os.path.dirname(os.path.abspath(splent_cli.__file__)), "templates"
        )


class TestGetSplentCliTemplatesDir:
    def test_contains_templates(self):
        result = PathUtils.get_splent_cli_templates_dir()
        assert result.endswith("/templates")
        assert "splent_cli" in result

    def test_is_under_cli_dir(self):
        cli_dir = PathUtils.get_splent_cli_dir()
        templates_dir = PathUtils.get_splent_cli_templates_dir()
        assert templates_dir.startswith(cli_dir)


class TestGetCommandsDir:
    def test_contains_commands(self):
        result = PathUtils.get_commands_dir()
        assert result.endswith("/commands")
        assert "splent_cli" in result


class TestGetCommandsPath:
    def test_is_absolute(self):
        result = PathUtils.get_commands_path()
        assert result.startswith("/")

    def test_same_as_commands_dir(self):
        # get_commands_path() is os.path.abspath of get_commands_dir() — same on absolute paths
        import os

        assert PathUtils.get_commands_path() == os.path.abspath(
            PathUtils.get_commands_dir()
        )


class TestGetSplentFrameworkDir:
    def test_returns_expected_path(self):
        result = PathUtils.get_splent_framework_dir()
        assert result == "/workspace/splent_framework/src/splent_framework"

    def test_changes_with_working_dir(self, monkeypatch):
        monkeypatch.setenv("WORKING_DIR", "/custom")
        assert (
            PathUtils.get_splent_framework_dir()
            == "/custom/splent_framework/src/splent_framework"
        )


class TestGetCoreDir:
    def test_same_as_framework_dir(self):
        assert PathUtils.get_core_dir() == PathUtils.get_splent_framework_dir()
