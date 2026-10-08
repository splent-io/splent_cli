"""
Tests for the clear:uploads command.

The uploads directory is the one features write to,
<WORKING_DIR>/<product>/src/<product>/static/uploads, resolved from the
product directory on disk.
"""

import pytest
from unittest.mock import patch
from click.testing import CliRunner

from splent_cli.commands.clear.clear_uploads import clear_uploads


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


@pytest.fixture
def uploads(tmp_path, monkeypatch):
    """A selected product whose static/uploads directory exists."""
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    path = tmp_path / "test_app" / "src" / "test_app" / "static" / "uploads"
    path.mkdir(parents=True)
    return path


class TestClearUploads:
    def test_clears_files_in_uploads_dir(self, runner, uploads):
        (uploads / "file1.txt").write_text("data")
        (uploads / "file2.txt").write_text("more data")

        result = runner.invoke(clear_uploads, [])

        assert result.exit_code == 0
        assert "successfully cleared" in result.output
        assert list(uploads.iterdir()) == []

    def test_clears_subdirs_in_uploads(self, runner, uploads):
        subdir = uploads / "user123"
        subdir.mkdir()
        (subdir / "photo.jpg").write_bytes(b"\xff")

        result = runner.invoke(clear_uploads, [])

        assert result.exit_code == 0
        assert not subdir.exists()

    def test_keeps_uploads_dir_itself(self, runner, uploads):
        result = runner.invoke(clear_uploads, [])

        assert result.exit_code == 0
        assert uploads.exists()

    def test_shows_warning_when_dir_missing(self, runner, uploads):
        uploads.rmdir()

        result = runner.invoke(clear_uploads, [])

        assert result.exit_code == 0
        assert "does not exist" in result.output

    def test_shows_error_on_permission_failure(self, runner, uploads):
        (uploads / "file.txt").write_text("x")

        def boom(path):
            raise PermissionError("denied")

        with patch("os.remove", side_effect=boom):
            result = runner.invoke(clear_uploads, [])

        # A failed deletion is a failure: product:clean branches on the exit
        # code and must not report the uploads as cleared.
        assert result.exit_code == 1
        assert "Error" in result.output
        assert "file.txt" in result.output
        assert "successfully cleared" not in result.output
