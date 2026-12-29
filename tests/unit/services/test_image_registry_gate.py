"""The release gate checks every registry the product image goes to.

A required registry that is not ready blocks the release before anything is
published. A mirror that is not ready is named in the hints and left out.
"""

import io
import json
import urllib.error
from unittest.mock import patch

import pytest

from splent_cli.services import image_registry, registry, release_gate


@pytest.fixture
def creds(monkeypatch):
    monkeypatch.setenv("SPLENT_FORGE_HOST", "git.splent.io")
    monkeypatch.setenv("SPLENT_FORGE_USER", "bot")
    monkeypatch.setenv("SPLENT_FORGE_TOKEN", "tok")
    monkeypatch.delenv("DOCKERHUB_USERNAME", raising=False)
    monkeypatch.delenv("DOCKERHUB_PASSWORD", raising=False)


def _targets(*mirrors):
    return image_registry.image_targets(
        "my_app", "1.2.3", "splent-io", ("forge",), tuple(mirrors)
    )


def _login(status=200, token="t"):
    return lambda host, u, p, scope=None, timeout=10: registry.RegistryLogin(
        status=status, token=token if status == 200 else ""
    )


class TestCheckImages:
    def test_a_ready_forge_registry(self, creds, monkeypatch):
        monkeypatch.setattr(registry, "registry_login", _login())
        monkeypatch.setattr(registry, "registry_tag_exists", lambda *a, **k: False)
        st = release_gate.check_images(_targets(), "1.2.3")
        assert st.ok is True
        assert st.already_published is False
        assert "git.splent.io/splent-io/my_app" in st.summary

    def test_a_version_already_pushed_is_reported(self, creds, monkeypatch):
        monkeypatch.setattr(registry, "registry_login", _login())
        monkeypatch.setattr(registry, "registry_tag_exists", lambda *a, **k: True)
        st = release_gate.check_images(_targets(), "1.2.3")
        assert st.ok is True
        assert st.already_published is True

    def test_rejected_credentials_block(self, creds, monkeypatch):
        monkeypatch.setattr(registry, "registry_login", _login(status=401))
        st = release_gate.check_images(_targets(), "1.2.3")
        assert st.ok is False
        assert "rejected the credentials" in st.summary
        assert any("SPLENT_FORGE_TOKEN" in h for h in st.hints)

    def test_missing_forge_credentials_block(self, creds, monkeypatch):
        monkeypatch.delenv("SPLENT_FORGE_TOKEN")
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        st = release_gate.check_images(_targets(), "1.2.3")
        assert st.ok is False
        assert "credentials are not set" in st.summary

    def test_a_mirror_without_credentials_is_named_and_does_not_block(
        self, creds, monkeypatch
    ):
        monkeypatch.setattr(registry, "registry_login", _login())
        monkeypatch.setattr(registry, "registry_tag_exists", lambda *a, **k: False)
        st = release_gate.check_images(_targets("dockerhub"), "1.2.3")
        assert st.ok is True
        assert any("Docker Hub mirror is left out" in h for h in st.hints)

    def test_no_registry_at_all_blocks(self):
        st = release_gate.check_images([], "1.2.3")
        assert st.ok is False


class _Resp(io.BytesIO):
    def __init__(self, body=b"", status=200):
        super().__init__(body)
        self.status = status

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestRegistryHttp:
    def test_login_exchanges_basic_credentials_for_a_token(self):
        seen = {}

        def fake(req, timeout=10):
            seen["url"] = req.full_url
            seen["auth"] = req.headers.get("Authorization")
            return _Resp(json.dumps({"token": "abc"}).encode())

        with patch("urllib.request.urlopen", fake):
            login = registry.registry_login(
                "git.splent.io", "bot", "tok", scope="repository:o/p:pull,push"
            )
        assert login.ok and login.token == "abc"
        assert seen["url"].startswith("https://git.splent.io/v2/token?")
        assert "scope=repository:o/p:pull,push" in seen["url"]
        assert seen["auth"].startswith("Basic ")

    @pytest.mark.parametrize(
        ("host", "realm", "service"),
        [
            ("ghcr.io", "https://ghcr.io/token", "ghcr.io"),
            (
                "registry.gitlab.com",
                "https://gitlab.com/jwt/auth",
                "container_registry",
            ),
        ],
    )
    def test_login_asks_the_registry_where(self, host, realm, service):
        asked = []

        def fake(req, timeout=10):
            asked.append(req)
            if req.full_url.endswith("/v2/"):
                raise urllib.error.HTTPError(
                    req.full_url,
                    401,
                    "no",
                    {"WWW-Authenticate": f'Bearer realm="{realm}",service="{service}"'},
                    io.BytesIO(b""),
                )
            return _Resp(json.dumps({"token": "abc"}).encode())

        with patch("urllib.request.urlopen", fake):
            login = registry.registry_login(host, "alice", "tok")

        assert login.ok
        assert asked[0].headers.get("Authorization") is None
        assert asked[1].full_url == f"{realm}?service={service}"

    def test_login_never_sends_the_credentials_in_the_clear(self):
        asked = []

        def fake(req, timeout=10):
            asked.append(req.full_url)
            if req.full_url.endswith("/v2/"):
                raise urllib.error.HTTPError(
                    req.full_url,
                    401,
                    "no",
                    {"WWW-Authenticate": 'Bearer realm="http://h/token"'},
                    io.BytesIO(b""),
                )
            return _Resp(b'{"token": "abc"}')

        with patch("urllib.request.urlopen", fake):
            registry.registry_login("h", "alice", "tok")

        assert asked[1].startswith("https://h/v2/token?")

    def test_login_reports_a_refusal(self):
        def fake(req, timeout=10):
            raise urllib.error.HTTPError(req.full_url, 401, "no", {}, io.BytesIO(b""))

        with patch("urllib.request.urlopen", fake):
            login = registry.registry_login("git.splent.io", "bot", "bad")
        assert login.status == 401 and not login.ok

    def test_a_missing_tag_is_false_and_an_error_is_raised(self):
        def missing(req, timeout=10):
            raise urllib.error.HTTPError(req.full_url, 404, "no", {}, io.BytesIO(b""))

        with patch("urllib.request.urlopen", missing):
            assert registry.registry_tag_exists("h", "o/p", "1.0.0", "t") is False

        def broken(req, timeout=10):
            raise urllib.error.HTTPError(req.full_url, 500, "no", {}, io.BytesIO(b""))

        with (
            patch("urllib.request.urlopen", broken),
            pytest.raises(registry.RegistryError),
        ):
            registry.registry_tag_exists("h", "o/p", "1.0.0", "t")
