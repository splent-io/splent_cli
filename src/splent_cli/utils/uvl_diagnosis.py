"""Why a selection does not satisfy a feature model.

product:validate asks the solver whether the product's selection is a
valid configuration of its line, and the solver only answers yes or no. A
no left the reader with "NOT satisfiable" and the whole model to search.

The selection phase 1 hands the solver is complete: every node of the
model is in or out. So what makes it invalid can be read off the model
directly, rule by rule, and named: a selected node whose parent is out, a
mandatory child left out, a group whose selected children are too few or
too many, a cross-tree constraint that does not hold. :func:`why_not` lists
each of those, in the model's order, and says nothing it cannot evaluate
(a comparison with a number that has no value), so an empty list only means
the reason is not one of these.
"""

from __future__ import annotations

import operator
from collections.abc import Mapping
from enum import Enum

from splent_cli.commands.uvl.uvl_utils import read_feature_model

# flamapy's ASTOperation, by member name: flamapy comes with the CLI's uvl
# extra, so nothing of it is imported before a model is read.
_IMPLIES = ("REQUIRES", "IMPLIES")


def _operation(node) -> str | None:
    """The name of the operation at NODE, None for a feature's name."""
    return node.data.name if isinstance(node.data, Enum) else None


_ARITHMETIC = {
    "ADD": operator.add,
    "SUB": operator.sub,
    "MUL": operator.mul,
}
_COMPARISONS = {
    "EQUALS": operator.eq,
    "NOT_EQUALS": operator.ne,
    "LOWER": operator.lt,
    "LOWER_EQUALS": operator.le,
    "GREATER": operator.gt,
    "GREATER_EQUALS": operator.ge,
}


def _number(node, numbers: Mapping[str, int | None]) -> int | None:
    """The number below NODE, None for one without a value."""
    op = _operation(node)
    if op is None:
        if isinstance(node.data, int):
            return node.data
        text = str(node.data)
        return int(text) if text.isdigit() else numbers.get(text)
    if op not in _ARITHMETIC:
        return None
    left, right = _number(node.left, numbers), _number(node.right, numbers)
    return None if None in (left, right) else _ARITHMETIC[op](left, right)


def _value(node, selected: set[str], numbers: Mapping[str, int | None]) -> bool | None:
    """The constraint below NODE under the selection, None when a number it
    compares has no value."""
    if node is None:
        return None
    op = _operation(node)
    if op is None:
        return str(node.data) in selected
    if op in _COMPARISONS:
        # A number whose node is out is not one of the product's.
        if any(n in numbers and n not in selected for n in _terms(node)):
            return None
        sides = _number(node.left, numbers), _number(node.right, numbers)
        return None if None in sides else _COMPARISONS[op](*sides)
    left = _value(node.left, selected, numbers)
    if op == "NOT":
        return None if left is None else not left
    right = _value(node.right, selected, numbers)
    if op in _IMPLIES and left is False:
        return True
    if left is None or right is None:
        return None
    if op in _IMPLIES:
        return (not left) or right
    if op == "EXCLUDES":
        return not (left and right)
    if op == "AND":
        return left and right
    if op == "OR":
        return left or right
    if op == "XOR":
        return left != right
    if op == "EQUIVALENCE":
        return left == right
    return None


_SYMBOLS = {
    "AND": "&",
    "OR": "|",
    "IMPLIES": "=>",
    "REQUIRES": "=>",
    "EQUIVALENCE": "<=>",
    "EQUALS": "==",
    "NOT_EQUALS": "!=",
    "LOWER": "<",
    "LOWER_EQUALS": "<=",
    "GREATER": ">",
    "GREATER_EQUALS": ">=",
    "ADD": "+",
    "SUB": "-",
    "MUL": "*",
}


def _text(node, nested: bool = False) -> str | None:
    """A constraint as the model writes it (``theme => settings``),
    None for one the model writes otherwise."""
    op = _operation(node)
    if op is None:
        return str(node.data)
    if op == "NOT":
        inner = _text(node.left, nested=True)
        return None if inner is None else f"!{inner}"
    if op == "EXCLUDES":
        inner = _text(node.left), _text(node.right)
        return None if None in inner else f"!({inner[0]} & {inner[1]})"
    symbol = _SYMBOLS.get(op)
    # a | b | c needs no parentheses, whichever way it was read.
    left, right = (
        _text(side, not (op in ("AND", "OR") and _operation(side) == op))
        for side in (node.left, node.right)
    )
    if symbol is None or left is None or right is None:
        return None
    text = f"{left} {symbol} {right}"
    return f"({text})" if nested and op not in _COMPARISONS else text


