"""Two features of a product set the same key: which one decides."""

import pytest

from splent_cli.commands.product.product_build import collect_feature_defaults
from splent_cli.utils.ci_services import plan_ci_services


@pytest.fixture
def feature(tmp_path):
    def write(name, page, requires=()):
        root = tmp_path / f"splent_feature_{name}"
        root.mkdir()
        (root / "pyproject.toml").write_text(
            f'[project]\nname = "splent_feature_{name}"\nversion = "1.0.0"\n'
            f"[tool.splent.contract.requires]\nfeatures = {list(requires)!r}\n"
            f"[tool.splent.config]\nSEARCH_PAGE = {page}\n"
        )
        return f"splent_feature_{name}"

    return write


def _page(workspace, features):
    defaults = collect_feature_defaults(
        str(workspace), features, "shop_app", lambda ref: None
    )
    return defaults.values["SEARCH_PAGE"]


@pytest.mark.parametrize("explore_first", [True, False])
def test_a_feature_decides_over_the_one_it_requires(tmp_path, feature, explore_first):
    explore = feature("explore", "false", ["search>=0.5.0"])
    search = feature("search", "true")
    listed = [explore, search] if explore_first else [search, explore]

    assert _page(tmp_path, listed) == "false"


def test_without_a_requirement_the_later_one_decides(tmp_path, feature):
    one, two = feature("one", "true"), feature("two", "false")

    assert _page(tmp_path, [one, two]) == "false"
    assert _page(tmp_path, [two, one]) == "true"


def _ci_env(workspace, features, config=None):
    data = {"tool": {"splent": {"features": features, "config": config or {}}}}
    return plan_ci_services(workspace, "shop_app", data).env


def test_the_tests_run_on_the_value_that_wins(tmp_path, feature):
    features = [feature("explore", "false", ["search"]), feature("search", "true")]

    assert _ci_env(tmp_path, features) == {"SEARCH_PAGE": "false"}


def test_the_tests_are_told_nothing_the_app_reads_on_its_own(tmp_path, feature):
    explore, search = feature("explore", "false"), feature("search", "true")

    assert _ci_env(tmp_path, [search]) == {}
    assert _ci_env(tmp_path, [explore, search], {"SEARCH_PAGE": True}) == {}


def test_two_features_that_agree_contest_nothing(tmp_path, feature):
    features = [feature("one", "true"), feature("two", "true")]

    assert _ci_env(tmp_path, features) == {}
