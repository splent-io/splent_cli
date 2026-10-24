"""db:status: the six documented states, the counts, the orphan hint, and the
head read from the migration scripts on disk."""

import os
from unittest.mock import MagicMock, patch

from click.testing import CliRunner

from splent_cli.commands.database import db_status as status_mod
from splent_cli.commands.database.db_status import _get_filesystem_head, db_status
from splent_framework.managers.feature_loader import FeatureError

MOD = "splent_cli.commands.database.db_status"


def _script(versions, fname, header):
    versions.mkdir(parents=True, exist_ok=True)
    (versions / fname).write_text(
        header + "\n\ndef upgrade():\n    pass\n\n\ndef downgrade():\n    pass\n"
    )


def _chain(tmp_path, name, revisions):
    """A migrations dir whose scripts form a linear chain ending at the last."""
    mdir = tmp_path / "migs" / name
    down = None
    for rev in revisions:
        header = f"revision = '{rev}'\ndown_revision = " + (
            f"'{down}'" if down else "None"
        )
        _script(mdir / "versions", f"{rev}.py", header)
        down = rev
    (mdir / "versions").mkdir(parents=True, exist_ok=True)
    return str(mdir)


# ---------------------------------------------------------------------------
# _get_filesystem_head
# ---------------------------------------------------------------------------


def test_filesystem_head_follows_down_revision_chain(tmp_path):
    mdir = _chain(tmp_path, "notes", ["r1", "r2", "r3"])
    assert _get_filesystem_head(mdir) == "r3"


def test_filesystem_head_accepts_typed_revision_declarations(tmp_path):
    versions = tmp_path / "m" / "versions"
    _script(
        versions,
        "a.py",
        "revision: str = 'aaa111'\ndown_revision: Union[str, None] = None",
    )
    _script(
        versions,
        "b.py",
        "revision: str = 'bbb222'\n"
        "down_revision: Union[str, Sequence[str], None] = 'aaa111'",
    )
    assert _get_filesystem_head(str(tmp_path / "m")) == "bbb222"


def test_filesystem_head_reads_merge_down_revisions(tmp_path):
    versions = tmp_path / "m" / "versions"
    _script(versions, "a.py", "revision = 'a'\ndown_revision = None")
    _script(versions, "b.py", "revision = 'b'\ndown_revision = 'a'")
    _script(versions, "c.py", "revision = 'c'\ndown_revision = 'a'")
    _script(versions, "m.py", "revision = 'm'\ndown_revision = ('b', 'c')")
    assert _get_filesystem_head(str(tmp_path / "m")) == "m"


def test_filesystem_head_is_deterministic_with_two_heads(tmp_path, monkeypatch):
    versions = tmp_path / "m" / "versions"
    _script(versions, "a.py", "revision = 'a'\ndown_revision = None")
    _script(versions, "z.py", "revision = 'zz'\ndown_revision = 'a'")
    _script(versions, "y.py", "revision = 'bb'\ndown_revision = 'a'")
    real = os.listdir
    heads = set()
    for order in (sorted, lambda x: sorted(x, reverse=True)):
        monkeypatch.setattr(status_mod.os, "listdir", lambda p, _o=order: _o(real(p)))
        heads.add(_get_filesystem_head(str(tmp_path / "m")))
    assert heads == {"bb"}


def test_filesystem_head_without_versions_is_none(tmp_path):
    assert _get_filesystem_head(str(tmp_path / "nothing")) is None


# ---------------------------------------------------------------------------
# db:status table
# ---------------------------------------------------------------------------


def _invoke(tmp_path, monkeypatch, *, rows, dirs, declared, dirs_error=None, args=()):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    product = tmp_path / "test_app"
    product.mkdir(exist_ok=True)
    feats = ", ".join(f'"{d}"' for d in declared)
    (product / "pyproject.toml").write_text(
        f'[project]\nname = "test_app"\n\n[tool.splent]\nfeatures = [{feats}]\n'
    )
    mm = MagicMock()
    mm.get_all_status.return_value = rows
    if dirs_error is not None:
        mm.get_all_feature_migration_dirs.side_effect = dirs_error
    else:
        mm.get_all_feature_migration_dirs.return_value = dirs
    with patch(f"{MOD}.current_app", MagicMock()), patch(f"{MOD}.MigrationManager", mm):
        return CliRunner(mix_stderr=False).invoke(db_status, list(args))


def _line(output, feat):
    return next(line for line in output.splitlines() if f"  {feat} " in line)


def _six_states(tmp_path):
    rows = [
        ("splent_feature_synced", "s2"),
        ("splent_feature_pending", "p1"),
        ("splent_feature_gone", "g1"),
        ("splent_feature_nofiles", "n1"),
        ("splent_feature_none", None),
    ]
    dirs = {
        "splent_feature_synced": _chain(tmp_path, "synced", ["s1", "s2"]),
        "splent_feature_pending": _chain(tmp_path, "pending", ["p1", "p2"]),
        "splent_feature_fresh": _chain(tmp_path, "fresh", ["f1"]),
        "splent_feature_none": _chain(tmp_path, "none", []),
    }
    declared = [
        "splent-io/splent_feature_synced@v1.0.0",
        "splent-io/splent_feature_pending",
        "splent-io/splent_feature_fresh",
        "splent-io/splent_feature_nofiles@v2.0.0",
        "splent-io/splent_feature_none",
    ]
    return rows, dirs, declared


