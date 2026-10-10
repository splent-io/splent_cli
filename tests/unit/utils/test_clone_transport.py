"""SPLENT_CLONE_TRANSPORT limits clones to one transport.

A CI runner or a server has no SSH key, and every clone there tried SSH
twice and waited for it to fail before going to HTTPS.
"""

import pytest

from splent_cli.utils import git_url


@pytest.mark.parametrize(
    "value, expected",
    [
        ("", ("ssh", "https")),
        ("https", ("https",)),
        ("SSH", ("ssh",)),
        ("ftp", ("ssh", "https")),
    ],
)
def test_the_transports(monkeypatch, value, expected):
    monkeypatch.setenv(git_url.CLONE_TRANSPORT_ENV, value)
    assert git_url.clone_transports() == expected


def test_https_only_leaves_no_ssh_candidate(monkeypatch):
    monkeypatch.setenv(git_url.CLONE_TRANSPORT_ENV, "https")
    transports = {
        t for _, _, t in git_url.candidate_urls("splent-io", "splent_feature_auth")
    }
    assert transports == {"https"}


def test_by_default_ssh_comes_first(monkeypatch):
    monkeypatch.delenv(git_url.CLONE_TRANSPORT_ENV, raising=False)
    candidates = git_url.candidate_urls("splent-io", "splent_feature_auth")
    assert candidates[0][2] == "ssh" and candidates[1][2] == "https"
