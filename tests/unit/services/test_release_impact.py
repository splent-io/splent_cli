"""The verdict feature:impact --products gives on each product."""

import pytest

from splent_cli.services.release_impact import (
    Impact,
    Target,
    published_targets,
    workspace_targets,
)
from splent_cli.services.test_lab import Result, Trial

INDEX = {
    "products": [
        {
            "name": "wiki",
            "ref": "splent-io/wiki",
            "host": "git.splent.io",
            "version": "v1.0.0",
            "features": [
                {"org": "splent-io", "package": "splent_feature_mail", "version": "v1"}
            ],
        },
        {
            "name": "hub",
            "ref": "github.com/acme/hub",
            "host": "github.com",
            "version": "v2.0.0",
            "features": [
                {"org": "splent-io", "package": "splent_feature_mail", "version": "v2"}
            ],
        },
        {
            "name": "other",
            "ref": "splent-io/other",
            "host": "git.splent.io",
            "version": "v1.0.0",
            "features": [
                {"org": "acme", "package": "splent_feature_mail", "version": "v1"}
            ],
        },
    ]
}


def _result(*failing, stopped=None, error=""):
    steps = [
        {"name": n, "ok": True, "why": "", "seconds": 1}
        for n in ("derive", "resolve", "validate", "install", "migrate")
    ]
    if stopped:
        steps = steps[: [s["name"] for s in steps].index(stopped) + 1]
        steps[-1] = {**steps[-1], "ok": False, "why": "it said no"}
    else:
        steps.append({"name": "tests", "ok": not failing, "why": "", "seconds": 1})
    tests = [
        {"feature": "a", "level": "unit", "test": t, "outcome": "failed", "why": ""}
        for t in failing
    ]
    return Result(Trial("x", {}), steps=steps, tests=tests, error=error)


def _impact(result, before=None):
    return Impact(Target("wiki", "v1"), result, before)


@pytest.mark.parametrize(
    "after, before, verdict",
    [
        (_result(), None, "safe"),
        (_result("t1"), _result(), "broken"),
        (_result("t1"), _result("t1"), "already failing"),
        (_result("t1", "t2"), _result("t1"), "broken"),
        (_result(stopped="validate"), _result(), "broken"),
        (_result(stopped="validate"), _result("t1"), "broken"),
        (_result(stopped="install"), _result(stopped="install"), "already failing"),
        (_result("t1"), _result(stopped="install"), "already failing"),
        (_result(error="docker"), None, "not tested"),
        (_result("t1"), _result(error="docker"), "not tested"),
    ],
)
def test_verdict(after, before, verdict):
    assert _impact(after, before).verdict == verdict


def test_only_what_the_version_breaks_is_blamed_on_it():
    impact = _impact(_result("t1", "t2"), _result("t1"))
    assert [t["test"] for t in impact.new_failures] == ["t2"]
    assert impact.why == "a t2"


@pytest.mark.parametrize(
    "second, before, verdict, blamed",
    [
        (_result("t1"), _result(), "broken", ["t1"]),
        (_result(), _result(), "safe", []),
        (_result("t2"), _result(), "broken", ["t2"]),
        (_result(), _result("t2"), "already failing", []),
        (_result(error="docker"), _result(), "broken", ["t1", "t2"]),
    ],
)
def test_only_a_test_that_fails_twice_is_the_versions_doing(
    second, before, verdict, blamed
):
    failing = ("t1",) if blamed == ["t1"] else ("t1", "t2")
    impact = _impact(_result(*failing), before)
    impact.second = second
    assert impact.verdict == verdict
    assert [t["test"] for t in impact.new_failures] == blamed
    if verdict == "safe":
        assert impact.why.startswith("at random")


def test_a_product_that_passes_has_nothing_to_explain():
    assert _impact(_result()).why == ""


def test_the_checks_after_the_one_that_stops_it_are_not_claimed():
    impact = _impact(_result(stopped="validate"), _result())
    assert impact.check("UVL and contracts") == "FAIL"
    assert impact.check("Install") == "-"
    assert impact.check("Migrations") == "-"
    assert impact.check("Tests") == "-"
    assert impact.why == "validate: it said no"


def test_published_products_are_cloned_from_their_own_host():
    found = published_targets(INDEX, "splent_io", "splent_feature_mail")
    assert [(t.name, t.pinned, t.clone) for t in found] == [
        (
            "wiki",
            "v1",
            {"url": "https://git.splent.io/splent-io/wiki.git", "ref": "v1.0.0"},
        ),
        ("hub", "v2", {"url": "https://github.com/acme/hub.git", "ref": "v2.0.0"}),
    ]


def test_a_product_of_the_workspace_brings_its_working_copies(tmp_path):
    product = tmp_path / "shop"
    product.mkdir()
    (product / "pyproject.toml").write_text(
        '[project]\nname = "shop"\n[tool.splent]\nfeatures = [\n'
        '  "splent_io/splent_feature_mail@v1.0.0",\n'
        '  "splent_io/splent_feature_notes",\n]\n'
    )
    notes = tmp_path / "splent_feature_notes"
    (notes / "src" / "splent_io" / "splent_feature_notes").mkdir(parents=True)
    (notes / "src/splent_io/splent_feature_notes/__init__.py").touch()
    (notes / "pyproject.toml").write_text(
        '[project]\nname = "splent_feature_notes"\n[tool.splent.contract]\n'
    )
    [target] = workspace_targets(tmp_path, "splent_feature_mail")
    assert target.pinned == "v1.0.0"
    assert target.clone is None
    assert target.copies == {"": product, "splent_feature_notes": notes}
    assert workspace_targets(tmp_path, "splent_feature_auth") == []


def test_only_the_move_the_version_causes_is_reported():
    def moved(package):
        return {"package": package, "before": "1", "after": "2", "because": []}

    after, before = _result("t1"), _result()
    after.moved = [moved("splent_framework"), moved("splent_cli")]
    before.moved = [moved("splent_cli")]
    assert _impact(after, before).moved == ["splent_framework moved from 1 to 2"]
    assert _impact(before).moved == ["splent_cli moved from 1 to 2"]
