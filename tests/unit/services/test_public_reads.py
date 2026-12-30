"""A public repository is read whatever token there is.

A forge puts in every CI job a token of that job's repository alone, and with
it the other repositories of the organization answer 404: the CI of a feature
found no release of what it needs, and feature:upgrade in the CI of a product
nothing newer than its pins.
"""

import io
import json
import urllib.error

import pytest

from splent_cli.services import registry, remote


@pytest.fixture
def forge(monkeypatch):
    monkeypatch.setenv("SPLENT_FORGE_HOST", "git.splent.io")
    monkeypatch.setenv("SPLENT_FORGE_TOKEN", "of-another-repository")
    asked = []
    repositories = {"public": [{"name": "v1.0.0"}, {"name": "v1.1.0"}]}

    def urlopen(req, timeout=None):
        token = req.get_header("Authorization") or req.unredirected_hdrs.get(
            "Authorization"
        )
        asked.append(bool(token))
        name = req.full_url.split("/repos/splent-io/")[1].split("/")[0]
        if token or name not in repositories:
            raise urllib.error.HTTPError(req.full_url, 404, "no", {}, None)
        return io.BytesIO(json.dumps(repositories[name]).encode())

    monkeypatch.setattr(registry.urllib.request, "urlopen", urlopen)
    return asked


def test_what_the_token_cannot_see_is_asked_for_without_it(forge):
    assert remote.lookup("splent-io", "public").versions() == ["v1.1.0", "v1.0.0"]
    assert forge == [True, False]


def test_what_does_not_exist_still_does_not(forge):
    with pytest.raises(remote.RemoteError) as exc:
        remote.lookup("splent-io", "missing").versions(quiet=False)
    assert exc.value.status == 404
    assert forge == [True, False]


def test_without_a_token_it_is_asked_once(forge, monkeypatch):
    monkeypatch.delenv("SPLENT_FORGE_TOKEN")
    assert remote.lookup("splent-io", "missing").versions() == []
    assert forge == [False]
