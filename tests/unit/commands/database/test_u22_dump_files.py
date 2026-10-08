"""db:dump target files: retention order, missing and directory targets."""

import os
import re
import time
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.database import db_dump as mod

DUMP_PAYLOAD = b"-- dump contents\n".ljust(mod.MIN_DUMP_BYTES * 2, b"x")
NEW_DUMP = re.compile(r"dump_mydb_\d{8}_\d{6}\.sql(\.gz)?")


@pytest.fixture
def db_env(monkeypatch):
    monkeypatch.setenv("SPLENT_APP", "test_app")
    monkeypatch.setenv("MARIADB_HOSTNAME", "localhost")
    monkeypatch.setenv("MARIADB_USER", "root")
    monkeypatch.setenv("MARIADB_PASSWORD", "pass")
    monkeypatch.setenv("MARIADB_DATABASE", "mydb")


def _write_payload(*args, **kwargs):
    out = kwargs.get("stdout")
    if out is not None and hasattr(out, "write"):
        out.write(DUMP_PAYLOAD)
    return MagicMock(returncode=0)


def _dump(*args):
    runner = CliRunner(mix_stderr=False)
    with (
        patch.object(mod, "require_tool"),
        patch("splent_cli.utils.proc.subprocess.run", side_effect=_write_payload),
    ):
        return runner.invoke(mod.db_dump, list(args))


def _old(name, mtime):
    with open(name, "wb") as fh:
        fh.write(b"old")
    os.utime(name, (mtime, mtime))


class TestRetentionOrder:
    def test_retention_never_prunes_the_new_dump(self, db_env, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        # A dump copied with its mtime from a host whose clock runs ahead.
        future = time.time() + 10 * 24 * 3600
        _old("dump_mydb_20240101_000000.sql", future)

        result = _dump("--retention", "1")

        assert result.exit_code == 0, result.output
        remaining = os.listdir(".")
        assert [f for f in remaining if NEW_DUMP.fullmatch(f)] != []
        assert any(not f.startswith("dump_mydb_2024") for f in remaining)
        assert "dump_mydb_20240101_000000.sql" not in remaining

    def test_retention_orders_by_the_timestamp_in_the_name(
        self, db_env, tmp_path, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)
        now = time.time()
        # Newest by mtime, oldest by name: the name decides.
        _old("dump_mydb_20240101_000000.sql", now - 10)
        _old("dump_mydb_20240103_000000.sql", now - 1000)

        result = _dump("--retention", "2")

        assert result.exit_code == 0, result.output
        remaining = set(os.listdir("."))
        assert "dump_mydb_20240103_000000.sql" in remaining
        assert "dump_mydb_20240101_000000.sql" not in remaining
        assert len(remaining) == 2

    def test_explicit_name_is_kept_even_when_older_by_name(
        self, db_env, tmp_path, monkeypatch
    ):
        """A file named with an old timestamp is still this run's dump."""
        monkeypatch.chdir(tmp_path)
        now = time.time()
        _old("dump_mydb_20250101_000000.sql", now)
        _old("dump_mydb_20250102_000000.sql", now)

        result = _dump("dump_mydb_20200101_000000.sql", "--retention", "1")

        assert result.exit_code == 0, result.output
        remaining = set(os.listdir("."))
        assert "dump_mydb_20200101_000000.sql" in remaining
        assert remaining == {"dump_mydb_20200101_000000.sql"}


class TestTargetDirectory:
    def test_dump_into_missing_directory_is_a_clean_error(
        self, db_env, tmp_path, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)

        result = _dump("nope/backup.sql")

        assert result.exit_code == 1
        assert isinstance(result.exception, SystemExit)
        assert "Directory 'nope' does not exist" in result.stderr
        assert os.listdir(".") == []

    def test_trailing_slash_to_missing_directory_is_a_clean_error(
        self, db_env, tmp_path, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)

        result = _dump("nope/")

        assert result.exit_code == 1
        assert isinstance(result.exception, SystemExit)
        assert "does not exist" in result.stderr

    @pytest.mark.parametrize("arg", ["backups", "backups/"])
    def test_dump_to_directory_uses_timestamped_name(
        self, db_env, tmp_path, monkeypatch, arg
    ):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "backups").mkdir()

        result = _dump(arg)

        assert result.exit_code == 0, result.output
        created = os.listdir(tmp_path / "backups")
        assert len(created) == 1
        assert NEW_DUMP.fullmatch(created[0])
        assert not created[0].endswith(".gz")
        assert not (tmp_path / "backups" / ".sql").exists()

    def test_dump_to_directory_with_gzip(self, db_env, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "backups").mkdir()

        result = _dump("backups", "--gzip")

        assert result.exit_code == 0, result.output
        created = os.listdir(tmp_path / "backups")
        assert len(created) == 1
        assert created[0].endswith(".sql.gz")
        assert NEW_DUMP.fullmatch(created[0])

    def test_retention_applies_inside_the_directory(
        self, db_env, tmp_path, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)
        backups = tmp_path / "backups"
        backups.mkdir()
        _old(str(backups / "dump_mydb_20240101_000000.sql"), time.time())

        result = _dump("backups", "--retention", "1")

        assert result.exit_code == 0, result.output
        created = os.listdir(backups)
        assert len(created) == 1
        assert NEW_DUMP.fullmatch(created[0])
        assert created[0] != "dump_mydb_20240101_000000.sql"

    def test_untimestamped_name_keeps_n_timestamped_dumps(
        self, db_env, tmp_path, monkeypatch
    ):
        """A plain name does not take one of the N slots of its prefix."""
        monkeypatch.chdir(tmp_path)
        now = time.time()
        _old("nightly_20240101_000000.sql", now)
        _old("nightly_20240102_000000.sql", now)
        _old("nightly_20240103_000000.sql", now)

        result = _dump("nightly.sql", "--retention", "2")

        assert result.exit_code == 0, result.output
        assert set(os.listdir(".")) == {
            "nightly.sql",
            "nightly_20240102_000000.sql",
            "nightly_20240103_000000.sql",
        }
