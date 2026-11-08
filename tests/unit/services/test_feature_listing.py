"""A release lists a third-party feature in the marketplace."""

import subprocess

import pytest

from splent_cli.services import credentials, feature_listing, marketplace_api


MARKETPLACE = "https://marketplace.example"


def _checkout(tmp_path, url):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    if url:
        subprocess.run(
            ["git", "-C", str(tmp_path), "remote", "add", "origin", url], check=True
        )
    return str(tmp_path)


class _Cred:
    token = "tok"
    from_environment = False


@pytest.fixture
def wired(monkeypatch):
    monkeypatch.setenv("SPLENT_MARKETPLACE_URL", MARKETPLACE)
    calls = []

    def _list(self, repository):
        calls.append((self.base_url, self.token, repository))
        return {"repository": repository}

    monkeypatch.setattr(marketplace_api.MarketplaceClient, "list_feature", _list)
    monkeypatch.setattr(credentials, "resolve", lambda url: _Cred())
    return calls


def test_a_third_party_release_is_listed(tmp_path, wired, capsys):
    path = _checkout(tmp_path, "git@github.com:acme/splent_feature_notes.git")
    assert feature_listing.list_released_feature(path) is True
    assert wired == [(MARKETPLACE, "tok", "github.com/acme/splent_feature_notes")]
    assert "listed in https://marketplace.example" in capsys.readouterr().out


def test_an_official_feature_is_not_listed(tmp_path, wired, monkeypatch):
    from splent_cli.utils import forge

    monkeypatch.setattr(forge, "_product_pyproject", lambda: None)
    monkeypatch.delenv("SPLENT_FORGE_HOST", raising=False)
    path = _checkout(
        tmp_path, "ssh://git@git.splent.io:2223/splent-io/splent_feature_auth.git"
    )
    assert feature_listing.list_released_feature(path) is False
    assert wired == []


def test_a_checkout_without_origin_is_not_listed(tmp_path, wired):
    assert feature_listing.list_released_feature(_checkout(tmp_path, None)) is False
    assert wired == []


def test_without_login_it_says_how_to_list(tmp_path, wired, monkeypatch, capsys):
    monkeypatch.setattr(credentials, "resolve", lambda url: None)
    path = _checkout(tmp_path, "https://github.com/acme/splent_feature_notes.git")
    assert feature_listing.list_released_feature(path) is False
    assert wired == []
    out = capsys.readouterr().out
    assert "not logged in" in out and "splent login" in out


def test_a_marketplace_without_listings_stays_quiet(
    tmp_path, wired, monkeypatch, capsys
):
    def _missing(self, repository):
        raise marketplace_api.MarketplaceError(
            "Not found.", status=404, code=marketplace_api.CODE_NOT_FOUND
        )

    monkeypatch.setattr(marketplace_api.MarketplaceClient, "list_feature", _missing)
    path = _checkout(tmp_path, "https://github.com/acme/splent_feature_notes.git")
    assert feature_listing.list_released_feature(path) is False
    assert capsys.readouterr().out == ""


def test_a_refusal_is_a_warning_not_a_failure(tmp_path, wired, monkeypatch, capsys):
    def _refused(self, repository):
        raise marketplace_api.MarketplaceError(
            "Forbidden.",
            status=403,
            code=marketplace_api.CODE_FORBIDDEN,
            server_message="This repository was withdrawn from the marketplace.",
        )

    monkeypatch.setattr(marketplace_api.MarketplaceClient, "list_feature", _refused)
    path = _checkout(tmp_path, "https://github.com/acme/splent_feature_notes.git")
    assert feature_listing.list_released_feature(path) is False
    assert "withdrawn" in capsys.readouterr().out


def test_an_unexpected_error_never_fails_the_release(tmp_path, wired, monkeypatch):
    def _boom(url):
        raise RuntimeError("keyring exploded")

    monkeypatch.setattr(credentials, "resolve", _boom)
    path = _checkout(tmp_path, "https://github.com/acme/splent_feature_notes.git")
    assert feature_listing.list_released_feature(path) is False
