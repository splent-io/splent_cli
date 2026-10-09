"""The static facts read what the framework reads from the live classes.

product:validate checks the refiners without importing any feature, so it
reads mixins and models from their source. Each case below is one source
file. The test reads it with the CLI's reader and also runs it against an
isolated SQLAlchemy, then compares with what
splent_framework.refinement.model_extender says about the live classes: the
attributes a mixin adds with their kind and @typing.override mark, the
column each one creates, and what a base model defines and maps.
"""

from __future__ import annotations

import sys
import textwrap
import types

import pytest
from flask_sqlalchemy import SQLAlchemy

import splent_framework.refinement.model_extender as model_extender
from splent_cli.utils.refinement_facts import SourcePackage, read_mixin, read_model

IMPORT = "splent_io.splent_feature_case"

HEADER = """\
import functools
import typing
import typing as t
from functools import cached_property, partialmethod
from typing import override
from typing import override as replaces

from flask_login import UserMixin
from sqlalchemy import ForeignKey, Integer, String
from sqlalchemy.ext.associationproxy import association_proxy
from sqlalchemy.ext.hybrid import hybrid_method, hybrid_property
from sqlalchemy.orm import (
    Mapped,
    backref,
    column_property,
    composite,
    declared_attr,
    deferred,
    dynamic_loader,
    mapped_column,
    query_expression,
    relationship,
    synonym,
)


def kept(func):
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        return func(*args, **kwargs)

    return wrapper


def shared_helper(self):
    return 1


@override
def marked_helper(self):
    return 1


SHARED_COLUMN = db.Column(db.Integer)


def timestamp():
    return db.Column(db.DateTime)


class Point:
    def __init__(self, x, y):
        self.x, self.y = x, y

    def __composite_values__(self):
        return self.x, self.y

"""


MIXINS = {
    "columns": """
        class M:
            plain = db.Column(db.Integer)
            named = db.Column("other_name", db.String(10))
            bare = db.Column()
            typed = mapped_column(Integer)
            typed_named = mapped_column("typed_col", Integer)
            typed_kw = mapped_column(type_=Integer)
            named_kw = mapped_column(Integer, name="kw_col")
            untyped = mapped_column()
            fk_only = mapped_column(ForeignKey("x.id"))
            name_only = mapped_column("just_a_name")
            type_and_fk = mapped_column(String(5), ForeignKey("x.id"))
            annotated: Mapped[int] = mapped_column(Integer)
            annotated_untyped: Mapped[int] = mapped_column()
            only_annotated: Mapped[int]
            prop_col = column_property(db.Column(db.Integer))
            lazy = deferred(db.Column(db.Integer))
            expr = query_expression()
            from_helper = timestamp()
            from_module = SHARED_COLUMN
            _private = db.Column(db.Integer)
    """,
    "relationships": """
        class M:
            rel = relationship("X")
            dyn = dynamic_loader("X")
            db_rel = db.relationship("X", lazy="dynamic")
            back = backref("things")
            syn = synonym("rel")
            point = composite(Point, db.Column("x", db.Integer), db.Column("y", db.Integer))
            proxy = association_proxy("rel", "name")
            fk = db.ForeignKey("x.id")
    """,
    "methods": """
        class M:
            def plain(self):
                return 1

            @override
            def marked(self):
                return 1

            @typing.override
            def marked_typing(self):
                return 1

            @t.override
            def marked_alias_module(self):
                return 1

            @replaces
            def marked_alias(self):
                return 1

            async def coro(self):
                return 1

            lam = lambda self: 1
            ref = marked
            ref_plain = plain
            module_fn = shared_helper
            module_marked = marked_helper
            partial = functools.partial(shared_helper, 1)
            pmethod = partialmethod(shared_helper)

            @kept
            @override
            def wrapped_inside(self):
                return 1

            @override
            @kept
            def wrapped_outside(self):
                return 1

            @functools.lru_cache
            def cached(self):
                return 1
    """,
    "properties": """
        class M:
            @property
            def plain(self):
                return 1

            @property
            @override
            def marked(self):
                return 1

            @override
            @property
            def mark_lost(self):
                return 1

            @property
            def with_setter(self):
                return 1

            @with_setter.setter
            def with_setter(self, value):
                pass

            @property
            @override
            def marked_with_setter(self):
                return 1

            @marked_with_setter.setter
            def marked_with_setter(self, value):
                pass

            @property
            def setter_marked(self):
                return 1

            @setter_marked.setter
            @override
            def setter_marked(self, value):
                pass

            @property
            def new_getter(self):
                return 1

            @new_getter.getter
            @override
            def new_getter(self):
                return 2

            def getter_fn(self):
                return 1

            @override
            def marked_getter_fn(self):
                return 1

            call_form = property(getter_fn)
            call_form_marked = property(marked_getter_fn)
            call_form_kw = property(fget=marked_getter_fn)

            @cached_property
            def cached(self):
                return 1

            @cached_property
            @override
            def cached_marked(self):
                return 1

            @override
            @functools.cached_property
            def cached_marked_outside(self):
                return 1
    """,
    "class_and_static": """
        class M:
            @classmethod
            def cm(cls):
                return 1

            @classmethod
            @override
            def cm_marked(cls):
                return 1

            @override
            @classmethod
            def cm_marked_outside(cls):
                return 1

            @staticmethod
            def sm():
                return 1

            @staticmethod
            @override
            def sm_marked():
                return 1

            @override
            @staticmethod
            def sm_marked_outside():
                return 1

            cm_call = classmethod(shared_helper)
            sm_call = staticmethod(marked_helper)
    """,
    "hybrids_and_declared": """
        class M:
            @hybrid_property
            def hp(self):
                return 1

            @hp.expression
            def hp(cls):
                return 1

            @hybrid_property
            @override
            def hp_marked(self):
                return 1

            @override
            @hybrid_property
            def hp_marked_outside(self):
                return 1

            @hybrid_property
            @override
            def hp_inplace(self):
                return 1

            @hp_inplace.inplace.expression
            @classmethod
            def _hp_inplace_expression(cls):
                return 1

            @hybrid_method
            def hm(self, x):
                return x

            @hybrid_method
            @override
            def hm_marked(self, x):
                return x

            @declared_attr
            def da(cls):
                return db.Column(db.Integer)

            @declared_attr
            @override
            def da_marked(cls):
                return db.Column(db.Integer)

            @declared_attr.directive
            def directive(cls):
                return "x"

            @declared_attr.cascading
            def cascading(cls):
                return db.Column(db.Integer)
    """,
    "skipped_values": """
        class M:
            LIMIT = 10
            NAME = "x"
            NOTHING = None
            ITEMS = [1, 2]
            PAIR = (1, 2)
            TABLE = {"a": 1}
            KINDS = {"a", "b"}
            FLAG = True
            obj = object()

            class Nested:
                pass

            Alias = Point
            only: int
    """,
    "inheritance": """
        class Base:
            from_base = db.Column(db.Integer)
            replaced = db.Column(db.Integer)
            hidden = db.Column(db.Integer)

            def base_method(self):
                return 1

            @override
            def overridden(self):
                return 1


        class Middle(Base):
            def replaced(self):
                return 2

            hidden: Mapped[int]

            def overridden(self):
                return 2


        class M(Middle):
            own = db.Column(db.String(5))
    """,
    "rebinding_and_del": """
        class M:
            x = db.Column(db.Integer)

            def x(self):
                return 1

            y = 1
            y = db.Column(db.Integer)

            z = db.Column(db.Integer)
            del z

            if True:
                cond = db.Column(db.Integer)
            try:
                tried = db.Column(db.Integer)
            except Exception:
                pass
    """,
}


