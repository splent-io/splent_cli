"""The licence gate of a feature's frontend bundle (SD-01, D8).

The core and the catalog are LGPL-3.0-or-later and the UVL layer
GPL-3.0-or-later, so what a bundle may ship depends on the feature's own
licence, and an unknown licence stops the release unless an exception with
an expiry lets it through.
"""

import datetime

import pytest

from splent_cli.utils.frontend_licenses import (
    AGPL,
    ALLOWED,
    BLOCKED,
    GPL,
    LGPL,
    REVIEW,
    canonical,
    check,
    policy_of,
    verdict,
)

TODAY = datetime.date(2026, 10, 25)


@pytest.mark.parametrize(
    "license_, policy",
    [
        ("LGPL-3.0-or-later", LGPL),
        ("GPL-3.0-or-later", GPL),
        ("AGPL-3.0-or-later", AGPL),
        ("MIT", LGPL),
        (None, LGPL),
    ],
)
def test_the_feature_licence_picks_the_column(license_, policy):
    assert policy_of(license_) == policy


def test_spdx_spellings_npm_still_carries_are_understood():
    assert canonical("GPL-3.0+") == "GPL-3.0-or-later"
    assert canonical("GPL-3.0") == "GPL-3.0-only"
    assert canonical("mit") == "MIT"
    assert canonical("WTFPL") is None


@pytest.mark.parametrize(
    "expression, policy, expected",
    [
        ("MIT", LGPL, ALLOWED),
        ("Apache-2.0", LGPL, ALLOWED),
        ("MPL-2.0", LGPL, ALLOWED),
        ("GPL-3.0-or-later", LGPL, BLOCKED),
        ("GPL-3.0-or-later", GPL, ALLOWED),
        ("GPL-2.0-only", GPL, BLOCKED),
        ("AGPL-3.0-only", LGPL, BLOCKED),
        ("AGPL-3.0-only", GPL, REVIEW),
        ("AGPL-3.0-only", AGPL, ALLOWED),
        ("OFL-1.1", LGPL, REVIEW),
        # A LaTeX package a feature hands out beside its code.
        ("LPPL-1.3c", GPL, REVIEW),
        # jszip: one of the options is enough.
        ("(MIT OR GPL-3.0-or-later)", LGPL, ALLOWED),
        # Both have to be: the worst of them.
        ("MIT AND GPL-3.0-or-later", LGPL, BLOCKED),
        ("GPL-2.0-or-later WITH Classpath-exception-2.0", GPL, ALLOWED),
        ("UNLICENSED", LGPL, BLOCKED),
        ("SEE LICENSE IN license.md", LGPL, BLOCKED),
        (None, LGPL, BLOCKED),
        ("(MIT OR", LGPL, BLOCKED),
    ],
)
def test_a_package_licence_gets_a_verdict(expression, policy, expected):
    assert verdict(expression, policy) == expected


def _third_party(*packages, vendored=()):
    return {
        "packages": [
            {"name": n, "version": v, "license": lic, "origin": "feature"}
            for n, v, lic in packages
        ],
        "vendored": list(vendored),
    }


def test_permissive_packages_pass_and_are_counted():
    report = check(
        _third_party(("chart.js", "4.5.1", "MIT"), ("webpack", "5.0.0", "MIT")),
        "LGPL-3.0-or-later",
        today=TODAY,
    )
    assert report.problems == [] and report.warnings == []
    assert report.licenses == {"MIT": 2} and report.checked == 2


def test_a_gpl_package_stops_an_lgpl_feature_and_not_a_gpl_one():
    third = _third_party(("tinymce", "8.9.1", "GPL-2.0-or-later"))
    lgpl = check(third, "LGPL-3.0-or-later", today=TODAY)
    assert lgpl.problems and "tinymce 8.9.1" in lgpl.problems[0]
    assert check(third, "GPL-3.0-or-later", today=TODAY).problems == []


def test_a_package_without_a_licence_stops_the_release():
    report = check(_third_party(("uvl-parser", "0.5.0", None)), "LGPL-3.0-or-later")
    assert "without a licence" in report.problems[0]


def test_an_exception_with_a_reason_and_an_expiry_lets_it_through():
    exceptions = [{"package": "tinymce", "reason": "D21", "expires": "2026-12-31"}]
    report = check(
        _third_party(("tinymce", "8.9.1", "GPL-2.0-or-later")),
        "LGPL-3.0-or-later",
        exceptions,
        today=TODAY,
    )
    assert report.problems == []
    assert "until 2026-12-31" in report.warnings[0]


def test_an_exception_close_to_its_expiry_says_so():
    exceptions = [{"package": "tinymce", "reason": "D21", "expires": "2026-11-01"}]
    report = check(
        _third_party(("tinymce", "8.9.1", "GPL-2.0-or-later")),
        "LGPL-3.0-or-later",
        exceptions,
        today=TODAY,
    )
    assert "in 7 day(s)" in report.warnings[0]


@pytest.mark.parametrize(
    "exception, why",
    [
        ({"package": "tinymce", "reason": "D21", "expires": "2026-01-01"}, "expired"),
        ({"package": "tinymce", "reason": "D21"}, "no expiry"),
        ({"package": "tinymce", "expires": "2027-01-01"}, "no reason"),
    ],
)
def test_an_exception_that_cannot_hold_lets_nothing_through(exception, why):
    report = check(
        _third_party(("tinymce", "8.9.1", "GPL-2.0-or-later")),
        "LGPL-3.0-or-later",
        [exception],
        today=TODAY,
    )
    assert report.problems and why in report.problems[0]


def test_a_review_licence_ships_with_a_warning():
    report = check(
        _third_party(("@fontsource/inter", "5.0.0", "OFL-1.1")), "LGPL-3.0-or-later"
    )
    assert report.problems == [] and "needs a review" in report.warnings[0]


def test_what_the_feature_vendors_outside_npm_is_gated_too():
    report = check(
        _third_party(vendored=[{"name": "fm_generator", "version": "0.0.2"}]),
        "LGPL-3.0-or-later",
    )
    assert "fm_generator 0.0.2 (vendored)" in report.problems[0]
