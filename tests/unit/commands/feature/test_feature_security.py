"""feature:security lists the SQL and XSS sinks of one feature or of
every editable one, and exits 1 when there is any.
"""

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature.feature_security import feature_security

NAME = "splent_feature_notes"

SQL = (
    "from sqlalchemy import text\n\n"
    "def run(conn, q):\n"
    "    return conn.execute(text(f'SELECT * FROM t WHERE a = {q}'))\n"
)
HANDLER = '<button onclick="go()">x</button>\n'


def _feature(root, name=NAME, files=None):
    package = root / name / "src" / "splent_io" / name
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (root / name / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\n\n[tool.splent.contract]\n'
    )
    for relative, text in (files or {}).items():
        path = package / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return root / name


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.delenv("SPLENT_APP", raising=False)
    return tmp_path


def run(*args):
    result = CliRunner(mix_stderr=False).invoke(feature_security, list(args))
    return result, result.output + (result.stderr or "")


def test_the_command_lists_the_findings_of_a_feature(ws):
    _feature(ws, files={"routes.py": SQL})

    result, out = run("notes")

    assert result.exit_code == 1, out
    assert NAME in out
    assert "routes.py:4 [sql-from-string] text() takes SQL built with" in out
    assert "1 finding(s) in 1 of 1 feature." in out


def test_without_a_name_it_scans_every_editable_feature(ws):
    _feature(ws, files={"routes.py": "x = 1\n"})
    _feature(ws, "splent_feature_tasks", files={"templates/t/a.html": HANDLER})

    result, out = run()

    assert result.exit_code == 1, out
    assert "splent_feature_tasks" in out
    assert "1 finding(s) in 1 of 2 features." in out


def test_a_clean_feature_exits_0(ws):
    _feature(ws, files={"routes.py": "x = 1\n"})

    result, out = run("splent-io/notes")

    assert result.exit_code == 0, out
    assert "No findings in 1 feature." in out


def test_an_unknown_feature_exits_1(ws):
    result, out = run("nothing")

    assert result.exit_code == 1
    assert "Feature 'nothing' not found" in out
    assert "Traceback" not in out
