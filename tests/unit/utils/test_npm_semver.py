"""npm's ranges, read in Python for product:validate's frontend phase (SD-01).

The CI job that validates a product installs Python alone, so the peers of
a feature are checked against the shell's version without npm. Each case
is what node-semver answers.
"""

import pytest

from splent_cli.utils.npm_semver import is_range, satisfies


@pytest.mark.parametrize(
    "version, range_, expected",
    [
        ("5.2.0", "^5.2.0", True),
        ("5.3.3", "^5.2.0", True),
        ("6.0.0", "^5.2.0", False),
        ("5.1.9", "^5.2.0", False),
        ("0.2.5", "^0.2.3", True),
        ("0.3.0", "^0.2.3", False),
        ("0.0.3", "^0.0.3", True),
        ("0.0.4", "^0.0.3", False),
        ("1.9.0", "^1.x", True),
        ("5.2.4", "~5.2.0", True),
        ("5.3.0", "~5.2.0", False),
        ("5.9.0", "~5", True),
        ("5.2.0", "5.2.0", True),
        ("5.2.1", "5.2.0", False),
        ("5.2.1", "=5.2", True),
        ("5.2.7", "5.2.x", True),
        ("5.3.0", "5.2.x", False),
        ("7.9.0", "*", True),
        ("7.9.0", "", True),
        ("5.2.0", ">=5.2.0 <6", True),
        ("6.0.0", ">=5.2.0 <6", False),
        ("5.2.0", ">5.1", True),
        ("5.1.9", ">5.1", False),
        ("5.2.0", "<=5.2", True),
        ("5.3.0", "<=5.2", False),
        ("5.2.0", "4.x || ^5.1.0", True),
        ("3.0.0", "4.x || ^5.1.0", False),
        ("5.2.0", "5.1 - 5.3", True),
        ("5.4.0", "5.1 - 5.3", False),
        ("5.3.9", "5.1.0 - 5.3", True),
        ("5.3.0-beta.1", "^5.2.0", False),
        ("5.3.0-beta.2", "^5.3.0-beta.1", True),
        ("5.3.0-alpha", "^5.3.0-beta.1", False),
    ],
)
def test_a_version_is_in_a_range_as_npm_says(version, range_, expected):
    assert satisfies(version, range_) is expected


def test_a_range_that_does_not_parse_is_not_one():
    assert is_range("^5.2.0")
    assert is_range(">= 1.2.3 < 2")
    assert not is_range("^five")
    assert not is_range("latest")


def test_a_version_that_does_not_parse_raises():
    with pytest.raises(ValueError):
        satisfies("5.2", "^5.2.0")
