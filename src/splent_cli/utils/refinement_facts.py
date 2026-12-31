"""
Static refinement facts, and the checks product:validate runs on them.

At boot the framework checks the refiners of a product against each other
and against their bases (``splent_framework.refinement.conflicts``), on facts
it takes from the imported features. The CLI runs the same rules before boot,
on the same facts read without importing any feature:

- declarations from each feature's pyproject.toml
  (``[tool.splent.refinement]`` and ``[tool.splent.contract.extensible]``),
  found through the product the way the boot finds them;
- what a mixin adds and what a base model defines, from an AST reading of the
  package sources that follows the runtime rules of
  ``splent_framework.refinement.model_extender`` (the most derived definition
  wins, private names and plain values are never injected, a ``mapped_column``
  without a type is skipped, ``@typing.override`` marks a method, a
  classmethod, a staticmethod, a cached or hybrid property whichever side of
  the wrapper it sits, but a ``property`` only from below it);
- the template files each package ships, from a walk of ``templates/``.

A class or value the sources import from outside any feature (flask_login's
UserMixin, the framework's ``db``) is inspected live: it is a library the CLI
can import without running feature code. A decorator the reader does not know
is taken to return a function that keeps the mark, as ``functools.wraps``
does. Code it cannot follow (a conditional branch it cannot evaluate, a value
built at runtime) is read for every branch or left out; the boot still checks
the live classes.

Besides the rules of ``find_conflicts``, the check includes what the
framework finds only while it applies a mixin: a column whose table name is
taken (``attr = db.Column("<name>", ...)``), and a method that would replace a
column or relationship of the base even marked ``@typing.override``.
"""

from __future__ import annotations

import ast
import glob
import importlib
import importlib.util
import itertools
import os
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from splent_framework.refinement import conflicts as rules
from splent_framework.refinement.conflicts import Conflict, MixinAttribute
from splent_cli.utils import project_toml
from splent_cli.utils.cache_utils import features_cache

# ---------------------------------------------------------------------------
# What the reader recognises
# ---------------------------------------------------------------------------

# Objects a decorator chain can produce, and the kind each one is injected as.
_FUNCTION = "function"
_CALLABLE = "callable"  # what an unknown decorator returned
_PROPERTY = "property"
_CACHED = "cached_property"
_HYBRID_PROPERTY = "hybrid_property"
_HYBRID_METHOD = "hybrid_method"
_CLASSMETHOD = "classmethod"
_STATICMETHOD = "staticmethod"
_DECLARED = "declared_attr"

_KIND_OF = {
    _FUNCTION: rules.METHOD,
    _CALLABLE: rules.METHOD,
    _PROPERTY: rules.PROPERTY,
    _CACHED: rules.PROPERTY,
    _HYBRID_PROPERTY: rules.PROPERTY,
    _HYBRID_METHOD: rules.METHOD,
    _CLASSMETHOD: rules.CLASSMETHOD,
    _STATICMETHOD: rules.STATICMETHOD,
    _DECLARED: rules.OTHER,
}

_WRAPPERS = {
    "property": _PROPERTY,
    "cached_property": _CACHED,
    "hybrid_property": _HYBRID_PROPERTY,
    "hybrid_method": _HYBRID_METHOD,
    "classmethod": _CLASSMETHOD,
    "staticmethod": _STATICMETHOD,
}

# Accessors that rebuild a property or hybrid from an existing one.
_ACCESSORS = {
    "setter",
    "deleter",
    "getter",
    "expression",
    "comparator",
    "update_expression",
    "overrides",
}

_COLUMN_CALLS = {"column_property", "deferred", "query_expression"}
_RELATIONSHIP_CALLS = {"relationship", "dynamic_loader", "relation"}
_MAPPER_PROPERTY_CALLS = {"synonym", "composite"}
_DESCRIPTOR_CALLS = {"association_proxy"}
_METHOD_CALLS = {"partial", "partialmethod"}
# Schema items mapped_column takes positionally that are not a column type.
_SCHEMA_ITEMS = {
    "ForeignKey",
    "Sequence",
    "Computed",
    "Identity",
    "CheckConstraint",
    "UniqueConstraint",
    "PrimaryKeyConstraint",
    "ForeignKeyConstraint",
    "Index",
    "FetchedValue",
    "DefaultClause",
}
_OVERRIDE_MODULES = {"typing", "typing_extensions"}
_SKIPPED_DIRS = {"tests", "migrations", "templates", "static", "__pycache__"}
_MAX_DEPTH = 8


@dataclass(frozen=True)
class _Value:
    """What a name in a class body is bound to, as far as the source tells.

    ``kind`` is the MixinAttribute kind the framework would inject, or None
    when it injects nothing (a plain value, a class, a skipped column).
    ``mapped`` says a model maps it (a column, relationship or other mapper
    property), ``column`` is the table column name a Column or
    mapped_column states, and ``obj`` what a decorator chain produced.
    """

    kind: str | None = None
    marked: bool = False
    mapped: bool = False
    column: str | None = None
    obj: str = ""


_NOTHING = _Value()


@dataclass(frozen=True)
class MixinFacts:
    """What a mixin adds to a model, as apply_model_mixin would add it.

    ``attributes`` maps each injected attribute to its kind and mark;
    ``columns`` maps each column attribute to the table column it creates.
    """

    attributes: dict[str, MixinAttribute]
    columns: dict[str, str]


@dataclass(frozen=True)
class ModelFacts:
    """What a base model defines.

    ``attributes`` is what the boot check reads (the public names of the
    class and its bases, ``dir()``); ``defined`` adds the table's column
    keys, which applying a mixin also refuses to cover; ``mapped`` is the
    columns, relationships and other mapped properties, which not even a
    method marked ``@typing.override`` may replace.
    """

    attributes: frozenset[str]
    defined: frozenset[str]
    mapped: frozenset[str]


# ---------------------------------------------------------------------------
# Sources of one package
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Symbol:
    """A module-level name: a class, a function, a value, a module or a
    live object imported from a library."""

    what: str  # "class", "function", "value", "module", "live"
    package: SourcePackage | None = None
    module: str = ""
    node: ast.AST | None = None
    obj: object = None


