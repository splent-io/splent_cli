"""db:rollback: --to-base, pinned snapshots, alembic exits, UVL dependents.

flask_migrate turns alembic's CommandError into sys.exit(1), so the mocks
raise SystemExit(1) the way production does.
"""

import contextlib
import json
import logging
import os
from unittest.mock import MagicMock, patch

from click.testing import CliRunner
from flask import Flask

from splent_cli.commands.database.db_rollback import _find_dependents, db_rollback

MOD = "splent_cli.commands.database.db_rollback"


@contextlib.contextmanager
def _env(tmp_path, monkeypatch, *, declared, mm, downgrade, dependents=()):
    monkeypatch.setenv("SPLENT_APP", "test_app")
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.delenv("SPLENT_DEBUG", raising=False)
    app = Flask(__name__)
    app.extensions["migrate"] = MagicMock()
    with (
        app.app_context(),
        patch(f"{MOD}.PathUtils.get_app_base_dir", return_value=str(tmp_path)),
        patch(f"{MOD}.get_features_from_pyproject", return_value=declared),
        patch(f"{MOD}.MigrationManager", mm),
        patch(f"{MOD}.alembic_downgrade", side_effect=downgrade) as down,
        patch(f"{MOD}._find_dependents", return_value=list(dependents)),
        patch(f"{MOD}.advance_state") as adv,
    ):
        yield down, adv


def _mm(mdirs, revisions):
    mm = MagicMock()
    mm.get_feature_migration_dir.side_effect = lambda f: mdirs.get(f)
    mm.get_all_status.return_value = []
    mm.get_current_feature_revision.side_effect = lambda f, _e: revisions.get(f)
    return mm


def _migs(tmp_path, name, files=("001_a.py", "002_b.py")):
    versions = tmp_path / name / "versions"
    versions.mkdir(parents=True)
    for f in files:
        (versions / f).write_text("# migration\n")
    return str(tmp_path / name), versions


# ---------------------------------------------------------------------------
# P04-17: --to-base
# ---------------------------------------------------------------------------


def test_rollback_to_base_uses_base_revision(tmp_path, monkeypatch):
    mdir, _ = _migs(tmp_path, "core")
    revisions = {"splent_feature_core": None}
    seen = []

    def downgrade(directory=None, revision=None):
        seen.append(revision)

    with _env(
        tmp_path,
        monkeypatch,
        declared=["splent_feature_core"],
        mm=_mm({"splent_feature_core": mdir}, revisions),
        downgrade=downgrade,
    ):
        result = CliRunner(mix_stderr=False).invoke(
            db_rollback, ["splent_feature_core", "--to-base"], input="\n"
        )

    assert result.exit_code == 0, result.output + result.stderr
    assert seen == ["base"]
    assert "splent_feature_core → base" in result.output


def test_cascade_to_base_takes_dependents_to_base_too(tmp_path, monkeypatch):
    core, _ = _migs(tmp_path, "core")
    dep, _ = _migs(tmp_path, "dep")
    applied = {"splent_feature_core": "c2", "splent_feature_dep": "d1"}
    seen = []

    def downgrade(directory=None, revision=None):
        seen.append((os.path.basename(directory), revision))
        name = "splent_feature_dep" if directory == dep else "splent_feature_core"
        applied[name] = None

    mm = _mm(
        {"splent_feature_core": core, "splent_feature_dep": dep},
        applied,
    )
    with _env(
        tmp_path,
        monkeypatch,
        declared=["splent_feature_core", "splent_feature_dep"],
        mm=mm,
        downgrade=downgrade,
        dependents=["splent_feature_dep"],
    ):
        result = CliRunner(mix_stderr=False).invoke(
            db_rollback,
            ["splent_feature_core", "--to-base", "--cascade"],
            input="\n",
        )

    assert result.exit_code == 0, result.output + result.stderr
    assert seen == [("dep", "base"), ("core", "base")]


def test_to_base_and_steps_together_are_refused(tmp_path, monkeypatch):
    mdir, _ = _migs(tmp_path, "core")
    with _env(
        tmp_path,
        monkeypatch,
        declared=["splent_feature_core"],
        mm=_mm({"splent_feature_core": mdir}, {}),
        downgrade=None,
    ) as (down, _adv):
        result = CliRunner(mix_stderr=False).invoke(
            db_rollback, ["splent_feature_core", "--to-base", "--steps", "3"]
        )

    assert result.exit_code != 0
    assert "--steps or --to-base" in (result.output + result.stderr)
    down.assert_not_called()


