"""db:seed reports duplicate data for the recommended seeder pattern.

BaseSeeder.seed() turns the IntegrityError it catches into a SeederError, so
a seeder written the recommended way never raises IntegrityError itself.
The duplicate-data hint (run db:seed --reset) has to follow the cause chain.
The seeders below go through the real BaseSeeder.seed() against an
in-memory SQLite database, so a change in that contract shows up here.

A failed seeder also makes the command exit non-zero: the product entrypoint
runs ``splent db:seed -y`` under ``set -e`` and CI reads the exit code.
"""

from unittest.mock import patch

import pytest
from click.testing import CliRunner
from flask import Flask
from sqlalchemy import String
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from splent_cli.commands.database import db_seed as mod
from splent_framework.db import db as _db
from splent_framework.seeders.BaseSeeder import BaseSeeder, SeederError


class U22SeedUser(_db.Model):
    __tablename__ = "u22_seed_users"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(120), unique=True)


def _integrity_error():
    return IntegrityError(
        "INSERT INTO user (email) VALUES (?)",
        ("a@b.c",),
        Exception("Duplicate entry 'a@b.c' for key 'email'"),
    )


class DuplicateSeeder(BaseSeeder):
    """The recommended pattern run against data that is already there."""

    def run(self):
        return self.seed([U22SeedUser(email="a@b.c")])


class ContextOnlySeeder(BaseSeeder):
    """A SeederError raised while handling an IntegrityError, without `from`."""

    def run(self):
        try:
            raise _integrity_error()
        except IntegrityError:
            raise SeederError("Failed to insert data into `user`")


class BrokenSeeder(BaseSeeder):
    def run(self):
        raise SeederError("fixture file users.json is missing")


class CrashingSeeder(BaseSeeder):
    def run(self):
        raise RuntimeError("boom")


class RawIntegritySeeder(BaseSeeder):
    def run(self):
        raise _integrity_error()


class GoodSeeder(BaseSeeder):
    def run(self):
        return self.seed([U22SeedUser(email="new@b.c")])


@pytest.fixture
def product(workspace, monkeypatch):
    monkeypatch.setenv("SPLENT_APP", "test_app")
    monkeypatch.setenv("SPLENT_ENV", "dev")
    (workspace / "test_app").mkdir()


@pytest.fixture
def database(product):
    """In-memory SQLite that already holds the row DuplicateSeeder inserts."""
    app = Flask(__name__)
    app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///:memory:"
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    _db.init_app(app)
    with app.app_context():
        U22SeedUser.__table__.create(_db.engine)
        _db.session.add(U22SeedUser(email="a@b.c"))
        _db.session.commit()
        yield _db
        _db.session.remove()
        U22SeedUser.__table__.drop(_db.engine)


def _seed_with(*seeders):
    with patch.object(mod, "get_installed_seeders", return_value=(list(seeders), [])):
        return CliRunner(mix_stderr=False).invoke(mod.db_seed, [])


class TestDuplicateDataHint:
    def test_seeder_error_from_base_seeder_shows_reset_hint(self, database):
        result = _seed_with(DuplicateSeeder())

        assert "DuplicateSeeder: duplicate data detected." in result.output
        assert "The database already contains seeded data." in result.output
        assert "Run: splent db:seed --reset" in result.output
        assert "Error in DuplicateSeeder" not in result.output
        assert "successfully populated" not in result.output
        assert result.exit_code == 1

    def test_base_seeder_rolls_back_so_the_session_stays_usable(self, database):
        _seed_with(DuplicateSeeder())

        assert database.session.query(U22SeedUser).count() == 1

    def test_integrity_error_in_context_also_counts(self, product):
        result = _seed_with(ContextOnlySeeder())

        assert "duplicate data detected" in result.output
        assert "splent db:seed --reset" in result.output
        assert result.exit_code == 1

    def test_raw_integrity_error_still_shows_reset_hint(self, product):
        result = _seed_with(RawIntegritySeeder())

        assert "RawIntegritySeeder: duplicate data detected." in result.output
        assert "splent db:seed --reset" in result.output
        assert result.exit_code == 1


class TestOtherSeederErrors:
    def test_seeder_error_without_integrity_cause_is_reported_as_is(self, product):
        result = _seed_with(BrokenSeeder())

        assert (
            "❌ Error in BrokenSeeder: fixture file users.json is missing"
            in result.output
        )
        assert "duplicate data" not in result.output
        assert "--reset" not in result.output
        assert "successfully populated" not in result.output

    @pytest.mark.parametrize("seeder", [BrokenSeeder, CrashingSeeder])
    def test_seeder_failure_exits_non_zero(self, product, seeder):
        result = _seed_with(seeder())

        assert result.exit_code == 1
        assert "successfully populated" not in result.output

    def test_failure_stops_the_remaining_seeders(self, database):
        result = _seed_with(CrashingSeeder(), GoodSeeder())

        assert result.exit_code == 1
        assert "GoodSeeder completed" not in result.output
        assert database.session.query(U22SeedUser).count() == 1

    def test_successful_run_exits_zero(self, database):
        result = _seed_with(GoodSeeder())

        assert result.exit_code == 0, result.output
        assert "✅ Database successfully populated." in result.output
        assert database.session.query(U22SeedUser).count() == 2


class TestCausedByIntegrityError:
    def test_direct(self):
        assert mod._caused_by_integrity_error(_integrity_error())

    def test_through_cause(self):
        try:
            try:
                raise _integrity_error()
            except IntegrityError as e:
                raise SeederError("wrapped") from e
        except SeederError as wrapped:
            assert mod._caused_by_integrity_error(wrapped)

    def test_unrelated(self):
        assert not mod._caused_by_integrity_error(SeederError("plain"))
        assert not mod._caused_by_integrity_error(RuntimeError("other"))
