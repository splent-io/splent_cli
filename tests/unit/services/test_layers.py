"""Whether each layer of a feature keeps to its own."""

import pytest

from splent_cli.services.layers import QUERY, SESSION, WEB, breaches

READS = "def all():\n    return Note.query.all()\n"
PAGES = "def page():\n    return db.paginate(select(Note))\n"
SAVES = "def save(note):\n    db.session.add(note)\n    db.session.commit()\n"
FINDS = "def one(id):\n    return db.session.get(Note, id)\n"
VIEW = '@notes_bp.route("/notes")\ndef page():\n    db.session.commit()\n'
ASKS = "from flask import current_app, request\n"
WHO = "from flask_login import current_user\n"
PLAIN = "from flask import current_app\n\nword = request.query\n"


def _found(tmp_path, name, text):
    package = tmp_path / "src" / "splent_io" / "splent_feature_notes"
    path = package / f"{name}.py"
    path.parent.mkdir(parents=True)
    (package / "__init__.py").touch()
    path.write_text(text)
    return [(b.path, b.line, b.rule) for b in breaches(tmp_path)]


@pytest.mark.parametrize(
    ("name", "text", "line", "rule"),
    [
        ("services", READS, 2, QUERY),
        ("kept", FINDS, 2, QUERY),
        ("services/notes", PAGES, 2, QUERY),
        ("routes", READS, 2, QUERY),
        ("routes", FINDS, 2, SESSION),
        ("routes_edit", FINDS, 2, SESSION),
        ("v2/notes", VIEW, 3, SESSION),
        ("services", ASKS, 1, WEB),
        ("repositories", WHO, 1, WEB),
    ],
)
def test_what_is_out_of_its_layer(tmp_path, name, text, line, rule):
    assert _found(tmp_path, name, text) == [(f"{name}.py", line, rule)]


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("repositories", READS),
        ("repositories/notes", PAGES),
        ("signals", FINDS),
        ("tests/test_notes", READS),
        ("services", SAVES),
        ("services", PLAIN),
        ("routes", ASKS + WHO),
        ("services", READS.rstrip() + "  # splent: allow query\n"),
    ],
)
def test_what_is_in_its_place(tmp_path, name, text):
    assert _found(tmp_path, name, text) == []


def test_every_one_of_a_route_that_saves(tmp_path):
    assert _found(tmp_path, "routes", SAVES) == [
        ("routes.py", 2, SESSION),
        ("routes.py", 3, SESSION),
    ]
