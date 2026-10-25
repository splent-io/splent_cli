"""The rule that ties a model's nodes to the features' parameters (P7).

A node stands for a parameter by its attributes, never by its name: param
names the key, value the choice, and a node with value alone takes the key
from its parent. These tests build the model's tree by hand, so they need
no solver; test_product_validate_uvl_params runs the same rule through
product:validate.
"""

from types import SimpleNamespace

import pytest
from splent_framework.params.schema import parse_schema

from splent_cli.commands.uvl.uvl_utils import ModelTree
from splent_cli.utils.feature_params import INFO, WARNING, FeatureDeclaration
from splent_cli.utils.uvl_params import (
    ParamNode,
    check_model,
    parameter_nodes,
    product_value,
    selection,
    wanted,
)


def tree(*nodes):
    """A tree from (name, parent, attributes) rows; the first is the root."""
    model = ModelTree(root=nodes[0][0])
    for name, parent, attributes in nodes:
        model.attributes[name] = attributes
        if parent:
            model.parents[name] = parent
    return model


def feature(name, schema):
    declared = parse_schema(f"splent_feature_{name}", schema)
    return FeatureDeclaration(
        entry=f"splent-io/splent_feature_{name}",
        name=f"splent_feature_{name}",
        root="",
        found=True,
        declared=declared,
    )


def package(name):
    return {"org": "splent-io", "package": f"splent_feature_{name}"}


CAPTCHA = {
    "CAPTCHA_PROTECTED_FORMS": {
        "type": "list",
        "choices": ["signup", "login"],
        "default": ["signup"],
        "uvl": True,
    }
}
HUB = {
    "HUB_HOME_ORDER": {
        "type": "enum",
        "choices": ["newest", "rated"],
        "default": "newest",
        "uvl": True,
    },
    "HUB_PUBLIC_API": {"type": "bool", "default": False, "uvl": True},
    "HUB_TITLE": {"type": "str", "default": ""},
}


def model(*extra):
    return tree(
        ("app", None, {}),
        ("captcha", "app", package("captcha")),
        (
            "captcha_on_signup",
            "captcha",
            {"param": "CAPTCHA_PROTECTED_FORMS", "value": "signup"},
        ),
        (
            "captcha_on_login",
            "captcha",
            {"param": "CAPTCHA_PROTECTED_FORMS", "value": "login"},
        ),
        ("hub", "app", package("hub")),
        ("hub_home_order", "hub", {"param": "HUB_HOME_ORDER"}),
        ("home_newest", "hub_home_order", {"value": "newest"}),
        ("home_rated", "hub_home_order", {"value": "rated"}),
        ("hub_public_api", "hub", {"param": "HUB_PUBLIC_API"}),
        *extra,
    )


def params():
    found = {}
    for name, schema in (("captcha", CAPTCHA), ("hub", HUB)):
        found.update(feature(name, schema).declared.params)
    return found


# -- reading the nodes -----------------------------------------------------------


def test_a_value_takes_its_parameter_from_its_parent():
    nodes = {node.name: node for node in parameter_nodes(model())}

    assert nodes["home_rated"].key == "HUB_HOME_ORDER"
    assert nodes["home_rated"].value == "rated"
    assert nodes["hub_home_order"].value is None
    assert nodes["captcha_on_login"].key == "CAPTCHA_PROTECTED_FORMS"


def test_a_node_belongs_to_the_nearest_feature_with_a_package():
    nodes = {node.name: node for node in parameter_nodes(model())}

    assert nodes["home_newest"].owner == "hub"
    assert nodes["captcha_on_signup"].owner == "captcha"


def test_the_features_and_abstract_nodes_are_not_parameter_nodes():
    names = {node.name for node in parameter_nodes(model())}

    assert not names & {"app", "captcha", "hub"}


# -- the value -------------------------------------------------------------------


def test_the_product_value_is_typed_and_falls_back_to_the_default():
    param = params()["HUB_PUBLIC_API"]

    assert product_value(param, {"HUB_PUBLIC_API": "true"}) is True
    assert product_value(param, {}) is False
    assert product_value(param, {"HUB_PUBLIC_API": "<SET>"}) is False


def test_a_value_the_schema_refuses_is_none():
    assert product_value(params()["HUB_HOME_ORDER"], {"HUB_HOME_ORDER": "x"}) is None


# -- the selection ---------------------------------------------------------------


def test_each_type_selects_its_nodes():
    config = {
        "CAPTCHA_PROTECTED_FORMS": ["login", "signup"],
        "HUB_HOME_ORDER": "rated",
        "HUB_PUBLIC_API": True,
    }

    chosen = selection(model(), params(), config)

    assert chosen == {
        "captcha_on_signup": "CAPTCHA_PROTECTED_FORMS = signup",
        "captcha_on_login": "CAPTCHA_PROTECTED_FORMS = login",
        "home_rated": "HUB_HOME_ORDER = rated",
        "hub_public_api": "HUB_PUBLIC_API = true",
    }


def test_the_defaults_select_when_the_product_says_nothing():
    chosen = selection(model(), params(), {})

    assert set(chosen) == {"captcha_on_signup", "home_newest"}


def test_a_parameter_without_uvl_selects_nothing():
    hub = {key: dict(entry) for key, entry in HUB.items()}
    hub["HUB_PUBLIC_API"]["uvl"] = False
    declared = feature("hub", hub).declared.params

    chosen = selection(model(), declared, {"HUB_PUBLIC_API": True})

    assert "hub_public_api" not in chosen


