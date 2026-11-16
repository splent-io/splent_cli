"""The order upgrades are tried in, and keeping the ones that pass."""

from types import SimpleNamespace

from splent_cli.services import upgrade_trial


def _u(short, *requires):
    feature = SimpleNamespace(short=short, name=f"splent_feature_{short}")
    return SimpleNamespace(feature=feature, requires=requires)


def _names(items):
    return [i.feature.short for i in items]


def test_a_feature_comes_after_the_features_it_requires():
    items = [_u("dataset", "auth", "hubfile"), _u("hubfile", "auth"), _u("auth")]

    assert _names(upgrade_trial.dependency_order(items)) == [
        "auth",
        "hubfile",
        "dataset",
    ]


def test_requirements_outside_the_upgrades_do_not_hold_anything_back():
    items = [_u("b", "media"), _u("a")]

    assert _names(upgrade_trial.dependency_order(items)) == ["b", "a"]


def test_a_cycle_still_gives_every_upgrade_once():
    items = [_u("a", "b"), _u("b", "a"), _u("c")]

    assert sorted(_names(upgrade_trial.dependency_order(items))) == ["a", "b", "c"]


def test_accumulate_keeps_what_passes_with_everything_kept_before():
    items = [_u("auth"), _u("signup", "auth"), _u("admin", "auth")]
    tried = []

    def passes(candidate):
        tried.append(_names(candidate))
        return "signup" not in _names(candidate)

    kept, left = upgrade_trial.accumulate(items, passes)

    assert _names(kept) == ["auth", "admin"]
    assert _names(left) == ["signup"]
    assert tried == [["auth"], ["auth", "signup"], ["auth", "admin"]]


# ── Halves, suspects and sets known already ──────────────────────────


def test_suspects_go_last_without_breaking_the_dependency_order():
    items = [_u("auth"), _u("signup", "auth"), _u("admin", "auth"), _u("team")]

    ordered = upgrade_trial.dependency_order(items, last={"auth", "signup"})

    # auth is a suspect, but signup and admin need it before them
    assert _names(ordered) == ["team", "auth", "admin", "signup"]


def test_a_failing_feature_makes_what_requires_it_a_suspect_too():
    items = [_u("auth"), _u("signup", "auth"), _u("dataset", "signup"), _u("team")]

    assert upgrade_trial.suspects(items, {"auth"}) == {"auth", "signup", "dataset"}
    assert upgrade_trial.suspects(items, {"not_upgraded"}) == set()


def test_one_culprit_among_eight_takes_a_few_tries_not_eight():
    items = [_u(f"f{i}") for i in range(8)]
    tries = upgrade_trial.Tries(lambda c: "f5" not in _names(c))
    assert tries(items) is False  # the whole set, as the command tries it first

    kept, left = upgrade_trial.largest_passing(items, tries)

    assert _names(left) == ["f5"]
    assert _names(kept) == ["f0", "f1", "f2", "f3", "f4", "f6", "f7"]
    # the whole set, then halves: [f0-f3] ok, [f4-f7] no, [f4 f5] no, f4 ok,
    # (f5 on top of f0-f4 is new) no, [f6 f7] ok
    assert tries.asked <= 7


def test_a_set_tried_already_is_not_tried_again():
    asked = []
    tries = upgrade_trial.Tries(lambda c: asked.append(_names(c)) or len(c) < 2)

    assert tries([_u("a"), _u("b")]) is False
    assert tries([_u("b"), _u("a")]) is False  # the same set

    assert asked == [["a", "b"]]
    assert tries.asked == 1


def test_two_culprits_are_both_left_out():
    items = [_u(f"f{i}") for i in range(6)]
    tries = upgrade_trial.Tries(lambda c: not {"f1", "f4"} & set(_names(c)))

    kept, left = upgrade_trial.largest_passing(items, tries)

    assert _names(left) == ["f1", "f4"]
    assert _names(kept) == ["f0", "f2", "f3", "f5"]


def test_upgrades_that_fail_only_together_keep_the_first():
    items = [_u("a"), _u("b"), _u("c")]
    tries = upgrade_trial.Tries(lambda c: not {"a", "c"} <= set(_names(c)))

    kept, left = upgrade_trial.largest_passing(items, tries)

    assert _names(kept) == ["a", "b"]
    assert _names(left) == ["c"]


def test_every_group_tried_is_heard_with_the_set_it_was_tried_in():
    items = [_u("a"), _u("b")]
    heard = []
    tries = upgrade_trial.Tries(lambda c: "b" not in _names(c))

    upgrade_trial.largest_passing(
        items,
        tries,
        on_step=lambda g, ok, c: heard.append((_names(g), ok, _names(c))),
    )

    assert heard == [
        (["a", "b"], False, ["a", "b"]),
        (["a"], True, ["a"]),
        (["b"], False, ["a", "b"]),
    ]
