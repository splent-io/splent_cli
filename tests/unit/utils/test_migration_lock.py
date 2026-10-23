"""db:upgrade migrates a database one process at a time (PL-7).

Two replicas starting together each ran db:upgrade, and alembic has no lock
of its own: both applied the same scripts and the second failed on a table
the first had just created. The upgrade now holds a named lock of the
database server for as long as it runs, and whether the database was empty
is decided under it, so only one replica seeds.
"""

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import click
import pytest
from click.testing import CliRunner
from sqlalchemy import create_engine, text

from splent_cli.utils import migration_lock as ml


class _Result:
    def __init__(self, value):
        self.value = value

    def scalar(self):
        return self.value


class _Connection:
    """Answers GET_LOCK with the queued values and records every statement."""

    def __init__(self, answers, log):
        self.answers = list(answers)
        self.log = log

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.log.append("close")
        return False

    def execute(self, statement, params=None):
        sql = str(statement)
        self.log.append((sql, dict(params or {})))
        if "GET_LOCK" in sql:
            return _Result(self.answers.pop(0))
        return _Result(1)


def _mariadb(answers, database="hub_db"):
    log = []
    engine = MagicMock()
    engine.dialect.name = "mariadb"
    engine.url.database = database
    engine.connect.side_effect = lambda: _Connection(answers, log)
    return engine, log


def _statements(log):
    return [entry[0] for entry in log if isinstance(entry, tuple)]


class TestTheLock:
    def test_takes_it_runs_the_block_and_releases_it(self, capsys):
        engine, log = _mariadb([1])
        ran = []

        with ml.migration_lock(engine, timeout=30):
            ran.append(_statements(log))

        assert ran == [["SELECT GET_LOCK(:name, 0)"]]
        assert _statements(log)[-1] == "SELECT RELEASE_LOCK(:name)"
        assert log[-1] == "close"
        assert log[0][1] == {"name": "splent_migrate:hub_db"}
        assert "waiting" not in capsys.readouterr().out

    def test_waits_for_another_migration_and_says_so(self, capsys):
        engine, log = _mariadb([0, 1])

        with ml.migration_lock(engine, timeout=30):
            pass

        assert _statements(log)[:2] == [
            "SELECT GET_LOCK(:name, 0)",
            "SELECT GET_LOCK(:name, :timeout)",
        ]
        assert log[1][1]["timeout"] == 30
        assert "another db:upgrade is migrating this database" in (
            capsys.readouterr().out
        )

    def test_gives_up_after_the_timeout_without_running(self):
        engine, _ = _mariadb([0, 0])
        ran = []

        with pytest.raises(click.ClickException) as e:
            with ml.migration_lock(engine, timeout=5):
                ran.append(True)

        assert ran == []
        assert "Nothing was migrated" in e.value.message
        assert "IS_USED_LOCK('splent_migrate:hub_db')" in e.value.message

    def test_released_when_the_block_fails(self):
        engine, log = _mariadb([1])

        with pytest.raises(RuntimeError):
            with ml.migration_lock(engine):
                raise RuntimeError("alembic failed")

        assert _statements(log)[-1] == "SELECT RELEASE_LOCK(:name)"

    def test_the_name_fits_the_server(self):
        engine, _ = _mariadb([1], database="x" * 100)
        assert len(ml.lock_name(engine)) == 64

    def test_sqlite_has_nothing_to_lock(self):
        engine = create_engine("sqlite://")
        with ml.migration_lock(engine):
            pass


class TestFreshDatabase:
    def test_an_empty_database_is_fresh(self, tmp_path):
        engine = create_engine("sqlite://")
        marker = tmp_path / "fresh"

        assert ml.record_fresh_database(engine, str(marker)) is True
        assert marker.exists()

    def test_the_tracking_table_does_not_count(self, tmp_path):
        """The entrypoint creates splent_migrations before migrating."""
        engine = create_engine("sqlite://")
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE splent_migrations (feature TEXT)"))
        marker = tmp_path / "fresh"

        assert ml.record_fresh_database(engine, str(marker)) is True
        assert marker.exists()

    def test_a_database_with_tables_is_not_and_a_stale_marker_goes(self, tmp_path):
        engine = create_engine("sqlite://")
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE user (id INTEGER)"))
        marker = tmp_path / "fresh"
        marker.write_text("")

        assert ml.record_fresh_database(engine, str(marker)) is False
        assert not marker.exists()


UP = "splent_cli.commands.database.db_upgrade"


@pytest.fixture
def upgrade(tmp_path, monkeypatch):
    """db:upgrade with a recording lock, and the lock's events in order."""
    from splent_cli.commands.database.db_upgrade import db_upgrade

    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    (tmp_path / "test_app").mkdir()
    events = []

    @contextmanager
    def lock(engine, timeout):
        events.append(("lock", timeout))
        yield
        events.append("unlock")

    def run(args, dirs):
        mm = MagicMock()
        mm.get_all_feature_migration_dirs.return_value = dirs
        mm.get_current_feature_revision.return_value = "r1"
        with (
            patch(f"{UP}.current_app", MagicMock()),
            patch(f"{UP}.MigrationManager", mm),
            patch(f"{UP}.get_features_from_pyproject", return_value=[]),
            patch(f"{UP}.migration_lock", lock),
            patch(
                f"{UP}.record_fresh_database",
                lambda engine, marker: events.append(("fresh", marker)),
            ),
            patch(
                f"{UP}.alembic_upgrade",
                lambda directory: events.append(("upgrade", directory)),
            ),
        ):
            return CliRunner(mix_stderr=False).invoke(db_upgrade, args)

    return run, events


class TestTheCommand:
    def test_migrates_under_the_lock(self, upgrade):
        run, events = upgrade

        result = run([], {"splent_feature_auth": "/m/auth"})

        assert result.exit_code == 0, result.output + result.stderr
        assert events == [
            ("lock", ml.DEFAULT_TIMEOUT),
            ("upgrade", "/m/auth"),
            "unlock",
        ]

    def test_decides_fresh_under_the_lock_before_migrating(self, upgrade):
        run, events = upgrade

        result = run(
            ["--fresh-marker", "/tmp/m", "--lock-timeout", "7"],
            {"splent_feature_auth": "/m/auth"},
        )

        assert result.exit_code == 0, result.output + result.stderr
        assert events == [
            ("lock", 7),
            ("fresh", "/tmp/m"),
            ("upgrade", "/m/auth"),
            "unlock",
        ]

    def test_with_nothing_to_apply_the_marker_is_still_decided(self, upgrade):
        """The entrypoint seeds on it whatever the features ship."""
        run, events = upgrade

        result = run(["--fresh-marker", "/tmp/m"], {})

        assert result.exit_code == 0, result.output + result.stderr
        assert events == [("lock", ml.DEFAULT_TIMEOUT), ("fresh", "/tmp/m"), "unlock"]

    def test_with_nothing_to_apply_and_no_marker_nothing_is_locked(self, upgrade):
        run, events = upgrade

        result = run([], {})

        assert result.exit_code == 0, result.output + result.stderr
        assert events == []
