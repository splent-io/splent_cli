"""
Publishing asks the marketplace index to rebuild itself.

The index lives in its own repository and used to hear about a release only
on its next scheduled run, hours later, so the only way to see something in
production sooner was to press the button by hand. Asking is best effort on
purpose: by the time it runs, the release is done and a tag and a PyPI
upload cannot be taken back, so nothing here may turn a finished release
into a failed command.
"""

import urllib.error
import urllib.request

import pytest

from splent_cli.services import index_refresh


class _Response:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_it_posts_to_the_workflow_dispatch_endpoint(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    seen = {}

    def fake_urlopen(request, timeout=None):
        seen["url"] = request.full_url
        seen["method"] = request.method
        seen["auth"] = request.get_header("Authorization")
        return _Response(204)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    assert index_refresh.request_rebuild(quiet=True) is True
    assert seen["url"].endswith("/actions/workflows/build-index.yml/dispatches")
    assert seen["method"] == "POST"
    assert seen["auth"] == "token t"
    assert seen["url"].startswith("https://api.github.com/repos/splent-io/")


def test_without_a_token_it_does_nothing_and_says_so(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    called = []
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda *a, **k: called.append(1),
    )
    assert index_refresh.request_rebuild(quiet=True) is False
    assert not called, "no token means no request at all"


@pytest.mark.parametrize("code", [403, 404, 500])
def test_a_refusal_never_raises(monkeypatch, code):
    """The release already happened; this cannot be what fails the command."""
    monkeypatch.setenv("GITHUB_TOKEN", "t")

    def fake_urlopen(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, code, "no", {}, None)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert index_refresh.request_rebuild(quiet=True) is False


def test_a_network_failure_never_raises(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")

    def fake_urlopen(request, timeout=None):
        raise OSError("offline")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert index_refresh.request_rebuild(quiet=True) is False


def test_the_target_repository_can_be_pointed_elsewhere(monkeypatch):
    """A private org runs its own index, so the target is configurable."""
    monkeypatch.setattr(index_refresh, "INDEX_REPO", "acme/their_index")
    assert index_refresh._repository().path == "acme/their_index"


def test_an_index_on_another_host_uses_that_hosts_token(monkeypatch):
    """The index repository's own host decides the endpoint and the token."""
    monkeypatch.setenv("GITHUB_TOKEN", "github-token")
    monkeypatch.setenv("SPLENT_TOKEN_git_example_org", "example-token")
    monkeypatch.setattr(index_refresh, "INDEX_REPO", "git.example.org/acme/idx")
    seen = {}

    def fake_urlopen(request, timeout=None):
        seen["url"] = request.full_url
        seen["auth"] = request.get_header("Authorization")
        return _Response(204)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert index_refresh.request_rebuild(quiet=True) is True
    assert seen["url"].startswith("https://git.example.org/api/v1/repos/acme/idx/")
    assert seen["auth"] == "token example-token"


class TestOnTheDefaultForge:
    """git.splent.io is the default forge, so its token is the one asked for.

    1.23.0 still defaulted to github.com, and spl:publish told a user with no
    token "no GITHUB_TOKEN, so the marketplace index was not asked to rebuild".
    """

    @pytest.fixture(autouse=True)
    def _default_forge(self, monkeypatch):
        monkeypatch.delenv("SPLENT_FORGE_HOST", raising=False)
        monkeypatch.delenv("SPLENT_FORGE_TOKEN", raising=False)
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    def test_without_a_token_it_names_the_forge_token(self, monkeypatch, capsys):
        monkeypatch.setattr(
            urllib.request,
            "urlopen",
            lambda *a, **k: pytest.fail("no token means no request"),
        )
        assert index_refresh.request_rebuild() is False
        out = capsys.readouterr().out
        assert "no SPLENT_FORGE_TOKEN" in out
        assert "GITHUB" not in out.upper()

    @pytest.mark.parametrize("var", ["SPLENT_FORGE_TOKEN", "GITHUB_TOKEN"])
    def test_the_forge_token_is_used_and_github_token_is_a_fallback(
        self, monkeypatch, var
    ):
        monkeypatch.setenv(var, "t")
        seen = {}

        def fake_urlopen(request, timeout=None):
            seen["url"] = request.full_url
            seen["auth"] = request.get_header("Authorization")
            return _Response(204)

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
        assert index_refresh.request_rebuild(quiet=True) is True
        assert seen["url"].startswith("https://git.splent.io/api/v1/repos/")
        assert seen["auth"] == "token t"
