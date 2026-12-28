"""What a uniform sample says of the whole line, against exact counts."""

from math import comb

import pytest

from splent_cli.services import line_statistics as stats


def _chance(total, bad, size, failed):
    """Exactly FAILED bad ones in the sample, counted."""
    return comb(bad, failed) * comb(total - bad, size - failed) / comb(total, size)


@pytest.mark.parametrize("share, size", [(0.25, 11), (0.05, 59), (0.01, 299)])
def test_in_a_huge_line_the_known_sizes(share, size):
    assert stats.size_to_find(73_096_888_320, share, 0.95) == size


@pytest.mark.parametrize("total", [1, 2, 7, 30, 61])
@pytest.mark.parametrize("share", [0.01, 0.05, 0.3, 1])
@pytest.mark.parametrize("confidence", [0.5, 0.95, 0.999])
def test_the_size_is_the_smallest_that_finds_it(total, share, confidence):
    size = stats.size_to_find(total, share, confidence)
    bad = max(1, -(-round(share * 100) * total // 100))
    assert _chance(total, bad, size, 0) <= 1 - confidence + 1e-12
    assert size == 1 or _chance(total, bad, size - 1, 0) > 1 - confidence - 1e-12


def test_a_small_line_needs_fewer():
    assert stats.size_to_find(432, 0.05, 0.95) < 59


@pytest.mark.parametrize("total, size", [(24, 6), (40, 15), (9, 9)])
def test_the_margin_holds_the_truth_as_often_as_it_says(total, size):
    for bad in range(total + 1):
        held = 0.0
        for failed in range(max(0, size - total + bad), min(size, bad) + 1):
            low, high = stats.failing_products(total, size, failed, 0.95)
            assert failed <= low <= high <= total - (size - failed)
            if low <= bad <= high:
                held += _chance(total, bad, size, failed)
        # Without failures, or with nothing else, all the doubt is on one side.
        assert held >= 0.925


def test_with_every_product_tested_there_is_no_margin():
    assert stats.failing_products(20, 20, 3, 0.95) == (3, 3)


def test_without_failures_the_margin_starts_at_none():
    low, high = stats.failing_products(10**10, 59, 0, 0.95)
    assert low == 0
    assert 0.049 < high / 10**10 < 0.05


def test_failures_and_passes_are_the_two_sides_of_one_margin():
    low, high = stats.failing_products(500, 40, 7, 0.9)
    assert stats.failing_products(500, 40, 33, 0.9) == (500 - high, 500 - low)
