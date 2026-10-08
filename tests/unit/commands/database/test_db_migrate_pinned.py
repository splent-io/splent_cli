"""db:migrate skips a pinned feature quietly instead of printing a red error.

lifecycle.require_editable prints the red "pinned (read-only), run
feature:unlock" block and exits, which is right for commands that refuse to
go on. db:migrate just moves to the next feature, so it only notes the skip.
"""

import json
import os
from unittest.mock import patch

from click.testing import CliRunner

from splent_cli.commands.database.db_migrate import db_migrate

ENTRY = "splent-io/splent_feature_auth@v1.0.0"
KEY = "splent_io/splent_feature_auth@v1.0.0"


def _product(tmp_path, monkeypatch, manifest_features=None):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    monkeypatch.delenv("SPLENT_DEBUG", raising=False)
    product = tmp_path / "test_app"
    product.mkdir()
    if manifest_features is not None:
        (product / "splent.manifest.json").write_text(
            json.dumps({"schema_version": 1, "features": manifest_features})
        )
    mdir = tmp_path / "features" / "splent_feature_auth" / "migrations"
    (mdir / "versions").mkdir(parents=True)
    return str(mdir)


def _run(mdir, entries, fake_migrate):
    with (
        patch(
            "splent_cli.commands.database.db_migrate."
            "MigrationManager.get_feature_migration_dir",
            return_value=mdir,
        ),
        patch(
            "splent_cli.commands.database.db_migrate.get_features_from_pyproject",
            return_value=entries,
        ),
        patch(
            "splent_cli.commands.database.db_migrate.alembic_migrate",
            side_effect=fake_migrate,
        ),
    ):
        return CliRunner(mix_stderr=False).invoke(db_migrate, ["splent_feature_auth"])


def test_pinned_feature_is_skipped_with_a_dim_note(tmp_path, monkeypatch):
    mdir = _product(
        tmp_path,
        monkeypatch,
        {KEY: {"mode": "pinned", "name": "splent_feature_auth", "state": "active"}},
    )
    calls = []

    result = _run(mdir, [ENTRY], lambda **kw: calls.append(kw))

    assert result.exit_code == 0
    assert (
        "  skipping splent_feature_auth (pinned, run feature:unlock to generate "
        "migrations for it)" in result.output
    )
    assert "❌" not in result.output
    assert "read-only" not in result.output
    assert calls == []


def test_versioned_entry_unknown_to_the_manifest_is_treated_as_pinned(
    tmp_path, monkeypatch
):
    mdir = _product(tmp_path, monkeypatch, manifest_features={})
    calls = []

    result = _run(mdir, [ENTRY], lambda **kw: calls.append(kw))

    assert result.exit_code == 0
    assert "skipping splent_feature_auth (pinned" in result.output
    assert calls == []


def test_editable_feature_still_gets_a_migration(tmp_path, monkeypatch):
    mdir = _product(
        tmp_path,
        monkeypatch,
        {
            "splent_io/splent_feature_auth": {
                "mode": "editable",
                "name": "splent_feature_auth",
            }
        },
    )
    versions = os.path.join(mdir, "versions")

    def fake_migrate(directory=None, message=None):
        with open(os.path.join(versions, "0001_auth.py"), "w") as f:
            f.write(
                "def upgrade():\n    op.add_column('t', sa.Column('c'))\n\n"
                "def downgrade():\n    op.drop_column('t', 'c')\n"
            )

    result = _run(mdir, ["splent-io/splent_feature_auth"], fake_migrate)

    assert result.exit_code == 0
    assert "skipping" not in result.output
    assert "new migration generated" in result.output
