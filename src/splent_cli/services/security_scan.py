"""Refuse the SQL injection and XSS sinks no runtime can catch.

The framework escapes what a template prints, ``| safe`` trusts only
Markup, and the ORM and ``text()`` with bound parameters send values apart
from the statement. None of that sees the code that builds a statement or
markup from a string before it gets there, or a template that runs code
the Content-Security-Policy refuses. This module reads a feature's sources,
without importing them, and names each such sink with its file, line, rule
and fix.

Python, read as a syntax tree:

- ``sql-from-string``. The SQL of ``text()``, ``.execute()``,
  ``.exec_driver_sql()`` or ``literal_column()``, or a string given to
  ``.filter()``, ``.where()``, ``.order_by()`` or ``.having()``, built with
  an f-string, ``%``, ``+`` or ``.format()`` from a value that is not a
  literal.
- ``markup-from-string``. ``Markup()`` of a string built that way from a
  value that is not escaped. ``Markup("...").format()`` escapes, so it is
  fine.
- ``template-from-string``. ``render_template_string()`` of a template that
  is not a literal.

Templates, the ``.html``, ``.j2``, ``.xml`` and ``.svg`` files under a
feature's ``templates/``:

- ``autoescape-off``. ``{% autoescape false %}``.
- ``inline-handler``. An ``on...=`` attribute in a tag.
- ``inline-script``. A ``<script>`` with code of its own and no ``src`` or
  ``nonce``. A data block (``application/json``, ``application/ld+json``
  or any other type that is not JavaScript) is fine.
- ``javascript-url``. An ``href``, ``src``, ``action`` or ``formaction``
  that starts with ``javascript:``.

A value is not variable when it is a literal, a module-level constant, a
pick from a constant mapping, or a local name every assignment of which is
one of those. A reviewed exception says so on its line, ``# splent: allow
<rule>`` in Python and ``{# splent: allow <rule> #}`` in a template. In
Python any line of the statement counts, so the comment holds wherever a
formatter moves it.
"""

from __future__ import annotations

import ast
import bisect
import contextlib
import dataclasses
import functools
import hashlib
import io
import json
import os
import re
import sys
import tokenize
from pathlib import Path

SQL = "sql-from-string"
MARKUP = "markup-from-string"
TEMPLATE = "template-from-string"
AUTOESCAPE = "autoescape-off"
HANDLER = "inline-handler"
SCRIPT = "inline-script"
JS_URL = "javascript-url"

#: Every rule and the fix it suggests.
RULES: dict[str, str] = {
    SQL: (
        'Bind the values, text("... WHERE id = :id").bindparams(id=value), '
        "or use the ORM."
    ),
    MARKUP: (
        'Build it with Markup("<b>{}</b>").format(value), which escapes each '
        "value, or wrap each value in escape()."
    ),
    TEMPLATE: (
        "Put the template in the feature's templates/ and call "
        "render_template() with the values as its context."
    ),
    AUTOESCAPE: (
        "Remove it. Build the HTML your code owns as Markup in Python, and "
        "| safe cleans any other string."
    ),
    HANDLER: (
        "Bind the handler in the feature's JavaScript with "
        "addEventListener, and find the element by a data- attribute."
    ),
    SCRIPT: (
        "Move the code to the feature's JavaScript, or add "
        'nonce="{{ csp_nonce() }}". Data goes in a '
        '<script type="application/json"> block.'
    ),
    JS_URL: (
        'Use a <button type="button"> and bind its click in the feature\'s JavaScript.'
    ),
}

#: The fix for an ordering a string chooses, which a request usually names.
ORDER_FIX = (
    "Order by a column taken from a mapping of the allowed ones "
    "(sort_by in splent_framework.security), never by a string."
)

TEMPLATE_SUFFIXES = frozenset({".html", ".j2", ".xml", ".svg"})

# Folders that are not the feature's own sources.
_SKIP_DIRS = frozenset(
    {
        "tests",
        "__pycache__",
        "node_modules",
        ".git",
        ".ruff_cache",
        ".pytest_cache",
        ".mypy_cache",
    }
)


@dataclasses.dataclass(frozen=True)
class Finding:
    """One sink, at ``path`` (relative to what was scanned) and ``line``."""

    path: str
    line: int
    rule: str
    message: str
    fix: str

    @property
    def location(self) -> str:
        return f"{self.path}:{self.line}"

    def __str__(self) -> str:
        return f"{self.location} [{self.rule}] {self.message}"


# ── Exceptions on the line ────────────────────────────────────────────

_ALLOW = re.compile(r"splent:\s*allow\s+([a-z][a-z-]*(?:\s*,\s*[a-z][a-z-]*)*)")
_TEMPLATE_ALLOW = re.compile(r"\{#.*?#\}", re.S)


