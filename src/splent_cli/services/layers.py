"""Whether each layer of a feature keeps to its own.

A route reads the request and answers it. The service has the rules and the
transaction. The repository has the queries. So a service is tested without a
browser, and a rule without knowing how its data is found.

Three things break that, and ``splent lint`` refuses them:

- ``query``: a database query out of the repositories.
- ``session``: a route that uses the database session.
- ``web``: a service or a repository that knows of the request, the browser's
  session or who is signed in, instead of being given what it needs.

A reviewed exception says so on its line, ``# splent: allow <rule>``.
"""

from __future__ import annotations

import ast
import dataclasses
from pathlib import Path

from splent_cli.services.security_scan import allowed_lines, feature_packages

QUERY, SESSION, WEB = "query", "session", "web"
SAYS = {
    QUERY: "a query out of the repositories",
    SESSION: "a route that uses the database session",
    WEB: "a service or a repository that knows of the request",
}

_READS = {"get", "query", "scalar", "scalars", "execute", "paginate"}
_WEB = {
    "flask": {
        *("abort", "flash", "jsonify", "make_response", "redirect"),
        *("render_template", "request", "session"),
    },
    "flask_login": {"current_user", "login_user", "logout_user"},
}
#: The decorators of a view: Flask's, and those of an HTTP method.
_ROUTE = {"route", "get", "post", "put", "patch", "delete"}
#: Migrations and seeders write their own data, and a signal is given the
#: session of whoever sends it.
_FREE_DIRS = {"tests", "migrations", "node_modules"}
_FREE_FILES = {"models", "seeders", "signals"}


@dataclasses.dataclass(frozen=True, order=True)
class Breach:
    path: str
    line: int
    rule: str


def breaches(root) -> list[Breach]:
    """Those of the feature at ROOT, with paths relative to its package."""
    found = set()
    for package in map(Path, feature_packages(root)):
        for path in package.rglob("*.py"):
            parts = path.relative_to(package).with_suffix("").parts
            if _FREE_DIRS & set(parts) or _FREE_FILES & set(parts):
                continue
            try:
                source = path.read_text(encoding="utf-8")
                tree = ast.parse(source)
            except (OSError, SyntaxError, UnicodeDecodeError):
                continue  # ruff says it.
            allowed = allowed_lines(source)
            where = path.relative_to(package).as_posix()
            # A line is said once: session, which sorts last, over query.
            by_line = dict(sorted(_breaches_of(tree, _layer(parts, tree))))
            found.update(
                Breach(where, line, rule)
                for line, rule in by_line.items()
                if rule not in allowed.get(line, ())
            )
    return sorted(found)


def _layer(parts, tree) -> str | None:
    """By its name (``routes.py``, ``routes_edit.py``, ``services/notes.py``),
    or a route wherever it is declared."""
    for layer in ("routes", "services", "repositories"):
        if any(part == layer or part.startswith(f"{layer}_") for part in parts):
            return layer
    return "routes" if any(map(_is_a_route, ast.walk(tree))) else None


def _is_a_route(node) -> bool:
    return isinstance(node, ast.FunctionDef) and any(
        isinstance(by, ast.Call)
        and isinstance(by.func, ast.Attribute)
        and by.func.attr in _ROUTE
        for by in node.decorator_list
    )


def _breaches_of(tree, layer):
    for node in ast.walk(tree):
        if layer == "routes" and _is_session(node):
            yield node.lineno, SESSION
        elif layer != "repositories" and _is_query(node):
            yield node.lineno, QUERY
        if layer in ("services", "repositories") and _brings_the_web(node):
            yield node.lineno, WEB


def _is_session(node) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "session"
        and isinstance(node.value, ast.Name)
        and node.value.id == "db"
    )


def _is_query(node) -> bool:
    if isinstance(node, ast.Attribute) and node.attr == "query":
        # Model.query, and not request.query or self.query.
        return isinstance(node.value, ast.Name) and node.value.id[:1].isupper()
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _READS
        and (
            _is_session(node.func.value)
            or isinstance(node.func.value, ast.Name)
            and node.func.value.id == "db"
        )
    )


def _brings_the_web(node) -> bool:
    return isinstance(node, ast.ImportFrom) and any(
        name.name in _WEB.get(node.module or "", ()) for name in node.names
    )
