"""What a release of a line works out of its model (services.line_release)."""

import pytest

pytest.importorskip("pysat")

from splent_cli.services import line_release
from splent_cli.services.line_sampling import LineModel

# auth in every product, search => engine, exactly one of red and blue.
NAMES = ["auth", "blue", "engine", "red", "search"]
VARS = {name: i for i, name in enumerate(NAMES, 1)}
A, B, E, R, S = VARS.values()
CLAUSES = [[A], [-S, E], [B, R], [-B, -R]]


def _model(*more):
    return LineModel(clauses=[*CLAUSES, *more], variables=VARS, features=NAMES)


def test_what_every_product_has_and_what_each_feature_brings():
    always, needs = line_release.always_and_needs(_model())
    assert always == {"auth"}
    assert needs == {"blue": [], "engine": [], "red": [], "search": ["engine"]}


def test_a_chain_of_constraints_counts_whole():
    _, needs = line_release.always_and_needs(_model([-E, R]))
    assert needs["search"] == ["engine", "red"]


def test_a_feature_no_product_can_have_stops_the_release():
    with pytest.raises(line_release.LineReleaseError, match="can have engine"):
        line_release.always_and_needs(_model([-E]))


def test_a_product_the_model_does_not_allow_says_what_clashes():
    assert line_release.problems(_model(), {"auth", "red"}) is None
    clash = line_release.problems(_model(), {"auth", "red", "blue"})
    assert clash == "with blue, with red"


def test_the_order_of_every_product_is_kept():
    order = line_release.common_order(
        NAMES, [["search", "red", "auth"], ["search", "blue", "auth"]]
    )
    assert sorted(order) == NAMES
    for a, b in (("search", "red"), ("red", "auth"), ("blue", "auth")):
        assert order.index(a) < order.index(b)
    with pytest.raises(line_release.LineReleaseError, match="opposite orders"):
        line_release.common_order(NAMES, [["red", "auth"], ["auth", "red"]])


def test_every_feature_of_the_line_has_a_version():
    with pytest.raises(line_release.LineReleaseError, match="No version for search"):
        line_release.build(
            "s", "1.0.0", _model(), {}, dict.fromkeys(NAMES[:-1], "v1"), {}, {}
        )
