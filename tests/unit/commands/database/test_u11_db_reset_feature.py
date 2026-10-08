"""db:reset FEATURE (single-feature reset) and the re-apply outcome of both modes.

Locks in:
  * only the declared feature named on the command line is reset; a name
    that merely prefixes other features ('edition' vs 'splent_feature_editions')
    is refused before anything is dropped, and table ownership is an exact
    package match;
  * the tables the refiners own are dropped too (and listed), because their
    migrations are replayed from the first one;
  * a failed re-apply (alembic's SystemExit included) is reported, the rest
    still run, and the command exits 1 with 'Migration re-apply failed for';
  * a failure between dropping and clearing the tracking reports the partial
    state and the re-run command;
  * a malformed product pyproject stops the command with one line before
    anything is dropped.

Everything is mocked at the boundary: db engine, model registry, migration
manager and alembic. No database, docker or network.
"""

import logging
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.database import db_reset as db_reset_mod
from splent_cli.commands.database.db_reset import _tables_owned_by, db_reset
from splent_framework.managers.feature_loader import FeatureError


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


def _mapper(module: str, table: str):
    cls = type(
        "Model_" + table,
        (),
        {"__module__": module, "__table__": SimpleNamespace(name=table)},
    )
    return SimpleNamespace(class_=cls)


def _write_feature(product, name, refines=None):
    d = product / "features" / "splent_io" / name
    d.mkdir(parents=True)
    body = f'[project]\nname = "{name}"\n'
    if refines:
        body += f'\n[tool.splent.refinement]\nrefines = "{refines}"\n'
    (d / "pyproject.toml").write_text(body)


