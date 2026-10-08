"""db:seed reports duplicate data for the recommended seeder pattern.

BaseSeeder.seed() turns the IntegrityError it catches into a SeederError, so
a seeder written the recommended way never raises IntegrityError itself.
The duplicate-data hint (run db:seed --reset) has to follow the cause chain.
"""

from unittest.mock import patch

import pytest
from click.testing import CliRunner
from sqlalchemy.exc import IntegrityError

from splent_cli.commands.database import db_seed as mod
from splent_framework.seeders.BaseSeeder import SeederError


def _integrity_error():
    return IntegrityError(
        "INSERT INTO user (email) VALUES (?)",
        ("a@b.c",),
        Exception("Duplicate entry 'a@b.c' for key 'email'"),
    )


class DuplicateSeeder:
    """What BaseSeeder.seed() raises on a second run against seeded data."""

    def run(self):
        try:
            raise _integrity_error()
        except IntegrityError as e:
            raise SeederError(f"Failed to insert data into `user`: {e}") from e


class ContextOnlySeeder:
    """A SeederError raised while handling an IntegrityError, without `from`."""

    def run(self):
        try:
            raise _integrity_error()
        except IntegrityError:
            raise SeederError("Failed to insert data into `user`")


class BrokenSeeder:
    def run(self):
        raise SeederError("fixture file users.json is missing")


class RawIntegritySeeder:
    def run(self):
        raise _integrity_error()


@pytest.fixture
def product(workspace, monkeypatch):
    monkeypatch.setenv("SPLENT_APP", "test_app")
    monkeypatch.setenv("SPLENT_ENV", "dev")
    (workspace / "test_app").mkdir()


def _seed_with(seeder):
    with patch.object(mod, "get_installed_seeders", return_value=[seeder]):
        return CliRunner(mix_stderr=False).invoke(mod.db_seed, [])


class TestDuplicateDataHint:
    def test_seeder_error_caused_by_integrity_error_shows_reset_hint(self, product):
        result = _seed_with(DuplicateSeeder())

        assert "DuplicateSeeder: duplicate data detected." in result.output
        assert "The database already contains seeded data." in result.output
        assert "Run: splent db:seed --reset" in result.output
        assert "Error in DuplicateSeeder" not in result.output
        assert "successfully populated" not in result.output

    def test_integrity_error_in_context_also_counts(self, product):
        result = _seed_with(ContextOnlySeeder())

        assert "duplicate data detected" in result.output
        assert "splent db:seed --reset" in result.output

    def test_raw_integrity_error_still_shows_reset_hint(self, product):
        result = _seed_with(RawIntegritySeeder())

        assert "RawIntegritySeeder: duplicate data detected." in result.output
        assert "splent db:seed --reset" in result.output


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
