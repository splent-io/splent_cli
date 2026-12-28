"""What product:test-matrix says a failure depends on."""

import pytest

from splent_cli.services import failure_causes
from splent_cli.services.line_sampling import Configuration

CHOICES = ["cache", "digest", "mail"]


def _configurations(*sets):
    return {n: Configuration(frozenset(s)) for n, s in enumerate(sets)}


def _group(sets, failing, test=("digest", "integration", "test_a")):
    results = {n: {test: (n not in failing, "boom")} for n in range(len(sets))}
    return failure_causes.group(results, _configurations(*sets), CHOICES)


def test_a_missing_feature_is_found():
    found = _group([{"digest"}, {"digest", "mail"}, {"digest", "cache"}], {0, 1})
    assert [f.causes for f in found] == [[(("cache", False),)]]


def test_a_feature_that_breaks_another_is_found():
    found = _group([{"digest"}, {"digest", "mail"}, {"digest", "cache"}], {1})
    assert found[0].causes == [(("mail", True),)]


def test_two_features_together_are_found():
    sets = [{"digest"}, {"digest", "mail"}, {"digest", "cache"}, set(CHOICES)]
    found = _group(sets, {3})
    assert found[0].causes == [(("cache", True), ("mail", True))]


def test_either_of_two_features_is_enough():
    """Two features that need something the line does not have."""
    sets = [{"digest"}, {"digest", "mail"}, {"digest", "cache"}, set(CHOICES)]
    [found] = _group(sets, {1, 2, 3})
    assert found.causes == []
    assert found.either == [("cache", "mail")]


def test_a_feature_that_adds_nothing_is_not_an_alternative():
    sets = [{"digest"}, {"digest", "mail"}, {"digest", "mail", "cache"}]
    [found] = _group(sets, {1, 2})
    assert found.causes == [(("mail", True),)]
    assert found.either == []


def test_the_feature_itself_is_never_its_own_cause():
    found = _group([{"digest"}, {"digest", "mail"}], {0})
    assert all(name != "digest" for c in found[0].causes for name, _ in c)


def test_a_failure_everywhere_has_no_cause():
    found = _group([{"digest"}, {"digest", "mail"}], {0, 1})
    assert found[0].everywhere
    assert found[0].causes == []


def test_a_test_counts_only_where_it_ran():
    results = {
        0: {("digest", "unit", "test_a"): (False, "boom")},
        1: {("mail", "unit", "test_b"): (True, "")},
    }
    found = failure_causes.group(
        results, _configurations({"digest"}, {"mail"}), CHOICES
    )
    assert found[0].failing == [0]
    assert found[0].passing == []


def test_tests_that_fail_together_are_one_failure():
    results = {
        0: {
            ("digest", "unit", "test_a"): (False, "one"),
            ("digest", "unit", "test_b"): (False, "two"),
        },
        1: {
            ("digest", "unit", "test_a"): (True, ""),
            ("digest", "unit", "test_b"): (True, ""),
        },
    }
    found = failure_causes.group(
        results, _configurations({"digest"}, {"digest", "cache"}), CHOICES
    )
    assert len(found) == 1
    assert found[0].tests == {"test_a": "one", "test_b": "two"}


def test_nothing_failed():
    assert _group([{"digest"}], set()) == []


@pytest.mark.parametrize(
    "feature, cause, text",
    [
        ("digest", [("cache", False)], "digest => cache"),
        ("digest", [("mail", True)], "digest => !mail"),
        ("digest", [("mail", True), ("cache", False)], "(digest & mail) => cache"),
        ("digest", [("a", False), ("b", False)], "digest => (a | b)"),
        ("digest", [("a", True), ("b", True)], "(digest & a) => !b"),
        ("", [("a", True), ("b", True)], "a => !b"),
        ("", [("a", True), ("b", False)], "a => b"),
        ("", [("a", True)], "!a"),
        ("", [("a", False)], "a"),
    ],
)
def test_constraint(feature, cause, text):
    assert failure_causes.constraint(feature, cause) == text


def test_every_constraint_is_uvl_flamapy_reads(tmp_path):
    from splent_cli.commands.uvl.uvl_utils import flama_model

    node = "\t\t\t{0} {{org 'splent-io', package 'splent_feature_{0}'}}\n"
    head = "features\n\tline\n\t\toptional\n" + "".join(
        node.format(n) for n in ("digest", "a", "b")
    )
    for number, cause in enumerate(
        ([("a", True), ("b", True)], [("a", False), ("b", False)], [("a", True)])
    ):
        text = failure_causes.constraint("digest", cause)
        file = tmp_path / f"m{number}.uvl"
        file.write_text(f"{head}constraints\n\t{text}\n")
        # Eight without it, and it leaves out exactly the failing ones.
        failing = 1 if len(cause) == 2 else 2
        assert flama_model(str(file)).configurations_number() == 8 - failing


def test_describe():
    assert (
        failure_causes.describe([("mail", True), ("cache", False)])
        == "with mail and without cache"
    )
