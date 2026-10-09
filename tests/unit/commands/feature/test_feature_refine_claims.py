"""feature:refine shows what other refiners of the base already take.

A refiner is never offered as a base (chains of refiners are not supported),
and naming one at the prompt explains why. Once the base is chosen, the
wizard lists the other refiners of that base and what each claims. A target
another refiner overrides is shown as taken and cannot be chosen; choosing
it is refused and the question comes back. A declared hook override is
scaffolded with replace_template_hook.

The prompts, their numbering and the lines Tutorials 6 and 7 show stay as
they were.
"""

from __future__ import annotations

import re
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature import feature_refine
from tests.unit.utils.refine_workspace import entry, feature, product

BASE = "splent_feature_notes"
OTHER_REFINER = "splent_feature_notes_a"
PLAIN = "splent_feature_other"
REFINER = "splent_feature_notes_tags"

EXTENSIBLE = {
    "models": ["Notes"],
    "services": ["NotesService"],
    "templates": ["notes/create.html", "notes/index.html"],
    "hooks": ["notes.index.before_list", "notes.sidebar"],
    "routes": True,
}


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    feature(
        tmp_path,
        BASE,
        extensible=EXTENSIBLE,
        provides_hooks=["notes.sidebar"],
        blueprints=["notes_bp"],
        models_py=(
            "from splent_framework.db import db\n\n\nclass Notes(db.Model):\n"
            "    id = db.Column(db.Integer, primary_key=True)\n"
        ),
        templates=EXTENSIBLE["templates"],
    )
    feature(
        tmp_path,
        OTHER_REFINER,
        refines=BASE,
        overrides={
            "templates": ["notes/index.html"],
            "services": ["NotesService"],
            "hooks": ["notes.sidebar"],
        },
        models={"Notes": "NotesAMixin"},
        models_py=(
            "from splent_framework.db import db\n\n\nclass NotesAMixin:\n"
            "    tags = db.Column(db.String(50))\n"
        ),
        templates=["notes/index.html"],
        extensible={"templates": ["notes_a/page.html"]},
    )
    feature(tmp_path, PLAIN, extensible={"templates": ["other/page.html"]})
    feature(tmp_path, REFINER)
    product(
        tmp_path,
        "test_app",
        [entry(BASE), entry(OTHER_REFINER), entry(PLAIN), entry(REFINER)],
    )
    return tmp_path


def _wizard(answers: str):
    with patch("splent_cli.commands.feature.feature_contract.update_contract"):
        result = CliRunner(mix_stderr=False).invoke(
            feature_refine.feature_refinement, [REFINER], input=answers
        )
    return result, result.output + (result.stderr or "")


def _pyproject(ws):
    return (ws / REFINER / "pyproject.toml").read_text()


# ---------------------------------------------------------------------------
# Step 1, the base
# ---------------------------------------------------------------------------


def test_a_refiner_is_not_offered_as_a_base(ws):
    result, out = _wizard("1\n0\n0\n0\n0\n0\n\n")

    assert "    1. notes\n" in out
    assert "    2. other\n" in out
    assert re.search(r"^\s+\d+\. notes_a$", out, re.M) is None
    assert re.search(r"^\s+\d+\. notes_tags$", out, re.M) is None
    assert "notes_a refines notes, so it is not offered. Refine notes instead." in out


def test_naming_a_refiner_explains_and_asks_again(ws):
    result, out = _wizard("notes_a\n1\n0\n0\n0\n0\n0\n\nn\n")

    assert (
        "notes_a refines notes, and a refiner cannot be refined. Chains of "
        "refiners are not supported, so refine notes instead." in out
    )
    assert out.count("  Select: ") >= 2
    assert "Refining: notes" in out


def test_a_base_can_be_named_instead_of_numbered(ws):
    result, out = _wizard("other\n0\n")

    assert "Refining: other" in out


def test_a_feature_that_others_refine_cannot_become_a_refiner(ws, monkeypatch):
    with patch("splent_cli.commands.feature.feature_contract.update_contract"):
        result = CliRunner(mix_stderr=False).invoke(
            feature_refine.feature_refinement, [BASE], input="2\n"
        )
    out = result.output + (result.stderr or "")

    assert result.exit_code == 1, out
    assert "notes_a refines notes" in out
    assert "Chains of refiners are not supported" in out


