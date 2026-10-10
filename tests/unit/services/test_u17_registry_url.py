"""Registry URL normalisation and the publish timeout (P12-24, P12-25, P12-26)."""

import pytest
import requests

from splent_cli.services import marketplace_api
from splent_cli.services.marketplace_api import MarketplaceClient, MarketplaceError
from splent_cli.services.marketplace_url import (
    REGISTRY_URL_ENV,
    InvalidRegistryURL,
    normalize_registry_url,
    resolve_registry,
)

BASE = "https://marketplace.splent.io"


# ── P12-24: a bad port is a clean rejection, not a traceback ─────────────


class TestBadPort:
    @pytest.mark.parametrize(
        "url",
        [
            "localhost:58l8",
            "http://localhost:99999",
            "https://marketplace.splent.io:-1",
            "http://[::1",
        ],
    )
    def test_bad_port_is_rejected_cleanly(self, url):
        with pytest.raises(InvalidRegistryURL):
            normalize_registry_url(url)

    def test_bad_port_from_the_environment_names_the_variable(self, monkeypatch):
        monkeypatch.setenv(REGISTRY_URL_ENV, "http://localhost:99999")
        with pytest.raises(InvalidRegistryURL) as exc:
            resolve_registry(None)
        assert REGISTRY_URL_ENV in str(exc.value)


# ── P12-25: a scheme-less IP literal is http ─────────────────────────────


class TestBareIp:
    @pytest.mark.parametrize(
        "url, expected",
        [
            ("192.168.1.20:5818", "http://192.168.1.20:5818"),
            ("10.0.0.5", "http://10.0.0.5"),
            ("[fe80::1]:5818", "http://[fe80::1]:5818"),
            ("[::1]", "http://[::1]"),
        ],
    )
    def test_bare_ip_infers_http(self, url, expected):
        assert normalize_registry_url(url) == expected

    def test_explicit_https_ip_is_kept(self):
        assert (
            normalize_registry_url("https://192.168.1.20:5818")
            == "https://192.168.1.20:5818"
        )

    def test_bare_public_domain_is_still_https(self):
        assert normalize_registry_url("marketplace.splent.io") == BASE

    @pytest.mark.parametrize("url", ["2001:db8::1", "http://2001:db8::1:5818"])
    def test_unbracketed_ipv6_asks_for_brackets(self, url):
        with pytest.raises(InvalidRegistryURL) as exc:
            normalize_registry_url(url)
        assert "brackets" in str(exc.value)
        assert "invalid port" not in str(exc.value)


# ── P12-26: a publish that timed out after sending is not "unreachable" ──


def _raise(exc):
    def _request(*a, **k):
        raise exc

    return _request


class TestPublishTimeout:
    def test_publish_read_timeout_is_not_reported_as_unreachable(self, monkeypatch):
        monkeypatch.setattr(
            marketplace_api.requests, "request", _raise(requests.ReadTimeout())
        )
        with pytest.raises(MarketplaceError) as exc:
            MarketplaceClient(BASE, token="tok").publish_spl(
                "demo_spl", b"features\n", "demo_spl.uvl"
            )
        err = exc.value
        assert err.code == marketplace_api.CODE_OUTCOME_UNKNOWN
        assert not err.unreachable
        assert "may have completed" in err.message
        # Sending the same bytes again is safe because the marketplace keys
        # every release on their sha256: it answers them with the DOI already
        # minted, or refuses while the first attempt is unresolved. So the
        # message can say so, and has to say why.
        assert "never mints a second one" in err.message

    def test_publish_connect_timeout_is_unreachable(self, monkeypatch):
        monkeypatch.setattr(
            marketplace_api.requests, "request", _raise(requests.ConnectTimeout())
        )
        with pytest.raises(MarketplaceError) as exc:
            MarketplaceClient(BASE, token="tok").publish_spl(
                "demo_spl", b"features\n", "demo_spl.uvl"
            )
        assert exc.value.code == marketplace_api.CODE_UNREACHABLE

    def test_read_timeout_on_a_read_stays_unreachable(self, monkeypatch):
        monkeypatch.setattr(
            marketplace_api.requests, "request", _raise(requests.ReadTimeout())
        )
        with pytest.raises(MarketplaceError) as exc:
            MarketplaceClient(BASE, token="tok").whoami()
        assert exc.value.code == marketplace_api.CODE_UNREACHABLE
