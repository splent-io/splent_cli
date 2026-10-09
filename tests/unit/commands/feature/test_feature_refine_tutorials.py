"""Tutorials 6 and 7 drive feature:refine with fixed answers.

The docs e2e (splent_docs/e2e/hooks.py, T6_REFINE_ANSWERS and
T7_REFINE_ANSWERS) types the same answers into the wizard and checks the
lines the tutorials show. A workspace shaped like the tutorial product runs
them here, so a change to the prompts, their order or their numbering shows
up in the CLI suite first.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature import feature_refine
from tests.unit.utils.refine_workspace import entry, feature, product

# Copied from splent_docs/e2e/hooks.py; keep them in sync.
T6_REFINE_ANSWERS = "6\n1\n1\n\n\n\nY\n"
T7_REFINE_ANSWERS = "y\n6\n1\n1\n\n1 2 3\n\n\nY\n"

REFINER = "splent_feature_notes_tags"
NOTES = "splent_feature_notes"
SLOTS = [
    "notes.create.form_extra",
    "notes.index.before_list",
    "notes.index.note_extra",
]


OTHERS = ["auth", "profile", "public", "settings", "theme"]


def _notes(tmp_path, slots):
    """The notes feature; Tutorial 7 adds its three hook slots."""
    feature(
        tmp_path,
        NOTES,
        extensible={
            "models": ["Notes"],
            "services": ["NotesService"],
            "templates": ["notes/create.html", "notes/edit.html", "notes/index.html"],
            "hooks": slots + ["notes.sidebar"],
            "routes": True,
        },
        provides_hooks=["notes.sidebar"],
        blueprints=["notes_bp"],
        models_py=(
            "from splent_framework.db import db\n\n\nclass Notes(db.Model):\n"
            "    id = db.Column(db.Integer, primary_key=True)\n"
        ),
    )


def _workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "my_first_app")
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    for short in OTHERS:
        feature(
            tmp_path,
            f"splent_feature_{short}",
            extensible={"templates": [f"{short}/page.html"]},
        )
    _notes(tmp_path, [])
    feature(
        tmp_path, REFINER, modules={"migrations/env.py": "FEATURE_TABLES = set()\n"}
    )
    product(
        tmp_path,
        "my_first_app",
        [entry(f"splent_feature_{s}") for s in OTHERS] + [entry(NOTES), entry(REFINER)],
    )


def _refine(answers):
    with patch("splent_cli.commands.feature.feature_contract.update_contract"):
        result = CliRunner(mix_stderr=False).invoke(
            feature_refine.feature_refinement, [REFINER], input=answers
        )
    return result, result.output


def _in_order(out: str, lines: list[str]) -> None:
    """Every line shows, in this order (other lines may come between)."""
    position = 0
    for line in lines:
        found = out.find(line, position)
        assert found >= 0, f"{line!r} not found after position {position}:\n{out}"
        position = found + len(line)


@pytest.fixture
def tutorial6(tmp_path, monkeypatch):
    _workspace(tmp_path, monkeypatch)
    return tmp_path


def test_tutorial_6_answers(tutorial6):
    result, out = _refine(T6_REFINE_ANSWERS)

    assert result.exit_code == 0, out
    _in_order(
        out,
        [
            "  Step 1: Which feature do you want to refine?",
            "    1. auth",
            "    6. notes",
            "       1 service(s), 1 model(s), 3 template(s), 1 hook(s), routes",
            "  Select: ",
            "  Step 3: Review",
            '  refines = "splent_feature_notes"',
            '  models = [{ target = "Notes", mixin = "NotesTagsMixin" }]',
            '  services = [{ target = "NotesService", replacement = '
            '"NotesServiceWithTags" }]',
            "  Write to pyproject.toml and scaffold code? [Y/n]: ",
            "  pyproject.toml updated.",
            "  scaffolded: models.py <- NotesTagsMixin",
            "  scaffolded: services.py <- NotesServiceWithTags",
            "  scaffolded: __init__.py",
            "  kept:       migrations/env.py (the framework migrates the columns "
            "the mixin injects)",
            "  contract updated.",
            "  done.",
        ],
    )


def test_tutorial_7_answers(tutorial6):
    first, _ = _refine(T6_REFINE_ANSWERS)
    assert first.exit_code == 0
    _notes(tutorial6, SLOTS)  # Tutorial 7 opens three slots in notes

    result, out = _refine(T7_REFINE_ANSWERS)

    assert result.exit_code == 0, out
    _in_order(
        out,
        [
            "  Refinement already configured (refines: splent_feature_notes)",
            "  Hook slots (fill with register_template_hook)",
            "  Available hook slots to fill:",
            "    1. notes.create.form_extra",
            "    2. notes.index.before_list",
            "    3. notes.index.note_extra",
            "    0. (none)",
            "  Select hook slots to fill (space-separated numbers, or 0 for none) "
            "[0]: ",
            "    fill: notes.create.form_extra",
            "    fill: notes.index.before_list",
            "    fill: notes.index.note_extra",
            "  Hooks (override with replace_template_hook)",
            "  kept:       models.py (NotesTagsMixin already there)",
            "  kept:       services.py (NotesServiceWithTags already there)",
            "  unchanged:  __init__.py",
            "  scaffolded: hooks.py <- 3 hook slot(s), with empty "
            "templates/hooks/*.html",
            "  kept:       migrations/env.py (the framework migrates the columns "
            "the mixin injects)",
            "  contract updated.",
            "  notes_tags already in features.",
        ],
    )
    assert "Other refiners of" not in out
    assert "taken by" not in out
