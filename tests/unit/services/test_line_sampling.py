"""The sample product:test-matrix takes from a line's model."""

import collections
import itertools
import random

import click
import pytest

from splent_cli.services import line_sampling
from splent_cli.services.line_sampling import Configuration

UVL = """features
	shop
		mandatory
			auth {org 'splent-io', package 'splent_feature_auth'}
			session
				alternative
					files {org 'splent-io', package 'splent_feature_files'}
					redis_session {org 'splent-io', package 'splent_feature_redis_session'}
		optional
			redis {org 'splent-io', package 'splent_feature_redis'}
			mail {org 'splent-io', package 'splent_feature_mail'}
			digest {org 'splent-io', package 'splent_feature_digest'}
				optional
					digest_daily {param 'DIGEST_DAILY'}
constraints
	redis_session => redis
	digest => mail
"""


@pytest.fixture
def path(tmp_path):
    file = tmp_path / "shop.uvl"
    file.write_text(UVL)
    return str(file)


@pytest.fixture
def model(path):
    return line_sampling.load(path)


def _valid(features) -> bool:
    f = set(features)
    return (
        "auth" in f
        and ("files" in f) != ("redis_session" in f)
        and ("redis_session" not in f or "redis" in f)
        and ("digest" not in f or "mail" in f)
    )


def _all_valid():
    names = ["auth", "files", "redis_session", "redis", "mail", "digest"]
    return {
        frozenset(c)
        for n in range(len(names) + 1)
        for c in itertools.combinations(names, n)
        if _valid(c)
    }


def test_only_nodes_with_a_package_are_features(model):
    assert model.features == [
        "auth",
        "digest",
        "files",
        "mail",
        "redis",
        "redis_session",
    ]


def test_a_mandatory_feature_is_not_a_choice(model):
    assert "auth" not in model.optional()


def test_all_gives_every_valid_configuration_once(model):
    found = line_sampling.sample(model, "all").configurations
    assert len(found) == len(set(found))
    assert {c.features for c in found} == _all_valid()


def test_pairwise_has_every_pair_the_model_allows(model):
    sample = line_sampling.sample(model)
    chosen = [c.features for c in sample.configurations]
    assert all(_valid(c) for c in chosen)
    names = model.optional()
    for a, b in itertools.combinations(names, 2):
        for x, y in itertools.product((True, False), repeat=2):
            possible = any((a in c) is x and (b in c) is y for c in _all_valid())
            taken = any((a in c) is x and (b in c) is y for c in chosen)
            assert taken is possible, (a, x, b, y)
    assert sample.coverage == 1
    assert len(chosen) < len(_all_valid())


def test_the_same_model_gives_the_same_sample(path):
    first = line_sampling.sample(line_sampling.load(path)).configurations
    second = line_sampling.sample(line_sampling.load(path)).configurations
    assert first == second


def test_a_limit_says_how_much_it_covers(model):
    sample = line_sampling.sample(model, limit=1)
    assert len(sample.configurations) == 1
    assert 0 < sample.coverage < 1


def test_random_gives_different_valid_configurations(model):
    found = line_sampling.sample(model, "random", 5, seed=3).configurations
    assert len(set(found)) == 5
    assert all(_valid(c.features) for c in found)
    assert found == line_sampling.sample(model, "random", 5, seed=3).configurations


def test_random_ends_when_there_are_no_more(model):
    found = line_sampling.sample(model, "random", 500).configurations
    assert {c.features for c in found} == _all_valid()


def test_including_a_feature_keeps_what_it_needs(model):
    found = line_sampling.sample(model, including="digest").configurations
    assert found
    assert all({"digest", "mail"} <= c.features for c in found)


def test_including_an_unknown_feature_is_refused(model):
    with pytest.raises(click.ClickException, match="no feature nothing"):
        line_sampling.sample(model, including="nothing")


def test_nearest_changes_what_the_model_needs_and_no_more(model):
    origin = Configuration(frozenset({"auth", "redis_session", "redis", "mail"}))
    changed = model.nearest(origin, ("redis", False))
    # The sessions in redis cannot stay, the rest does.
    assert changed.features == {"auth", "files", "mail"}