class SourcePackage:
    """The sources of one feature package, parsed on demand.

    ``directory`` is the package folder (``src/<namespace>/<feature>``) and
    ``import_name`` its dotted name. ``others`` maps the import names of the
    other packages the reader may follow an import into.
    """

    def __init__(
        self,
        directory: str | os.PathLike,
        import_name: str,
        *,
        others: Mapping[str, SourcePackage] | None = None,
    ) -> None:
        self.directory = Path(directory)
        self.import_name = import_name
        self.others: Mapping[str, SourcePackage] = others if others is not None else {}
        self._trees: dict[str, ast.Module | None] = {}
        self._nodes: dict[tuple, _Node] = {}

    # -- modules ------------------------------------------------------------

    def module_file(self, dotted: str) -> Path | None:
        base = self.directory.joinpath(*dotted.split(".")) if dotted else self.directory
        if dotted and base.with_suffix(".py").is_file():
            return base.with_suffix(".py")
        init = base / "__init__.py"
        return init if init.is_file() else None

    def is_package(self, dotted: str) -> bool:
        path = self.module_file(dotted)
        return path is not None and path.name == "__init__.py"

    def tree(self, dotted: str) -> ast.Module | None:
        if dotted not in self._trees:
            path = self.module_file(dotted)
            tree = None
            if path is not None:
                try:
                    tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
                except (OSError, SyntaxError, ValueError):
                    tree = None
            self._trees[dotted] = tree
        return self._trees[dotted]

    def modules(self) -> list[str]:
        """Every module of the package but tests and migrations, sorted."""
        found = []
        for root, dirs, files in os.walk(self.directory):
            dirs[:] = sorted(
                d for d in dirs if d not in _SKIPPED_DIRS and not d.startswith(".")
            )
            rel = Path(root).relative_to(self.directory)
            for name in sorted(files):
                if not name.endswith(".py"):
                    continue
                parts = list(rel.parts)
                if name != "__init__.py":
                    parts.append(name[:-3])
                found.append(".".join(parts))
        return found

    def local(self, absolute: str) -> str | None:
        """The dotted path inside this package of an absolute module name."""
        if absolute == self.import_name:
            return ""
        if absolute.startswith(self.import_name + "."):
            return absolute[len(self.import_name) + 1 :]
        return None

    def relative(self, current: str, level: int, module: str | None) -> str | None:
        """The module ``from <level dots><module>`` names, seen from
        ``current``; None when it climbs out of the package."""
        parts = current.split(".") if current else []
        if not self.is_package(current):
            parts = parts[:-1]
        drop = level - 1
        if drop > len(parts):
            return None
        if drop:
            parts = parts[:-drop]
        if module:
            parts += module.split(".")
        return ".".join(parts)

    # -- names --------------------------------------------------------------

    def lookup(self, dotted: str, name: str, depth: int = 0) -> _Symbol | None:
        """What ``name`` is bound to at module level in ``dotted``."""
        if depth > _MAX_DEPTH:
            return None
        tree = self.tree(dotted)
        if tree is None:
            return None
        found: _Symbol | None = None
        stars: list[tuple[str | None, str]] = []
        for stmt in _flatten(tree.body):
            if isinstance(stmt, ast.ClassDef) and stmt.name == name:
                found = _Symbol("class", self, dotted, stmt)
            elif (
                isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
                and stmt.name == name
            ):
                found = _Symbol("function", self, dotted, stmt)
            elif isinstance(stmt, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == name for t in stmt.targets
            ):
                found = _Symbol("value", self, dotted, stmt.value)
            elif (
                isinstance(stmt, ast.AnnAssign)
                and isinstance(stmt.target, ast.Name)
                and stmt.target.id == name
                and stmt.value is not None
            ):
                found = _Symbol("value", self, dotted, stmt.value)
            elif isinstance(stmt, ast.ImportFrom):
                source = self._import_source(dotted, stmt)
                for alias in stmt.names:
                    if alias.name == "*":
                        stars.append(source)
                    elif (alias.asname or alias.name) == name:
                        found = self._imported(source, alias.name, depth) or found
            elif isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    bound = alias.asname or alias.name.split(".")[0]
                    if bound == name:
                        target = alias.name if alias.asname else bound
                        found = self._module_symbol(target) or found
        if found is None:
            for source in stars:
                found = self._imported(source, name, depth, star=True)
                if found is not None:
                    break
        return found

    def _import_source(self, dotted: str, stmt: ast.ImportFrom):
        """(local dotted path or None, absolute module name or "")."""
        if stmt.level:
            return self.relative(dotted, stmt.level, stmt.module), ""
        module = stmt.module or ""
        return self.local(module), module

    def _imported(self, source, name: str, depth: int, *, star: bool = False):
        local, absolute = source
        if local is not None:
            symbol = self.lookup(local, name, depth + 1)
            if symbol is None and not star:
                sub = f"{local}.{name}" if local else name
                if self.module_file(sub) is not None:
                    return _Symbol("module", self, sub)
            return symbol
        if not absolute:
            return None
        other = _other_package(self.others, absolute)
        if other is not None:
            package, inner = other
            symbol = package.lookup(inner, name, depth + 1)
            if symbol is None and not star:
                sub = f"{inner}.{name}" if inner else name
                if package.module_file(sub) is not None:
                    return _Symbol("module", package, sub)
            return symbol
        if star or _is_feature_module(absolute):
            return None
        module = _import_library(absolute)
        if module is None or not hasattr(module, name):
            sub = _import_library(f"{absolute}.{name}")
            return _Symbol("live", obj=sub) if sub is not None else None
        return _Symbol("live", obj=getattr(module, name))

    def _module_symbol(self, absolute: str) -> _Symbol | None:
        local = self.local(absolute)
        if local is not None:
            return _Symbol("module", self, local)
        other = _other_package(self.others, absolute)
        if other is not None:
            return _Symbol("module", other[0], other[1])
        if _is_feature_module(absolute):
            return None
        module = _import_library(absolute)
        return _Symbol("live", obj=module) if module is not None else None


def _flatten(body: list[ast.stmt]) -> Iterable[ast.stmt]:
    """Statements of a block, those of if/try/with blocks included."""
    for stmt in body:
        if isinstance(stmt, ast.If):
            yield from _flatten(stmt.body)
            yield from _flatten(stmt.orelse)
        elif isinstance(stmt, ast.Try) or (
            hasattr(ast, "TryStar") and isinstance(stmt, ast.TryStar)
        ):
            yield from _flatten(stmt.body)
            for handler in stmt.handlers:
                yield from _flatten(handler.body)
            yield from _flatten(stmt.orelse)
            yield from _flatten(stmt.finalbody)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            yield from _flatten(stmt.body)
        else:
            yield stmt


def _other_package(others: Mapping[str, SourcePackage], absolute: str):
    for package in others.values():
        local = package.local(absolute)
        if local is not None:
            return package, local
    return None


def _is_feature_module(absolute: str) -> bool:
    return any(part.startswith(rules.FEATURE_PREFIX) for part in absolute.split("."))


# The tools themselves: importing them runs no feature or product code.
_TOOLS = {"splent_framework", "splent_cli"}


def _import_library(name: str):
    """A library module, imported to inspect a class or value it defines.

    Code of the workspace is never imported: not a feature package (see
    _is_feature_module), nor anything else installed from the workspace in
    editable mode, such as a product. A module that cannot be imported is
    simply not inspected.
    """
    top = name.split(".")[0]
    if top not in _TOOLS and _lives_in_workspace(top):
        return None
    try:
        return importlib.import_module(name)
    except Exception:  # noqa: BLE001 - anything a library raises on import
        return None