def _rules_allowed(comment: str) -> set[str]:
    match = _ALLOW.search(comment)
    if not match:
        return set()
    return {rule.strip() for rule in match.group(1).split(",")}


def _python_allows(source: str) -> dict[int, set[str]]:
    """``{line: rules}`` of the ``# splent: allow`` comments of SOURCE."""
    allows: dict[int, set[str]] = {}
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.COMMENT:
                rules = _rules_allowed(token.string)
                if rules:
                    allows.setdefault(token.start[0], set()).update(rules)
    except (tokenize.TokenError, SyntaxError):
        pass
    return allows


# ── Python ────────────────────────────────────────────────────────────

_TEXT_NAMES = frozenset(
    {
        "sqlalchemy.text",
        "sqlalchemy.sql.text",
        "sqlalchemy.sql.expression.text",
        "sqlalchemy.sql.elements.text",
    }
)
_SQLALCHEMY_MODULES = frozenset(
    {"sqlalchemy", "sqlalchemy.sql", "sqlalchemy.sql.expression"}
)
# The objects a bare ``.text()`` or ``.literal_column()`` is SQLAlchemy's on:
# the module under any alias, and Flask-SQLAlchemy's db.
_SQLALCHEMY_HOLDERS = frozenset({"db", "sa", "sqlalchemy"})
_MARKUP_MODULES = frozenset({"markupsafe", "flask", "jinja2", "jinja2.utils"})
_ESCAPE_MODULES = _MARKUP_MODULES | {"html", "Markup", "markupsafe.Markup"}
_EXECUTE = frozenset({"execute", "exec_driver_sql"})
_CLAUSES = frozenset({"filter", "where", "order_by", "having"})
# String methods whose result is as constant as their inputs.
_STR_METHODS = frozenset(
    {
        "format",
        "join",
        "upper",
        "lower",
        "strip",
        "lstrip",
        "rstrip",
        "replace",
        "title",
        "capitalize",
    }
)

_F_STRING = "an f-string"
_PERCENT = "% formatting"
_PLUS = "+ concatenation"
_FORMAT = ".format()"


@dataclasses.dataclass
class _Binding:
    """How a name gets its value in a scope: ``assign`` and ``aug`` with
    the value, ``for`` with what is iterated, ``opaque`` otherwise (a
    parameter, an import, an ``as`` target)."""

    kind: str
    value: ast.AST | None = None


class _Scope:
    def __init__(self, node, parent: _Scope | None, cls: str | None = None):
        self.node = node
        self.parent = parent
        self.is_class = isinstance(node, ast.ClassDef)
        self.cls = cls
        self.bindings: dict[str, list[_Binding]] = {}

    def bind(self, name: str, kind: str, value=None) -> None:
        self.bindings.setdefault(name, []).append(_Binding(kind, value))


def _dotted(node) -> str | None:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def _target_names(target) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        return [n for elt in target.elts for n in _target_names(elt)]
    if isinstance(target, ast.Starred):
        return _target_names(target.value)
    return []