def test_steps_still_builds_a_relative_revision(tmp_path, monkeypatch):
    mdir, _ = _migs(tmp_path, "core")
    seen = []
    with _env(
        tmp_path,
        monkeypatch,
        declared=["splent_feature_core"],
        mm=_mm({"splent_feature_core": mdir}, {"splent_feature_core": "r1"}),
        downgrade=lambda directory=None, revision=None: seen.append(revision),
    ):
        result = CliRunner(mix_stderr=False).invoke(
            db_rollback, ["splent_feature_core", "--steps", "2"]
        )

    assert result.exit_code == 0, result.output
    assert seen == ["-2"]


# ---------------------------------------------------------------------------
# P04-04: a pinned snapshot never loses its migration files
# ---------------------------------------------------------------------------


def test_pinned_feature_rollback_to_base_never_offers_deletion(tmp_path, monkeypatch):
    mdir, versions = _migs(tmp_path, "auth")
    (tmp_path / "splent.manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "features": {
                    "splent_io/splent_feature_auth@v1.0.0": {
                        "mode": "pinned",
                        "name": "splent_feature_auth",
                        "state": "migrated",
                    }
                },
            }
        )
    )
    before = sorted(os.listdir(versions))
    with _env(
        tmp_path,
        monkeypatch,
        declared=["splent-io/splent_feature_auth@v1.0.0"],
        mm=_mm({"splent_feature_auth": mdir}, {"splent_feature_auth": None}),
        downgrade=lambda **kw: None,
    ) as (down, adv):
        result = CliRunner(mix_stderr=False).invoke(
            db_rollback, ["splent_feature_auth", "--to-base"], input="y\ny\n"
        )

    assert result.exit_code == 0, result.output + result.stderr
    # The rollback itself happened.
    down.assert_called_once()
    assert adv.call_args.kwargs["to"] == "installed"
    # The deletion offer did not.
    assert "irreversible" not in result.output.lower()
    assert "Permanently delete" not in result.output
    assert "feature:unlock splent_feature_auth" in result.output
    assert sorted(os.listdir(versions)) == before


def test_versioned_entry_unknown_to_the_manifest_is_pinned_too(tmp_path, monkeypatch):
    mdir, versions = _migs(tmp_path, "auth")
    before = sorted(os.listdir(versions))
    with _env(
        tmp_path,
        monkeypatch,
        declared=["splent-io/splent_feature_auth@v1.0.0"],
        mm=_mm({"splent_feature_auth": mdir}, {"splent_feature_auth": None}),
        downgrade=lambda **kw: None,
    ):
        result = CliRunner(mix_stderr=False).invoke(
            db_rollback, ["splent_feature_auth"], input="y\n"
        )

    assert result.exit_code == 0, result.output
    assert "Permanently delete" not in result.output
    assert sorted(os.listdir(versions)) == before


def test_editable_feature_still_gets_the_deletion_offer(tmp_path, monkeypatch):
    mdir, versions = _migs(tmp_path, "notes")
    with _env(
        tmp_path,
        monkeypatch,
        declared=["splent-io/splent_feature_notes"],
        mm=_mm({"splent_feature_notes": mdir}, {"splent_feature_notes": None}),
        downgrade=lambda **kw: None,
    ):
        result = CliRunner(mix_stderr=False).invoke(
            db_rollback, ["splent_feature_notes"], input="y\n"
        )

    assert result.exit_code == 0, result.output
    assert "Permanently delete" in result.output
    assert os.listdir(versions) == []


# ---------------------------------------------------------------------------
# P04-10: alembic's sys.exit lands in the partial-state branches
# ---------------------------------------------------------------------------


def _log_and_exit(message):
    def _fail(**_kw):
        logging.getLogger("flask_migrate").error(message)
        raise SystemExit(1)

    return _fail


def test_dependent_sys_exit_reports_partial_state(tmp_path, monkeypatch):
    core, _ = _migs(tmp_path, "core")
    dep_a, _ = _migs(tmp_path, "dep_a")
    dep_b, _ = _migs(tmp_path, "dep_b")
    mm = _mm(
        {
            "splent_feature_core": core,
            "splent_feature_a": dep_a,
            "splent_feature_b": dep_b,
        },
        {"splent_feature_a": "a1", "splent_feature_b": "b1"},
    )
    fail = _log_and_exit("Error: Relative revision -2 didn't produce 2 migrations")

    def downgrade(directory=None, revision=None):
        if directory == dep_a:
            fail()

    with _env(
        tmp_path,
        monkeypatch,
        declared=["splent_feature_core", "splent_feature_a", "splent_feature_b"],
        mm=mm,
        downgrade=downgrade,
        dependents=["splent_feature_a", "splent_feature_b"],
    ) as (down, _adv):
        result = CliRunner(mix_stderr=False).invoke(
            db_rollback, ["splent_feature_core", "--cascade", "--steps", "2"]
        )

    combined = result.output + result.stderr
    assert result.exit_code == 1
    assert "❌ splent_feature_a" in combined
    assert "Relative revision -2" in combined
    assert "Partial rollback" in combined
    assert "'splent_feature_core' was NOT rolled back" in combined
    assert "Already rolled back (not restored): splent_feature_b" in combined
    assert "splent db:upgrade" in combined
    assert "Traceback" not in combined
    # The target was never touched after the failure.
    assert down.call_count == 2