def _lives_in_workspace(top: str) -> bool:
    """True when the top-level package ``top`` is installed from the
    workspace (an editable product or feature), not from site-packages."""
    workspace = os.getenv("WORKING_DIR")
    if not workspace:
        return False
    try:
        spec = importlib.util.find_spec(top)
    except (ImportError, ValueError):
        return False
    if spec is None:
        return False
    places = list(spec.submodule_search_locations or []) or [spec.origin or ""]
    root = os.path.realpath(workspace)
    for place in places:
        path = os.path.realpath(place) if place else ""
        if not path or "site-packages" in path or "dist-packages" in path:
            continue
        if path == root or path.startswith(root + os.sep):
            return True
    return False


# ---------------------------------------------------------------------------
# Classes
# ---------------------------------------------------------------------------


@dataclass
class _ClassBody:
    """The names one class body binds, read in order like Python runs it."""

    bindings: dict[str, _Value] = field(default_factory=dict)
    # annotation-only names, mapped to whether the annotation is Mapped[...]
    annotations: dict[str, bool] = field(default_factory=dict)


class _Node:
    """One class of an MRO: from the sources, live, or not resolvable."""

    def __init__(self, key, *, local=None, live=None) -> None:
        self.key = key
        self.local = local  # (package, module, ClassDef)
        self.live = live  # a live class
        self._body: _ClassBody | None = None
        self._bases: list[_Node] | None = None

    def bases(self) -> list[_Node]:
        if self._bases is None:
            if self.live is not None:
                self._bases = [
                    _live_node(b) for b in self.live.__bases__ if b is not object
                ]
            elif self.local is not None:
                package, module, node = self.local
                found = []
                for expr in node.bases:
                    resolved = _resolve_class(package, module, expr)
                    if resolved is not None:
                        found.append(resolved)
                self._bases = found
            else:
                self._bases = []
        return self._bases

    def body(self) -> _ClassBody:
        if self._body is None:
            if self.local is not None:
                package, module, node = self.local
                self._body = _read_class_body(package, module, node)
            elif self.live is not None:
                self._body = _live_class_body(self.live)
            else:
                self._body = _ClassBody()
        return self._body


_LIVE_NODES: dict[int, _Node] = {}


def _live_node(cls) -> _Node:
    node = _LIVE_NODES.get(id(cls))
    if node is None or node.live is not cls:
        node = _Node(("live", id(cls)), live=cls)
        _LIVE_NODES[id(cls)] = node
    return node


def _local_node(package: SourcePackage, module: str, node: ast.ClassDef) -> _Node:
    key = ("local", str(package.directory), module, node.name, node.lineno)
    cached = package._nodes.get(key)
    if cached is None:
        cached = _Node(key, local=(package, module, node))
        package._nodes[key] = cached
    return cached


def _resolve_class(package: SourcePackage, module: str, expr: ast.expr):
    """The class a base expression names, or None."""
    if isinstance(expr, ast.Subscript):
        expr = expr.value
    symbol = _resolve_expr(package, module, expr)
    if symbol is None:
        return None
    if symbol.what == "class":
        return _local_node(symbol.package, symbol.module, symbol.node)
    if symbol.what == "live" and isinstance(symbol.obj, type):
        if symbol.obj is object:
            return None
        return _live_node(symbol.obj)
    return None


def _resolve_expr(package: SourcePackage, module: str, expr: ast.expr, depth=0):
    """What a Name or a dotted Attribute names at module level."""
    if depth > _MAX_DEPTH:
        return None
    if isinstance(expr, ast.Name):
        symbol = package.lookup(module, expr.id)
        if symbol is not None and symbol.what == "value" and depth < _MAX_DEPTH:
            # An alias at module level: Base = OtherBase
            if isinstance(symbol.node, (ast.Name, ast.Attribute)):
                return (
                    _resolve_expr(symbol.package, symbol.module, symbol.node, depth + 1)
                    or symbol
                )
        if symbol is None and expr.id == "object":
            return _Symbol("live", obj=object)
        return symbol
    if isinstance(expr, ast.Attribute):
        owner = _resolve_expr(package, module, expr.value, depth + 1)
        if owner is None:
            if expr.attr == "Model":
                # db.Model with db unresolved: the framework's declarative base
                return _Symbol("live", obj=_declarative_base())
            return None
        if owner.what == "module":
            return owner.package.lookup(owner.module, expr.attr)
        if owner.what == "live":
            try:
                return _Symbol("live", obj=getattr(owner.obj, expr.attr))
            except Exception:  # noqa: BLE001 - a descriptor of a library object
                return None
        return None
    return None


def _declarative_base():
    from splent_framework.db import db

    return db.Model


def _mro(node: _Node) -> list[_Node]:
    """C3 linearisation, like Python's; depth first left to right when the
    sources are inconsistent."""
    try:
        return _c3(node, set())
    except ValueError:
        seen, order = set(), []

        def walk(n):
            if n.key in seen:
                return
            seen.add(n.key)
            order.append(n)
            for b in n.bases():
                walk(b)

        walk(node)
        return order


def _c3(node: _Node, active: set) -> list[_Node]:
    if node.key in active:
        raise ValueError("cycle")
    active = active | {node.key}
    sequences = [_c3(b, active) for b in node.bases()]
    sequences.append(list(node.bases()))
    result = [node]
    sequences = [list(s) for s in sequences if s]
    while sequences:
        for seq in sequences:
            head = seq[0]
            if not any(head.key in [n.key for n in s[1:]] for s in sequences):
                break
        else:
            raise ValueError("inconsistent")
        result.append(head)
        sequences = [[n for n in s if n.key != head.key] for s in sequences]
        sequences = [s for s in sequences if s]
    return result


# ---------------------------------------------------------------------------
# Reading a class body
# ---------------------------------------------------------------------------


def _read_class_body(package: SourcePackage, module: str, node: ast.ClassDef):
    body = _ClassBody()
    reader = _BodyReader(package, module, body)
    reader.read(node.body)
    return body


