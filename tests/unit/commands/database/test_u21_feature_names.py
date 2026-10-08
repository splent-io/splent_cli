"""db:migrate, db:upgrade and db:rollback read FEATURE the same way.

The org prefix and the version are dropped and a short name gets the
splent_feature_ prefix, so 'splent-io/splent_feature_auth@v1.0.0',
'splent_feature_auth@v1.0.0', 'splent_feature_auth' and 'auth' all name the
package splent_feature_auth before any lookup. db:rollback checks the
declared list by exact package name, never by substring.
"""

import contextlib
import json
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner
from flask import Flask

from splent_cli.commands.database.db_migrate import db_migrate
from splent_cli.commands.database.db_rollback import db_rollback
from splent_cli.commands.database.db_upgrade import (
    db_upgrade,
    normalize_feature_arg,
)

ENTRY = "splent-io/splent_feature_auth@v1.0.0"
KEY = "splent_io/splent_feature_auth@v1.0.0"
FORMS = [
    "splent-io/splent_feature_auth@v1.0.0",
    "splent_feature_auth@v1.0.0",
    "splent_feature_auth",
    "auth",
]


@pytest.mark.parametrize("form", FORMS)
def test_every_accepted_form_reduces_to_the_package_name(form):
    assert normalize_feature_arg(form, [ENTRY]) == "splent_feature_auth"


def test_undeclared_name_still_gets_the_package_form():
    assert normalize_feature_arg("notes", []) == "splent_feature_notes"
    assert (
        normalize_feature_arg("splent-io/splent_feature_notes@v2", [])
        == "splent_feature_notes"
    )


def test_a_declared_name_without_the_prefix_is_kept():
    assert normalize_feature_arg("custom_pkg", ["acme/custom_pkg@v1"]) == "custom_pkg"


def _product(tmp_path, monkeypatch, manifest_features):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    monkeypatch.delenv("SPLENT_DEBUG", raising=False)
    product = tmp_path / "test_app"
    product.mkdir()
    (product / "splent.manifest.json").write_text(
        json.dumps({"schema_version": 1, "features": manifest_features})
    )
    mdir = tmp_path / "migs" / "splent_feature_auth" / "migrations"
    (mdir / "versions").mkdir(parents=True)
    return product, str(mdir)


@pytest.mark.parametrize("form", FORMS)
def test_migrate_namespaced_argument_does_not_bypass_the_pin(
    tmp_path, monkeypatch, form
):
    product, mdir = _product(
        tmp_path,
        monkeypatch,
        {KEY: {"mode": "pinned", "name": "splent_feature_auth", "state": "active"}},
    )
    looked_up = []
    calls = []

    def lookup(name):
        looked_up.append(name)
        return mdir

    mod = "splent_cli.commands.database.db_migrate"
    with (
        patch(f"{mod}.PathUtils.get_app_base_dir", return_value=str(product)),
        patch(f"{mod}.MigrationManager.get_feature_migration_dir", side_effect=lookup),
        patch(f"{mod}.get_features_from_pyproject", return_value=[ENTRY]),
        patch(f"{mod}.alembic_migrate", side_effect=lambda **kw: calls.append(kw)),
    ):
        result = CliRunner(mix_stderr=False).invoke(db_migrate, [form])

    assert result.exit_code == 0, result.output
    assert "skipping splent_feature_auth (pinned" in result.output
    assert calls == []
    assert looked_up == ["splent_feature_auth"]


@pytest.mark.parametrize("form", FORMS)
def test_upgrade_records_the_package_name(tmp_path, monkeypatch, form):
    product, mdir = _product(tmp_path, monkeypatch, {})
    app = MagicMock()
    mod = "splent_cli.commands.database.db_upgrade"
    with (
        patch(f"{mod}.current_app", app),
        patch(f"{mod}.PathUtils.get_app_base_dir", return_value=str(product)),
        patch(f"{mod}.MigrationManager") as mm,
        patch(f"{mod}.get_features_from_pyproject", return_value=[ENTRY]),
        patch(f"{mod}.alembic_upgrade", return_value=None),
        patch(f"{mod}.advance_state") as adv,
    ):
        mm.get_feature_migration_dir.return_value = mdir
        mm.get_current_feature_revision.return_value = "rev1"
        result = CliRunner(mix_stderr=False).invoke(db_upgrade, [form])

    assert result.exit_code == 0, result.output + result.stderr
    mm.get_feature_migration_dir.assert_called_once_with("splent_feature_auth")
    mm.update_feature_status.assert_called_once_with(app, "splent_feature_auth", "rev1")
    assert adv.call_args.args[2] == KEY
    assert adv.call_args.kwargs["to"] == "migrated"


