"""
The parameters a feature model selects (01 §5.2 P7).

A feature marks a parameter whose value constrains other branches of the
line with ``uvl = true`` in its [tool.splent.config_schema]: a bool, an enum
or a list. The SPL's model reflects it with nodes that have no
package and say, in two attributes, which parameter and which value they
stand for:

    captcha {org 'splent-io', package 'splent_feature_captcha'}
        optional
            captcha_on_signup {param 'CAPTCHA_PROTECTED_FORMS', value 'signup'}
            captcha_on_login {param 'CAPTCHA_PROTECTED_FORMS', value 'login'}
    dataset {org 'splent-io', package 'splent_feature_dataset'}
        mandatory
            dataset_home_order {param 'DATASET_HOME_ORDER'}
                alternative
                    home_newest {value 'newest'}
                    home_most_items {value 'items'}

Nodes are matched by those attributes and never by name, so the model's
author names them for the reader:

- ``param 'KEY'`` ties a node to the parameter KEY. For a bool the node
  stands for true. For an enum or a list, a node with ``param`` and no
  ``value`` holds the choices, and its children carry ``value``. A list
  without choices has one such node, which stands for the list: it is
  selected when the list is not empty (hubfile's generic_files, for
  HUBFILE_FILE_EXTENSIONS).
- An ``Integer`` node with ``param`` is the number an int or a size holds, a
  size in megabytes, rounded up. The rules of the model compare it
  (``nginx_max_body_mb >= media_max_upload_mb``). It is there whenever its
  feature is, and one with no limit, or no value yet, is not compared.
- ``value 'C'`` makes a node the choice C of the parameter its own
  ``param`` names, or else its parent's.

Before the solver runs, the selection gets the nodes the product's values
select (its [tool.splent.config], else the feature's default): a bool's
node when the value is true, an enum's choice when it is the value, a
list's choices when the list holds them, and the node of a list without
choices when the list is not empty. A node that holds the choices is
selected as the parent of the one selected, as every abstract parent is.
A parameter no feature of the product declares selects nothing, and
neither does a value the schema refuses, which phase 6 reports.

The selection used to be the packages and their parents. With nodes like
these in the model and a CLI that does not read them, a product's selection is
unsatisfiable, since nothing selects captcha_on_signup. So a CLI that reads
them is released before any model that has them.

:func:`check_model` is the drift check: a ``uvl = true`` parameter the
model has no node for, and a node that stands for a parameter or a value
no schema of the product declares.
"""

from __future__ import annotations

from dataclasses import dataclass

from splent_framework.params.schema import (
    MISSING,
    PLACEHOLDER,
    ParamError,
    short_name,
)

from splent_cli.utils.feature_params import INFO, WARNING, Finding, _names

#: The attributes of a parameter node.
PARAM = "param"
VALUE = "value"

#: The types an Integer node can stand for.
NUMBERS = ("int", "size")
_MB = 1024 * 1024


@dataclass(frozen=True)
class ParamNode:
    """A node of the model that stands for a parameter or one of its values."""

    name: str
    key: str  # "" when neither the node nor its parent names one
    value: str | None  # None for a bool's node, or one that holds the choices
    owner: str  # the nearest ancestor with a package, as its short name
    package: str  # the node's own, which a parameter node has none of
    number: bool = False  # an Integer node


def parameter_nodes(tree) -> list[ParamNode]:
    """The parameter nodes of a model (uvl_utils.read_model_tree)."""
    nodes = []
    for name, attributes in tree.attributes.items():
        if PARAM not in attributes and VALUE not in attributes:
            continue
        key = attributes.get(PARAM)
        if key is None:
            parent = tree.parents.get(name)
            key = tree.attributes.get(parent, {}).get(PARAM, "")
        owner = next((a for a in tree.ancestors(name) if tree.package(a)), "")
        nodes.append(
            ParamNode(
                name=name,
                key=key,
                value=attributes.get(VALUE),
                owner=short_name(tree.package(owner)) if owner else "",
                package=tree.package(name),
                number=name in tree.numbers,
            )
        )
    return sorted(nodes, key=lambda node: node.name)


def product_value(param, product_config: dict):
    """What the product decides for ``param``, typed, else its default.
    None when there is neither, or the value is one the schema refuses."""
    raw = product_config.get(param.key, MISSING)
    if raw is MISSING or raw == PLACEHOLDER:
        return None if param.default is MISSING else param.default
    try:
        return param.convert(raw)
    except ParamError:
        return None


