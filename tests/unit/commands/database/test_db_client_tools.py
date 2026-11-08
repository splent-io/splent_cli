"""db:dump, db:restore and db:console run the MariaDB client the machine has.

The commands ran mysqldump and mysql. The production image installs Debian's
mariadb-client, whose real tools are mariadb and mariadb-dump; the mysql*
names are compatibility links that upstream MariaDB has deprecated. The
commands now run the MariaDB names when they are on PATH and fall back to the
MySQL names, which a developer machine with only a MySQL client still has.
"""

import re
import stat
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.database import db_console as console_mod
from splent_cli.commands.database import db_dump as dump_mod
from splent_cli.commands.database.db_restore import db_restore
from splent_cli.utils import db_client
from splent_cli.utils.template_drift import product_ctx, render_template

PAYLOAD = b"-- dump\n".ljust(dump_mod.MIN_DUMP_BYTES * 2, b"x")


def _path_with(tmp_path, monkeypatch, *names):
    """A PATH holding only stand-ins for ``names``."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name in names:
        tool = bin_dir / name
        tool.write_text("#!/bin/sh\nexit 0\n")
        tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", str(bin_dir))
    return bin_dir


@pytest.fixture
def db_env(tmp_path, monkeypatch):
    monkeypatch.setenv("SPLENT_APP", "test_app")
    monkeypatch.setenv("MARIADB_HOSTNAME", "db")
    monkeypatch.setenv("MARIADB_USER", "u")
    monkeypatch.setenv("MARIADB_PASSWORD", "p")
    monkeypatch.setenv("MARIADB_DATABASE", "mydb")
    monkeypatch.chdir(tmp_path)
    return tmp_path


class Recorder:
    def __init__(self):
        self.tools = []

    def __call__(self, cmd, **kwargs):
        self.tools.append(cmd[0])
        out = kwargs.get("stdout")
        if out is not None and hasattr(out, "write"):
            out.write(PAYLOAD)
        return MagicMock(returncode=0)


class TestChoice:
    def test_mariadb_names_win_when_both_are_there(self, tmp_path, monkeypatch):
        _path_with(
            tmp_path, monkeypatch, "mariadb", "mariadb-dump", "mysql", "mysqldump"
        )
        assert db_client.dump_tool() == "mariadb-dump"
        assert db_client.client_tool() == "mariadb"

    def test_a_mysql_only_machine_keeps_working(self, tmp_path, monkeypatch):
        _path_with(tmp_path, monkeypatch, "mysql", "mysqldump")
        assert db_client.dump_tool() == "mysqldump"
        assert db_client.client_tool() == "mysql"

    def test_a_mariadb_only_machine_works(self, tmp_path, monkeypatch):
        _path_with(tmp_path, monkeypatch, "mariadb", "mariadb-dump")
        assert db_client.dump_tool() == "mariadb-dump"
        assert db_client.client_tool() == "mariadb"


class TestCommands:
    def test_dump_runs_mariadb_dump(self, db_env, monkeypatch):
        _path_with(db_env, monkeypatch, "mariadb", "mariadb-dump")
        rec = Recorder()
        with patch("splent_cli.utils.proc.subprocess.run", side_effect=rec):
            result = CliRunner(mix_stderr=False).invoke(
                dump_mod.db_dump, [str(db_env / "d.sql")]
            )
        assert result.exit_code == 0, result.output + result.stderr
        assert rec.tools == ["mariadb-dump"]

    def test_restore_runs_mariadb_dump_then_mariadb(self, db_env, monkeypatch):
        _path_with(db_env, monkeypatch, "mariadb", "mariadb-dump")
        (db_env / "d.sql").write_bytes(PAYLOAD)
        rec = Recorder()
        with patch("splent_cli.utils.proc.subprocess.run", side_effect=rec):
            result = CliRunner(mix_stderr=False).invoke(
                db_restore, [str(db_env / "d.sql"), "--yes"]
            )
        assert result.exit_code == 0, result.output + result.stderr
        assert rec.tools == ["mariadb-dump", "mariadb"]

    def test_console_runs_mariadb(self, db_env, monkeypatch):
        _path_with(db_env, monkeypatch, "mariadb", "mariadb-dump")
        rec = Recorder()
        with patch("splent_cli.utils.proc.subprocess.run", side_effect=rec):
            result = CliRunner(mix_stderr=False).invoke(console_mod.db_console, [])
        assert result.exit_code == 0, result.output
        assert rec.tools == ["mariadb"]

    def test_no_client_at_all_names_both_and_how_to_install(self, db_env, monkeypatch):
        _path_with(db_env, monkeypatch)
        result = CliRunner(mix_stderr=False).invoke(
            dump_mod.db_dump, [str(db_env / "d.sql")]
        )
        assert result.exit_code != 0
        message = result.output + result.stderr
        assert "mariadb-client" in message
        assert "mariadb-dump" in message


# ---------------------------------------------------------------------------
# The production image has them
# ---------------------------------------------------------------------------


def _runtime_stage():
    text = render_template(
        "product/product_Dockerfile.prod.j2", product_ctx("probe_app")
    )
    return text.split("FROM python:3.13.18-slim", 1)[1]


def test_the_runtime_stage_installs_mariadb_client():
    runtime = _runtime_stage()
    install = re.search(r"apt-get install[^\n]*\\\n((?:\s+[\w.-]+ \\\n)+)", runtime)
    assert install, runtime
    packages = install.group(1).split()
    assert "mariadb-client" in packages


def test_the_runtime_stage_is_debian_where_mariadb_client_has_both_tools():
    """python:3.13-slim is Debian, whose mariadb-client package ships mariadb
    and mariadb-dump (and the mysql links). Nothing else installs a client."""
    runtime = _runtime_stage()
    assert "apk add" not in runtime
    assert "default-mysql-client" not in runtime


def test_no_db_command_hardcodes_a_client_name():
    root = Path(dump_mod.__file__).parent
    for name in ("db_dump.py", "db_restore.py", "db_console.py"):
        text = (root / name).read_text()
        assert not re.search(
            r"""\[\s*["'](mysql|mysqldump|mariadb|mariadb-dump)["']""", text
        ), name
        assert not re.search(r"""require_tool\(\s*["']""", text), name


def test_the_choice_is_made_at_run_time_not_import_time(tmp_path, monkeypatch):
    _path_with(tmp_path, monkeypatch, "mysqldump")
    assert db_client.dump_tool() == "mysqldump"
    # Installing the MariaDB client later is picked up by the next command.
    _path_with(tmp_path, monkeypatch, "mariadb-dump")
    assert db_client.dump_tool() == "mariadb-dump"