# ---------------------------------------------------------------------------
# db:rollback
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _rollback_env(tmp_path, monkeypatch, *, declared, mm):
    monkeypatch.setenv("SPLENT_APP", "test_app")
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    app = Flask(__name__)
    app.extensions["migrate"] = MagicMock()
    mod = "splent_cli.commands.database.db_rollback"
    with (
        app.app_context(),
        patch(f"{mod}.PathUtils.get_app_base_dir", return_value=str(tmp_path)),
        patch(f"{mod}.get_features_from_pyproject", return_value=declared),
        patch(f"{mod}.MigrationManager", mm),
        patch(f"{mod}.alembic_downgrade") as down,
        patch(f"{mod}._find_dependents", return_value=[]),
        patch(f"{mod}.advance_state") as adv,
    ):
        yield down, adv


@pytest.mark.parametrize(
    "form",
    [
        "splent-io/splent_feature_notes@v1.0.0",
        "splent_feature_notes@v1.0.0",
        "splent_feature_notes",
        "notes",
    ],
)
def test_rollback_namespaced_argument_uses_the_package_name(
    tmp_path, monkeypatch, form
):
    mdir = tmp_path / "notes_migs"
    (mdir / "versions").mkdir(parents=True)
    mm = MagicMock()
    mm.get_feature_migration_dir.return_value = str(mdir)
    mm.get_current_feature_revision.return_value = "rev_prev"
    with _rollback_env(
        tmp_path,
        monkeypatch,
        declared=["splent-io/splent_feature_notes"],
        mm=mm,
    ) as (down, adv):
        result = CliRunner(mix_stderr=False).invoke(db_rollback, [form])

    assert result.exit_code == 0, result.output + result.stderr
    mm.get_feature_migration_dir.assert_called_with("splent_feature_notes")
    for call in mm.get_current_feature_revision.call_args_list:
        assert call.args[0] == "splent_feature_notes"
    mm.update_feature_status.assert_called_once()
    assert mm.update_feature_status.call_args.args[1] == "splent_feature_notes"
    assert "splent_feature_notes → rev_prev" in result.output
    adv.assert_called_once()
    assert adv.call_args.kwargs["to"] == "migrated"


def test_orphan_detected_when_a_longer_name_is_declared(tmp_path, monkeypatch):
    """'splent_feature_notes' is undeclared even though
    'splent_feature_notes_tags' is: the orphan cleanup must be reachable."""
    mm = MagicMock()
    mm.get_feature_migration_dir.return_value = None
    mm.get_all_status.return_value = [("splent_feature_notes", "rev1")]
    with _rollback_env(
        tmp_path,
        monkeypatch,
        declared=["splent-io/splent_feature_notes_tags@v1.0.0"],
        mm=mm,
    ) as (down, _adv):
        result = CliRunner(mix_stderr=False).invoke(
            db_rollback, ["splent_feature_notes"], input="y\n"
        )

    assert result.exit_code == 0, result.output
    assert "orphan" in result.output
    mm.delete_feature_status.assert_called_once()
    assert mm.delete_feature_status.call_args.args[1] == "splent_feature_notes"
    down.assert_not_called()


def test_undeclared_prefix_of_a_declared_feature_is_rejected(tmp_path, monkeypatch):
    """'auth' must not count as declared because 'splent_feature_oauth' is."""
    mm = MagicMock()
    mm.get_feature_migration_dir.return_value = None
    mm.get_all_status.return_value = []
    with _rollback_env(
        tmp_path,
        monkeypatch,
        declared=["splent-io/splent_feature_oauth@v1.0.0"],
        mm=mm,
    ) as (down, _adv):
        result = CliRunner(mix_stderr=False).invoke(db_rollback, ["auth"])

    assert result.exit_code == 1
    assert "'splent_feature_auth' is not declared in this product" in result.output
    assert "nothing to roll back" not in result.output
    down.assert_not_called()