class _BodyReader:
    def __init__(self, package: SourcePackage, module: str, body: _ClassBody):
        self.package = package
        self.module = module
        self.body = body

    def read(self, statements: list[ast.stmt]) -> None:
        for stmt in statements:
            self.statement(stmt)

    def statement(self, stmt: ast.stmt) -> None:
        bindings = self.body.bindings
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self._bind(stmt.name, self.decorated(stmt.decorator_list))
        elif isinstance(stmt, ast.ClassDef):
            self._bind(stmt.name, _NOTHING)
        elif isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                self._assign(target, stmt.value)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            if stmt.value is not None:
                self._bind(stmt.target.id, self.value(stmt.value))
            elif stmt.target.id not in bindings:
                self.body.annotations[stmt.target.id] = _is_mapped_annotation(
                    stmt.annotation
                )
        elif isinstance(stmt, ast.AugAssign) and isinstance(stmt.target, ast.Name):
            self._bind(stmt.target.id, _NOTHING)
        elif isinstance(stmt, ast.Delete):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    bindings.pop(target.id, None)
        elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
            for alias in stmt.names:
                if alias.name != "*":
                    self._bind(alias.asname or alias.name.split(".")[0], _NOTHING)
        elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
            if isinstance(stmt, (ast.For, ast.AsyncFor)):
                self._assign(stmt.target, None)
            self.read(stmt.body)
            self.read(stmt.orelse)
        elif isinstance(stmt, (ast.If, ast.With, ast.AsyncWith, ast.Try)) or (
            hasattr(ast, "TryStar") and isinstance(stmt, ast.TryStar)
        ):
            self.read(list(_flatten([stmt])))

    def _bind(self, name: str, value: _Value) -> None:
        self.body.bindings[name] = value
        self.body.annotations.pop(name, None)

    def _assign(self, target: ast.expr, value: ast.expr | None) -> None:
        if isinstance(target, ast.Name):
            self._bind(target.id, self.value(value) if value is not None else _NOTHING)
        elif isinstance(target, (ast.Tuple, ast.List)):
            values = (
                value.elts
                if isinstance(value, (ast.Tuple, ast.List))
                and len(value.elts) == len(target.elts)
                else [None] * len(target.elts)
            )
            for sub, sub_value in zip(target.elts, values):
                self._assign(sub, sub_value)
        elif isinstance(target, ast.Starred):
            self._assign(target.value, None)

    # -- values -------------------------------------------------------------

    def value(self, expr: ast.expr, depth: int = 0) -> _Value:
        if depth > _MAX_DEPTH:
            return _NOTHING
        if isinstance(expr, ast.Lambda):
            return _Value(rules.METHOD, obj=_FUNCTION)
        if isinstance(expr, ast.Name):
            if expr.id in self.body.bindings:
                return self.body.bindings[expr.id]
            return self._module_value(self.package, self.module, expr, depth)
        if isinstance(expr, ast.Attribute):
            return self._module_value(self.package, self.module, expr, depth)
        if isinstance(expr, ast.Call):
            return self.call(expr, depth)
        return _NOTHING

    def _module_value(self, package, module, expr, depth) -> _Value:
        symbol = _resolve_expr(package, module, expr)
        return _symbol_value(symbol, depth)

    def call(self, call: ast.Call, depth: int) -> _Value:
        name = _terminal(call.func)
        if name == "Column":
            return _Value(rules.COLUMN, mapped=True, column=_column_name(call))
        if name == "mapped_column":
            typed, column = _mapped_column(call)
            return _Value(rules.COLUMN if typed else None, mapped=True, column=column)
        if name in _RELATIONSHIP_CALLS:
            return _Value(rules.RELATIONSHIP, mapped=True)
        if name in _COLUMN_CALLS:
            return _Value(rules.COLUMN, mapped=True)
        if name in _MAPPER_PROPERTY_CALLS:
            return _Value(rules.OTHER, mapped=True)
        if name in _DESCRIPTOR_CALLS:
            return _Value(rules.OTHER)
        if name == "declared_attr":
            return _Value(rules.OTHER, mapped=True, obj=_DECLARED)
        if name in _METHOD_CALLS:
            return _Value(rules.METHOD, obj=_CALLABLE)
        if name in _WRAPPERS:
            inner = _first_argument(call, "fget" if name == "property" else "")
            marked = self.value(inner, depth + 1).marked if inner is not None else False
            obj = _WRAPPERS[name]
            return _Value(_KIND_OF[obj], marked=marked, obj=obj)
        if name == "override" and call.args:
            inner = self.value(call.args[0], depth + 1)
            if inner.obj == _PROPERTY or inner.kind is None:
                return inner
            return _Value(inner.kind, True, inner.mapped, inner.column, inner.obj)
        if name in _SCHEMA_ITEMS or name in {"backref", "object"}:
            return _NOTHING
        return self._helper_result(call, depth)

    def _helper_result(self, call: ast.Call, depth: int) -> _Value:
        """A call to a function of the package: what its return gives."""
        if not isinstance(call.func, (ast.Name, ast.Attribute)):
            return _NOTHING
        symbol = _resolve_expr(self.package, self.module, call.func)
        if symbol is None:
            return _NOTHING
        if symbol.what == "live":
            return _NOTHING  # a library call: its result is not known statically
        if symbol.what != "function":
            return _NOTHING
        reader = _BodyReader(symbol.package, symbol.module, _ClassBody())
        for stmt in ast.walk(symbol.node):
            if isinstance(stmt, ast.Return) and stmt.value is not None:
                return reader.value(stmt.value, depth + 1)
        return _NOTHING

    # -- decorators ---------------------------------------------------------

    def decorated(self, decorators: list[ast.expr]) -> _Value:
        obj, marked = _FUNCTION, False
        for dec in reversed(decorators):
            if self.is_override(dec):
                if obj != _PROPERTY:  # a property object cannot carry the mark
                    marked = True
                continue
            target = dec.func if isinstance(dec, ast.Call) else dec
            name = _terminal(target)
            previous = self._accessed(target)
            if _is_declared_attr(target):
                obj = _DECLARED
            elif name in _WRAPPERS and isinstance(target, (ast.Name, ast.Attribute)):
                obj = _WRAPPERS[name]
            elif previous is not None:
                # @x.setter and the like rebuild x around the same getter;
                # only @x.getter brings a new one.
                obj = previous.obj
                if target.attr != "getter":
                    marked = previous.marked
            else:
                obj = _CALLABLE
        if obj == _DECLARED:
            return _Value(rules.OTHER, mapped=True, obj=_DECLARED)
        return _Value(_KIND_OF[obj], marked=marked, obj=obj)

    def _accessed(self, target: ast.expr) -> _Value | None:
        """The property or hybrid ``@x.setter`` (or ``@x.inplace.setter``)
        rebuilds, when ``x`` is one bound earlier in this class body."""
        if not isinstance(target, ast.Attribute) or target.attr not in _ACCESSORS:
            return None
        owner = target.value
        if isinstance(owner, ast.Attribute) and owner.attr == "inplace":
            owner = owner.value
        if not isinstance(owner, ast.Name):
            return None
        previous = self.body.bindings.get(owner.id)
        if previous is None or previous.obj not in (_PROPERTY, _HYBRID_PROPERTY):
            return None
        return previous

    def is_override(self, dec: ast.expr) -> bool:
        if isinstance(dec, ast.Attribute):
            return dec.attr == "override"
        if not isinstance(dec, ast.Name):
            return False
        if dec.id == "override":
            return True
        symbol = self.package.lookup(self.module, dec.id)
        if symbol is not None and symbol.what == "live":
            obj = symbol.obj
            return getattr(obj, "__name__", "") == "override" and (
                getattr(obj, "__module__", "") in _OVERRIDE_MODULES
            )
        return False