class _Collector(ast.NodeVisitor):
    """Builds the scopes of a module: who binds each name, and how."""

    def __init__(self, module):
        self.scopes: dict[ast.AST, _Scope] = {}
        self.classes: dict[str, dict[str, ast.AST]] = {}
        self.aliases: dict[str, str] = {}
        self.stack: list[_Scope] = []
        self.stack.append(self._open(module, None))

    def _open(self, node, cls) -> _Scope:
        scope = _Scope(node, self.stack[-1] if self.stack else None, cls)
        self.scopes[node] = scope
        return scope

    @property
    def scope(self) -> _Scope:
        return self.stack[-1]

    def _bind_target(self, target, kind, value) -> None:
        if isinstance(target, ast.Name):
            self.scope.bind(target.id, kind, value)
        elif isinstance(target, (ast.Tuple, ast.List)):
            pairs = (
                isinstance(value, (ast.Tuple, ast.List))
                and len(value.elts) == len(target.elts)
                and kind == "assign"
            )
            for i, elt in enumerate(target.elts):
                if pairs and not isinstance(elt, ast.Starred):
                    self._bind_target(elt, kind, value.elts[i])
                else:
                    for name in _target_names(elt):
                        self.scope.bind(
                            name, "for" if kind == "for" else "opaque", value
                        )
        elif isinstance(target, ast.Starred):
            for name in _target_names(target.value):
                self.scope.bind(name, "opaque")

    # Scopes

    def _function(self, node) -> None:
        self.scope.bind(node.name, "opaque")
        for default in node.args.defaults + node.args.kw_defaults:
            if default is not None:
                self.visit(default)
        for decorator in node.decorator_list:
            self.visit(decorator)
        cls = self.scope.node.name if self.scope.is_class else self.scope.cls
        self.stack.append(self._open(node, cls))
        args = node.args
        for arg in args.posonlyargs + args.args + args.kwonlyargs:
            self.scope.bind(arg.arg, "opaque")
        for arg in (args.vararg, args.kwarg):
            if arg is not None:
                self.scope.bind(arg.arg, "opaque")
        for stmt in node.body:
            self.visit(stmt)
        self.stack.pop()

    visit_FunctionDef = _function
    visit_AsyncFunctionDef = _function

    def visit_Lambda(self, node) -> None:
        self.stack.append(self._open(node, self.scope.cls))
        args = node.args
        for arg in args.posonlyargs + args.args + args.kwonlyargs:
            self.scope.bind(arg.arg, "opaque")
        self.visit(node.body)
        self.stack.pop()

    def visit_ClassDef(self, node) -> None:
        self.scope.bind(node.name, "opaque")
        for base in node.bases:
            self.visit(base)
        self.stack.append(self._open(node, node.name))
        if self.stack[-2].node is self.stack[0].node:
            attrs = self.classes.setdefault(node.name, {})
            for stmt in node.body:
                if isinstance(stmt, ast.Assign):
                    for target in stmt.targets:
                        if isinstance(target, ast.Name):
                            attrs[target.id] = stmt.value
                elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                    if isinstance(stmt.target, ast.Name):
                        attrs[stmt.target.id] = stmt.value
        for stmt in node.body:
            self.visit(stmt)
        self.stack.pop()

    # Bindings

    def visit_Assign(self, node) -> None:
        for target in node.targets:
            self._bind_target(target, "assign", node.value)
        self.generic_visit(node)

    def visit_AnnAssign(self, node) -> None:
        if node.value is not None:
            self._bind_target(node.target, "assign", node.value)
        self.generic_visit(node)

    def visit_AugAssign(self, node) -> None:
        if isinstance(node.target, ast.Name):
            self.scope.bind(node.target.id, "aug", node.value)
        self.generic_visit(node)

    def visit_NamedExpr(self, node) -> None:
        self._bind_target(node.target, "assign", node.value)
        self.generic_visit(node)

    def _loop(self, node) -> None:
        self._bind_target(node.target, "for", node.iter)
        self.generic_visit(node)

    visit_For = _loop
    visit_AsyncFor = _loop
    visit_comprehension = _loop

    def visit_withitem(self, node) -> None:
        if node.optional_vars is not None:
            for name in _target_names(node.optional_vars):
                self.scope.bind(name, "opaque")
        self.generic_visit(node)

    def visit_ExceptHandler(self, node) -> None:
        if node.name:
            self.scope.bind(node.name, "opaque")
        self.generic_visit(node)

    def visit_Import(self, node) -> None:
        for alias in node.names:
            if alias.asname:
                self.aliases[alias.asname] = alias.name
                self.scope.bind(alias.asname, "opaque")
            else:
                head = alias.name.split(".")[0]
                self.aliases.setdefault(head, head)
                self.scope.bind(head, "opaque")

    def visit_ImportFrom(self, node) -> None:
        module = node.module or ""
        for alias in node.names:
            name = alias.asname or alias.name
            self.aliases[name] = f"{module}.{alias.name}" if module else alias.name
            self.scope.bind(name, "opaque")

    def visit_Global(self, node) -> None:
        for name in node.names:
            self.scope.bind(name, "opaque")

    visit_Nonlocal = visit_Global