# ---------------------------------------------------------------------------
# Step 2, what the other refiners claim
# ---------------------------------------------------------------------------


def test_the_other_refiners_of_the_base_and_their_claims(ws):
    result, out = _wizard("1\n0\n0\n0\n0\n0\n\nn\n")

    assert "  Other refiners of notes\n" in out
    assert "    notes_a\n" in out
    assert "      overrides template notes/index.html\n" in out
    assert "      overrides service NotesService\n" in out
    assert "      overrides hook notes.sidebar\n" in out
    assert "      extends model Notes, adding tags\n" in out


def test_taken_targets_are_marked_with_their_owner(ws):
    result, out = _wizard("1\n0\n0\n0\n0\n0\n\nn\n")

    assert "    1. NotesService  (taken by notes_a)" in out
    assert "    1. notes/create.html\n" in out
    assert "    2. notes/index.html  (taken by notes_a)" in out
    assert "    1. notes.sidebar  (taken by notes_a)" in out
    assert "    1. Notes  (also extended by notes_a)" in out


def test_choosing_a_taken_target_is_refused_and_asked_again(ws):
    # base 1, models 0, services 1 (taken) then 0, templates 2 (taken) then
    # 1, hook slots 0, hooks to override 0, no routes, write.
    result, out = _wizard("1\n0\n1\n0\n2\n1\n0\n0\n\ny\n")

    assert result.exit_code == 0, out
    assert (
        "    NotesService is taken by notes_a. Only one refiner may override it." in out
    )
    assert (
        "    notes/index.html is taken by notes_a. Only one refiner may override it."
        in out
    )
    text = _pyproject(ws)
    assert 'templates = [{ target = "notes/create.html", replacement = "" }]' in text
    assert "NotesService" not in text
    assert "notes/index.html" not in text


def test_the_feature_being_configured_does_not_take_its_own_targets(ws):
    """Running the wizard again (Tutorial 7) keeps what this feature claimed
    selectable."""
    feature(
        ws,
        REFINER,
        refines=BASE,
        overrides={"templates": ["notes/create.html"]},
        templates=["notes/create.html"],
    )

    result, out = _wizard("y\n1\n0\n0\n1\n0\n0\n\ny\n")

    assert result.exit_code == 0, out
    assert "notes/create.html  (taken" not in out
    assert 'target = "notes/create.html"' in _pyproject(ws)


# ---------------------------------------------------------------------------
# Hook overrides are scaffolded as replacements
# ---------------------------------------------------------------------------


def test_a_declared_hook_override_scaffolds_replace_template_hook(tmp_path):
    root = tmp_path / REFINER
    (root / "src" / "splent_io" / REFINER).mkdir(parents=True)

    assert feature_refine._scaffold_hooks(
        str(root),
        "splent_io",
        REFINER,
        ["notes.index.before_list"],
        override_hooks=["notes.sidebar"],
    )

    text = (root / "src" / "splent_io" / REFINER / "hooks.py").read_text()
    assert (
        "from splent_framework.hooks.template_hooks import "
        "register_template_hook, replace_template_hook\n" in text
    )
    assert (
        'register_template_hook("notes.index.before_list", notes_index_before_list)'
        in text
    )
    assert 'replace_template_hook("notes.sidebar", notes_sidebar)' in text
    assert "def notes_sidebar(*args, **kwargs):" in text
    compile(text, "hooks.py", "exec")
    tpl = (
        root
        / "src"
        / "splent_io"
        / REFINER
        / "templates"
        / "hooks"
        / "notes_sidebar.html"
    )
    assert tpl.is_file()


def test_only_overrides_import_only_replace_template_hook(tmp_path):
    root = tmp_path / REFINER
    (root / "src" / "splent_io" / REFINER).mkdir(parents=True)

    feature_refine._scaffold_hooks(
        str(root), "splent_io", REFINER, [], override_hooks=["notes.sidebar"]
    )

    text = (root / "src" / "splent_io" / REFINER / "hooks.py").read_text()
    assert text.startswith(
        "from splent_framework.hooks.template_hooks import replace_template_hook\n"
    )
    assert "register_template_hook" not in text


