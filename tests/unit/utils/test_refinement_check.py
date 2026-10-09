"""The static refinement check of a product (product:validate phase 4).

Features are written to a scratch workspace and read the way product:validate
reads a real product: declarations from pyproject.toml, mixins and models
from their source, templates from templates/. The conflicts are the ones
splent_framework.refinement.conflicts defines, plus the ones the framework
only finds while it applies a mixin (a column name, a mapped attribute of
the base), which the boot would hit just the same.
"""

from __future__ import annotations

import textwrap

import pytest
from flask_sqlalchemy import SQLAlchemy

import splent_framework.refinement.model_extender as model_extender
from splent_cli.utils.refinement_facts import check_product
from splent_framework.managers.feature_loader import FeatureError
from splent_framework.refinement.conflicts import (
    BaseFacts,
    RefinerFacts,
    find_conflicts,
)
from splent_framework.refinement.registry import (
    RefinementEntry,
    clear_registry,
    get_registry,
)
from tests.unit.utils.refine_workspace import entry, feature, product

BASE = "splent_feature_notes"
A = "splent_feature_notes_a"
B = "splent_feature_notes_b"

IMPORTS = """\
import functools
from typing import override

from sqlalchemy.orm import Mapped
"""

BASE_MODEL = """
class Notes(db.Model):
    __tablename__ = "notes"
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(50))
    contact = db.Column("email", db.String(50))

    def summary(self):
        return self.title

    @property
    def label(self):
        return self.title
"""

TEMPLATES = ["notes/index.html", "notes/create.html"]


def _models_py(body: str) -> str:
    return (
        "from splent_framework.db import db\n"
        + IMPORTS
        + "\n\n"
        + textwrap.dedent(body).strip()
        + "\n"
    )


def _mixin(name: str, body: str) -> str:
    body = textwrap.indent(textwrap.dedent(body).strip(), "    ")
    return f"class {name}:\n{body}\n"


def _base(ws, **kwargs):
    kwargs.setdefault("models_py", _models_py(BASE_MODEL))
    kwargs.setdefault("templates", TEMPLATES)
    return feature(
        ws,
        BASE,
        extensible={
            "models": ["Notes"],
            "services": ["NotesService"],
            "templates": TEMPLATES,
            "hooks": ["notes.index.before_list"],
            "routes": True,
        },
        **kwargs,
    )


def _refiner(ws, name, mixin_body=None, **kwargs):
    cls = "".join(w.capitalize() for w in name.split("_")[2:]) + "Mixin"
    if mixin_body is not None:
        kwargs["models"] = {"Notes": cls}
        kwargs["models_py"] = _models_py(_mixin(cls, mixin_body))
    kwargs.setdefault("refines", BASE)
    return feature(ws, name, **kwargs)


def _check(ws, names, **kwargs):
    entries = [entry(n) for n in names]
    root = product(ws, "test_app", entries)
    return check_product(str(ws), str(root), entries, **kwargs)


def _codes(result):
    return [c.code for c in result.conflicts]


# ---------------------------------------------------------------------------
# A product whose refiners do not collide
# ---------------------------------------------------------------------------


def test_refiners_with_their_own_columns_do_not_collide(tmp_path):
    _base(tmp_path)
    _refiner(tmp_path, A, "tags = db.Column(db.String(50))")
    _refiner(
        tmp_path,
        B,
        "owner_id = db.Column(db.Integer)\n\ndef owner(self):\n    return 1",
    )

    result = _check(tmp_path, [BASE, A, B])

    assert result.conflicts == []
    assert result.errors == []
    assert result.refiners == [A, B]
    assert result.ok


def test_a_product_without_refiners_is_fine(tmp_path):
    _base(tmp_path)

    result = _check(tmp_path, [BASE])

    assert result.ok
    assert result.refiners == []


# ---------------------------------------------------------------------------
# One rule at a time
# ---------------------------------------------------------------------------


def test_two_refiners_adding_one_column_collide(tmp_path):
    _base(tmp_path)
    _refiner(tmp_path, A, "tags = db.Column(db.String(50))")
    _refiner(tmp_path, B, "tags = db.Column(db.Text)")

    result = _check(tmp_path, [BASE, A, B])

    assert _codes(result) == ["attribute-twice"]
    message = result.conflicts[0].message
    assert A in message and B in message and "tags" in message
    assert "!(notes_a & notes_b)" in message