class _PythonScan(ast.NodeVisitor):
    def __init__(self, tree, path: str, allows: dict[int, set[str]]):
        collector = _Collector(tree)
        collector.visit(tree)
        self.scopes = collector.scopes
        self.classes = collector.classes
        self.aliases = collector.aliases
        self.module_scope = self.scopes[tree]
        self.stack = [self.module_scope]
        self.path = path
        self.allows = allows
        self.findings: list[Finding] = []
        self.statements: list[ast.stmt] = []

    def visit(self, node):
        if not isinstance(node, ast.stmt):
            return super().visit(node)
        self.statements.append(node)
        try:
            return super().visit(node)
        finally:
            self.statements.pop()

    # Scopes, as the collector opened them

    def _enter(self, node) -> None:
        self.stack.append(self.scopes.get(node, self.stack[-1]))
        self.generic_visit(node)
        self.stack.pop()

    visit_FunctionDef = _enter
    visit_AsyncFunctionDef = _enter
    visit_Lambda = _enter
    visit_ClassDef = _enter

    # Names and callees

    def _canonical(self, func) -> str | None:
        dotted = _dotted(func)
        if dotted is None:
            return None
        head, dot, rest = dotted.partition(".")
        return self.aliases.get(head, head) + (dot + rest if dot else "")

    def _is_sqlalchemy_call(self, func, name: str) -> bool:
        canonical = self._canonical(func)
        if canonical is None:
            return False
        if canonical == name or canonical in {
            f"{module}.{name}" for module in _SQLALCHEMY_MODULES
        }:
            return True
        if name == "text" and canonical in _TEXT_NAMES:
            return True
        if isinstance(func, ast.Attribute) and func.attr == name:
            base = canonical.rsplit(".", 1)[0]
            return base in _SQLALCHEMY_MODULES or (
                base.rsplit(".", 1)[-1] in _SQLALCHEMY_HOLDERS
            )
        return False

    def _is_markup(self, func) -> bool:
        canonical = self._canonical(func)
        if canonical is None:
            return False
        module, _, last = canonical.rpartition(".")
        return last == "Markup" and (
            not module
            or module in _MARKUP_MODULES
            or module.startswith("splent_framework")
        )

    def _is_escape(self, func) -> bool:
        canonical = self._canonical(func)
        if canonical is None:
            return False
        module, _, last = canonical.rpartition(".")
        if last == "html_params":
            # WTForms' attributes, each value escaped.
            return not module or module.startswith("wtforms")
        return last in {"escape", "escape_silent"} and (
            not module
            or module in _ESCAPE_MODULES
            or module.endswith(".Markup")
            or module.startswith("splent_framework")
        )

    def _is_render_template_string(self, func) -> bool:
        canonical = self._canonical(func)
        return bool(canonical) and canonical.rsplit(".", 1)[-1] == (
            "render_template_string"
        )

    def _markup_safe(self, node) -> bool:
        """Whether NODE is markup that escaped what it holds: escape(),
        WTForms' html_params(), Markup() (checked on its own) and Markup's
        format() and join()."""
        if not isinstance(node, ast.Call):
            return False
        func = node.func
        if self._is_escape(func) or self._is_markup(func):
            return True
        return (
            isinstance(func, ast.Attribute)
            and func.attr in {"format", "join"}
            and isinstance(func.value, ast.Call)
            and self._is_markup(func.value.func)
        )

    # What is constant

    def _lookup(self, name: str) -> tuple[_Scope, list[_Binding]] | None:
        scope = self.stack[-1]
        first = True
        while scope is not None:
            if (first or not scope.is_class) and name in scope.bindings:
                return scope, scope.bindings[name]
            first = False
            scope = scope.parent
        return None

    def _static(self, node, safe=None, seen=frozenset()) -> bool:
        """Whether NODE has a value the source fixes: no request, no
        argument, no row of the database can change it."""
        if node is None:
            return True
        if isinstance(node, ast.Constant):
            return True
        if isinstance(node, ast.JoinedStr):
            return all(self._static(v, safe, seen) for v in node.values)
        if isinstance(node, ast.FormattedValue):
            return self._static(node.value, safe, seen) and self._static(
                node.format_spec, safe, seen
            )
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            return all(self._static(e, safe, seen) for e in node.elts)
        if isinstance(node, ast.Dict):
            return all(self._static(k, safe, seen) for k in node.keys) and all(
                self._static(v, safe, seen) for v in node.values
            )
        if isinstance(node, ast.BinOp):
            return self._static(node.left, safe, seen) and self._static(
                node.right, safe, seen
            )
        if isinstance(node, ast.UnaryOp):
            return self._static(node.operand, safe, seen)
        if isinstance(node, ast.IfExp):
            return self._static(node.body, safe, seen) and self._static(
                node.orelse, safe, seen
            )
        if isinstance(node, ast.BoolOp):
            return all(self._static(v, safe, seen) for v in node.values)
        if isinstance(node, ast.Subscript):
            # A pick from a constant, whatever the key: one of its values.
            return self._static(node.value, safe, seen)
        if isinstance(node, ast.Name):
            return self._name_static(node.id, safe, seen)
        if isinstance(node, ast.Attribute):
            return self._attribute_static(node, safe, seen)
        if isinstance(node, ast.Call):
            if safe is not None and safe(node):
                return True
            func = node.func
            if isinstance(func, ast.Attribute):
                if func.attr == "get":
                    return self._static(func.value, safe, seen) and (
                        len(node.args) < 2 or self._static(node.args[1], safe, seen)
                    )
                if func.attr in _STR_METHODS:
                    return (
                        self._static(func.value, safe, seen)
                        and all(self._static(a, safe, seen) for a in node.args)
                        and all(
                            self._static(k.value, safe, seen) for k in node.keywords
                        )
                    )
        return False

    def _name_static(self, name: str, safe, seen) -> bool:
        if name in seen:
            return True
        found = self._lookup(name)
        if found is None:
            return False
        scope, bindings = found
        seen = seen | {name}
        saved = self.stack
        self.stack = self._stack_of(scope)
        try:
            for binding in bindings:
                if binding.kind == "opaque":
                    return False
                if not self._static(binding.value, safe, seen):
                    return False
            return True
        finally:
            self.stack = saved

    def _stack_of(self, scope: _Scope) -> list[_Scope]:
        chain = []
        while scope is not None:
            chain.append(scope)
            scope = scope.parent
        return list(reversed(chain))

    def _attribute_static(self, node, safe, seen) -> bool:
        # A model's table and its name are fixed by the model.
        if node.attr in {"__tablename__", "__table__"}:
            return True
        if isinstance(node.value, ast.Name):
            owner = node.value.id
            if owner in {"self", "cls"}:
                owner = self.stack[-1].cls or ""
            attrs = self.classes.get(owner)
            if attrs is not None and node.attr in attrs:
                saved = self.stack
                self.stack = [self.module_scope]
                try:
                    return self._static(attrs[node.attr], safe, seen)
                finally:
                    self.stack = saved
        # An attribute of a constant, such as the name of a model's table.
        return self._static(node.value, safe, seen)

    # What builds a string

    def _stringish(self, node, seen=frozenset()) -> bool:
        if isinstance(node, ast.Constant):
            return isinstance(node.value, str)
        if isinstance(node, ast.JoinedStr):
            return True
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod)):
            return self._stringish(node.left, seen) or (
                isinstance(node.op, ast.Add) and self._stringish(node.right, seen)
            )
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            return node.func.attr in {"format", "join"}
        if isinstance(node, ast.Name) and node.id not in seen:
            found = self._lookup(node.id)
            if found is None:
                return False
            return any(
                b.kind in {"assign", "aug"}
                and self._stringish(b.value, seen | {node.id})
                for b in found[1]
            )
        return False

    def _built(self, node, *, strict: bool, safe=None, seen=frozenset()):
        """``(how, node)`` when NODE builds a string from a value that is
        not constant (an f-string, ``%``, ``+`` or ``.format()``), else None.

        ``strict`` says the place takes only a string, so any ``+`` or ``%``
        is a string's. Elsewhere one counts only with a string in it.
        """
        if node is None or self._static(node, safe):
            return None
        if isinstance(node, ast.JoinedStr):
            return _F_STRING, node
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
            if strict or self._stringish(node.left):
                return _PERCENT, node
            return None
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            if strict or self._stringish(node):
                return _PLUS, node
            return None
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "format"
            and not (safe is not None and safe(node))
        ):
            return _FORMAT, node
        if isinstance(node, ast.IfExp):
            return self._built(
                node.body, strict=strict, safe=safe, seen=seen
            ) or self._built(node.orelse, strict=strict, safe=safe, seen=seen)
        if isinstance(node, ast.Name) and node.id not in seen:
            found = self._lookup(node.id)
            if found is None:
                return None
            scope, bindings = found
            saved = self.stack
            self.stack = self._stack_of(scope)
            try:
                for binding in bindings:
                    if binding.kind not in {"assign", "aug"}:
                        continue
                    hit = self._built(
                        binding.value,
                        strict=strict,
                        safe=safe,
                        seen=seen | {node.id},
                    )
                    if hit:
                        return hit
            finally:
                self.stack = saved
        return None

    # Findings

    def _statement_lines(self) -> range:
        """The lines of the statement being read: all of a simple one, the
        header of a compound one (``if``, ``with``, ``def``)."""
        if not self.statements:
            return range(0)
        statement = self.statements[-1]
        end = statement.end_lineno or statement.lineno
        body = getattr(statement, "body", None)
        if isinstance(body, list) and body:
            end = max(statement.lineno, body[0].lineno - 1)
        return range(statement.lineno, end + 1)

    def _allowed(self, rule: str, *nodes) -> bool:
        lines = set(self._statement_lines())
        for node in nodes:
            start = getattr(node, "lineno", None)
            if start is not None:
                end = getattr(node, "end_lineno", None) or start
                lines.update(range(start, end + 1))
        return any(rule in self.allows.get(line, ()) for line in lines)

    def _report(self, rule, call, arg, built, what, fix=None) -> None:
        how, where = built
        if self._allowed(rule, call, where):
            return
        line = getattr(arg, "lineno", call.lineno)
        if where.lineno != line:
            how = f"{how} on line {where.lineno}"
        self.findings.append(
            Finding(self.path, line, rule, f"{what} {how}", fix or RULES[rule])
        )

    @staticmethod
    def _arg(call, position: int, *keywords: str):
        if len(call.args) > position and not isinstance(
            call.args[position], ast.Starred
        ):
            return call.args[position]
        for keyword in call.keywords:
            if keyword.arg in keywords:
                return keyword.value
        return None

    def visit_Call(self, node) -> None:
        self._check(node)
        self.generic_visit(node)

    def _check(self, call) -> None:
        func = call.func
        if self._is_sqlalchemy_call(func, "text"):
            arg = self._arg(call, 0, "text")
            built = self._built(arg, strict=True)
            if built:
                self._report(SQL, call, arg, built, "text() takes SQL built with")
            return
        if self._is_sqlalchemy_call(func, "literal_column"):
            arg = self._arg(call, 0, "text")
            built = self._built(arg, strict=True)
            if built:
                self._report(
                    SQL, call, arg, built, "literal_column() takes SQL built with"
                )
            return
        if self._is_markup(func):
            arg = self._arg(call, 0, "base", "object")
            built = self._built(arg, strict=True, safe=self._markup_safe)
            if built:
                self._report(
                    MARKUP,
                    call,
                    arg,
                    built,
                    "Markup() trusts, without escaping them, values put in with",
                )
            return
        if self._is_render_template_string(func):
            arg = self._arg(call, 0, "source")
            if arg is not None and not self._static(arg):
                if not self._allowed(TEMPLATE, call):
                    self.findings.append(
                        Finding(
                            self.path,
                            arg.lineno,
                            TEMPLATE,
                            "render_template_string() renders a template that "
                            "is not a literal",
                            RULES[TEMPLATE],
                        )
                    )
            return
        if not isinstance(func, ast.Attribute):
            return
        if func.attr in _EXECUTE:
            arg = self._arg(call, 0, "statement")
            built = self._built(arg, strict=func.attr == "exec_driver_sql")
            if built:
                self._report(
                    SQL, call, arg, built, f".{func.attr}() takes SQL built with"
                )
        elif func.attr in _CLAUSES:
            fix = ORDER_FIX if func.attr == "order_by" else None
            for arg in call.args:
                if isinstance(arg, ast.Starred):
                    continue
                built = self._built(arg, strict=False)
                if built:
                    self._report(
                        SQL,
                        call,
                        arg,
                        built,
                        f".{func.attr}() takes SQL text built with",
                        fix,
                    )


