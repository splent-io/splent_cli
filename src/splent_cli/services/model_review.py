"""What a feature model says, and what it only seems to.

A rule that rules out no product, and a feature that goes with everything,
are not mistakes to the solver. A model made of those is a list of packages,
though, and tells nobody which products make sense.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from splent_cli.commands.uvl.uvl_utils import (
    flama_model,
    get_root_feature,
)
from splent_cli.utils.uvl_diagnosis import rule_terms, rule_text


@dataclass
class Review:
    features: int
    configurations: int | None
    dead: list[str]
    #: Optional to the reader, and in every product.
    always: list[str]
    #: What rules out some product, and what rules out none.
    telling: list[str]
    idle: list[str]
    #: In no choice and in no rule that tells: they go with everything.
    alone: list[str]
    #: The ones that compare numbers, which SAT does not read.
    skipped: list[str] = field(default_factory=list)


def review(uvl_path: str) -> Review:
    analysis = flama_model(uvl_path)
    model = analysis.fm_model
    features = {feature.name: feature for feature in model.get_features()}
    core = set(analysis.core_features() or ())
    dead = sorted(analysis.dead_features() or ())
    numeric = analysis.without_numbers
    rules = [rule for rule in model.get_constraints() if rule not in numeric]
    tells = _telling(model, rules)
    named = {
        name for rule, says in zip(rules, tells) if says for name in rule_terms(rule)
    }
    named |= {name for rule in numeric for name in rule_terms(rule)}
    return Review(
        features=len(features),
        configurations=analysis.configurations_number(),
        dead=dead,
        always=sorted(core & _said_optional(model)),
        telling=[rule_text(r) for r, says in zip(rules, tells) if says],
        idle=[rule_text(r) for r, says in zip(rules, tells) if not says],
        alone=sorted(
            name
            for name in _said_optional(model) - named - core - set(dead)
            if not features[name].get_relations()
        ),
        skipped=[rule_text(rule) for rule in numeric],
    )


def breakable(uvl_path: str, pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """The ``(a, b)`` of PAIRS whose rule ``a => b`` would rule something out:
    some product has a without b."""
    try:
        from pysat.solvers import Solver
    except ImportError:
        return pairs
    analysis = flama_model(uvl_path)
    sat = analysis.discover.use_transformation_m2m(analysis.fm_model, "pysat")
    ids = sat.variables
    with Solver(
        name="glucose3", bootstrap_with=sat.get_all_clauses().clauses
    ) as solver:
        return [
            (a, b)
            for a, b in pairs
            if a not in ids
            or b not in ids
            or solver.solve(assumptions=[ids[a], -ids[b]])
        ]


def _said_optional(model) -> set[str]:
    """The children of an ``optional``, which no group chooses among."""
    found, stack = set(), [get_root_feature(model)]
    while stack:
        for relation in stack.pop().get_relations():
            stack.extend(relation.children)
            if relation.is_optional():
                found |= {child.name for child in relation.children}
    return found


def _telling(model, rules: list) -> list[bool]:
    """Whether each rule rules out something the rest of the model allows.

    It does when the rest has a product that breaks it. A rule is several
    clauses, and to break it is to break any of them. One that says nothing
    is left out for the next, the last ones first, so the ones found can all
    be deleted at once.
    """
    from pysat.solvers import Solver

    kept = model.ctcs
    try:
        tree = _clauses(model, [])
        of_each = [_clauses(model, [rule]) - tree for rule in rules]
    finally:
        model.ctcs = kept
    found = [True] * len(rules)
    for index in reversed(range(len(rules))):
        others = tree.union(
            *(c for i, c in enumerate(of_each) if i != index and found[i])
        )
        with Solver(name="glucose3", bootstrap_with=map(list, others)) as solver:
            found[index] = any(
                solver.solve(assumptions=[-lit for lit in c]) for c in of_each[index]
            )
    return found


def _clauses(model, rules: list) -> set[tuple[int, ...]]:
    """The tree and ``rules`` as clauses over the features alone: with
    helper variables, breaking a clause would not be breaking the rule."""
    from flamapy.metamodels.fm_metamodel.models import ClauseSet

    model.ctcs = rules
    found = ClauseSet.from_feature_model(model, cnf_method="distributive")
    return {tuple(clause) for clause in found.clauses}