def test_status_renders_every_documented_state(tmp_path, monkeypatch):
    rows, dirs, declared = _six_states(tmp_path)
    result = _invoke(tmp_path, monkeypatch, rows=rows, dirs=dirs, declared=declared)

    assert result.exit_code == 0, result.output + result.stderr
    out = result.output
    assert "synced" in _line(out, "splent_feature_synced")
    assert "pending" in _line(out, "splent_feature_pending")
    assert "p2" in _line(out, "splent_feature_pending")
    assert "orphan" in _line(out, "splent_feature_gone")
    assert "no files" in _line(out, "splent_feature_nofiles")
    assert "not applied" in _line(out, "splent_feature_fresh")
    assert "none" in _line(out, "splent_feature_none")


def test_orphans_are_not_counted_as_out_of_sync(tmp_path, monkeypatch):
    rows, dirs, declared = _six_states(tmp_path)
    result = _invoke(tmp_path, monkeypatch, rows=rows, dirs=dirs, declared=declared)

    # pending + no files + not applied, never the orphan or the synced one.
    assert "3 feature(s) out of sync" in result.output
    assert "1 orphan(s) in DB no longer declared: splent_feature_gone" in (
        result.output
    )


def test_orphan_hint_names_db_rollback(tmp_path, monkeypatch):
    rows, dirs, declared = _six_states(tmp_path)
    result = _invoke(tmp_path, monkeypatch, rows=rows, dirs=dirs, declared=declared)
    assert "splent db:rollback <feature>" in result.output


def test_all_synced_prints_no_counts(tmp_path, monkeypatch):
    dirs = {"splent_feature_synced": _chain(tmp_path, "synced", ["s1"])}
    result = _invoke(
        tmp_path,
        monkeypatch,
        rows=[("splent_feature_synced", "s1")],
        dirs=dirs,
        declared=["splent-io/splent_feature_synced"],
    )
    assert result.exit_code == 0
    assert "out of sync" not in result.output
    assert "orphan" not in result.output


class TestCheck:
    """--check stops a start whose schema is behind its code (PL-7)."""

    def test_a_feature_out_of_sync_exits_1(self, tmp_path, monkeypatch):
        rows, dirs, declared = _six_states(tmp_path)
        result = _invoke(
            tmp_path,
            monkeypatch,
            rows=rows,
            dirs=dirs,
            declared=declared,
            args=["--check"],
        )
        assert result.exit_code == 1
        assert "3 feature(s) out of sync" in result.output

    def test_at_head_with_an_orphan_exits_0(self, tmp_path, monkeypatch):
        result = _invoke(
            tmp_path,
            monkeypatch,
            rows=[("splent_feature_synced", "s1"), ("splent_feature_gone", "g1")],
            dirs={"splent_feature_synced": _chain(tmp_path, "synced", ["s1"])},
            declared=["splent-io/splent_feature_synced"],
            args=["--check"],
        )
        assert result.exit_code == 0, result.output
        assert "orphan" in result.output

    def test_without_it_out_of_sync_still_exits_0(self, tmp_path, monkeypatch):
        rows, dirs, declared = _six_states(tmp_path)
        result = _invoke(tmp_path, monkeypatch, rows=rows, dirs=dirs, declared=declared)
        assert result.exit_code == 0


def test_db_revision_on_either_of_two_heads_is_synced(tmp_path, monkeypatch):
    mdir = tmp_path / "branches"
    versions = mdir / "versions"
    _script(versions, "a.py", "revision = 'a'\ndown_revision = None")
    _script(versions, "b.py", "revision = 'bb'\ndown_revision = 'a'")
    _script(versions, "z.py", "revision = 'zz'\ndown_revision = 'a'")
    result = _invoke(
        tmp_path,
        monkeypatch,
        rows=[("splent_feature_x", "zz")],
        dirs={"splent_feature_x": str(mdir)},
        declared=["splent-io/splent_feature_x"],
    )
    assert "synced" in _line(result.output, "splent_feature_x")


def test_unreadable_splent_migrations_exits_1(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    mm = MagicMock()
    mm.get_all_status.side_effect = RuntimeError("no such table")
    with patch(f"{MOD}.current_app", MagicMock()), patch(f"{MOD}.MigrationManager", mm):
        result = CliRunner(mix_stderr=False).invoke(db_status, [])
    assert result.exit_code == 1
    assert "Could not read splent_migrations" in result.output


def test_malformed_pyproject_is_one_clean_line(tmp_path, monkeypatch):
    result = _invoke(
        tmp_path,
        monkeypatch,
        rows=[],
        dirs={},
        declared=[],
        dirs_error=FeatureError("Failed to parse features: Invalid TOML"),
    )
    combined = result.output + result.stderr
    assert result.exit_code == 1
    assert "Cannot read the features of" in combined
    assert os.path.join("test_app", "pyproject.toml") in combined
    assert "Invalid TOML" in combined
    assert "Traceback" not in combined