def test_a_column_that_shadows_a_base_column(tmp_path):
    _base(tmp_path)
    _refiner(tmp_path, A, "title = db.Column(db.String(10))")

    result = _check(tmp_path, [BASE, A])

    assert _codes(result) == ["shadows-base"]
    assert "Notes.title" in result.conflicts[0].message


def test_an_unmarked_method_that_shadows_a_base_method(tmp_path):
    _base(tmp_path)
    _refiner(tmp_path, A, "def summary(self):\n    return 'mine'")

    result = _check(tmp_path, [BASE, A])

    assert _codes(result) == ["shadows-base"]
    assert "@typing.override" in result.conflicts[0].message


def test_a_method_marked_override_may_replace_a_base_method(tmp_path):
    _base(tmp_path)
    _refiner(tmp_path, A, "@override\ndef summary(self):\n    return 'mine'")

    assert _check(tmp_path, [BASE, A]).conflicts == []


def test_a_marked_method_never_replaces_a_base_column(tmp_path):
    _base(tmp_path)
    _refiner(tmp_path, A, "@override\ndef title(self):\n    return 'mine'")

    result = _check(tmp_path, [BASE, A])

    assert _codes(result) == ["shadows-base"]
    assert "even marked with @typing.override" in result.conflicts[0].message


def test_override_above_property_does_not_mark_it(tmp_path):
    _base(tmp_path)
    _refiner(tmp_path, A, "@override\n@property\ndef label(self):\n    return 'x'")

    assert _codes(_check(tmp_path, [BASE, A])) == ["shadows-base"]


def test_override_below_property_marks_it(tmp_path):
    _base(tmp_path)
    _refiner(tmp_path, A, "@property\n@override\ndef label(self):\n    return 'x'")

    assert _check(tmp_path, [BASE, A]).conflicts == []


def test_a_column_named_like_a_base_column(tmp_path):
    _base(tmp_path)
    _refiner(tmp_path, A, 'mail2 = db.Column("email", db.String(5))')

    result = _check(tmp_path, [BASE, A])

    assert _codes(result) == ["shadows-base"]
    assert "Notes.email" in result.conflicts[0].message


def test_two_refiners_naming_one_column(tmp_path):
    _base(tmp_path)
    _refiner(tmp_path, A, "tags = db.Column(db.String(50))")
    _refiner(tmp_path, B, 'labels = db.Column("tags", db.String(50))')

    result = _check(tmp_path, [BASE, A, B])

    assert _codes(result) == ["attribute-twice"]
    assert "the column tags" in result.conflicts[0].message


def test_two_refiners_overriding_one_template(tmp_path):
    _base(tmp_path)
    for name in (A, B):
        _refiner(
            tmp_path,
            name,
            overrides={"templates": ["notes/index.html"]},
            templates=["notes/index.html"],
        )

    result = _check(tmp_path, [BASE, A, B])

    assert _codes(result) == ["duplicate-override"]
    assert "notes/index.html" in result.conflicts[0].message


def test_two_refiners_overriding_one_service(tmp_path):
    _base(tmp_path)
    for name in (A, B):
        _refiner(tmp_path, name, overrides={"services": ["NotesService"]})

    assert _codes(_check(tmp_path, [BASE, A, B])) == ["duplicate-override"]


def test_two_refiners_replacing_one_hook(tmp_path):
    _base(tmp_path)
    for name in (A, B):
        _refiner(tmp_path, name, overrides={"hooks": ["notes.index.before_list"]})

    assert _codes(_check(tmp_path, [BASE, A, B])) == ["duplicate-override"]


def test_a_refiner_of_a_refiner_is_a_chain(tmp_path):
    _base(tmp_path)
    _refiner(tmp_path, A)
    _refiner(tmp_path, B, refines=A)

    result = _check(tmp_path, [BASE, A, B])

    assert "chain" in _codes(result)
    chain = next(c for c in result.conflicts if c.code == "chain")
    assert f"Make {B} refine {BASE} directly" in chain.message


def test_a_template_shipped_without_declaring_it(tmp_path):
    _base(tmp_path)
    _refiner(tmp_path, A, templates=["notes/index.html", "notes_a/extra.html"])

    result = _check(tmp_path, [BASE, A])

    assert _codes(result) == ["undeclared-template"]
    assert "notes/index.html" in result.conflicts[0].message