def _symbol_value(symbol: _Symbol | None, depth: int) -> _Value:
    """What binding a module-level symbol to a class attribute gives."""
    if symbol is None or depth > _MAX_DEPTH:
        return _NOTHING
    if symbol.what == "class" or symbol.what == "module":
        return _NOTHING
    if symbol.what == "function":
        reader = _BodyReader(symbol.package, symbol.module, _ClassBody())
        return reader.decorated(symbol.node.decorator_list)
    if symbol.what == "value":
        reader = _BodyReader(symbol.package, symbol.module, _ClassBody())
        return reader.value(symbol.node, depth + 1)
    if symbol.what == "live":
        return _live_value(symbol.obj)
    return _NOTHING


def _live_value(raw) -> _Value:
    """A live object, described the way the framework describes it."""
    from sqlalchemy import Column
    from sqlalchemy.orm import MapperProperty, declared_attr
    from sqlalchemy.orm.properties import MappedColumn

    from splent_framework.refinement.model_extender import describe_attribute

    try:
        attribute = describe_attribute(raw)
    except Exception:  # noqa: BLE001 - an odd library object
        return _NOTHING
    mapped = isinstance(raw, (MapperProperty, declared_attr)) or (
        attribute is not None and attribute.kind in (rules.COLUMN, rules.RELATIONSHIP)
    )
    if attribute is None:
        return _Value(None, mapped=mapped)
    column = raw.column if isinstance(raw, MappedColumn) else raw
    name = column.name if isinstance(column, Column) else None
    return _Value(attribute.kind, attribute.marked_override, mapped, name or None)


def _live_class_body(cls) -> _ClassBody:
    body = _ClassBody()
    for name, raw in vars(cls).items():
        body.bindings[name] = _live_value(raw)
    try:
        import inspect

        annotations = inspect.get_annotations(cls)
    except Exception:  # noqa: BLE001 - unresolvable annotations
        annotations = {}
    for name, annotation in annotations.items():
        if name not in body.bindings:
            body.annotations[name] = "Mapped[" in str(annotation) or (
                getattr(annotation, "__name__", "") == "Mapped"
            )
    return body


def _terminal(expr: ast.expr) -> str:
    """The last name of a dotted expression (``db.Column`` gives Column)."""
    if isinstance(expr, ast.Call):
        return _terminal(expr.func)
    if isinstance(expr, ast.Attribute):
        return expr.attr
    if isinstance(expr, ast.Name):
        return expr.id
    return ""


def _is_declared_attr(expr: ast.expr) -> bool:
    """declared_attr, db.declared_attr, declared_attr.directive and the like."""
    while isinstance(expr, ast.Attribute):
        if expr.attr == "declared_attr":
            return True
        if expr.attr in ("directive", "cascading"):
            expr = expr.value
            continue
        return False
    return isinstance(expr, ast.Name) and expr.id == "declared_attr"


def _is_mapped_annotation(annotation: ast.expr) -> bool:
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        return annotation.value.replace(" ", "").split("[")[0].endswith("Mapped")
    if isinstance(annotation, ast.Subscript):
        return _terminal(annotation.value) == "Mapped"
    return False


def _string(expr: ast.expr | None) -> str | None:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return expr.value
    return None


def _is_none(expr: ast.expr) -> bool:
    return isinstance(expr, ast.Constant) and expr.value is None


def _column_name(call: ast.Call) -> str | None:
    """The name a Column(...) call gives its column, if it states one."""
    if call.args and _string(call.args[0]) is not None:
        return _string(call.args[0])
    for kw in call.keywords:
        if kw.arg == "name" and _string(kw.value) is not None:
            return _string(kw.value)
    return None


def _mapped_column(call: ast.Call) -> tuple[bool, str | None]:
    """(whether a mapped_column(...) call states a type, its column name)."""
    args = [a for a in call.args if not isinstance(a, ast.Starred)]
    name = None
    if args and _string(args[0]) is not None:
        name = _string(args[0])
        args = args[1:]
    elif args and _is_none(args[0]):
        args = args[1:]
    typed = (
        bool(args) and not _is_none(args[0]) and _terminal(args[0]) not in _SCHEMA_ITEMS
    )
    for kw in call.keywords:
        if kw.arg == "type_" and not _is_none(kw.value):
            typed = True
        elif kw.arg == "name" and _string(kw.value) is not None:
            name = _string(kw.value)
    return typed, name


def _first_argument(call: ast.Call, keyword: str) -> ast.expr | None:
    if call.args:
        return call.args[0]
    for kw in call.keywords:
        if keyword and kw.arg == keyword:
            return kw.value
    return None


# ---------------------------------------------------------------------------
# Mixins and models
# ---------------------------------------------------------------------------


def _find_class(package: SourcePackage, module: str, name: str) -> _Node | None:
    symbol = package.lookup(module, name)
    if symbol is None:
        return None
    if symbol.what == "value" and isinstance(symbol.node, (ast.Name, ast.Attribute)):
        symbol = _resolve_expr(symbol.package, symbol.module, symbol.node)
        if symbol is None:
            return None
    if symbol.what == "class":
        return _local_node(symbol.package, symbol.module, symbol.node)
    if symbol.what == "live" and isinstance(symbol.obj, type):
        return _live_node(symbol.obj)
    return None


def read_mixin(
    package: SourcePackage, mixin: str, *, module: str = "models"
) -> MixinFacts | None:
    """What the mixin class ``mixin`` of ``<package>.models`` adds to a model.

    The framework takes the mixin from the refiner's models module (defined
    there or imported into it). None when it is not there.
    """
    node = _find_class(package, module, mixin)
    if node is None:
        return None
    attributes: dict[str, MixinAttribute] = {}
    columns: dict[str, str] = {}
    seen: set[str] = set()
    for klass in _mro(node):
        if klass.live is object:
            continue
        body = klass.body()
        for name, value in body.bindings.items():
            if name in seen:
                continue
            seen.add(name)
            if name.startswith("_") or value.kind is None:
                continue
            attributes[name] = MixinAttribute(value.kind, value.marked)
            if value.kind == rules.COLUMN:
                columns[name] = value.column or name
        for name in body.annotations:
            seen.add(name)
    return MixinFacts(attributes, columns)


