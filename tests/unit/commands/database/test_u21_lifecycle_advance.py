"""The manifest states db:upgrade and db:rollback write.

db:upgrade moves a feature to 'migrated', including a feature that ships no
migrations at all; db:rollback moves it back to 'installed' at base and
keeps 'migrated' after a partial rollback.
"""

import contextlib
from unittest.mock import MagicMock, patch

from click.testing import CliRunner
from flask import Flask

from splent_cli.commands.database.db_rollback import db_rollback
from splent_cli.commands.database.db_upgrade import db_upgrade

UP = "splent_cli.commands.database.db_upgrade"
RB = "splent_cli.commands.database.db_rollback"


def _link(product, name, *, migrations, version=None):
    """A product link features/splent_io/<name>[@<version>]/src/splent_io/<name>."""
    leaf = f"{name}@{version}" if version else name
    pkg = product / "features" / "splent_io" / leaf / "src" / "splent_io" / name
    pkg.mkdir(parents=True)
    if migrations:
        (pkg / "migrations" / "versions").mkdir(parents=True)
    return pkg


@contextlib.contextmanager
def _upgrade_env(tmp_path, monkeypatch, *, declared, dirs):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    product = tmp_path / "test_app"
    product.mkdir(exist_ok=True)
    mm = MagicMock()
    mm.get_all_feature_migration_dirs.return_value = dirs
    mm.get_feature_migration_dir.side_effect = lambda f: dirs.get(f)
    mm.get_current_feature_revision.return_value = "head1"
    with (
        patch(f"{UP}.current_app", MagicMock()),
        patch(f"{UP}.PathUtils.get_app_base_dir", return_value=str(product)),
        patch(f"{UP}.MigrationManager", mm),
        patch(f"{UP}.get_features_from_pyproject", return_value=declared),
        patch(f"{UP}.alembic_upgrade", return_value=None),
        patch(f"{UP}.advance_state") as adv,
    ):
        yield product, adv


def _targets(adv):
    return {c.args[2]: c.kwargs["to"] for c in adv.call_args_list}


def test_upgrade_advances_feature_to_migrated(tmp_path, monkeypatch):
    product = tmp_path / "test_app"
    pkg = _link(product, "splent_feature_notes", migrations=True)
    with _upgrade_env(
        tmp_path,
        monkeypatch,
        declared=["splent-io/splent_feature_notes"],
        dirs={"splent_feature_notes": str(pkg / "migrations")},
    ) as (_product, adv):
        result = CliRunner(mix_stderr=False).invoke(db_upgrade, [])

    assert result.exit_code == 0, result.output + result.stderr
    adv.assert_called_once()
    call = adv.call_args
    assert call.args[0] == str(product)
    assert call.args[1] == "test_app"
    assert call.args[2] == "splent_io/splent_feature_notes"
    assert call.kwargs == {
        "to": "migrated",
        "namespace": "splent_io",
        "name": "splent_feature_notes",
        "version": None,
    }


def test_upgrade_marks_features_without_migrations_as_migrated(tmp_path, monkeypatch):
    product = tmp_path / "test_app"
    notes = _link(product, "splent_feature_notes", migrations=True)
    _link(product, "splent_feature_theme", migrations=False, version="v1.0.0")
    with _upgrade_env(
        tmp_path,
        monkeypatch,
        declared=[
            "splent-io/splent_feature_notes",
            "splent-io/splent_feature_theme@v1.0.0",
            # Declared but not linked yet: never marked.
            "splent-io/splent_feature_ghost",
        ],
        dirs={"splent_feature_notes": str(notes / "migrations")},
    ) as (_product, adv):
        result = CliRunner(mix_stderr=False).invoke(db_upgrade, [])

    assert result.exit_code == 0, result.output + result.stderr
    assert _targets(adv) == {
        "splent_io/splent_feature_notes": "migrated",
        "splent_io/splent_feature_theme@v1.0.0": "migrated",
    }


