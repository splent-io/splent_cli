"""
Tests for the clear:uploads command.

The uploads directory is the one the app keeps protected uploads in,
PROTECTED_UPLOADS_DIR, resolved from the environment the CLI loaded for the
product.
"""

import pytest
from unittest.mock import patch
from click.testing import CliRunner

from splent_cli.commands.clear.clear_uploads import clear_uploads
from splent_cli.services import web_container


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


@pytest.fixture
def uploads(tmp_path, monkeypatch):
    """A selected product whose PROTECTED_UPLOADS_DIR exists."""
    monkeypatch.setenv("WORKING_DIR", str(tmp_path / "workspace"))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    (tmp_path / "workspace" / "test_app").mkdir(parents=True)
    path = tmp_path / "volumes" / "protected_uploads"
    path.mkdir(parents=True)
    monkeypatch.setenv("PROTECTED_UPLOADS_DIR", str(path))
    monkeypatch.setattr(web_container, "running", lambda name: False)
    return path


class TestClearUploads:
    def test_clears_files_in_uploads_dir(self, runner, uploads):
        (uploads / "file1.txt").write_text("data")
        (uploads / "file2.txt").write_text("more data")

        result = runner.invoke(clear_uploads, ["--yes"])

        assert result.exit_code == 0
        assert "successfully cleared" in result.output
        assert list(uploads.iterdir()) == []

    def test_clears_subdirs_in_uploads(self, runner, uploads):
        subdir = uploads / "hubfile" / "user_1"
        subdir.mkdir(parents=True)
        (subdir / "model.uvl").write_text("features")

        result = runner.invoke(clear_uploads, ["--yes"])

        assert result.exit_code == 0
        assert not (uploads / "hubfile").exists()

    def test_keeps_uploads_dir_itself(self, runner, uploads):
        result = runner.invoke(clear_uploads, ["--yes"])

        assert result.exit_code == 0
        assert uploads.exists()

    def test_shows_warning_when_dir_missing(self, runner, uploads):
        uploads.rmdir()

        result = runner.invoke(clear_uploads, ["--yes"])

        assert result.exit_code == 0
        assert "does not exist" in result.output

    def test_shows_error_on_permission_failure(self, runner, uploads):
        (uploads / "file.txt").write_text("x")

        def boom(path):
            raise PermissionError("denied")

        with patch("os.remove", side_effect=boom):
            result = runner.invoke(clear_uploads, ["--yes"])

        # A failed deletion is a failure: product:clean branches on the exit
        # code and must not report the uploads as cleared.
        assert result.exit_code == 1
        assert "Error" in result.output
        assert "file.txt" in result.output
        assert "successfully cleared" not in result.output


class TestConfirmation:
    def test_asks_before_deleting_and_names_the_directory(self, runner, uploads):
        (uploads / "a.uvl").write_text("x")

        result = runner.invoke(clear_uploads, [], input="y\n")

        assert result.exit_code == 0
        assert str(uploads) in result.output
        assert list(uploads.iterdir()) == []

    def test_a_no_keeps_everything(self, runner, uploads):
        (uploads / "a.uvl").write_text("x")

        result = runner.invoke(clear_uploads, [], input="n\n")

        assert result.exit_code == 1
        assert (uploads / "a.uvl").exists()

    def test_without_a_terminal_nothing_is_deleted(self, runner, uploads):
        (uploads / "a.uvl").write_text("x")

        result = runner.invoke(clear_uploads, [])

        assert result.exit_code == 1
        assert (uploads / "a.uvl").exists()
