"""feature:extract moves a product's own code into a feature it goes on using."""

import ast

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature.feature_extract import feature_extract
from splent_cli.services import extraction

APP = "test_app"
NAME = "splent_feature_stories"
TARGET = f"splent_io.{NAME}"

INIT = """\
from flask import Flask

from test_app import (
    a11y,
    stories,
)
from test_app.stories import register as go


def create_app():
    import test_app.stories as again

    app = Flask(__name__)
    a11y.register()
    stories.register(app)
    go(app)
    again.register(app)
    return app
"""


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", APP)
    (tmp_path / ".env").write_text(f"SPLENT_APP={APP}\n")
    files = {
        "__init__.py": INIT,
        "a11y.py": "def register():\n    pass\n",
        "stories.py": "from test_app.shapes import circle\n\n\ndef register(app):\n    circle()\n",
        "shapes.py": "def circle():\n    pass\n",
        "templates/stories/list.html": "<script src=\"{{ url_for('static', filename='js/stories.js') }}\"></script>\n",
        "templates/base_template.html": "x\n",
        "static/js/stories.js": "// x\n",
    }
    for path, text in files.items():
        target = tmp_path / APP / "src" / APP / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    (tmp_path / APP / "pyproject.toml").write_text(
        f'[project]\nname = "{APP}"\n\n[tool.splent]\nfeatures = []\n'
    )
    return tmp_path


def run(*args):
    result = CliRunner(mix_stderr=False).invoke(
        feature_extract, [f"splent-io/{NAME}", *args, "--no-git"]
    )
    return result.exit_code, result.output + (result.stderr or "")


def test_it_moves_the_code_and_the_product_uses_it_from_there(ws):
    code, out = run(
        "stories.py", "shapes.py", "templates/stories", "static/js/stories.js"
    )

    assert code == 0, out
    package = ws / NAME / "src" / "splent_io" / NAME
    product = ws / APP / "src" / APP
    assert (package / "templates/stories/list.html").is_file()
    assert (package / "assets/js/stories.js").is_file()
    assert f"from {TARGET}.shapes import circle" in (package / "stories.py").read_text()
    assert not (package / "routes.py").exists()
    assert not (product / "stories.py").exists()
    assert not (product / "templates/stories").exists()
    assert (product / "templates/base_template.html").is_file()

    init = (product / "__init__.py").read_text()
    ast.parse(init)
    assert "from test_app import a11y\n" in init
    assert f"from {TARGET} import stories\n" in init
    assert f"from {TARGET}.stories import register as go\n" in init
    assert f"    import {TARGET}.stories as again\n" in init
    assert NAME in (ws / APP / "pyproject.toml").read_text()
    assert "list.html:1 uses static/js/stories.js" in out


def test_code_that_stays_behind_stops_it(ws):
    code, out = run("stories.py")

    assert code == 1
    assert "stories.py:1 test_app.shapes" in out
    assert not (ws / NAME).exists()
    assert (ws / APP / "src" / APP / "stories.py").is_file()


def test_a_dry_run_changes_nothing(ws):
    code, out = run("stories.py", "shapes.py", "--dry-run")

    assert code == 0, out
    assert "stories.py → stories.py" in out
    assert not (ws / NAME).exists()


@pytest.mark.parametrize("path", ["missing.py", "../secret.py", "__init__.py"])
def test_it_refuses_what_it_cannot_move(ws, path):
    code, _ = run(path)

    assert code == 1
    assert not (ws / NAME).exists()


def test_an_import_that_binds_the_product_is_left_and_reported(ws):
    init = ws / APP / "src" / APP / "__init__.py"
    init.write_text("import test_app.shapes\n\ntest_app.shapes.circle()\n")

    code, out = run("shapes.py", "stories.py")

    assert code == 0, out
    assert "test_app/__init__.py:1 names a module that moved" in out


def test_text_that_imports_nothing_that_moved_is_untouched():
    text = "from test_app  import a11y # x\nimport os\n"

    assert extraction.rewrite_imports(text, "test_app", TARGET, {"stories"}) == text
