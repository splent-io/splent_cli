"""feature:release refuses a feature with SQL or XSS sinks.

The release stops before it changes anything, as it does for a revision
id no database can record, and --skip-checks does not skip it: a reviewed
exception is marked on its line instead. The dry run reports the same
findings as a blocker.
"""

from unittest.mock import patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature.feature_release import _refuse_security_findings

NAME = "splent_feature_notes"

SQL = (
    "from sqlalchemy import text\n\n"
    "def run(conn, q):\n"
    "    return conn.execute(text(f'SELECT * FROM t WHERE a = {q}'))\n"
)
HANDLER = '<button onclick="go()">x</button>\n'


def _feature(root, name=NAME, files=None):
    feature = root / name
    package = feature / "src" / "splent_io" / name
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (feature / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\nversion = "1.0.0"\n[tool.splent.contract]\n'
    )
    for relative, text in (files or {}).items():
        path = package / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return feature


# ── feature:release ───────────────────────────────────────────────────


def test_the_release_stops_before_anything_changes(tmp_path, capsys):
    feature = _feature(
        tmp_path,
        files={"routes.py": SQL, "templates/notes/index.html": HANDLER},
    )
    before = (feature / "pyproject.toml").read_text()

    with pytest.raises(SystemExit) as exc:
        _refuse_security_findings(str(feature), NAME)

    out = capsys.readouterr().out
    assert exc.value.code == 1
    assert f"{NAME} has 2 SQL or XSS sink(s) the toolchain refuses" in out
    assert "routes.py:4 [sql-from-string]" in out
    assert "templates/notes/index.html:1 [inline-handler]" in out
    assert "addEventListener" in out
    assert "# splent: allow <rule>" in out
    assert "No version bump, no commit, no tag, no release." in out
    assert (feature / "pyproject.toml").read_text() == before


def test_the_release_goes_on_when_there_is_none(tmp_path):
    _refuse_security_findings(
        str(_feature(tmp_path, files={"routes.py": "x = 1\n"})), NAME
    )


def test_the_release_goes_on_past_a_reviewed_exception(tmp_path):
    allowed = SQL.replace("}'))\n", "}'))  # splent: allow sql-from-string\n")
    _refuse_security_findings(
        str(_feature(tmp_path, files={"routes.py": allowed})), NAME
    )


def test_the_release_refuses_it_before_the_version_is_asked(tmp_path, monkeypatch):
    """The gate runs with the other refusals, before the version, the
    channels and the pipeline, and --skip-checks does not skip it."""
    from splent_cli.commands.feature import feature_release as module

    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    (tmp_path / "test_app").mkdir()
    (tmp_path / "test_app" / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\n'
    )
    (tmp_path / ".env").write_text("SPLENT_APP=test_app\n")
    _feature(tmp_path, files={"routes.py": SQL})

    with (
        patch.object(module, "_refuse_invalid_requirements"),
        patch.object(module.release, "confirm_single_channel") as confirm,
        patch.object(module.release, "run_release_pipeline") as pipeline,
    ):
        result = CliRunner().invoke(
            module.feature_release, [NAME, "v1.1.0", "--skip-checks"]
        )

    assert result.exit_code == 1, result.output
    assert "SQL or XSS sink(s) the toolchain refuses" in result.output
    confirm.assert_not_called()
    pipeline.assert_not_called()


def test_the_dry_run_blocks_it(tmp_path):
    from splent_cli.services import release_dry_run

    feature = _feature(tmp_path, files={"templates/notes/x.html": HANDLER})
    with (
        patch.object(release_dry_run, "_check_git"),
        patch.object(release_dry_run, "_check_channels"),
        patch.object(release_dry_run, "_build_in_copy"),
    ):
        r = release_dry_run.rehearse_feature_release(
            feature_path=str(feature),
            namespace="splent_io",
            feature_name=NAME,
            version="v1.1.0",
            repo=f"splent-io/{NAME}",
            git_state=release_dry_run.GitState(is_repo=True),
            channels=(),
            skip_checks=True,
            workspace=str(tmp_path),
            product=None,
            attach=False,
        )

    assert any("1 SQL or XSS sink(s) the toolchain refuses" in b for b in r.blockers)


def test_the_dry_run_passes_a_clean_feature(tmp_path, capsys):
    from splent_cli.services import release_dry_run

    r = release_dry_run.Rehearsal()
    release_dry_run._check_security(r, str(_feature(tmp_path)), NAME)

    assert r.blockers == []
    assert "no SQL or XSS sink" in capsys.readouterr().out
