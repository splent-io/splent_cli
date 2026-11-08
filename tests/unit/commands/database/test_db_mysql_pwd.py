"""db:dump, db:restore and db:console pass the password in MYSQL_PWD, not -p.

The dump and restore tests run the whole command (a payload above
MIN_DUMP_BYTES, exit 0, every tool actually invoked), so a command that
aborts early cannot leave them green.
"""

from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.database import db_console as console_mod
from splent_cli.commands.database import db_dump as dump_mod
from splent_cli.commands.database.db_restore import db_restore

DUMP_PAYLOAD = b"-- dump contents\n".ljust(dump_mod.MIN_DUMP_BYTES * 2, b"x")


@pytest.fixture(autouse=True)
def mysql_named_client(monkeypatch):
    """These tests describe a machine whose client answers to the MySQL names
    (mysql, mysqldump), whatever the machine running them has on PATH. The
    choice between those and the MariaDB names is tested in
    test_db_client_tools.py."""
    from splent_cli.utils import db_client

    monkeypatch.setattr(db_client, "_first_on_path", lambda names: names[-1])


def _db_env(monkeypatch, password):
    monkeypatch.setenv("SPLENT_APP", "test_app")
    monkeypatch.setenv("MARIADB_HOSTNAME", "localhost")
    monkeypatch.setenv("MARIADB_USER", "root")
    monkeypatch.setenv("MARIADB_PASSWORD", password)
    monkeypatch.setenv("MARIADB_DATABASE", "mydb")


class Recorder:
    def __init__(self, returncode=0):
        self.calls = []
        self.returncode = returncode

    def __call__(self, cmd, **kwargs):
        self.calls.append((list(cmd), dict(kwargs.get("env") or {})))
        out = kwargs.get("stdout")
        if out is not None and hasattr(out, "write"):
            out.write(DUMP_PAYLOAD)
        return MagicMock(returncode=self.returncode)


@pytest.fixture
def in_tmp(tmp_path, monkeypatch):
    # db:restore writes its pre-restore backup to the current directory.
    monkeypatch.chdir(tmp_path)
    return tmp_path


class TestDbDumpMysqlPwd:
    def test_dump_password_only_in_env_and_dump_succeeds(self, in_tmp, monkeypatch):
        _db_env(monkeypatch, "secret123")
        rec = Recorder()

        with (
            patch.object(dump_mod, "require_tool"),
            patch("splent_cli.utils.proc.subprocess.run", side_effect=rec),
        ):
            result = CliRunner(mix_stderr=False).invoke(
                dump_mod.db_dump, [str(in_tmp / "dump.sql")]
            )

        assert result.exit_code == 0, result.output + result.stderr
        assert (in_tmp / "dump.sql").read_bytes() == DUMP_PAYLOAD
        assert [cmd[0] for cmd, _ in rec.calls] == ["mysqldump"]
        cmd, env = rec.calls[0]
        assert not any("secret123" in arg for arg in cmd)
        assert not any(arg.startswith("-p") for arg in cmd)
        assert env.get("MYSQL_PWD") == "secret123"


class TestDbRestoreMysqlPwd:
    def test_restore_password_only_in_env_and_both_tools_run(self, in_tmp, monkeypatch):
        _db_env(monkeypatch, "secret456")
        dump_file = in_tmp / "dump.sql"
        dump_file.write_bytes(DUMP_PAYLOAD)
        rec = Recorder()

        with patch("splent_cli.utils.proc.subprocess.run", side_effect=rec):
            result = CliRunner(mix_stderr=False).invoke(
                db_restore, [str(dump_file), "--yes"]
            )

        assert result.exit_code == 0, result.output + result.stderr
        # Pre-restore backup first, then the import.
        assert [cmd[0] for cmd, _ in rec.calls] == ["mysqldump", "mysql"]
        for cmd, env in rec.calls:
            assert not any("secret456" in arg for arg in cmd)
            assert not any(arg.startswith("-p") for arg in cmd)
            assert env.get("MYSQL_PWD") == "secret456"


class TestDbConsole:
    def _invoke(self, rec):
        with (
            patch.object(console_mod, "require_tool"),
            patch("splent_cli.utils.proc.subprocess.run", side_effect=rec),
        ):
            return CliRunner(mix_stderr=False).invoke(console_mod.db_console, [])

    def test_password_not_in_command_args_console(self, monkeypatch):
        _db_env(monkeypatch, "secret789")
        rec = Recorder()

        result = self._invoke(rec)

        assert result.exit_code == 0, result.output
        assert len(rec.calls) == 1
        cmd, env = rec.calls[0]
        assert cmd == ["mysql", "-hlocalhost", "-uroot", "mydb"]
        assert not any("secret789" in arg for arg in cmd)
        assert env.get("MYSQL_PWD") == "secret789"

    def test_console_lists_missing_variables_and_hints_product_env(self, monkeypatch):
        _db_env(monkeypatch, "x")
        monkeypatch.delenv("MARIADB_PASSWORD")
        monkeypatch.delenv("MARIADB_DATABASE")
        rec = Recorder()

        with patch.object(console_mod, "load_workspace_env"):
            result = self._invoke(rec)

        assert result.exit_code == 1
        assert "Missing required environment variables" in result.output
        assert "   - MARIADB_PASSWORD" in result.output
        assert "   - MARIADB_DATABASE" in result.output
        assert "MARIADB_HOSTNAME" not in result.output
        assert "splent product:env --merge --dev" in result.output
        assert rec.calls == []

    def test_console_mysql_failure_names_host_and_user(self, monkeypatch):
        _db_env(monkeypatch, "secret789")
        rec = Recorder(returncode=1)

        result = self._invoke(rec)

        assert result.exit_code == 1
        assert "mysql exited 1" in result.output
        assert "host 'localhost' as user 'root'" in result.output
        assert "secret789" not in result.output