MODELS = {
    "plain": """
        class Thing(db.Model):
            __tablename__ = "thing"
            id = db.Column(db.Integer, primary_key=True)
            email_address = db.Column("email", db.String(50))
            count: Mapped[int]
            typed: Mapped[int] = mapped_column()
            syn = synonym("email_address")
            prop_col = column_property(db.Column(db.Integer))
            owner = relationship("Other")
            LIMIT = 10

            def meth(self):
                return 1

            @property
            def prop(self):
                return 1

            @hybrid_property
            def hybrid(self):
                return 1

            proxy = association_proxy("owner", "name")

            class Inner:
                pass
    """,
    "model_mixins": """
        class Visibility:
            visible = db.Column(db.Boolean, default=True)
            CHOICES = ("a", "b")

            def is_visible(self):
                return self.visible

            @declared_attr
            def owner_id(cls):
                return db.Column(db.Integer)


        class Page(db.Model, Visibility):
            __tablename__ = "page"
            id = db.Column(db.Integer, primary_key=True)
            title = db.Column(db.String(50))
    """,
    "external_base": """
        class User(db.Model, UserMixin):
            __tablename__ = "user"
            id = db.Column(db.Integer, primary_key=True)
            email = db.Column(db.String(50))
    """,
}

MODEL_NAMES = {"plain": "Thing", "model_mixins": "Page", "external_base": "User"}


def _source(body: str) -> str:
    return HEADER + "\n" + textwrap.dedent(body).strip() + "\n"


def _write(tmp_path, source: str):
    """The file as a feature has it, importing the framework's db (the run
    gets an isolated one instead)."""
    pkg = tmp_path / "src" / "splent_io" / "splent_feature_case"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "models.py").write_text("from splent_framework.db import db\n" + source)
    return SourcePackage(pkg, IMPORT)


@pytest.fixture
def run(monkeypatch):
    """Run a source as the module splent_io.splent_feature_case.models, the
    way SQLAlchemy needs it to read Mapped[...] annotations."""

    def _run(source: str, db):
        module = types.ModuleType(f"{IMPORT}.models")
        module.db = db
        monkeypatch.setitem(sys.modules, module.__name__, module)
        exec(compile(source, f"{IMPORT}/models.py", "exec"), module.__dict__)
        return module.__dict__

    return _run