def test_a_declared_template_that_is_not_shipped(tmp_path):
    _base(tmp_path)
    _refiner(tmp_path, A, overrides={"templates": ["notes/create.html"]})

    assert _codes(_check(tmp_path, [BASE, A])) == ["missing-template"]


def test_conflicts_come_out_in_rule_order(tmp_path):
    _base(tmp_path)
    _refiner(
        tmp_path,
        A,
        'tags = db.Column(db.String(5))\nmail2 = db.Column("email", db.String(5))',
        overrides={"templates": ["notes/create.html"]},
    )
    _refiner(tmp_path, B, "tags = db.Column(db.String(5))\ntitle = db.Column(db.Text)")

    assert _codes(_check(tmp_path, [BASE, A, B])) == [
        "attribute-twice",
        "shadows-base",
        "shadows-base",
        "missing-template",
    ]


# ---------------------------------------------------------------------------
# Declarations, sources, order
# ---------------------------------------------------------------------------


def test_an_override_of_a_target_the_base_does_not_offer(tmp_path):
    _base(tmp_path)
    _refiner(tmp_path, A, overrides={"services": ["OtherService"]})

    result = _check(tmp_path, [BASE, A])

    assert not result.ok
    assert any("does not declare it as extensible" in e for e in result.errors)


def test_a_refiner_whose_base_is_not_in_the_product(tmp_path):
    _base(tmp_path)
    _refiner(tmp_path, A)

    result = _check(tmp_path, [A])

    assert any("is not declared in the product" in e for e in result.errors)


def test_a_malformed_refinement_table_is_an_error(tmp_path):
    _base(tmp_path)
    feature(
        tmp_path,
        A,
        raw_refinement="""
            [tool.splent.refinement]
            refines = "splent_feature_notes"

            [tool.splent.refinement.extends]
            models = [{ target = "Notes" }]
        """,
    )

    result = _check(tmp_path, [BASE, A])

    assert any(A in e and "mixin" in e for e in result.errors)


def test_a_feature_without_a_local_copy_is_not_checked(tmp_path):
    _base(tmp_path)
    entries = [entry(BASE), entry(A, "v9.9.9")]
    root = product(tmp_path, "test_app", entries)

    result = check_product(str(tmp_path), str(root), entries)

    assert result.unchecked == [A]
    assert result.ok


def test_a_pinned_refiner_is_read_from_its_snapshot(tmp_path):
    _base(tmp_path)
    _refiner(tmp_path, A, "tags = db.Column(db.String(50))")
    _refiner(tmp_path, A, "title = db.Column(db.Text)", version="v1.0.0")
    entries = [entry(BASE), entry(A, "v1.0.0")]
    root = product(tmp_path, "test_app", entries)

    result = check_product(str(tmp_path), str(root), entries)

    assert _codes(result) == ["shadows-base"]


def test_first_and_second_follow_the_load_order(tmp_path):
    """B is listed first, but A refines nothing B needs, so the declared
    order stands; the base still loads before both."""
    _base(tmp_path)
    _refiner(tmp_path, A, "tags = db.Column(db.String(5))")
    _refiner(tmp_path, B, "tags = db.Column(db.String(5))")

    result = _check(tmp_path, [B, A, BASE])

    assert result.refiners == [B, A]
    assert result.conflicts[0].features == (B, A)


def test_uvl_names_come_from_the_model(tmp_path):
    _base(tmp_path)
    _refiner(tmp_path, A, "tags = db.Column(db.String(5))")
    _refiner(tmp_path, B, "tags = db.Column(db.String(5))")
    uvl = tmp_path / "model.uvl"
    uvl.write_text(
        "features\n    app\n        optional\n"
        "            n {org 'splent-io', package 'splent_feature_notes'}\n"
        "            first {org 'splent-io', package 'splent_feature_notes_a'}\n"
        "            second {org 'splent-io', package 'splent_feature_notes_b'}\n"
    )

    result = _check(tmp_path, [BASE, A, B], uvl_path=str(uvl))

    assert "!(first & second)" in result.conflicts[0].message


# ---------------------------------------------------------------------------
# The static verdict is the runtime verdict
# ---------------------------------------------------------------------------