def test_upgrade_with_no_migrations_anywhere_still_marks_features(
    tmp_path, monkeypatch
):
    product = tmp_path / "test_app"
    _link(product, "splent_feature_theme", migrations=False)
    with _upgrade_env(
        tmp_path,
        monkeypatch,
        declared=["splent-io/splent_feature_theme"],
        dirs={},
    ) as (_product, adv):
        result = CliRunner(mix_stderr=False).invoke(db_upgrade, [])

    assert result.exit_code == 0, result.output
    assert "No feature migrations" in result.output
    assert _targets(adv) == {"splent_io/splent_feature_theme": "migrated"}


def test_upgrade_one_feature_without_migrations_is_marked(tmp_path, monkeypatch):
    product = tmp_path / "test_app"
    _link(product, "splent_feature_theme", migrations=False)
    with _upgrade_env(
        tmp_path,
        monkeypatch,
        declared=["splent-io/splent_feature_theme"],
        dirs={},
    ) as (_product, adv):
        result = CliRunner(mix_stderr=False).invoke(db_upgrade, ["theme"])

    assert result.exit_code == 0, result.output
    assert "splent_feature_theme has no migrations" in result.output
    assert _targets(adv) == {"splent_io/splent_feature_theme": "migrated"}


def test_failed_upgrade_does_not_advance(tmp_path, monkeypatch):
    product = tmp_path / "test_app"
    pkg = _link(product, "splent_feature_notes", migrations=True)
    with _upgrade_env(
        tmp_path,
        monkeypatch,
        declared=["splent-io/splent_feature_notes"],
        dirs={"splent_feature_notes": str(pkg / "migrations")},
    ) as (_product, adv):
        with patch(f"{UP}.alembic_upgrade", side_effect=SystemExit(1)):
            result = CliRunner(mix_stderr=False).invoke(db_upgrade, [])

    assert result.exit_code != 0
    adv.assert_not_called()


# ---------------------------------------------------------------------------
# db:rollback
# ---------------------------------------------------------------------------


def _rollback(tmp_path, monkeypatch, *, revision_after, args):
    monkeypatch.setenv("SPLENT_APP", "test_app")
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    mdir = tmp_path / "migs"
    (mdir / "versions").mkdir(parents=True)
    mm = MagicMock()
    mm.get_feature_migration_dir.return_value = str(mdir)
    mm.get_current_feature_revision.return_value = revision_after
    app = Flask(__name__)
    app.extensions["migrate"] = MagicMock()
    with (
        app.app_context(),
        patch(f"{RB}.PathUtils.get_app_base_dir", return_value=str(tmp_path)),
        patch(
            f"{RB}.get_features_from_pyproject",
            return_value=["splent-io/splent_feature_notes"],
        ),
        patch(f"{RB}.MigrationManager", mm),
        patch(f"{RB}.alembic_downgrade", return_value=None),
        patch(f"{RB}._find_dependents", return_value=[]),
        patch(f"{RB}.advance_state") as adv,
    ):
        result = CliRunner(mix_stderr=False).invoke(
            db_rollback, ["splent_feature_notes", *args], input="\n"
        )
    return result, adv


def test_rollback_to_base_regresses_to_installed(tmp_path, monkeypatch):
    result, adv = _rollback(
        tmp_path, monkeypatch, revision_after=None, args=["--to-base"]
    )
    assert result.exit_code == 0, result.output
    adv.assert_called_once()
    assert adv.call_args.args[1:3] == ("test_app", "splent_io/splent_feature_notes")
    assert adv.call_args.kwargs == {
        "to": "installed",
        "namespace": "splent_io",
        "name": "splent_feature_notes",
        "version": None,
    }


def test_partial_rollback_keeps_migrated(tmp_path, monkeypatch):
    result, adv = _rollback(tmp_path, monkeypatch, revision_after="r1", args=[])
    assert result.exit_code == 0, result.output
    adv.assert_called_once()
    assert adv.call_args.kwargs["to"] == "migrated"