def test_a_parameter_no_feature_declares_selects_nothing():
    chosen = selection(model(), {}, {"CAPTCHA_PROTECTED_FORMS": ["signup"]})

    assert chosen == {}


# -- drift -----------------------------------------------------------------------


def findings(tree_, features, config=None):
    return [(f.severity, f.message) for f in check_model(tree_, features, config or {})]


def warnings(tree_, features):
    return [m for s, m in findings(tree_, features) if s == WARNING]


def test_a_model_that_agrees_has_no_warnings():
    result = findings(model(), [feature("captcha", CAPTCHA), feature("hub", HUB)])

    assert [m for s, m in result if s == WARNING] == []
    assert (
        INFO,
        "The parameters select captcha_on_signup (CAPTCHA_PROTECTED_FORMS = "
        "signup) and home_newest (HUB_HOME_ORDER = newest) in the model",
    ) in result


def test_a_value_without_a_parameter_is_a_warning():
    extra = ("stray", "hub", {"value": "x"})

    found = warnings(model(extra), [feature("hub", HUB)])

    assert any("node stray has a value but no param" in m for m in found)


def test_a_parameter_node_with_a_package_is_a_warning():
    extra = ("odd", "hub", {"param": "HUB_PUBLIC_API", **package("odd")})

    found = warnings(model(extra), [feature("hub", HUB)])

    assert any(
        "node odd has a package and stands for HUB_PUBLIC_API" in m for m in found
    )


def test_a_node_for_a_parameter_without_uvl_is_a_warning():
    extra = ("hub_title", "hub", {"param": "HUB_TITLE"})

    found = warnings(model(extra), [feature("hub", HUB)])

    assert any(
        "hub_title stands for HUB_TITLE, which hub declares without uvl = true" in m
        for m in found
    )


def test_a_bool_node_with_a_value_is_a_warning():
    extra = ("api_on", "hub", {"param": "HUB_PUBLIC_API", "value": "on"})

    found = warnings(model(extra), [feature("hub", HUB)])

    assert any("gives HUB_PUBLIC_API the value on" in m for m in found)


def test_the_nodes_of_a_feature_the_product_does_not_select_are_left_alone():
    found = warnings(model(), [feature("hub", HUB)])

    assert not any("CAPTCHA" in m for m in found)


def test_a_feature_without_a_schema_is_not_held_to_one():
    found = warnings(model(), [feature("hub", HUB), feature("captcha", None)])

    assert not any("captcha" in m for m in found)


# -- what a product sets to select a node -------------------------------------


@pytest.mark.parametrize(
    "node, kind, said",
    [
        (
            ParamNode("on_signup", "FORMS", "signup", "captcha", ""),
            "list",
            "FORMS includes signup",
        ),
        (ParamNode("rated", "ORDER", "rated", "hub", ""), "enum", "ORDER = rated"),
        (ParamNode("api", "API", None, "hub", ""), "bool", "API = true"),
        (ParamNode("api", "API", None, "hub", ""), None, "API = true"),
        (
            ParamNode("order", "ORDER", None, "hub", ""),
            "enum",
            "ORDER, one of its choices",
        ),
    ],
)
def test_what_a_node_asks_of_the_product(node, kind, said):
    param = SimpleNamespace(type=kind) if kind else None

    assert wanted(node, param) == said


# -- a list without choices --------------------------------------------------------


def _framework_takes_lists_without_choices() -> bool:
    """Whether the framework accepts uvl = true on a list without choices
    (splent_framework 1.27.0 and later)."""
    declared = parse_schema("splent_feature_x", {"K": {"type": "list", "uvl": True}})
    return not declared.errors


lists_without_choices = pytest.mark.skipif(
    not _framework_takes_lists_without_choices(),
    reason="the installed splent_framework refuses uvl = true on a list without choices",
)

HUBFILE = {
    "HUBFILE_FILE_EXTENSIONS": {"type": "list", "default": [".uvl"], "uvl": True}
}


def files_model():
    """The next model's or-group of the kinds of file a hub takes: uvl, a
    feature, and generic_files, which stands for hubfile's list."""
    return tree(
        ("app", None, {}),
        ("hubfile", "app", package("hubfile")),
        ("tipo_artefacto", "hubfile", {}),
        ("uvl", "tipo_artefacto", package("uvl")),
        ("generic_files", "tipo_artefacto", {"param": "HUBFILE_FILE_EXTENSIONS"}),
    )


@lists_without_choices
def test_a_list_without_choices_selects_its_node_when_it_is_not_empty():
    declared = feature("hubfile", HUBFILE).declared.params

    chosen = selection(files_model(), declared, {"HUBFILE_FILE_EXTENSIONS": ["*"]})

    assert chosen == {"generic_files": "HUBFILE_FILE_EXTENSIONS is not empty"}


@lists_without_choices
def test_an_empty_list_selects_nothing():
    declared = feature("hubfile", HUBFILE).declared.params

    assert selection(files_model(), declared, {"HUBFILE_FILE_EXTENSIONS": []}) == {}


@lists_without_choices
def test_the_model_agrees_with_a_list_without_choices():
    assert warnings(files_model(), [feature("hubfile", HUBFILE)]) == []


def test_what_the_node_of_a_list_without_choices_asks_of_the_product():
    node = ParamNode("generic_files", "EXTENSIONS", None, "hubfile", "")
    param = SimpleNamespace(type="list", choices=())

    assert wanted(node, param) == "EXTENSIONS, not empty"