def read_model(package: SourcePackage, model: str) -> ModelFacts | None:
    """What the model ``model`` of a base package defines.

    Looked up like the framework does, inside the base's package: in its
    models module first, then in the other modules (tests and migrations
    aside). None when no class, or more than one, has that name.
    """
    node = _find_class(package, "models", model)
    if node is None:
        candidates = []
        for dotted in package.modules():
            tree = package.tree(dotted)
            if tree is None:
                continue
            for stmt in _flatten(tree.body):
                if isinstance(stmt, ast.ClassDef) and stmt.name == model:
                    candidates.append(_local_node(package, dotted, stmt))
        if len(candidates) != 1:
            return None
        node = candidates[0]

    attributes: set[str] = set()
    columns: set[str] = set()
    mapped: set[str] = set()
    for klass in _mro(node):
        if klass.live is object:
            continue
        body = klass.body()
        for name, value in body.bindings.items():
            if not name.startswith("_"):
                attributes.add(name)
            if value.mapped and not name.startswith("_"):
                mapped.add(name)
                if value.column:
                    columns.add(value.column)
        for name, is_mapped in body.annotations.items():
            if is_mapped and not name.startswith("_"):
                attributes.add(name)
                mapped.add(name)
    return ModelFacts(
        attributes=frozenset(attributes),
        defined=frozenset(attributes | columns),
        mapped=frozenset(mapped | columns),
    )


# ---------------------------------------------------------------------------
# Features of a product
# ---------------------------------------------------------------------------


@dataclass
class FeatureSource:
    """Where one feature's files are, if there is a local copy of them."""

    name: str
    namespace: str
    version: str | None
    root: Path | None
    entry: str = ""
    _data: dict | None = field(default=None, repr=False)

    @property
    def available(self) -> bool:
        return self.root is not None and (self.root / "pyproject.toml").is_file()

    def splent(self) -> dict:
        """[tool.splent] of its pyproject.toml. Raises OSError or
        tomllib.TOMLDecodeError when it cannot be read."""
        if self._data is None:
            with open(self.root / "pyproject.toml", "rb") as f:
                self._data = project_toml.load(f)
        splent = self._data.get("tool", {}).get("splent", {})
        return splent if isinstance(splent, dict) else {}

    def refinement(self) -> object:
        return self.splent().get("refinement", {}) or {}

    def extensible(self) -> object:
        contract = self.splent().get("contract", {})
        if not isinstance(contract, dict):
            return contract
        return contract.get("extensible", {}) or {}

    def package_dir(self) -> Path | None:
        if self.root is None:
            return None
        preferred = self.root / "src" / self.namespace / self.name
        if (preferred / "__init__.py").is_file():
            return preferred
        for candidate in sorted(glob.glob(str(self.root / "src" / "*" / self.name))):
            if os.path.isfile(os.path.join(candidate, "__init__.py")):
                return Path(candidate)
        return None

    def import_name(self) -> str:
        package = self.package_dir()
        namespace = package.parent.name if package is not None else self.namespace
        return f"{namespace}.{self.name}"


def product_source(workspace: str, product_dir: str, entry: str) -> FeatureSource:
    """The local copy of one product entry, found as the boot finds it: a
    pinned entry is its product link or cache snapshot, never an editable
    checkout of the same name."""
    from splent_cli.commands.feature.feature_compat import product_feature_dir
    from splent_cli.utils.feature_utils import parse_feature_entry

    namespace, name, version = parse_feature_entry(entry)
    root = product_feature_dir(workspace, product_dir, namespace, name, version)
    return FeatureSource(name, namespace, version, root, entry)


def spl_source(workspace: str, org: str, package: str) -> FeatureSource:
    """The local copy of an SPL feature the product does not list: the
    editable checkout at the workspace root, else the newest cached
    snapshot."""
    from splent_cli.utils.feature_utils import DEFAULT_NAMESPACE, normalize_namespace

    namespace = normalize_namespace(org) if org else DEFAULT_NAMESPACE
    root = Path(workspace) / package
    if (root / "pyproject.toml").is_file():
        return FeatureSource(package, namespace, None, root)
    cache = features_cache(workspace, namespace)
    snapshots = sorted(
        (p for p in cache.glob(f"{package}@*") if (p / "pyproject.toml").is_file()),
        key=lambda p: _version_key(p.name.split("@", 1)[1]),
    )
    if snapshots:
        newest = snapshots[-1]
        return FeatureSource(package, namespace, newest.name.split("@", 1)[1], newest)
    legacy = cache / package
    if (legacy / "pyproject.toml").is_file():
        return FeatureSource(package, namespace, None, legacy)
    return FeatureSource(package, namespace, None, None)


def _version_key(version: str):
    from packaging.version import InvalidVersion, Version

    try:
        return (1, Version(version.lstrip("v")), version)
    except InvalidVersion:
        return (0, None, version)


def _packages(sources: Iterable[FeatureSource]) -> dict[str, SourcePackage]:
    """A SourcePackage per available feature, each able to follow imports
    into the others."""
    packages: dict[str, SourcePackage] = {}
    by_import: dict[str, SourcePackage] = {}
    for source in sources:
        if not source.available:
            continue
        directory = source.package_dir()
        if directory is None:
            continue
        package = SourcePackage(directory, source.import_name(), others=by_import)
        packages[source.name] = package
        by_import[package.import_name] = package
    return packages


def join_names(names: Iterable[str]) -> str:
    """Names as a sentence lists them: a, b and c."""
    names = list(names)
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def uvl_package_names(uvl_path: str | None) -> dict[str, str]:
    """{package name: UVL feature name}, as the boot reads it from the UVL."""
    text = _read_text(uvl_path)
    if text is None:
        return {}
    from splent_framework.managers.feature_order import FeatureLoadOrderResolver

    package_map = FeatureLoadOrderResolver._parse_package_map(text)
    return {package: short for short, package in package_map.items()}


def _read_text(path: str | None) -> str | None:
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


# ---------------------------------------------------------------------------
# Load order
# ---------------------------------------------------------------------------


def read_refines(product_dir: str | os.PathLike, entries: list[str]) -> dict[str, str]:
    """{refiner: base} for a product's entries, from the metadata the boot
    reads (FeatureManager.read_refines, splent_framework 1.17.0).

    Raises FeatureError when a feature's pyproject.toml is not valid TOML.
    """
    from splent_framework.managers.feature_manager import FeatureManager

    return FeatureManager.read_refines(str(product_dir), list(entries))


def load_order_facts(product_dir: str | os.PathLike, entries: list[str]) -> dict:
    """What orders a product's features besides its model, as the arguments
    FeatureLoadOrderResolver takes: ``resolve(entries, uvl, **facts)``."""
    from splent_framework.managers.feature_manager import FeatureManager

    facts: dict = {"refines": read_refines(product_dir, entries)}
    # A framework before 1.50 orders by the model and the refinements alone.
    read_requires = getattr(FeatureManager, "read_requires", None)
    if read_requires is not None:
        facts["requires"] = read_requires(str(product_dir), list(entries))
    return facts