@pytest.fixture
def db(monkeypatch):
    fresh = SQLAlchemy()
    monkeypatch.setattr(model_extender, "db", fresh)
    return fresh


def _runtime_columns(cls) -> dict[str, str]:
    """{attribute: column name} for every column the runtime would inject."""
    found = {}
    for name, raw, _ in model_extender._mixin_items(cls, None):
        attribute = model_extender.describe_attribute(raw)
        if attribute is not None and attribute.kind == "column":
            found[name] = model_extender._column_name(raw, name)
    return found


@pytest.mark.parametrize("case", sorted(MIXINS))
def test_mixin_attributes_match_the_runtime(tmp_path, db, run, case):
    source = _source(MIXINS[case])
    live = run(source, db)["M"]

    facts = read_mixin(_write(tmp_path, source), "M")

    assert facts is not None
    assert facts.attributes == model_extender.mixin_attributes(live)
    assert facts.columns == _runtime_columns(live)


@pytest.mark.parametrize("case", sorted(MODELS))
def test_model_facts_match_the_runtime(tmp_path, db, run, case):
    source = _source(MODELS[case])
    live = run(source, db)[MODEL_NAMES[case]]

    facts = read_model(_write(tmp_path, source), MODEL_NAMES[case])

    assert facts is not None
    assert facts.attributes == model_extender.model_attributes(live)
    candidates = (
        set(facts.defined)
        | set(facts.mapped)
        | set(model_extender.model_attributes(live))
        | set(live.__table__.c.keys())
    )
    for name in sorted(candidates):
        assert (name in facts.defined) == model_extender._base_defines(live, name), name
        assert (name in facts.mapped) == model_extender._base_maps(live, name), name


# ---------------------------------------------------------------------------
# Where the classes come from
# ---------------------------------------------------------------------------


def _package(tmp_path, files: dict[str, str]):
    pkg = tmp_path / "src" / "splent_io" / "splent_feature_case"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    for rel, source in files.items():
        path = pkg / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(source).lstrip())
    return SourcePackage(pkg, IMPORT)


def test_a_mixin_imported_into_models_is_read_from_its_module(tmp_path):
    pkg = _package(
        tmp_path,
        {
            "models.py": "from .mixins import TagsMixin as NotesMixin\n",
            "mixins.py": """
                from splent_framework.db import db


                class Base:
                    shared = db.Column(db.Integer)


                class TagsMixin(Base):
                    tags = db.Column(db.String(50))
            """,
        },
    )

    facts = read_mixin(pkg, "NotesMixin")

    assert sorted(facts.attributes) == ["shared", "tags"]


def test_a_mixin_imported_by_absolute_name_is_found(tmp_path):
    pkg = _package(
        tmp_path,
        {
            "models.py": f"from {IMPORT}.parts.mixins import TagsMixin\n",
            "parts/__init__.py": "",
            "parts/mixins.py": """
                from splent_framework.db import db


                class TagsMixin:
                    tags = db.Column(db.String(50))
            """,
        },
    )

    assert sorted(read_mixin(pkg, "TagsMixin").attributes) == ["tags"]


def test_a_missing_mixin_has_no_facts(tmp_path):
    pkg = _package(tmp_path, {"models.py": "X = 1\n"})

    assert read_mixin(pkg, "TagsMixin") is None


def test_a_package_without_models_has_no_facts(tmp_path):
    pkg = _package(tmp_path, {})

    assert read_mixin(pkg, "TagsMixin") is None
    assert read_model(pkg, "Notes") is None


def test_a_model_is_found_in_another_module_of_its_package(tmp_path):
    pkg = _package(
        tmp_path,
        {
            "models.py": "from .entities import *\n",
            "entities.py": """
                from splent_framework.db import db


                class Notes(db.Model):
                    id = db.Column(db.Integer, primary_key=True)
                    title = db.Column(db.String(50))
            """,
        },
    )

    facts = read_model(pkg, "Notes")

    assert {"id", "title", "query", "metadata"} <= facts.attributes
    assert {"id", "title"} == facts.mapped


def test_a_source_that_does_not_parse_has_no_facts(tmp_path):
    pkg = _package(tmp_path, {"models.py": "class M(:\n"})

    assert read_mixin(pkg, "M") is None


def test_code_installed_from_the_workspace_is_never_imported(tmp_path, monkeypatch):
    """A class a feature takes from a product (or anything else installed
    from the workspace) is not inspected live: importing it would run
    product code. Only libraries are."""
    product = tmp_path / "some_app"
    product.mkdir()
    marker = tmp_path / "imported.txt"
    (product / "__init__.py").write_text(
        f"open({str(marker)!r}, 'w').write('ran')\nclass Base:\n    x = 1\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    pkg = _package(
        tmp_path / "feature",
        {
            "models.py": """
                from some_app import Base
                from splent_framework.db import db


                class M(Base):
                    own = db.Column(db.Integer)
            """
        },
    )

    facts = read_mixin(pkg, "M")

    assert not marker.exists()
    assert sorted(facts.attributes) == ["own"]
    monkeypatch.delitem(sys.modules, "some_app", raising=False)
