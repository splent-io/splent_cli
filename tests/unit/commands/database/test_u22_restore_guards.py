"""db:restore safety guards: nothing is imported without a safe backup.

Every test runs in its own temporary directory, because the pre-restore
backup is written to the current directory.
"""

import gzip
import os
import stat
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.database import db_restore as mod

FIXED_NOW = datetime(2026, 10, 9, 12, 0, 0)
BACKUP = "pre_restore_mydb_20261009_120000.sql"


@pytest.fixture(autouse=True)
def mysql_named_client(monkeypatch):
    """These tests describe a machine whose client answers to the MySQL names
    (mysql, mysqldump), whatever the machine running them has on PATH. The
    choice between those and the MariaDB names is tested in
    test_db_client_tools.py."""
    from splent_cli.utils import db_client

    monkeypatch.setattr(db_client, "_first_on_path", lambda names: names[-1])


class _FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return FIXED_NOW


@pytest.fixture
def db_env(monkeypatch, tmp_path):
    monkeypatch.setenv("SPLENT_APP", "test_app")
    monkeypatch.setenv("MARIADB_HOSTNAME", "dbhost")
    monkeypatch.setenv("MARIADB_USER", "root")
    monkeypatch.setenv("MARIADB_PASSWORD", "pass")
    monkeypatch.setenv("MARIADB_DATABASE", "mydb")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mod, "datetime", _FrozenDatetime)
    return tmp_path


class FakeTools:
    """Stands in for subprocess.run: records each tool and what mysql read."""

    def __init__(self, dump_rc=0, import_rc=0):
        self.dump_rc = dump_rc
        self.import_rc = import_rc
        self.tools = []
        self.imported = None

    def __call__(self, cmd, **kwargs):
        self.tools.append(cmd[0])
        if cmd[0] == "mysqldump":
            kwargs["stdout"].write(b"-- CURRENT STATE OF mydb\n")
            return MagicMock(returncode=self.dump_rc)
        self.imported = kwargs["stdin"].read()
        return MagicMock(returncode=self.import_rc)


def _restore(tools, *args, input=None):
    with patch("splent_cli.utils.proc.subprocess.run", side_effect=tools):
        return CliRunner(mix_stderr=False).invoke(
            mod.db_restore, list(args), input=input
        )