# ---------------------------------------------------------------------------
# The product check
# ---------------------------------------------------------------------------


@dataclass
class ProductRefinement:
    """The refinement check of one product.

    ``errors`` are declarations the boot refuses (a malformed table, an
    override of something the base does not offer, a base missing from the
    product). ``conflicts`` are the collisions. ``unchecked`` lists the
    features with no local copy, whose facts are unknown.
    """

    refiners: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    conflicts: list[Conflict] = field(default_factory=list)
    unchecked: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors and not self.conflicts


@dataclass
class _Refiner:
    facts: rules.RefinerFacts
    columns: dict[str, dict[str, str]]  # model -> {attribute: column}


def check_product(
    workspace: str | os.PathLike,
    product_dir: str | os.PathLike,
    entries: list[str],
    *,
    uvl_path: str | None = None,
) -> ProductRefinement:
    """Check the refiners of a product as its boot would, before it boots."""
    from splent_framework.refinement.parser import parse_extensible, parse_refinement
    from splent_framework.refinement.validator import validate_refinements

    workspace, product_dir = str(workspace), str(product_dir)
    sources = [product_source(workspace, product_dir, e) for e in entries]
    result = ProductRefinement()
    refinements, extensibles = {}, {}
    for source in sources:
        if not source.available:
            result.unchecked.append(source.name)
            continue
        try:
            ext_raw, ref_raw = source.extensible(), source.refinement()
        except (OSError, tomllib.TOMLDecodeError) as e:
            result.errors.append(
                f"The pyproject.toml of {source.name} cannot be read ({e})."
            )
            continue
        try:
            if ext_raw:
                extensibles[source.name] = parse_extensible(ext_raw)
            config = parse_refinement(ref_raw)
        except ValueError as e:
            result.errors.append(f"{source.name}: {e}")
            continue
        if config is not None:
            refinements[source.name] = config

    known = {s.name for s in sources}
    result.errors += validate_refinements(
        refinements, extensibles, known, conflicts=False
    )

    ordered = _ordered_names(product_dir, sources, entries, uvl_path, refinements)
    result.refiners = [name for name in ordered if name in refinements]
    packages = _packages(sources)

    refiners = [
        _refiner_facts(name, refinements[name], packages.get(name))
        for name in result.refiners
    ]
    bases: dict[str, rules.BaseFacts] = {}
    models: dict[str, dict[str, ModelFacts]] = {}
    for refiner in refiners:
        base = refiner.facts.base
        if base in bases or base not in packages:
            continue  # checked already, or not in the product (an error above)
        package = packages[base]
        wanted = sorted(
            {
                model
                for r in refiners
                if r.facts.base == base
                for model in r.facts.model_extensions
            }
        )
        found = {m: read_model(package, m) for m in wanted}
        models[base] = {m: f for m, f in found.items() if f is not None}
        bases[base] = rules.BaseFacts(
            name=base,
            is_refiner=base in refinements,
            model_attributes={m: f.attributes for m, f in models[base].items()},
            templates=rules.template_files(str(package.directory / "templates")),
            refines=refinements[base].refines if base in refinements else "",
        )

    uvl_names = uvl_package_names(uvl_path)
    result.conflicts = _conflicts(refiners, bases, models, uvl_names)
    return result


def _ordered_names(product_dir, sources, entries, uvl_path, refinements) -> list[str]:
    """Feature names in load order, the declared order when it cannot be
    resolved (validation reports why)."""
    from splent_framework.managers.feature_loader import FeatureError
    from splent_framework.managers.feature_order import FeatureLoadOrderResolver

    try:
        facts = load_order_facts(product_dir, entries)
        facts["refines"] = {n: config.refines for n, config in refinements.items()}
        ordered = FeatureLoadOrderResolver().resolve(list(entries), uvl_path, **facts)
    except FeatureError:
        ordered = list(entries)
    by_entry = {s.entry: s.name for s in sources}
    return [by_entry.get(e, e) for e in ordered]


def _refiner_facts(name, config, package: SourcePackage | None) -> _Refiner:
    facts = rules.RefinerFacts(
        name=name,
        base=config.refines,
        overrides={
            rules.TEMPLATES: {o.target for o in config.overrides_templates},
            rules.SERVICES: {o.target for o in config.overrides_services},
            rules.HOOKS: {o.target for o in config.overrides_hooks},
        },
        model_extensions={m.target: m.mixin for m in config.extends_models},
    )
    columns: dict[str, dict[str, str]] = {}
    if package is not None:
        attributes = {}
        for model, mixin in facts.model_extensions.items():
            mixin_facts = read_mixin(package, mixin)
            if mixin_facts is not None:
                attributes[model] = mixin_facts.attributes
                columns[model] = mixin_facts.columns
        facts.model_attributes = attributes
        facts.templates = rules.template_files(str(package.directory / "templates"))
    return _Refiner(facts, columns)


def _conflicts(
    refiners: list[_Refiner],
    bases: Mapping[str, rules.BaseFacts],
    models: Mapping[str, Mapping[str, ModelFacts]],
    uvl_names: Mapping[str, str],
) -> list[Conflict]:
    """find_conflicts, with the two model rules read the way the framework
    applies a mixin (column names, mapped attributes of the base).

    Every conflict find_conflicts reports stays reported; the model rules
    only add to them and word a shadowed column or relationship as the
    framework does when it applies the mixin.
    """
    found = rules.find_conflicts(
        [r.facts for r in refiners], bases, uvl_names=uvl_names
    )
    model_codes = (rules.ATTRIBUTE_TWICE, rules.SHADOWS_BASE)
    applied = _attributes_twice(refiners, uvl_names) + _shadows(refiners, models)
    keys = {(c.code, c.features, c.target) for c in applied}
    others = [c for c in found if c.code not in model_codes]
    leftovers = [
        c
        for c in found
        if c.code in model_codes and (c.code, c.features, c.target) not in keys
    ]
    # Rule order, as find_conflicts gives it; within a rule, load order.
    order = {code: i for i, code in enumerate(rules.CODES)}
    return sorted(
        others + applied + leftovers, key=lambda c: order.get(c.code, len(order))
    )


def _attributes_twice(
    refiners: list[_Refiner], uvl_names: Mapping[str, str]
) -> list[Conflict]:
    """Two refiners putting one attribute or one table column on a model.

    A name is the attribute or the column it creates; the first refiner in
    load order to bring it keeps it, as when the framework applies them.
    """
    found = []
    claimed: dict[tuple[str, str], dict[str, str]] = {}
    for refiner in refiners:
        facts = refiner.facts
        for model in facts.model_attributes:
            record = claimed.setdefault((facts.base, model), {})
            columns = refiner.columns.get(model, {})
            mine = {}
            for attr in sorted(facts.attributes_of(model)):
                names = tuple(dict.fromkeys((attr, columns.get(attr, attr))))
                clash = next(
                    (n for n in names if n in record and record[n] != facts.name),
                    None,
                )
                if clash is not None:
                    found.append(
                        rules.attribute_twice(
                            model,
                            attr,
                            facts.base,
                            record[clash],
                            facts.name,
                            column=clash if clash != attr else None,
                            uvl_names=uvl_names,
                        )
                    )
                for name in names:
                    mine.setdefault(name, facts.name)
            for name, owner in mine.items():
                record.setdefault(name, owner)
    return found