def selects(node: ParamNode, param, value) -> bool:
    """Whether ``value`` of ``param`` selects ``node``."""
    if node.package or value is None:
        return False
    if param.type == "bool":
        return node.value is None and value is True
    if node.value is None:
        if param.type == "list" and not param.choices:
            # A list without choices: its node stands for the list.
            return bool(value)
        # It holds the choices: selected as the parent of the one selected.
        return False
    if param.type == "enum":
        return node.value == value
    if param.type == "list":
        return node.value in value
    return False


def as_number(param, value) -> int | None:
    """``value`` of ``param`` as its Integer node has it."""
    if value is None or param.type not in NUMBERS:
        return None
    return -(-value // _MB) if param.type == "size" else value


def numbers(tree, params: dict, product_config: dict) -> dict[str, int | None]:
    """What each Integer node of the model is in the product, by name, with
    None for one that has no limit or no value yet.

    A limit the product leaves out is the one the build works out from what
    its features ask (splent_cli.utils.front)."""
    from splent_cli.utils.front import limits_of

    worked = limits_of(params, product_config)
    found = {}
    for node in parameter_nodes(tree):
        param = params.get(node.key)
        if node.number and param is not None and param.uvl:
            value = product_value(param, product_config)
            if value is None and param.key in worked:
                value = param.convert(worked[param.key])
            found[node.name] = as_number(param, value)
    return found


def selection(tree, params: dict, product_config: dict) -> dict[str, str]:
    """The nodes the product's values select, each with what selected it
    (``CAPTCHA_PROTECTED_FORMS = signup``).

    ``params`` are the parameters the product's features declare, by key
    (feature_params.product_params); only those with ``uvl = true`` select.
    """
    chosen = {}
    for node in parameter_nodes(tree):
        param = params.get(node.key)
        if param is None or not param.uvl:
            continue
        if node.number:
            if param.type in NUMBERS and not node.package:
                chosen[node.name] = node.key
            continue
        value = product_value(param, product_config)
        if selects(node, param, value):
            if node.value is not None:
                said = f"= {node.value}"
            elif param.type == "list":
                said = "is not empty"
            else:
                said = "= true"
            chosen[node.name] = f"{node.key} {said}"
    return chosen


def _of_product(workspace, data, selected, env) -> tuple[dict, dict]:
    """The parameters of the features in ``selected``, by short name, and the
    product's [tool.splent.config]."""
    from splent_cli.utils.feature_params import product_params

    params = {
        key: param
        for key, param in product_params(workspace, data, env).items()
        if param.short in selected
    }
    splent = data.get("tool", {}).get("splent", {})
    config = splent.get("config", {}) if isinstance(splent, dict) else {}
    return params, config if isinstance(config, dict) else {}


def parameter_selection(workspace, data, tree, selected, env) -> dict[str, str]:
    """The nodes the product's parameters select in the model, each with what
    selected it. Only the parameters of the features in ``selected``, by
    short name, for the features of ``env``."""
    return selection(tree, *_of_product(workspace, data, selected, env))


def parameter_numbers(workspace, data, tree, selected, env) -> dict[str, int | None]:
    """:func:`numbers` for the features of the product in ``selected``."""
    if not tree.numbers:
        return {}
    return numbers(tree, *_of_product(workspace, data, selected, env))


def _number_says(param) -> str:
    """What a number is when nothing is configured: ``MEDIA_SIZE = 100M``."""
    if param.default is MISSING:
        return f"{param.key}, worked out from the features"
    if param.type == "size":
        size = as_number(param, param.default)
        return f"{param.key} = " + ("no limit" if size is None else f"{size}M")
    return f"{param.key} = {param.default}"


def defaults(tree, params: dict) -> list[dict]:
    """What each parameter node of the model is when nothing is configured.

    The marketplace configurator reasons over the model before a product
    exists, so its parameters hold their defaults. One entry per node a
    value selects (not the ones that hold the choices, which follow their
    children): ``node``, ``key``, ``feature`` (the model's node of the
    feature that declares the parameter, "" when none does), ``default``
    (whether the default selects it once that feature is in) and ``says``
    (what a product sets to select it).
    """
    nodes = parameter_nodes(tree)
    names = {node.name for node in nodes}
    holders = {
        tree.parents.get(node.name)
        for node in nodes
        if node.value is not None and tree.parents.get(node.name) in names
    }
    by_short = {
        short_name(tree.package(name)): name
        for name in tree.attributes
        if tree.package(name)
    }
    chosen = selection(tree, params, {})
    out = []
    for node in nodes:
        if node.package or node.name in holders:
            continue
        param = params.get(node.key)
        declared = param is not None and param.uvl
        out.append(
            {
                "node": node.name,
                "key": node.key,
                "feature": by_short.get(param.short, "") if declared else "",
                "default": node.name in chosen,
                "says": _number_says(param)
                if node.number and declared
                else wanted(node, param),
            }
        )
    return out


def wanted(node: ParamNode, param=None) -> str:
    """What a product sets in [tool.splent.config] to select ``node``:
    ``CAPTCHA_PROTECTED_FORMS includes signup``, ``HUB_HOME_ORDER = rated``,
    ``HUB_PUBLIC_API = true``. ``param`` is the parameter's declaration,
    when a feature of the product has one."""
    kind = getattr(param, "type", None)
    if node.number:
        return f"{node.key}, a {'size' if kind == 'size' else 'number'}"
    if node.value is not None:
        if kind == "list":
            return f"{node.key} includes {node.value}"
        return f"{node.key} = {node.value}"
    if kind in (None, "bool"):
        return f"{node.key} = true"
    if kind == "list" and not getattr(param, "choices", ()):
        return f"{node.key}, not empty"
    return f"{node.key}, one of its choices"


# -- drift -------------------------------------------------------------------


def check_model(tree, features, product_config: dict) -> list[Finding]:
    """Where the model and the schemas of the product's features disagree.

    ``features`` are the product's FeatureDeclaration (feature_params
    .read_features). A node is checked against the schemas when the feature
    it hangs from is one of them with a schema; the nodes of the other
    features stand for parameters this product cannot read, and are left
    alone. Every finding is a warning, and the list closes with one INFO
    naming the nodes the product's values select.
    """
    findings: list[Finding] = []
    nodes = parameter_nodes(tree)
    params = {}
    for feature in features:
        for key, param in feature.declared.params.items():
            params.setdefault(key, param)
    with_schema = {feature.short for feature in features if feature.has_schema}

    for node in nodes:
        problem = _node_problem(node, params, with_schema)
        if problem:
            findings.append(Finding(WARNING, problem))

    for key, param in params.items():
        if not param.uvl:
            continue
        mine = [n for n in nodes if n.key == key and not n.package]
        problem, note = _coverage(param, mine)
        if problem:
            findings.append(Finding(WARNING, problem))
        if note:
            findings.append(Finding(INFO, note))

    chosen = selection(tree, params, product_config)
    if chosen:
        listed = _names(f"{name} ({why})" for name, why in sorted(chosen.items()))
        findings.append(Finding(INFO, f"The parameters select {listed} in the model"))
    return findings


def _node_problem(node: ParamNode, params: dict, with_schema: set) -> str:
    where = f"The model's node {node.name}"
    if not node.key:
        return (
            f"{where} has a value but no param, on itself or its parent, so no "
            "parameter selects it"
        )
    if node.package:
        return (
            f"{where} has a package and stands for {node.key}: a parameter "
            "node has no package, and the parameter never selects it"
        )
    param = params.get(node.key)
    if param is None:
        if node.owner not in with_schema:
            return ""
        return (
            f"{where} stands for {node.key}, which {node.owner} does not declare "
            "in [tool.splent.config_schema]"
        )
    if not param.uvl:
        return (
            f"{where} stands for {node.key}, which {param.short} declares without "
            "uvl = true, so its value never selects it"
        )
    if node.number != (param.type in NUMBERS):
        said = "is an Integer" if node.number else "is not an Integer"
        return f"{where} {said}, and {node.key} is {param.expected()}"
    if param.type == "bool":
        if node.value is not None:
            return (
                f"{where} gives {node.key} the value {node.value}, and a bool's "
                "node has none: it stands for true"
            )
        return ""
    if node.value is not None and param.choices and node.value not in param.choices:
        return (
            f"{where} stands for {node.key} = {node.value}, which {param.short} "
            f"does not accept ({param.expected()})"
        )
    return ""


def _coverage(param, nodes: list[ParamNode]) -> tuple[str, str]:
    """A warning when the model has no node for a uvl = true parameter or
    for a choice of an enum, and a note for the choices of a list it leaves
    out, which then constrain nothing."""
    where = f"{param.key} ({param.short}) has uvl = true"
    if not nodes:
        return f"{where} and the model has no node for it", ""
    if param.type == "bool" or param.type in NUMBERS:
        return "", ""
    present = {node.value for node in nodes if node.value is not None}
    missing = [choice for choice in param.choices if choice not in present]
    if not missing:
        return "", ""
    names = _names(missing)
    if param.type == "enum":
        return (
            f"{where} and the model has no node for {names}, so a product that "
            "chooses it selects nothing in its alternative",
            "",
        )
    return (
        "",
        f"The model has no node for {names} of {param.key}, so a product "
        "naming them is not constrained by it",
    )
