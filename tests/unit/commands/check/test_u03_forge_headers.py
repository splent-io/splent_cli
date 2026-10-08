"""The forge token never follows a redirect, and check:forge fails cleanly.

urllib's redirect handler copies every header of a Request into the
redirected one, with no host comparison, so a forge answering 30x to another
host received the token there too. check:forge, check:contracts and the
registry now send it with add_unredirected_header, which urllib never
forwards.
"""

import io
import json
import urllib.error
import urllib.request
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.check.check_contracts import _exists_remotely
from splent_cli.commands.check.check_github import check_forge
from splent_cli.commands.check.check_pypi import check_pypi
from splent_cli.services import registry

TOKEN = "t0k3n" + "x" * 30 + "abcd"


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


@pytest.fixture
def forgejo(monkeypatch):
    monkeypatch.setenv("SPLENT_FORGE_HOST", "git.example.org")
    for var in ("GITHUB_USER", "GITHUB_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("SPLENT_FORGE_USER", "alice")
    monkeypatch.setenv("SPLENT_FORGE_TOKEN", TOKEN)


def _response(body: bytes, status: int = 200):
    resp = MagicMock()
    resp.read.return_value = body
    resp.status = status
    resp.headers.get = lambda key, default="?": default
    resp.__enter__ = lambda s: s
    resp.__exit__ = MagicMock(return_value=False)
    return resp


def _redirected(req: urllib.request.Request) -> urllib.request.Request:
    """The request urllib would send after a 302 to another host."""
    handler = urllib.request.HTTPRedirectHandler()
    new = handler.redirect_request(
        req, io.BytesIO(b""), 302, "Found", {}, "https://elsewhere.example/x"
    )
    assert new is not None
    return new


def _assert_token_stays_home(req: urllib.request.Request):
    assert req.get_header("Authorization") == f"token {TOKEN}"
    assert "Authorization" not in req.headers  # redirectable headers
    redirected = _redirected(req)
    assert redirected.get_header("Authorization") is None
    assert TOKEN not in json.dumps(dict(redirected.header_items()))


# ---------------------------------------------------------------------------
# P02-05: the token is never forwarded on a redirect
# ---------------------------------------------------------------------------


class TestTokenIsNotForwardedOnRedirect:
    def test_check_forge(self, runner, forgejo):
        seen = []

        def fake_urlopen(req, timeout=None):
            seen.append(req)
            return _response(json.dumps({"login": "alice"}).encode())

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            result = runner.invoke(check_forge, [])
        assert result.exit_code == 0, result.output
        _assert_token_stays_home(seen[0])

    def test_check_contracts_exists_remotely(self, forgejo):
        seen = []

        def fake_urlopen(req, timeout=None):
            seen.append(req)
            return _response(b"{}")

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            assert _exists_remotely("splent-io", "splent_feature_x") is True
        assert seen[0].full_url == (
            "https://git.example.org/api/v1/repos/splent-io/splent_feature_x"
        )
        _assert_token_stays_home(seen[0])

    def test_registry_request(self, forgejo):
        seen = []

        def fake_urlopen(req, timeout=None):
            seen.append(req)
            return _response(b'{"ok": true}')

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            assert registry.github_json("https://git.example.org/api/v1/x", TOKEN) == {
                "ok": True
            }
        _assert_token_stays_home(seen[0])

    def test_registry_create_release(self, forgejo):
        seen = []

        def fake_urlopen(req, timeout=None):
            seen.append(req)
            return _response(b'{"id": 1}', status=201)

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            registry.github_create_release(
                "splent-io", "r", tag="v1.0.0", name="v1.0.0", body="", token=TOKEN
            )
        _assert_token_stays_home(seen[0])


# ---------------------------------------------------------------------------
# P02-06: the shared mask in check:forge and check:pypi
# ---------------------------------------------------------------------------

ALPHABET = "Zq7Hunter2Hunt9xYwVb3Kp0LmNo4RsTu5Wv6XyAb1C"


def _shown(length: int) -> int:
    return 0 if length < 12 else min(4, length // 8)


@pytest.mark.parametrize("length", [1, 6, 8, 9, 12, 40])
def test_check_forge_never_echoes_a_short_token(runner, monkeypatch, length):
    token = ALPHABET[:length]
    monkeypatch.setenv("SPLENT_FORGE_HOST", "git.example.org")
    monkeypatch.setenv("SPLENT_FORGE_USER", "alice")
    monkeypatch.setenv("SPLENT_FORGE_TOKEN", token)
    err = urllib.error.HTTPError("url", 401, "Unauthorized", {}, None)
    with patch("urllib.request.urlopen", side_effect=err):
        result = runner.invoke(check_forge, [])
    assert token not in result.output
    assert token[: _shown(length) + 2] not in result.output
    if length < 12:
        assert "SPLENT_FORGE_TOKEN = ****\n" in result.output


@pytest.mark.parametrize("length", [1, 6, 8, 9, 12, 40])
def test_check_pypi_never_echoes_a_short_password(runner, monkeypatch, length):
    password = ALPHABET[:length]
    monkeypatch.setenv("TWINE_USERNAME", "myuser")
    monkeypatch.setenv("TWINE_PASSWORD", password)
    err = urllib.error.HTTPError("url", 403, "Forbidden", {}, None)
    with patch("urllib.request.urlopen", side_effect=err):
        result = runner.invoke(check_pypi, [])
    assert password not in result.output
    assert password[: _shown(length) + 2] not in result.output


# ---------------------------------------------------------------------------
# P02-17: an answer check:forge cannot read is a clean failure
# ---------------------------------------------------------------------------


class TestUnreadableAnswers:
    def _invoke(self, runner, **urlopen):
        with patch("urllib.request.urlopen", **urlopen):
            return runner.invoke(check_forge, [])

    def _assert_clean_failure(self, result):
        assert result.exit_code == 1
        assert result.exception is None or isinstance(result.exception, SystemExit)
        assert "Traceback" not in result.output
        assert "[✖]" in result.output
        assert "https://git.example.org/api/v1/user" in result.output

    def test_html_page(self, runner, forgejo):
        result = self._invoke(
            runner, return_value=_response(b"<html>login</html>", status=200)
        )
        self._assert_clean_failure(result)
        assert "not a JSON" in result.output

    def test_bytes_that_are_not_text(self, runner, forgejo):
        result = self._invoke(runner, return_value=_response(b"\xff\xfe\xfa"))
        self._assert_clean_failure(result)

    def test_a_json_list(self, runner, forgejo):
        result = self._invoke(runner, return_value=_response(b"[1, 2]"))
        self._assert_clean_failure(result)

    def test_read_timeout(self, runner, forgejo):
        resp = _response(b"")
        resp.read.side_effect = TimeoutError("timed out")
        result = self._invoke(runner, return_value=resp)
        self._assert_clean_failure(result)
        assert "timed out" in result.output

    def test_connection_reset(self, runner, forgejo):
        result = self._invoke(runner, side_effect=ConnectionResetError("reset"))
        self._assert_clean_failure(result)


# ---------------------------------------------------------------------------
# D04-19: check:pypi accepts what the release gate accepts, 200 and 400
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", [201, 202, 204])
def test_check_pypi_refuses_a_2xx_the_gate_refuses(runner, monkeypatch, status):
    monkeypatch.setenv("TWINE_USERNAME", "myuser")
    monkeypatch.setenv("TWINE_PASSWORD", "mypassword123")
    with patch("urllib.request.urlopen", return_value=_response(b"", status=status)):
        result = runner.invoke(check_pypi, [])
    assert result.exit_code == 1
    assert f"HTTP {status}" in result.output
    assert "PyPI credentials OK" not in result.output


def test_check_pypi_accepts_200(runner, monkeypatch):
    monkeypatch.setenv("TWINE_USERNAME", "myuser")
    monkeypatch.setenv("TWINE_PASSWORD", "mypassword123")
    with patch("urllib.request.urlopen", return_value=_response(b"", status=200)):
        result = runner.invoke(check_pypi, [])
    assert result.exit_code == 0, result.output
    assert "PyPI credentials OK" in result.output