def rule_text(constraint) -> str:
    """A constraint of a model, as the model writes it."""
    return _text(constraint.ast.root) or constraint.ast.pretty_str()


def rule_terms(constraint) -> list[str]:
    """The features a constraint of a model names."""
    return _terms(constraint.ast.root)


def _terms(node) -> list[str]:
    """The features a constraint names, left to right, once each."""
    if node is None:
        return []
    if _operation(node) is None:
        name = str(node.data)
        return [] if name.isdigit() else [name]
    found = _terms(node.left)
    found += [name for name in _terms(node.right) if name not in found]
    return found


def _state(
    names: list[str], selected: set[str], numbers: Mapping[str, int | None]
) -> str:
    """``a is selected, b is not, c is 20`` for what a constraint names."""
    values = [f"{n} is {numbers[n]}" for n in names if numbers.get(n) is not None]
    names = [name for name in names if numbers.get(name) is None]
    on = [name for name in names if name in selected]
    off = [name for name in names if name not in selected]
    parts = []
    if on:
        parts.append(f"{', '.join(on)} {'is' if len(on) == 1 else 'are'} selected")
    if off:
        verb = "is not" if len(off) == 1 else "are not"
        parts.append(f"{', '.join(off)} {verb}")
    return ", ".join(parts + values)


def _package(feature) -> str:
    """The node's package attribute, "" for an abstract node."""
    for attribute in feature.get_attributes() or []:
        if attribute.name == "package":
            return str(attribute.default_value or "").strip("'\"")
    return ""


def _group_problem(feature, relation, selected: set[str]) -> str | None:
    children = [child.name for child in relation.children]
    chosen = [name for name in children if name in selected]
    listed = ", ".join(children)
    if relation.is_mandatory():
        if chosen:
            return None
        child = relation.children[0]
        # An abstract child is selected by what it groups: name the group
        # that has nothing selected rather than the node nobody declares.
        for inner in child.get_relations() if not _package(child) else ():
            problem = _group_problem(child, inner, selected)
            if problem and not inner.is_mandatory():
                return f"{problem} (it is mandatory under {feature.name})"
        return f"{child.name} is mandatory under {feature.name} and is not selected"
    if relation.is_optional():
        return None
    if relation.is_alternative():
        if len(chosen) == 1:
            return None
        if not chosen:
            return (
                f"{feature.name} (alternative group: {listed}) has no selected "
                "child, it takes exactly one"
            )
        return (
            f"{feature.name} (alternative group: {listed}) has {len(chosen)} "
            f"selected children ({', '.join(chosen)}), it takes exactly one"
        )
    if relation.is_or():
        if chosen:
            return None
        return f"{feature.name} (or-group: {listed}) has no selected child"
    low, high = relation.card_min, relation.card_max
    if low <= len(chosen) <= high:
        return None
    return (
        f"{feature.name} (group [{low}..{high}]: {listed}) has {len(chosen)} "
        "selected children"
    )


def why_not(
    uvl_path: str,
    selected: set[str],
    numbers: Mapping[str, int | None] | None = None,
) -> list[str]:
    """What makes SELECTED, every node in it and none other, not a valid
    configuration of the model at UVL_PATH: one sentence per broken rule.
    NUMBERS are the values of its Integer nodes."""
    numbers = numbers or {}
    model = read_feature_model(uvl_path)
    reasons: list[str] = []
    for feature in model.get_features():
        if feature.name not in selected:
            continue
        parent = feature.get_parent()
        if parent is not None and parent.name not in selected:
            reasons.append(
                f"{feature.name} is selected and its parent {parent.name} is not"
            )
        for relation in feature.get_relations():
            problem = _group_problem(feature, relation, selected)
            if problem:
                reasons.append(problem)
    for constraint in model.get_constraints():
        root = constraint.ast.root
        if _value(root, selected, numbers) is False:
            reasons.append(
                f"the constraint {rule_text(constraint)} does not hold: "
                f"{_state(_terms(root), selected, numbers)}"
            )
    return reasons