class TestGuards:
    def test_missing_file_exits_1(self, db_env):
        tools = FakeTools()
        result = _restore(tools, "nope.sql", "--yes")

        assert result.exit_code == 1
        assert "File not found: nope.sql" in result.output
        assert tools.tools == []

    def test_declined_confirmation_exits_zero_without_running_anything(self, db_env):
        (db_env / "dump.sql").write_text("-- good\n")
        tools = FakeTools()

        result = _restore(tools, "dump.sql", input="n\n")

        assert result.exit_code == 0
        assert "Cancelled" in result.output
        assert tools.tools == []
        assert not (db_env / BACKUP).exists()

    def test_corrupt_gz_aborts_before_any_subprocess(self, db_env):
        good = gzip.compress(b"-- good dump\n" * 100)
        (db_env / "dump.sql.gz").write_bytes(good[: len(good) // 2])
        tools = FakeTools()

        result = _restore(tools, "dump.sql.gz", "--yes")

        assert result.exit_code == 1
        assert "Could not decompress" in result.output
        assert "Nothing was written to the database." in result.output
        assert tools.tools == []
        assert sorted(os.listdir(db_env)) == ["dump.sql.gz"]

    def test_gz_dump_is_decompressed_and_temp_file_removed(self, db_env):
        (db_env / "dump.sql.gz").write_bytes(gzip.compress(b"-- good dump\n"))
        tools = FakeTools()

        result = _restore(tools, "dump.sql.gz", "--yes")

        assert result.exit_code == 0, result.output
        assert tools.tools == ["mysqldump", "mysql"]
        assert tools.imported == b"-- good dump\n"
        assert sorted(os.listdir(db_env)) == sorted([BACKUP, "dump.sql.gz"])

    def test_backup_failure_aborts_and_removes_backup(self, db_env):
        (db_env / "dump.sql").write_text("-- good\n")
        tools = FakeTools(dump_rc=2)

        result = _restore(tools, "dump.sql", "--yes")

        assert result.exit_code == 1
        assert "Could not create a pre-restore backup of 'mydb'" in result.output
        assert "'dbhost'" in result.output
        assert tools.tools == ["mysqldump"]
        assert not (db_env / BACKUP).exists()

    def test_import_failure_prints_rollback_hint(self, db_env):
        (db_env / "dump.sql").write_text("-- good\n")
        tools = FakeTools(import_rc=1)

        result = _restore(tools, "dump.sql", "--yes")

        assert result.exit_code == 1
        assert tools.tools == ["mysqldump", "mysql"]
        assert "Error restoring database" in result.output
        assert f"splent db:restore {BACKUP} --yes" in result.output
        assert (db_env / BACKUP).read_bytes() == b"-- CURRENT STATE OF mydb\n"

    def test_backup_is_private(self, db_env):
        (db_env / "dump.sql").write_text("-- good\n")

        result = _restore(FakeTools(), "dump.sql", "--yes")

        assert result.exit_code == 0, result.output
        mode = stat.S_IMODE(os.stat(db_env / BACKUP).st_mode)
        assert mode == 0o600

    def test_backup_runs_before_import(self, db_env):
        (db_env / "dump.sql").write_text("-- good\n")
        tools = FakeTools()

        result = _restore(tools, "dump.sql", "--yes")

        assert result.exit_code == 0, result.output
        assert tools.tools == ["mysqldump", "mysql"]
        assert tools.imported == b"-- good\n"
        assert f"Pre-restore backup saved to: {BACKUP}" in result.output


class TestBackupNeverOverwrites:
    def test_restoring_the_backup_of_the_same_second_keeps_it(self, db_env):
        """Running the printed rollback command within the same second."""
        (db_env / BACKUP).write_bytes(b"-- GOOD BACKUP\n")
        tools = FakeTools()

        result = _restore(tools, BACKUP, "--yes")

        assert result.exit_code == 0, result.output
        assert (db_env / BACKUP).read_bytes() == b"-- GOOD BACKUP\n"
        assert tools.imported == b"-- GOOD BACKUP\n"
        second = db_env / "pre_restore_mydb_20261009_120000_1.sql"
        assert second.read_bytes() == b"-- CURRENT STATE OF mydb\n"
        assert f"Pre-restore backup saved to: {second.name}" in result.output

    def test_pre_restore_backup_never_overwrites_existing_file(self, db_env):
        (db_env / "dump.sql").write_text("-- good\n")
        (db_env / BACKUP).write_bytes(b"-- older backup\n")
        (db_env / "pre_restore_mydb_20261009_120000_1.sql").write_bytes(b"-- one\n")

        result = _restore(FakeTools(), "dump.sql", "--yes")

        assert result.exit_code == 0, result.output
        assert (db_env / BACKUP).read_bytes() == b"-- older backup\n"
        assert (
            db_env / "pre_restore_mydb_20261009_120000_1.sql"
        ).read_bytes() == b"-- one\n"
        third = db_env / "pre_restore_mydb_20261009_120000_2.sql"
        assert third.read_bytes() == b"-- CURRENT STATE OF mydb\n"

    def test_backup_never_follows_a_symlink_to_the_dump(self, db_env):
        (db_env / "dump.sql").write_bytes(b"-- good\n")
        os.symlink(db_env / "dump.sql", db_env / BACKUP)
        tools = FakeTools()

        result = _restore(tools, "dump.sql", "--yes")

        assert result.exit_code == 0, result.output
        assert (db_env / "dump.sql").read_bytes() == b"-- good\n"
        assert tools.imported == b"-- good\n"
