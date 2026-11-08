"""Releases, workflows and mirrors through the facade.

A repository is released on its own host with that host's token. A copy kept
somewhere else (a mirror) is pinned to its host without moving the repository
it shares a name with.
"""

import json
import urllib.error
import urllib.request

import pytest

from splent_cli.services import registry, remote


class _Response:
    def __init__(self, status=201, body=None):
        self.status = status
        self._body = json.dumps(body or {}).encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


@pytest.fixture
def requests(monkeypatch):
    """Every request sent, as ``(url, method, auth, body)``."""
    sent = []

    def fake_urlopen(request, timeout=None):
        body = json.loads(request.data.decode()) if request.data else None
        sent.append(
            (
                request.full_url,
                request.method,
                request.get_header("Authorization"),
                body,
            )
        )
        return _Response(201, {"html_url": "https://example/r/1"})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return sent


@pytest.fixture
def two_hosts(monkeypatch):
    """git.splent.io is the default forge, github.com is somewhere else."""
    monkeypatch.delenv("SPLENT_FORGE_HOST", raising=False)
    monkeypatch.setenv("SPLENT_FORGE_TOKEN", "forge-secret")
    monkeypatch.setenv("GITHUB_TOKEN", "github-secret")


# ---------------------------------------------------------------------------
# publish
# ---------------------------------------------------------------------------


def test_a_repository_on_github_is_released_with_the_github_token(two_hosts, requests):
    repository = remote.from_url("git@github.com:someorg/splent_feature_x.git")
    result = repository.publish("v1.0.0", notes="hi")

    assert result.created is True
    url, method, auth, _ = requests[0]
    assert url.startswith("https://api.github.com/repos/someorg/splent_feature_x/")
    assert method == "POST"
    assert auth == "token github-secret"


def test_a_repository_on_the_default_forge_is_released_with_its_own_token(
    two_hosts, requests
):
    repository = remote.lookup("splent-io/splent_feature_y")
    repository.publish("v1.0.0")

    url, _, auth, _ = requests[0]
    assert url.startswith("https://git.splent.io/api/v1/repos/splent-io/")
    assert "forge-secret" in auth
    assert "github-secret" not in auth


def test_publish_without_a_token_names_the_hosts_variable(monkeypatch, requests):
    monkeypatch.delenv("SPLENT_FORGE_HOST", raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", "github-secret")
    repository = remote.from_url("https://code.example.org/o/r")

    with pytest.raises(remote.RemoteError, match="SPLENT_TOKEN_code_example_org"):
        repository.publish("v1.0.0")
    assert requests == []


# ---------------------------------------------------------------------------
# with_token / credential
# ---------------------------------------------------------------------------


def test_the_credential_is_the_hosts_token_by_default(two_hosts):
    assert remote.lookup("splent-io/x").credential == "forge-secret"


def test_an_explicit_token_wins_and_is_not_shown(two_hosts):
    repository = remote.lookup("splent-io/x").with_token("override")
    assert repository.credential == "override"
    assert "override" not in repr(repository)


def test_an_empty_explicit_token_falls_back_to_the_hosts(two_hosts):
    assert remote.lookup("splent-io/x").with_token("").credential == "forge-secret"


def test_an_explicit_token_is_sent(two_hosts, requests):
    remote.lookup("splent-io/x").with_token("override").publish("v1.0.0")
    assert "override" in requests[0][2]


# ---------------------------------------------------------------------------
# at
# ---------------------------------------------------------------------------


def test_a_pinned_repository_talks_to_its_host(two_hosts, requests):
    mirror = remote.at("github.com", "splent-io", "x")
    assert mirror.host == "github.com"
    assert mirror.web_url == "https://github.com/splent-io/x"

    mirror.publish("v1.0.0")
    url, _, auth, _ = requests[0]
    assert url.startswith("https://api.github.com/repos/splent-io/x/")
    assert auth == "token github-secret"


def test_pinning_does_not_move_the_repository_it_shares_a_name_with(two_hosts):
    remote.at("github.com", "splent-io", "x")
    assert remote.lookup("splent-io/x").host == "git.splent.io"


# ---------------------------------------------------------------------------
# run_workflow
# ---------------------------------------------------------------------------


def test_run_workflow_posts_a_dispatch_with_the_ref(two_hosts, requests):
    repository = remote.from_url("git@github.com:org/index.git")
    assert repository.run_workflow("build.yml", ref="main") == 201

    url, method, auth, body = requests[0]
    assert url == (
        "https://api.github.com/repos/org/index/actions/workflows/build.yml/dispatches"
    )
    assert method == "POST"
    assert auth == "token github-secret"
    assert body == {"ref": "main"}


def test_run_workflow_without_a_token_sends_nothing(monkeypatch, requests):
    with pytest.raises(remote.RemoteError, match="GITHUB_TOKEN"):
        remote.lookup("org/index").run_workflow("build.yml")
    assert requests == []


def test_a_refused_workflow_is_a_remote_error_with_the_status(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")

    def refuse(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 403, "no", {}, None)

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    with pytest.raises(remote.RemoteError) as e:
        remote.lookup("org/index").run_workflow("build.yml")
    assert e.value.status == 403
    assert isinstance(e.value, registry.RegistryError)


def test_an_unreachable_host_is_a_remote_error_without_a_status(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")

    def down(request, timeout=None):
        raise urllib.error.URLError("down")

    monkeypatch.setattr(urllib.request, "urlopen", down)
    with pytest.raises(remote.RemoteError) as e:
        remote.lookup("org/index").run_workflow("build.yml")
    assert e.value.status is None


# ---------------------------------------------------------------------------
# batch_env
# ---------------------------------------------------------------------------


def test_batch_env_never_prompts():
    env = remote.batch_env()
    assert env.get("GIT_TERMINAL_PROMPT") == "0"