def _shadows(
    refiners: list[_Refiner], models: Mapping[str, Mapping[str, ModelFacts]]
) -> list[Conflict]:
    """Attributes that take a name the base model defines, as applying the
    mixin finds them: by attribute or column name, and a column or
    relationship of the base never replaced, marked or not."""
    found = []
    for refiner in refiners:
        facts = refiner.facts
        base_models = models.get(facts.base, {})
        for model in facts.model_attributes:
            base_model = base_models.get(model)
            if base_model is None:
                continue
            columns = refiner.columns.get(model, {})
            for attr, attribute in sorted(facts.attributes_of(model).items()):
                names = tuple(dict.fromkeys((attr, columns.get(attr, attr))))
                taken = next((n for n in names if n in base_model.defined), None)
                if taken is None:
                    continue
                mapped = any(n in base_model.mapped for n in names)
                if mapped or not attribute.may_shadow:
                    found.append(
                        rules.shadows_base(
                            facts.name,
                            facts.base,
                            model,
                            attr,
                            attribute,
                            base_is_mapped=mapped,
                            base_attr=taken if taken != attr else None,
                        )
                    )
    return found


# ---------------------------------------------------------------------------
# The SPL check
# ---------------------------------------------------------------------------


@dataclass
class PairWarning:
    """Two refiners of the SPL that collide, with what the UVL says.

    ``allowed`` is True when the UVL allows both in one product, None when
    that could not be checked (``reason`` says why).
    """

    first: str  # UVL names
    second: str
    conflicts: list[Conflict]
    allowed: bool | None = True
    reason: str = ""

    @property
    def exclusion(self) -> str:
        return f"!({self.first} & {self.second})"


@dataclass
class SplRefinement:
    refiners: list[str] = field(default_factory=list)  # UVL names
    warnings: list[PairWarning] = field(default_factory=list)
    unchecked: list[str] = field(default_factory=list)  # UVL names


_PAIR_CODES = (rules.DUPLICATE_OVERRIDE, rules.ATTRIBUTE_TWICE)


def check_spl(
    workspace: str | os.PathLike,
    product_dir: str | os.PathLike,
    entries: list[str],
    uvl_path: str,
    *,
    skip_unchecked: Iterable[str] = (),
) -> SplRefinement:
    """Check every pair of refiners of the product's SPL.

    A pair whose facts are available locally is checked with the conflict
    rules between two refiners (two overrides of one target, one attribute
    or column added twice). A pair that collides, and whose features are not
    both in the product (the product check reports those), is checked
    against the UVL with the SAT machinery of product:validate's
    configuration phase; it is a warning when the UVL allows both in one
    product. Features with no local copy are listed in ``unchecked``,
    except those named in ``skip_unchecked`` (already reported).
    """
    from splent_framework.managers.feature_order import FeatureLoadOrderResolver
    from splent_framework.refinement.parser import parse_refinement

    workspace, product_dir = str(workspace), str(product_dir)
    text = _read_text(uvl_path) or ""
    package_map = FeatureLoadOrderResolver._parse_package_map(text)
    orgs = _parse_orgs(text)
    uvl_names = {package: short for short, package in package_map.items()}
    in_product = {}
    for e in entries:
        source = product_source(workspace, product_dir, e)
        in_product[source.name] = source

    result = SplRefinement()
    skipped = set(skip_unchecked)
    sources: list[tuple[str, FeatureSource]] = []
    for short, package in package_map.items():
        source = in_product.get(package) or spl_source(
            workspace, orgs.get(short, ""), package
        )
        if not source.available:
            if package not in skipped:
                result.unchecked.append(short)
            continue
        sources.append((short, source))

    packages = _packages(s for _, s in sources)
    refiners: list[tuple[str, _Refiner]] = []
    for short, source in sources:
        try:
            config = parse_refinement(source.refinement())
        except (ValueError, OSError, tomllib.TOMLDecodeError):
            continue  # a broken declaration is the product check's to report
        if config is None:
            continue
        refiners.append(
            (short, _refiner_facts(source.name, config, packages.get(source.name)))
        )
    result.refiners = [short for short, _ in refiners]

    solver = None
    for (sa, ra), (sb, rb) in itertools.combinations(refiners, 2):
        if ra.facts.name in in_product and rb.facts.name in in_product:
            continue
        pair = [ra, rb]
        found = [
            c
            for c in _conflicts(pair, {}, {}, uvl_names)
            if c.code in _PAIR_CODES
            and set(c.features) == {ra.facts.name, rb.facts.name}
        ]
        if not found:
            continue
        if solver is None:
            solver = _PairSolver(uvl_path)
        allowed = solver.allows(sa, sb)
        if allowed is False:
            continue
        result.warnings.append(
            PairWarning(sa, sb, found, allowed=allowed, reason=solver.error)
        )
    return result


def _parse_orgs(uvl_text: str) -> dict[str, str]:
    """{UVL feature name: org attribute}."""
    import re

    orgs = {}
    for line in uvl_text.splitlines():
        stripped = line.strip()
        name = re.match(r"^(\w+)\s*\{", stripped)
        org = re.search(r"org\s+['\"]([^'\"]+)['\"]", stripped)
        if name and org:
            orgs[name.group(1)] = org.group(1)
    return orgs


class _PairSolver:
    """Whether the UVL allows two features in one product, answered by the
    SAT check product:validate's configuration phase runs (flamapy, a
    partial configuration selecting both)."""

    def __init__(self, uvl_path: str) -> None:
        self.error = ""
        self._model = None
        try:
            from splent_cli.commands.uvl.uvl_utils import flama_model

            self._model = flama_model(uvl_path)
        except Exception as e:  # noqa: BLE001 - flamapy missing or the model unreadable
            self.error = getattr(e, "message", "") or str(e)

    def allows(self, first: str, second: str) -> bool | None:
        if self._model is None:
            return None
        from splent_cli.commands.uvl.uvl_utils import write_csvconf_full

        conf = write_csvconf_full([first, second], {first, second})
        try:
            return bool(
                self._model.satisfiable_configuration(conf, full_configuration=False)
            )
        except Exception as e:  # noqa: BLE001
            self.error = str(e)
            return None
        finally:
            try:
                os.remove(conf)
            except OSError:
                pass
