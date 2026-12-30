"""What a feature's views need of the server in front, read from its source.

A view says it with a mark (``splent_framework.front``)::

    @dataset_bp.route("/datasets/<int:dataset_id>/publish", methods=["POST"])
    @long_request
    def sync_dataset(dataset_id): ...

and feature:contract writes its addresses in the contract, where the server
in front takes them from, whatever feature they are of. The source is read
and never run, so the contract of a feature needs no product.

The search starts at the mark and not at the routes: every address of a
marked view is looked for in the whole feature, in the three ways a feature
declares one (a decorator, ``add_url_rule``, and a table of
``("/address", view)`` that a loop registers). A marked view without an
address stops the contract. Left out in silence, the server would cut its
requests and nobody would know why.
"""

from __future__ import annotations

import ast
from pathlib import Path

import click

#: The marks, as splent_framework.front names them.
MARKS = ("guarded_form", "long_request")
_ROUTE_METHODS = ("route", "get", "post", "put", "patch", "delete")


def _name(node) -> str:
    """The last name of ``a``, ``b.a`` or ``b.a(...)``, "" for the rest."""
    if isinstance(node, ast.Call):
        node = node.func
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


def _text(node) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _groups(tree) -> dict[str, str]:
    """``admin = notes_bp.group("/admin/notes")``: what its routes start with."""
    found = {}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Call)
            and _name(node.value) == "group"
            and node.value.args
        ):
            path = _text(node.value.args[0])
            for target in node.targets:
                if path is not None and isinstance(target, ast.Name):
                    found[target.id] = path.rstrip("/")
    return found


def _decorated(function, groups) -> set[str]:
    """The addresses in the decorators of ``function``."""
    found = set()
    for decorator in function.decorator_list:
        if (
            isinstance(decorator, ast.Call)
            and isinstance(decorator.func, ast.Attribute)
            and decorator.func.attr in _ROUTE_METHODS
        ):
            rule = decorator.args[0] if decorator.args else None
            for keyword in decorator.keywords:
                rule = keyword.value if keyword.arg == "rule" else rule
            path = _text(rule)
            if path is not None:
                found.add(groups.get(_name(decorator.func.value), "") + path)
    return found


def _registered(trees, view: str) -> set[str]:
    """The addresses registered for ``view`` away from its definition."""
    found = set()
    for tree in trees:
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _name(node) == "add_url_rule":
                values = [*node.args, *(k.value for k in node.keywords)]
            elif isinstance(node, (ast.Tuple, ast.List)):
                values = node.elts
            else:
                continue
            if any(_name(value) == view for value in values):
                texts = [_text(value) for value in values]
                found.update(t for t in texts if t and t.startswith("/"))
    return found


def front_marks(src_dir: Path) -> dict[str, list[str]]:
    """The addresses each mark asks for, ``{"long_request": ["/a/<int:b>"]}``,
    as Flask rules. Only the marks the feature uses."""
    trees = []
    for path in sorted(Path(src_dir).rglob("*.py")):
        if "tests" in path.relative_to(src_dir).parts:
            continue
        text = path.read_text(encoding="utf-8")
        try:
            trees.append((path, ast.parse(text)))
        except SyntaxError:
            continue

    found: dict[str, set[str]] = {}
    lost = []
    for path, tree in trees:
        groups = _groups(tree)
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            marks = {_name(d) for d in node.decorator_list} & set(MARKS)
            if not marks:
                continue
            addresses = _decorated(node, groups) | _registered(
                [tree for _, tree in trees], node.name
            )
            if not addresses:
                lost.append(f"{path.relative_to(src_dir)}:{node.lineno} {node.name}")
            for mark in marks:
                found.setdefault(mark, set()).update(addresses)
    if lost:
        raise click.ClickException(
            "These views say what they need of the server in front, and no "
            "address of theirs was found in the feature:\n"
            + "\n".join(f"  {view}" for view in lost)
            + "\n  Write the address as text in the route's decorator, in "
            'add_url_rule, or beside the view in a table: ("/address", view).'
        )
    return {mark: sorted(paths) for mark, paths in sorted(found.items())}