class World:
    """A fake product: declared features, models, migration dirs and a db."""

    def __init__(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SPLENT_APP", "test_app")
        monkeypatch.delenv("SPLENT_ENV", raising=False)
        self.product = tmp_path / "test_app"
        self.product.mkdir()
        self.entries: list[str] = []
        self.mappers: list = []
        self.dirs: dict[str, str] = {}
        self.conn = MagicMock(name="conn")
        self.begin_calls = 0
        self.fail_begin_at = None
        self.engine = MagicMock(name="engine")
        self.engine.begin.side_effect = lambda: self._begin()
        self.upgrade = MagicMock(name="alembic_upgrade")
        self.uploads_errors: list[str] = []
        self.dirs_error = None

    @contextmanager
    def _begin(self):
        self.begin_calls += 1
        if self.fail_begin_at == self.begin_calls:
            raise OSError("Lost connection to MySQL server during query")
        yield self.conn

    def feature(self, name, tables=(), refines=None, on_disk=True, declared=True):
        if declared:
            self.entries.append(f"splent-io/{name}@v1.0.0")
            self.dirs[name] = f"/m/{name}"
        if on_disk:
            _write_feature(self.product, name, refines)
        for t in tables:
            self.mappers.append(_mapper(f"splent_io.{name}.models", t))

    def run(self, args, input=None):
        db_mock = MagicMock(name="db")
        db_mock.engine = self.engine
        db_mock.Model.registry.mappers = self.mappers

        mm = MagicMock(name="MigrationManager")
        if self.dirs_error is not None:
            mm.get_all_feature_migration_dirs.side_effect = self.dirs_error
        else:
            mm.get_all_feature_migration_dirs.return_value = dict(self.dirs)
        mm.get_current_feature_revision.return_value = "head1"

        paths = MagicMock(name="PathUtils")
        paths.get_app_base_dir.return_value = str(self.product)

        fake_meta = MagicMock()
        fake_meta.sorted_tables = []

        runner = CliRunner(mix_stderr=False)
        with (
            patch.object(db_reset_mod, "db", db_mock),
            patch.object(db_reset_mod, "current_app", MagicMock()),
            patch.object(db_reset_mod, "importlib", MagicMock()),
            patch.object(db_reset_mod, "MetaData", return_value=fake_meta),
            patch.object(db_reset_mod, "MigrationManager", mm),
            patch.object(db_reset_mod, "alembic_upgrade", self.upgrade),
            patch.object(
                db_reset_mod,
                "get_features_from_pyproject",
                return_value=list(self.entries),
            ),
            patch.object(db_reset_mod, "advance_state", MagicMock()),
            patch.object(db_reset_mod, "PathUtils", paths),
            patch.object(
                db_reset_mod,
                "clear_product_uploads",
                return_value=list(self.uploads_errors),
            ),
        ):
            result = runner.invoke(db_reset, args, input=input)
        self.result = result
        self.out = result.output + (result.stderr or "")
        return result

    def sql(self) -> str:
        return " | ".join(
            c.args[0].text for c in self.conn.execute.call_args_list if c.args
        )

    def dropped(self) -> list[str]:
        prefix = "DROP TABLE IF EXISTS `"
        return [
            c.args[0].text[len(prefix) : -1]
            for c in self.conn.execute.call_args_list
            if c.args and c.args[0].text.startswith(prefix)
        ]

    def upgraded(self) -> list[str]:
        return [c.kwargs["directory"] for c in self.upgrade.call_args_list]


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def _no_traceback(text):
    assert "Traceback" not in text


# ---------------------------------------------------------------------------
# P04-01: exact ownership and declared features only
# ---------------------------------------------------------------------------


class TestExactFeature:
    def test_prefix_of_other_features_is_refused_before_dropping(self, world):
        world.feature("splent_feature_events", ["event"])
        world.feature("splent_feature_editions", ["edition", "edition_photo"])
        world.feature("splent_feature_edition_staff", ["edition_staff"])

        world.run(["edition", "-y"])

        assert world.result.exit_code == 1
        assert "'edition' is not a feature of test_app" in world.out
        assert "splent_feature_editions" in world.out  # the declared list
        world.engine.begin.assert_not_called()
        world.upgrade.assert_not_called()
        _no_traceback(world.out)

    def test_does_not_drop_prefix_sibling_tables(self, world):
        world.feature("splent_feature_notes", ["notes"])
        world.feature("splent_feature_notes_tags", ["notes_tag_link"])

        world.run(["notes", "-y"])

        assert world.result.exit_code == 0, world.out
        assert world.dropped() == ["notes", "alembic_splent_feature_notes"]
        assert "notes_tag_link" not in world.sql()
        assert world.upgraded() == ["/m/splent_feature_notes"]

    def test_tables_owned_by_matches_package_boundary(self):
        mappers = [
            _mapper("splent_io.splent_feature_edition.models", "a"),
            _mapper("splent_io.splent_feature_edition", "b"),
            _mapper("splent_io.splent_feature_edition.sub.models", "c"),
            _mapper("splent_io.splent_feature_editions.models", "x"),
            _mapper("splent_io.splent_feature_edition_staff.models", "y"),
        ]
        db_mock = MagicMock()
        db_mock.Model.registry.mappers = mappers
        with (
            patch.object(db_reset_mod, "db", db_mock),
            patch.object(db_reset_mod, "importlib", MagicMock()),
        ):
            tables = _tables_owned_by("splent_io.splent_feature_edition")
        assert tables == ["a", "b", "c"]

    @pytest.mark.parametrize(
        "arg",
        [
            "notes",
            "splent_feature_notes",
            "splent_feature_notes@v1.0.0",
            "splent-io/splent_feature_notes@v1.0.0",
            "splent-io/splent_feature_notes",
        ],
    )
    def test_accepts_short_package_org_and_version_forms(self, world, arg):
        world.feature("splent_feature_notes", ["notes"])

        world.run([arg, "-y"])

        assert world.result.exit_code == 0, world.out
        assert "Reset feature: splent_feature_notes" in world.out
        assert "notes" in world.dropped()

    def test_feature_without_tables_is_refused(self, world):
        world.feature("splent_feature_events", ["event"])
        world.feature("splent_feature_theme")

        world.run(["theme", "-y"])

        assert "owns no tables" in world.out
        world.engine.begin.assert_not_called()


# ---------------------------------------------------------------------------
# P04-02: refiners' tables are dropped and replayed in order
# ---------------------------------------------------------------------------


class TestRefiners:
    def _innosoft(self, world):
        world.feature("splent_feature_events", ["event"])
        world.feature(
            "splent_feature_editions",
            ["edition", "edition_photo"],
            refines="splent_feature_events",
        )
        world.feature(
            "splent_feature_edition_staff",
            ["edition_staff"],
            refines="splent_feature_events",
        )
        world.feature("splent_feature_auth", ["user"])

    def test_drops_refiner_tables_and_reapplies_in_order(self, world):
        self._innosoft(world)

        world.run(["events", "-y"])

        assert world.result.exit_code == 0, world.out
        dropped = world.dropped()
        for t in ("event", "edition", "edition_photo", "edition_staff"):
            assert t in dropped
        assert "user" not in dropped
        assert (
            "tables to drop : event, edition, edition_photo, edition_staff" in world.out
        )
        assert world.upgraded() == [
            "/m/splent_feature_events",
            "/m/splent_feature_editions",
            "/m/splent_feature_edition_staff",
        ]
        assert "reset complete" in world.out

    def test_confirmation_lists_refiner_tables_and_declining_drops_nothing(self, world):
        self._innosoft(world)

        world.run(["events"], input="n\n")

        assert world.result.exit_code != 0
        assert "edition_staff" in world.out
        assert "also re-applies: splent_feature_editions" in world.out
        world.engine.begin.assert_not_called()

    def test_refiner_of_a_refiner_is_included(self, world):
        world.feature("splent_feature_projects", ["project"])
        world.feature(
            "splent_feature_research_projects",
            ["research_line"],
            refines="splent_feature_projects",
        )
        world.feature(
            "splent_feature_grants",
            ["grant"],
            refines="splent_feature_research_projects",
        )

        world.run(["projects", "-y"])

        assert world.result.exit_code == 0, world.out
        assert {"project", "research_line", "grant"} <= set(world.dropped())
        assert world.upgraded()[-1] == "/m/splent_feature_grants"

    def test_undeclared_refiner_on_disk_is_left_alone(self, world):
        world.feature("splent_feature_events", ["event"])
        world.feature(
            "splent_feature_editions",
            ["edition"],
            refines="splent_feature_events",
            declared=False,
        )

        world.run(["events", "-y"])

        assert world.result.exit_code == 0, world.out
        assert "edition" not in world.dropped()
        assert "alembic_splent_feature_editions" not in world.sql()


# ---------------------------------------------------------------------------
# P04-09, P04-11: re-apply failures
# ---------------------------------------------------------------------------


def _fail_for(directory, message):
    def _upgrade(directory=None, **_):
        if directory == directory_to_fail:
            logging.getLogger("alembic").error(message)
            raise SystemExit(1)

    directory_to_fail = directory
    return _upgrade


class TestReapplyFailures:
    def test_full_reset_continues_after_alembic_exit_and_exits_1(self, world):
        world.feature("splent_feature_a", ["a"])
        world.feature("splent_feature_b", ["b"])
        world.feature("splent_feature_c", ["c"])
        world.upgrade.side_effect = _fail_for(
            "/m/splent_feature_b", "Multiple head revisions are present"
        )

        world.run(["-y"])

        assert world.upgraded() == [
            "/m/splent_feature_a",
            "/m/splent_feature_b",
            "/m/splent_feature_c",
        ]
        assert world.result.exit_code == 1
        assert "❌ splent_feature_b: Multiple head revisions are present" in world.out
        assert "Migration re-apply failed for: splent_feature_b" in world.out
        assert "Database reset complete" not in world.out
        _no_traceback(world.out)

    def test_full_reset_exception_exits_1(self, world):
        world.feature("splent_feature_a", ["a"])
        world.feature("splent_feature_b", ["b"])
        world.upgrade.side_effect = [RuntimeError("boom"), None]

        world.run(["-y"])

        assert world.result.exit_code == 1
        assert "Migration re-apply failed for: splent_feature_a" in world.out
        assert "Database reset complete" not in world.out

    def test_single_feature_refiner_failure_exits_1(self, world):
        world.feature("splent_feature_events", ["event"])
        world.feature(
            "splent_feature_editions", ["edition"], refines="splent_feature_events"
        )
        world.upgrade.side_effect = _fail_for(
            "/m/splent_feature_editions", "Table 'edition' already exists"
        )

        world.run(["events", "-y"])

        assert world.result.exit_code == 1
        assert "Migration re-apply failed for: splent_feature_editions" in world.out
        assert "reset complete" not in world.out
        _no_traceback(world.out)

    def test_full_reset_success_exits_0(self, world):
        world.feature("splent_feature_a", ["a"])

        world.run(["-y"])

        assert world.result.exit_code == 0, world.out
        assert "Database reset complete" in world.out

    def test_uploads_failure_warns_and_migrations_still_run(self, world):
        world.feature("splent_feature_a", ["a"])
        world.uploads_errors = ["a.jpg: denied"]

        world.run(["-y"])

        assert world.result.exit_code == 0, world.out
        assert "Uploads were not cleared. The reset continues." in world.out
        assert world.upgraded() == ["/m/splent_feature_a"]


# ---------------------------------------------------------------------------
# P04-13: partial state between the two phases
# ---------------------------------------------------------------------------


class TestPartialState:
    def test_tracking_failure_reports_partial_state(self, world):
        world.feature("splent_feature_notes", ["notes"])
        world.fail_begin_at = 2  # the tracking transaction

        world.run(["notes", "-y"])

        assert world.result.exit_code == 1
        assert "PARTIAL" in world.out
        assert "Dropped so far: notes" in world.out
        assert (
            "Re-run splent db:reset splent_feature_notes once the database is reachable"
            in (world.out)
        )
        world.upgrade.assert_not_called()
        _no_traceback(world.out)

    def test_drop_failure_reports_partial_state(self, world):
        world.feature("splent_feature_notes", ["notes"])
        world.fail_begin_at = 1

        world.run(["notes", "-y"])

        assert world.result.exit_code == 1
        assert "Dropped so far: none" in world.out
        _no_traceback(world.out)


# ---------------------------------------------------------------------------
# Framework followup: malformed product pyproject
# ---------------------------------------------------------------------------


class TestMalformedPyproject:
    @pytest.mark.parametrize("args", [["-y"], ["notes", "-y"]])
    def test_feature_error_is_one_clean_line_before_dropping(self, world, args):
        world.feature("splent_feature_notes", ["notes"])
        world.dirs_error = FeatureError(
            "Failed to parse features: splent_feature_notes is declared with two versions"
        )

        world.run(args)

        assert world.result.exit_code == 1
        pyproject = str(world.product / "pyproject.toml")
        assert f"Cannot read the features of {pyproject}" in world.out
        assert "declared with two versions" in world.out
        world.engine.begin.assert_not_called()
        _no_traceback(world.out)

    def test_invalid_feature_list_is_reported(self, world):
        world.feature("splent_feature_notes", ["notes"])

        with patch.object(
            db_reset_mod,
            "_entry_lookup",
            side_effect=ValueError("features must be a list"),
        ):
            world.run(["notes", "-y"])

        assert world.result.exit_code == 1
        assert "Cannot read the features of" in world.out
        world.engine.begin.assert_not_called()