def test_fill_only_scaffold_is_unchanged(tmp_path):
    """Tutorial 7 fills three slots; its hooks.py keeps the same text."""
    root = tmp_path / REFINER
    (root / "src" / "splent_io" / REFINER).mkdir(parents=True)

    feature_refine._scaffold_hooks(str(root), "splent_io", REFINER, ["a.b"])

    text = (root / "src" / "splent_io" / REFINER / "hooks.py").read_text()
    assert text == (
        "from splent_framework.hooks.template_hooks import register_template_hook\n"
        "from flask import render_template\n"
        "\n\n"
        "def a_b(*args, **kwargs):\n"
        '    """Fill the a.b slot."""\n'
        '    return render_template("hooks/a_b.html")\n'
        "\n"
        'register_template_hook("a.b", a_b)\n'
    )


def test_a_hooks_py_that_replaces_something_is_kept(tmp_path):
    root = tmp_path / REFINER
    pkg = root / "src" / "splent_io" / REFINER
    pkg.mkdir(parents=True)
    mine = 'replace_template_hook("notes.sidebar", lambda: "")\n'
    (pkg / "hooks.py").write_text(mine)

    assert not feature_refine._scaffold_hooks(
        str(root), "splent_io", REFINER, [], override_hooks=["notes.sidebar"]
    )
    assert (pkg / "hooks.py").read_text() == mine


def test_the_wizard_scaffolds_the_chosen_hook_override(ws):
    """With no other refiner taking it, notes.sidebar can be chosen."""
    other = ws / OTHER_REFINER / "pyproject.toml"
    other.write_text(other.read_text().replace('{ target = "notes.sidebar" }', ""))

    # base 1, models 0, services 0, templates 0, slots 0, override 1, no routes, write
    result, out = _wizard("1\n0\n0\n0\n0\n1\n\ny\n")

    assert result.exit_code == 0, out
    hooks = (ws / REFINER / "src" / "splent_io" / REFINER / "hooks.py").read_text()
    assert 'replace_template_hook("notes.sidebar", notes_sidebar)' in hooks
    assert "scaffolded: hooks.py <- 1 hook override(s)" in out


# ---------------------------------------------------------------------------
# Tutorials 6 and 7
# ---------------------------------------------------------------------------


def test_tutorial_numbering_is_kept(tmp_path, monkeypatch):
    """Six features with extension points and the refiner last, as in
    Tutorial 6: notes is still number 6."""
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    names = ["auth", "profile", "public", "settings", "theme"]
    for short in names:
        feature(
            tmp_path,
            f"splent_feature_{short}",
            extensible={"templates": [f"{short}/x.html"]},
        )
    feature(
        tmp_path,
        BASE,
        extensible={"models": ["Notes"], "services": ["NotesService"]},
        models_py="class Notes:\n    pass\n",
    )
    feature(tmp_path, REFINER)
    product(
        tmp_path,
        "test_app",
        [entry(f"splent_feature_{s}") for s in names] + [entry(BASE), entry(REFINER)],
    )

    with patch("splent_cli.commands.feature.feature_contract.update_contract"):
        result = CliRunner(mix_stderr=False).invoke(
            feature_refine.feature_refinement, [REFINER], input="6\n1\n1\nY\n"
        )
    out = result.output

    assert result.exit_code == 0, out
    assert "    6. notes\n" in out
    assert "  Refining: notes" in out
    assert 'models = [{ target = "Notes", mixin = "NotesTagsMixin" }]' in out
    assert "Other refiners of" not in out


def test_when_only_refiners_have_extension_points_it_says_why(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    feature(tmp_path, BASE)
    feature(
        tmp_path,
        OTHER_REFINER,
        refines=BASE,
        extensible={"templates": ["notes_a/page.html"]},
    )
    feature(tmp_path, REFINER)
    product(tmp_path, "test_app", [entry(BASE), entry(OTHER_REFINER), entry(REFINER)])

    result, out = _wizard("")

    assert result.exit_code == 1, out
    assert "No features with extensible points found in this product." in out
    assert "notes_a refines notes, so it is not offered. Refine notes instead." in out