def scan_python(source: str, path: str = "<string>") -> list[Finding]:
    """The findings in the Python SOURCE of the file PATH. A file that does
    not parse has none: the tests and the linter say why."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return []
    scan = _PythonScan(tree, path, _python_allows(source))
    for stmt in tree.body:
        scan.visit(stmt)
    return sorted(scan.findings, key=lambda f: (f.line, f.rule))


# ── Templates ─────────────────────────────────────────────────────────

_JINJA_COMMENT = re.compile(r"\{#.*?#\}", re.S)
_JINJA_CODE = re.compile(r"\{\{.*?\}\}|\{%.*?%\}", re.S)
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)
_AUTOESCAPE_OFF = re.compile(r"\{%[-+]?\s*autoescape\s+false\s*[-+]?%\}", re.I)
_TAG = re.compile(r"<([A-Za-z][A-Za-z0-9:-]*)")
_ATTRIBUTE = re.compile(r"""([^\s"'<>/=]+)(?:\s*=\s*("[^"]*"|'[^']*'|[^\s"'=<>`]+))?""")
_HANDLER = re.compile(r"on[a-z]+")
_URL_ATTRIBUTES = frozenset({"href", "src", "action", "formaction", "xlink:href"})
_SCRIPT_TYPES = frozenset(
    {"module", "importmap", "speculationrules", "text/jscript", "text/livescript"}
)


def _blank(pattern: re.Pattern, text: str) -> str:
    """TEXT with what PATTERN matches turned into spaces, its newlines
    kept, so every offset and line stays where it was."""
    return pattern.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), text)


def _tag_end(text: str, start: int) -> int:
    """The offset of the ``>`` that closes the tag opened before START, or
    -1. A ``>`` inside a quoted attribute value does not close it."""
    quote = None
    after_equals = False
    for i in range(start, len(text)):
        c = text[i]
        if quote:
            if c == quote:
                quote = None
        elif c == ">":
            return i
        elif c in "\"'" and after_equals:
            quote = c
            after_equals = False
        elif c == "=":
            after_equals = True
        elif not c.isspace():
            after_equals = False
    return -1


def _executes(script_type: str | None) -> bool:
    """Whether a browser runs a ``<script>`` of this type."""
    kind = (script_type or "").split(";")[0].strip().lower()
    return (
        not kind
        or "javascript" in kind
        or "ecmascript" in kind
        or kind in _SCRIPT_TYPES
    )


def scan_template(text: str, path: str = "<template>") -> list[Finding]:
    """The findings in the template TEXT of the file PATH."""
    newlines = [i for i, c in enumerate(text) if c == "\n"]

    def line_of(offset: int) -> int:
        return bisect.bisect_right(newlines, offset - 1) + 1

    allows: dict[int, set[str]] = {}
    for match in _TEMPLATE_ALLOW.finditer(text):
        rules = _rules_allowed(match.group(0))
        if rules:
            allows.setdefault(line_of(match.start()), set()).update(rules)

    findings: list[Finding] = []

    def add(rule: str, offset: int, message: str, *also: int) -> None:
        line = line_of(offset)
        if any(rule in allows.get(n, ()) for n in (line, *also)):
            return
        findings.append(Finding(path, line, rule, message, RULES[rule]))

    without_comments = _blank(_JINJA_COMMENT, text)
    for match in _AUTOESCAPE_OFF.finditer(without_comments):
        add(
            AUTOESCAPE,
            match.start(),
            "{% autoescape false %} prints every value without escaping it",
        )

    markup = _blank(_HTML_COMMENT, _blank(_JINJA_CODE, without_comments))
    lowered = markup.lower()
    position = 0
    while True:
        tag = _TAG.search(markup, position)
        if tag is None:
            break
        end = _tag_end(markup, tag.end())
        if end < 0:
            break
        name = tag.group(1).lower()
        tag_line = line_of(tag.start())
        attributes: dict[str, str] = {}
        for attribute in _ATTRIBUTE.finditer(markup, tag.end(), end):
            attr = attribute.group(1).lower()
            value = (attribute.group(2) or "").strip("\"'")
            attributes.setdefault(attr, value)
            if _HANDLER.fullmatch(attr):
                add(
                    HANDLER,
                    attribute.start(),
                    f"<{name} {attr}=> runs inline code, which the "
                    "Content-Security-Policy blocks",
                    tag_line,
                )
            elif attr in _URL_ATTRIBUTES:
                url = re.sub(r"[\x00-\x20]", "", value).lower()
                if url.startswith("javascript:"):
                    add(
                        JS_URL,
                        attribute.start(),
                        f'<{name} {attr}="javascript:..."> runs code from a '
                        "URL, which the Content-Security-Policy blocks",
                        tag_line,
                    )
        position = end + 1
        if name in {"script", "style"}:
            close = lowered.find(f"</{name}", position)
            close = len(markup) if close < 0 else close
            body = without_comments[position:close]
            if (
                name == "script"
                and body.strip()
                and "src" not in attributes
                and "nonce" not in attributes
                and _executes(attributes.get("type"))
            ):
                add(
                    SCRIPT,
                    tag.start(),
                    "<script> runs inline code without a nonce, which the "
                    "Content-Security-Policy blocks",
                )
            position = close
    return sorted(findings, key=lambda f: (f.line, f.rule))


# ── Files, features and products ──────────────────────────────────────


def _is_template(relative: Path) -> bool:
    return relative.suffix.lower() in TEMPLATE_SUFFIXES and (
        "templates" in relative.parts[:-1]
    )


def _source_files(directory: Path):
    for current, dirs, files in os.walk(directory):
        dirs[:] = sorted(
            d for d in dirs if d not in _SKIP_DIRS and not d.endswith(".egg-info")
        )
        for name in sorted(files):
            yield Path(current) / name


# What each file held is kept between runs, by its bytes and the scanner's
# own, so an unchanged file is not parsed again: a pinned feature's
# snapshot never changes, and a working copy changes a file at a time.
_KEPT: dict | None = None
_KEPT_MOST = 20000


@functools.cache
def _scanner_stamp() -> str:
    """This scanner: its source and the Python whose ast it reads with."""
    with open(__file__, "rb") as f:
        own = f.read()
    return hashlib.sha256(own + repr(sys.version_info[:2]).encode()).hexdigest()[:16]


@contextlib.contextmanager
def _keeping_findings():
    """Read and write what each file held, around a scan that may be one of
    several in this one (a product's features)."""
    global _KEPT
    if _KEPT is not None:
        yield
        return
    from splent_cli.utils.user_cache import user_cache_path, write_atomically

    folder = user_cache_path("security-findings")
    path = os.path.join(folder, f"{_scanner_stamp()}.json")
    try:
        with open(path, "rb") as f:
            kept = json.load(f)
        if not isinstance(kept, dict):
            kept = {}
    except (OSError, ValueError):
        kept = {}
    known = len(kept)
    used: set[str] = set()
    _KEPT = {"rows": kept, "used": used}
    try:
        yield
    finally:
        _KEPT = None
        if len(kept) != known:
            if len(kept) > _KEPT_MOST:
                kept = {key: kept[key] for key in used}
            if write_atomically(path, json.dumps(kept).encode()):
                for name in os.listdir(folder):  # another scanner's
                    if name.endswith(".json") and name != os.path.basename(path):
                        with contextlib.suppress(OSError):
                            os.remove(os.path.join(folder, name))


def _scan_file(scan, data: bytes, relative: str) -> list[Finding]:
    def fresh() -> list[Finding]:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return []
        # As read_text() reads it, with universal newlines.
        return scan(text.replace("\r\n", "\n").replace("\r", "\n"), relative)

    if _KEPT is None:
        return fresh()
    key = hashlib.sha256(scan.__name__.encode() + b"\0" + data).hexdigest()
    _KEPT["used"].add(key)
    rows = _KEPT["rows"].get(key)
    if isinstance(rows, list):
        try:
            return [Finding(relative, *row) for row in rows]
        except TypeError:
            pass
    found = fresh()
    _KEPT["rows"][key] = [[f.line, f.rule, f.message, f.fix] for f in found]
    return found


def scan_directory(directory, *, templates: bool = True) -> list[Finding]:
    """The findings in the Python files under DIRECTORY and, with
    TEMPLATES, in its templates, with paths relative to it. A ``tests``
    folder is not scanned."""
    directory = Path(directory)
    findings: list[Finding] = []
    with _keeping_findings():
        for path in _source_files(directory):
            relative = path.relative_to(directory)
            if path.suffix == ".py":
                scan = scan_python
            elif templates and _is_template(relative):
                scan = scan_template
            else:
                continue
            try:
                data = path.read_bytes()
            except OSError:
                continue
            findings += _scan_file(scan, data, relative.as_posix())
    return findings


def feature_packages(root) -> list[Path]:
    """The package folders, ``src/<namespace>/<name>``, of the feature at
    ROOT (a working copy or a snapshot ``<name>@<version>``)."""
    root = Path(root)
    name = root.name.partition("@")[0]
    src = root / "src"
    if not src.is_dir():
        return []
    found = sorted(p for p in src.glob(f"*/{name}") if p.is_dir())
    if found:
        return found
    return sorted(
        p for p in src.glob("*/*") if p.is_dir() and (p / "__init__.py").is_file()
    )


def scan_feature(root) -> list[Finding]:
    """The findings in the feature at ROOT, with paths relative to its
    package, its tests left out."""
    findings: list[Finding] = []
    with _keeping_findings():
        for package in feature_packages(root):
            findings += scan_directory(package)
    return findings


@dataclasses.dataclass
class ProductScan:
    """What the features of a product hold: ``findings`` by feature (its
    short name), ``unchecked`` the features with no local copy, ``pinned``
    the release each pinned feature was read from.

    A finding in a pinned release cannot be fixed in the product, only by a
    later release of the feature, so it does not fail the scan."""

    findings: dict[str, list[Finding]] = dataclasses.field(default_factory=dict)
    checked: list[str] = dataclasses.field(default_factory=list)
    unchecked: list[str] = dataclasses.field(default_factory=list)
    pinned: dict[str, str] = dataclasses.field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not any(
            found
            for feature, found in self.findings.items()
            if feature not in self.pinned
        )

    @property
    def count(self) -> int:
        return sum(len(found) for found in self.findings.values())


def short_name(name: str) -> str:
    return name.removeprefix("splent_feature_")


def scan_product(workspace: str, entries) -> ProductScan:
    """The features ENTRIES names, each read from the copy the product
    loads: its snapshot when it is pinned, its working copy when not."""
    with _keeping_findings():
        return _scan_product(workspace, entries)


def _scan_product(workspace: str, entries) -> ProductScan:
    from splent_cli.services import compose

    result = ProductScan()
    seen = set()
    for entry in entries:
        ref = compose.normalize_feature_ref(entry)
        name = ref.partition("/")[2].partition("@")[0]
        if name in seen:
            continue
        seen.add(name)
        root = compose.feature_dir(workspace, ref)
        short = short_name(name)
        if not feature_packages(root):
            result.unchecked.append(short)
            continue
        result.checked.append(short)
        version = ref.partition("@")[2]
        if version:
            result.pinned[short] = version
        found = scan_feature(root)
        if found:
            result.findings[short] = found
    return result


def echo_findings(findings, indent: str = "    ", prefix: str = "") -> None:
    """Print FINDINGS, each with its fix under it."""
    import click

    for finding in findings:
        click.secho(f"{indent}{prefix}{finding}", fg="red")
        click.secho(f"{indent}  {finding.fix}", fg="bright_black")


ALLOW_HINT = (
    "A reviewed exception says so on its line, # splent: allow <rule> in "
    "Python and {# splent: allow <rule> #} in a template."
)
