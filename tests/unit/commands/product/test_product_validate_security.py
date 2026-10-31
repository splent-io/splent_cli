"""product:validate phase 8, the SQL and XSS sinks of the product's features.

Each feature is read from the copy the product loads. A finding in a feature
the product edits is an error: the product is not valid until the sink is
fixed or marked as a reviewed exception on its line. One in a pinned release
is a warning, since only a later release of the feature can fix it.
"""

from click.testing import CliRunner
import pytest

from splent_cli.commands.product.product_validate import product_validate

APP = "test_app"


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", APP)
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    (tmp_path / ".env").write_text(f"SPLENT_APP={APP}\n")
    return tmp_path


def feature(ws, name, files):
    package = ws / name / "src" / "splent_io" / name
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (ws / name / "pyproject.toml").write_text(f'[project]\nname = "{name}"\n')
    for relative, text in files.items():
        path = package / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def product(ws, *features):
    root = ws / APP
    root.mkdir(exist_ok=True)
    listed = ", ".join(f'"splent-io/{f}"' for f in features)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{APP}"\n\n[tool.splent]\nfeatures = [{listed}]\n'
    )


def validate(*args):
    result = CliRunner(mix_stderr=False).invoke(
        product_validate, ["--only", "security", *args]
    )
    return result, result.output + (result.stderr or "")


SQL = (
    "from sqlalchemy import text\n\n"
    "def run(conn, q):\n"
    "    return conn.execute(text(f'SELECT * FROM t WHERE a = {q}'))\n"
)


def test_a_clean_product_is_valid(ws):
    feature(ws, "splent_feature_notes", {"routes.py": "x = 1\n"})
    feature(ws, "splent_feature_auth", {"templates/auth/a.html": "<p>ok</p>"})
    product(ws, "splent_feature_notes", "splent_feature_auth")

    result, out = validate()

    assert result.exit_code == 0, out
    assert "8. Security" in out
    assert "No SQL or XSS sink in the features' code and templates" in out
    assert "(2 features)" in out
    assert "Product is valid" in out


def test_a_finding_is_an_error_with_its_fix(ws):
    feature(ws, "splent_feature_notes", {"routes.py": SQL})
    feature(
        ws,
        "splent_feature_auth",
        {"templates/auth/a.html": '<a href="javascript:void(0)">x</a>\n'},
    )
    product(ws, "splent_feature_notes", "splent_feature_auth")

    result, out = validate()

    assert result.exit_code == 2, out
    assert (
        "notes  routes.py:4 [sql-from-string] text() takes SQL built with an f-string"
    ) in out
    assert "bindparams(id=value)" in out
    assert "auth  templates/auth/a.html:1 [javascript-url]" in out
    assert "Product validation failed" in out


def released(ws, name, version, files):
    """A pinned copy of NAME in the cache, as product:derive leaves it."""
    cached = ws / ".splent_cache" / "features" / "splent_io" / f"{name}@{version}"
    package = cached / "src" / "splent_io" / name
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (cached / "pyproject.toml").write_text(f'[project]\nname = "{name}"\n')
    for relative, text in files.items():
        path = package / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def test_a_finding_in_a_pinned_release_is_a_warning(ws):
    feature(ws, "splent_feature_notes", {"routes.py": "x = 1\n"})
    released(
        ws,
        "splent_feature_theme",
        "v0.16.0",
        {"templates/t.html": "<script>x()</script>"},
    )
    product(ws, "splent_feature_notes", "splent_feature_theme@v0.16.0")

    result, out = validate()

    assert result.exit_code == 0, out
    assert "theme@v0.16.0  templates/t.html:1 [inline-script]" in out
    assert "theme was pinned to a release" in out
    assert "Product is valid" in out


def test_an_editable_finding_still_fails_next_to_a_pinned_one(ws):
    feature(ws, "splent_feature_notes", {"routes.py": SQL})
    released(
        ws,
        "splent_feature_theme",
        "v0.16.0",
        {"templates/t.html": "<script>x()</script>"},
    )
    product(ws, "splent_feature_notes", "splent_feature_theme@v0.16.0")

    result, out = validate()

    assert result.exit_code == 2, out
    assert "❌ notes  routes.py:4 [sql-from-string]" in out
    assert "theme@v0.16.0  templates/t.html:1 [inline-script]" in out


def test_an_allowed_line_passes(ws):
    feature(
        ws,
        "splent_feature_notes",
        {"routes.py": SQL.replace("}'))\n", "}'))  # splent: allow sql-from-string\n")},
    )
    product(ws, "splent_feature_notes")

    result, out = validate()

    assert result.exit_code == 0, out


def test_a_feature_without_a_local_copy_is_said_not_checked(ws):
    feature(ws, "splent_feature_notes", {"routes.py": "x = 1\n"})
    product(ws, "splent_feature_notes", "splent_feature_gone@v1.0.0")

    result, out = validate()

    assert result.exit_code == 0, out
    assert "gone was not checked, there is no local copy of it" in out


def test_it_runs_with_every_phase(ws, monkeypatch):
    """Without --only, phase 8 runs after the others and fails the product."""
    from splent_cli.commands.product import product_validate as module

    feature(ws, "splent_feature_notes", {"routes.py": SQL})
    product(ws, "splent_feature_notes")
    for name in (
        "_run_sat_check",
        "_run_compat_check",
        "_run_deps_check",
        "_run_refinement_check",
        "_run_spl_refinement_check",
        "_run_menus_check",
        "_run_params_check",
        "_run_frontend_check",
    ):
        monkeypatch.setattr(module, name, _crash)

    result = CliRunner(mix_stderr=False).invoke(product_validate, [])
    out = result.output + (result.stderr or "")

    assert result.exit_code == 2, out
    assert "8. Security" in out
    assert "notes  routes.py:4 [sql-from-string]" in out


def _crash(*args, **kwargs):
    raise RuntimeError("not under test")


def test_only_security_is_a_choice():
    assert (
        "security"
        in next(p for p in product_validate.params if p.name == "only").type.choices
    )