def test_target_sys_exit_after_dependents_explains_mixed_state(tmp_path, monkeypatch):
    core, _ = _migs(tmp_path, "core")
    dep, _ = _migs(tmp_path, "dep")
    mm = _mm(
        {"splent_feature_core": core, "splent_feature_dep": dep},
        {"splent_feature_dep": "d1", "splent_feature_core": "c1"},
    )

    def downgrade(directory=None, revision=None):
        if directory == core:
            raise SystemExit(1)

    with _env(
        tmp_path,
        monkeypatch,
        declared=["splent_feature_core", "splent_feature_dep"],
        mm=mm,
        downgrade=downgrade,
        dependents=["splent_feature_dep"],
    ):
        result = CliRunner(mix_stderr=False).invoke(
            db_rollback, ["splent_feature_core", "--cascade"]
        )

    combined = result.output + result.stderr
    assert result.exit_code == 1
    assert "❌ splent_feature_core" in combined
    assert "alembic exited without reporting an error" in combined
    assert "mixed state" in combined
    assert "splent db:upgrade splent_feature_dep" in combined
    assert "Traceback" not in combined


def test_lone_target_sys_exit_is_reported(tmp_path, monkeypatch):
    core, _ = _migs(tmp_path, "core")
    with _env(
        tmp_path,
        monkeypatch,
        declared=["splent_feature_core"],
        mm=_mm({"splent_feature_core": core}, {"splent_feature_core": "c1"}),
        downgrade=_log_and_exit("Error: boom"),
    ) as (_down, adv):
        result = CliRunner(mix_stderr=False).invoke(
            db_rollback, ["splent_feature_core"]
        )

    assert result.exit_code == 1
    assert "❌ splent_feature_core: Error: boom" in result.output
    adv.assert_not_called()


# ---------------------------------------------------------------------------
# P04-26: _find_dependents on a real UVL
# ---------------------------------------------------------------------------

UVL = """features
    shop
        mandatory
            core {org 'splent-io', package 'splent_feature_core'}
        optional
            a {org 'splent-io', package 'splent_feature_a'}
            b {org 'splent-io', package 'splent_feature_b'}
            c {org 'splent-io', package 'splent_feature_c'}

constraints
    c => core
    b => a
    a => core
"""


def _uvl_product(tmp_path):
    product = tmp_path / "shop_app"
    (product / "uvl").mkdir(parents=True)
    (product / "uvl" / "shop.uvl").write_text(UVL)
    (product / "pyproject.toml").write_text(
        '[project]\nname = "shop_app"\n\n[tool.splent.uvl]\nfile = "shop.uvl"\n'
    )
    return str(product)


def test_find_dependents_returns_only_direct_dependents_in_constraint_order(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    product = _uvl_product(tmp_path)
    with patch("splent_cli.services.spl_store.product_uvl", return_value=None):
        assert _find_dependents("splent_feature_core", product) == [
            "splent_feature_c",
            "splent_feature_a",
        ]
        assert _find_dependents("splent_feature_a", product) == ["splent_feature_b"]
        assert _find_dependents("splent_feature_b", product) == []


def test_find_dependents_prefers_the_spl_store_model(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    product = _uvl_product(tmp_path)
    other = tmp_path / "other.uvl"
    other.write_text(UVL.replace("c => core", "b => core"))
    with patch("splent_cli.services.spl_store.product_uvl", return_value=str(other)):
        assert _find_dependents("splent_feature_core", product) == [
            "splent_feature_b",
            "splent_feature_a",
        ]


def test_find_dependents_without_uvl_returns_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    product = tmp_path / "bare_app"
    product.mkdir()
    (product / "pyproject.toml").write_text('[project]\nname = "bare_app"\n')
    with patch("splent_cli.services.spl_store.product_uvl", return_value=None):
        assert _find_dependents("splent_feature_core", str(product)) == []