SCENARIOS = {
    "own columns": [
        "tags = db.Column(db.String(50))\n\ndef tag_list(self):\n    return []"
    ],
    "column over column": ["title = db.Column(db.String(10))"],
    "unmarked method over method": ["def summary(self):\n    return 1"],
    "marked method over method": ["@override\ndef summary(self):\n    return 1"],
    "marked method over column": ["@override\ndef title(self):\n    return 1"],
    "mark lost above property": [
        "@override\n@property\ndef label(self):\n    return 1"
    ],
    "marked property": ["@property\n@override\ndef label(self):\n    return 1"],
    "column named like a base column": ['mail2 = db.Column("email", db.String(5))'],
    "attribute named like a base column": ["email = db.Column(db.String(5))"],
    "method over the query property": ["def query(self):\n    return 1"],
    "annotation only over a column": ["title: Mapped[str]"],
    "constant over a column": ["title = 'not injected'"],
    "two refiners, one column": [
        "tags = db.Column(db.String(5))",
        "tags = db.Column(db.String(5))",
    ],
    "two refiners, one column name": [
        "tags = db.Column(db.String(5))",
        'labels = db.Column("tags", db.String(5))',
    ],
    "two refiners, a name over a column name": [
        'x = db.Column("bar", db.String(5))',
        "bar = db.Column(db.String(5))",
    ],
    "two refiners, one marked override": [
        "@override\ndef summary(self):\n    return 1",
        "@override\ndef summary(self):\n    return 2",
    ],
    "two refiners, own columns": [
        "tags = db.Column(db.String(5))",
        "owner = db.Column(db.Integer)",
    ],
}


@pytest.fixture
def isolated_db(monkeypatch):
    fresh = SQLAlchemy()
    monkeypatch.setattr(model_extender, "db", fresh)
    clear_registry()
    yield fresh
    clear_registry()


def _runtime_problems(db, bodies: list[str]) -> list[str]:
    """What the framework says when it boots this product: the boot check
    on the live classes first, then each mixin applied in load order."""
    registry = get_registry()
    names = [A, B][: len(bodies)]
    for name in names:
        registry.register_refiner(
            name,
            BASE,
            refiner_import=f"splent_io.{name}",
            base_import=f"splent_io.{BASE}",
        )
        registry.register(
            RefinementEntry(
                refiner=name,
                base=BASE,
                category="model",
                target="Notes",
                replacement="Mixin",
                action="extend",
                refiner_import=f"splent_io.{name}",
                base_import=f"splent_io.{BASE}",
            )
        )
    registry.set_features({n: f"splent_io.{n}" for n in [BASE, *names]})
    registry.mark_ready()

    def run(source, module):
        namespace = {"__name__": module, "db": db}
        exec(compile(IMPORTS + "\n" + source, module, "exec"), namespace)
        return namespace

    notes = run(BASE_MODEL, f"splent_io.{BASE}.models")["Notes"]
    mixins = [
        run(_mixin("Mixin", body), f"splent_io.{name}.models")["Mixin"]
        for name, body in zip(names, bodies)
    ]
    boot = find_conflicts(
        [
            RefinerFacts(
                name,
                BASE,
                model_extensions={"Notes": "Mixin"},
                model_attributes={"Notes": model_extender.mixin_attributes(cls)},
            )
            for name, cls in zip(names, mixins)
        ],
        {
            BASE: BaseFacts(
                BASE, model_attributes={"Notes": model_extender.model_attributes(notes)}
            )
        },
    )
    if boot:
        return [c.message for c in boot]
    for name, cls in zip(names, mixins):
        try:
            model_extender.apply_model_mixin("Notes", cls, refiner=name)
        except FeatureError as e:
            return [str(e)]
    return []


@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
def test_the_static_check_fails_exactly_when_the_boot_fails(
    tmp_path, isolated_db, scenario
):
    bodies = SCENARIOS[scenario]
    runtime = _runtime_problems(isolated_db, bodies)

    _base(tmp_path)
    for name, body in zip([A, B], bodies):
        _refiner(tmp_path, name, body)
    static = _check(tmp_path, [BASE, A, B][: len(bodies) + 1])

    assert bool(static.conflicts) == bool(runtime), (static.conflicts, runtime)