def test_nearest_is_none_for_a_change_the_model_forbids(model):
    origin = Configuration(frozenset({"auth", "files"}))
    assert model.nearest(origin, ("auth", False)) is None


def test_a_parameter_follows_its_default(path):
    constrained = UVL + "\tdigest_daily => redis\n"
    with open(path, "w") as f:
        f.write(constrained)
    on = [{"node": "digest_daily", "feature": "digest", "default": True}]
    off = [{"node": "digest_daily", "feature": "digest", "default": False}]
    with_it = line_sampling.load(path, on)
    assert not with_it.allows([("digest", True), ("redis", False)])
    assert line_sampling.load(path, off).allows([("digest", True), ("redis", False)])


def test_a_model_without_configurations_says_so(tmp_path):
    file = tmp_path / "none.uvl"
    file.write_text(UVL + "\t!auth\n")
    with pytest.raises(click.ClickException, match="no valid configuration"):
        line_sampling.load(str(file))


def test_a_line_without_choices_has_one_configuration(tmp_path):
    file = tmp_path / "one.uvl"
    file.write_text(
        "features\n\tone\n\t\tmandatory\n"
        "\t\t\tauth {org 'splent-io', package 'splent_feature_auth'}\n"
    )
    sample = line_sampling.sample(line_sampling.load(str(file)))
    assert [c.features for c in sample.configurations] == [{"auth"}]
    assert sample.coverage == 1


NOISY = UVL.replace(
    "\t\t\tdigest {",
    "\t\t\textras\n\t\t\t\toptional\n\t\t\t\t\tcolour\n\t\t\t\t\tshape\n\t\t\tdigest {",
)


def test_the_products_are_counted_once_whatever_their_other_nodes(tmp_path):
    from splent_cli.commands.uvl.uvl_utils import flama_model

    file = tmp_path / "noisy.uvl"
    file.write_text(NOISY)
    model = line_sampling.load(str(file))
    assert flama_model(str(file)).configurations_number() > len(_all_valid())
    assert model.products() == len(_all_valid())
    assert line_sampling.sample(model).total == len(_all_valid())
    assert line_sampling.within(model, "digest").products() == sum(
        "digest" in c for c in _all_valid()
    )


def test_random_takes_every_product_as_often_as_any_other(tmp_path):
    """Chi-squared over the products, with nodes that are no feature in the
    model, which would favour some of them."""
    file = tmp_path / "noisy.uvl"
    file.write_text(NOISY)
    model = line_sampling.load(str(file))
    runs = 2000
    times = collections.Counter(
        line_sampling.sample(model, "random", 1, seed=seed).configurations[0].features
        for seed in range(runs)
    )
    valid = _all_valid()
    assert set(times) == valid
    expected = runs / len(valid)
    distance = sum((times[c] - expected) ** 2 / expected for c in valid)
    freedom = len(valid) - 1
    assert distance < freedom + 4 * (2 * freedom) ** 0.5


def test_random_leaves_the_shared_generator_as_it_was(model):
    random.seed(5)
    first = random.random()
    random.seed(5)
    line_sampling.sample(model, "random", 3, seed=9)
    assert random.random() == first


def test_random_of_a_part_of_the_line_stays_in_it(model):
    found = line_sampling.sample(model, "random", 500, including="digest")
    assert {c.features for c in found.configurations} == {
        c for c in _all_valid() if "digest" in c
    }
    assert found.total == len(found.configurations)


def test_a_parameter_at_its_default_leaves_out_what_it_forbids(path):
    with open(path, "w") as f:
        f.write(UVL + "\tdigest_daily => redis\n")
    on = [{"node": "digest_daily", "feature": "digest", "default": True}]
    model = line_sampling.load(path, on)
    found = line_sampling.sample(model, "random", 500)
    valid = {c for c in _all_valid() if "digest" not in c or "redis" in c}
    assert {c.features for c in found.configurations} == valid
    assert found.total == len(valid)


def test_the_diagram_goes_away_in_silence(path, capfd):
    """dd writes to the terminal when a BDD dies before its nodes, which would
    end up in the middle of --json."""
    import gc

    model = line_sampling.load(path)
    line_sampling.sample(model, "random", 3)
    line_sampling.sample(model, "random", 3, including="digest")
    del model
    gc.collect()
    assert "referenced" not in "".join(capfd.readouterr())
