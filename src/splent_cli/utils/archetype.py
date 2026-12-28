"""Feature archetype detection (full / light / service / config).

The archetype is DERIVED from source code, never declared by hand: a
feature with real models or migrations of its own is ``full``, with routes
but neither ``light``, with implemented services only ``service``, otherwise
``config``.

Shared by ``feature:clean`` and the contract generator so the marketplace
index can rely on a single definition of "what kind of feature is this".
The code checks below are shared with ``feature:clean`` as well, so what
counts as a route or a real method cannot drift between the two.
"""

import ast
import os
import re

ARCHETYPES = ("full", "light", "config", "service")

ARCHETYPE_LABELS = {
    "full": "Complete domain feature (models, routes, services, templates, migrations)",
    "light": "Lightweight UI feature (routes, hooks, templates)",
    "config": "Infrastructure feature (config.py only)",
    "service": "Backend service (services, config, commands, signals)",
}

# A decorator is the common way to declare a route, but a feature whose
# paths come from configuration has to build them at registration time
# instead. Those are routes too, and missing them labelled a wiki's archive
# feature as config, which reads as "serves nothing".
ROUTE_PATTERN = re.compile(r"@\w+\.(?:route|get|post)\s*\(|add_url_rule\s*\(")


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def _parse(text: str) -> ast.Module | None:
    try:
        return ast.parse(text)
    except (SyntaxError, ValueError):
        return None


def _is_dunder(name: str) -> bool:
    return name.startswith("__") and name.endswith("__")


def _is_trivial_body(body: list[ast.stmt]) -> bool:
    """True when a body is only an optional docstring plus ``pass`` or ``...``."""
    stmts = list(body)
    if (
        stmts
        and isinstance(stmts[0], ast.Expr)
        and isinstance(stmts[0].value, ast.Constant)
        and isinstance(stmts[0].value.value, str)
    ):
        stmts = stmts[1:]
    return all(
        isinstance(s, ast.Pass)
        or (
            isinstance(s, ast.Expr)
            and isinstance(s.value, ast.Constant)
            and s.value.value is Ellipsis
        )
        for s in stmts
    )


def has_real_functions(text: str) -> bool:
    """True when *text* defines a function or method that does something.

    Dunder methods do not count, and neither does a body that is only a
    docstring, ``pass`` or ``...``. Signatures are read by the parser, so
    return annotations and signatures split over several lines are seen.
    Source that does not parse is somebody's code, so it counts as real.
    """
    if not text or not text.strip():
        return False
    tree = _parse(text)
    if tree is None:
        return True
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not _is_dunder(node.name) and not _is_trivial_body(node.body):
                return True
    return False


def _is_empty_value(node: ast.AST | None) -> bool:
    """``[]``, ``()``, ``{}``, ``None`` or ``set()``: a placeholder value."""
    if node is None:
        return True
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return not node.elts
    if isinstance(node, ast.Dict):
        return not node.keys
    if isinstance(node, ast.Constant):
        return node.value is None
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in ("set", "list", "dict", "tuple")
        and not node.args
        and not node.keywords
    )


def has_module_code(text: str) -> bool:
    """True when a module does anything beyond the scaffold's skeleton.

    Docstrings, imports, ``pass`` and names bound to an empty value
    (``cli_commands = []``) are skeleton, and so is an undecorated function
    whose body is only a docstring, ``pass`` or ``...``. Anything else is
    code: a call such as ``replace_template_hook(...)`` or
    ``user_logged_in.connect(...)``, a class, a decorated function (the
    decorator registers it), a function that does something, or a name bound
    to a real value. Source that does not parse counts as code.
    """
    if not text or not text.strip():
        return False
    tree = _parse(text)
    if tree is None:
        return True
    for stmt in tree.body:
        if isinstance(stmt, (ast.Import, ast.ImportFrom, ast.Pass)):
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
            continue
        if isinstance(stmt, ast.Assign) and _is_empty_value(stmt.value):
            continue
        if isinstance(stmt, ast.AnnAssign) and _is_empty_value(stmt.value):
            continue
        if (
            isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
            and not stmt.decorator_list
            and _is_trivial_body(stmt.body)
        ):
            continue
        return True
    return False


def has_model_bound_init(text: str) -> bool:
    """True when a class's ``__init__`` calls ``super().__init__(<something>)``.

    That is how a repository binds its model (``super().__init__(Event)``),
    so a repository with nothing else is still the real class its service
    builds on, not a stub.
    """
    tree = _parse(text or "")
    if tree is None:
        return bool(text and text.strip())
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef) or node.name != "__init__":
            continue
        for call in ast.walk(node):
            if (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr == "__init__"
                and isinstance(call.func.value, ast.Call)
                and isinstance(call.func.value.func, ast.Name)
                and call.func.value.func.id == "super"
                and (call.args or call.keywords)
            ):
                return True
    return False


def _is_empty_literal(node: ast.AST) -> bool:
    return isinstance(node, (ast.List, ast.Tuple)) and not node.elts


def _is_self_seed(call: ast.Call) -> bool:
    return (
        isinstance(call.func, ast.Attribute)
        and call.func.attr == "seed"
        and isinstance(call.func.value, ast.Name)
        and call.func.value.id == "self"
    )


def seeders_are_stub(text: str) -> bool:
    """True when a seeders module seeds nothing.

    It is a stub only when every call it makes is ``self.seed(...)`` with
    nothing to seed: no argument, an empty list literal, or a name only ever
    bound to an empty list (the feature:create scaffold). Any other call,
    such as building a model or ``data.append(...)``, is real code.
    """
    if not text or not text.strip():
        return True
    tree = _parse(text)
    if tree is None:
        return False

    bindings: dict[str, list[ast.AST]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    bindings.setdefault(target.id, []).append(node.value)
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
            if isinstance(node.target, ast.Name) and node.value is not None:
                bindings.setdefault(node.target.id, []).append(node.value)

    def _empty_arg(arg: ast.AST) -> bool:
        if _is_empty_literal(arg):
            return True
        if isinstance(arg, ast.Name):
            values = bindings.get(arg.id)
            return bool(values) and all(_is_empty_literal(v) for v in values)
        return False

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not _is_self_seed(node):
            return False
        if node.keywords or any(not _empty_arg(a) for a in node.args):
            return False
    return True


def has_migrations(src_dir: str) -> bool:
    """True when the feature ships migration scripts (migrations/versions/*.py).

    A feature can own a schema without a model: confirmemail dropped its
    scaffold model, and the migration that drops its table is still part of
    every product's history, so the feature is full and its migrations stay.
    """
    versions = os.path.join(src_dir, "migrations", "versions")
    try:
        return any(name.endswith(".py") for name in os.listdir(versions))
    except OSError:
        return False


def detect_archetype(src_dir: str) -> str:
    """Detect the real archetype from source file contents."""
    models = _read(os.path.join(src_dir, "models.py"))
    routes = _read(os.path.join(src_dir, "routes.py"))
    services = _read(os.path.join(src_dir, "services.py"))

    has_models = models and re.search(r"db\.Column", models)
    has_routes = routes and ROUTE_PATTERN.search(routes)
    has_services = services and has_real_functions(services)

    if has_models or has_migrations(src_dir):
        return "full"
    if has_routes:
        return "light"
    if has_services:
        return "service"
    return "config"
