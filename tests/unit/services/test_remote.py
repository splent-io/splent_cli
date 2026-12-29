"""The one way commands reach where features live.

``remote.lookup`` answers for any host the way ``modfetch.Lookup`` does in
Go: the caller asks a repository for versions, files or releases and never
learns which API was spoken or which variable held the token.
"""

import json
import pytest

from splent_cli.services import registry, remote
from splent_cli.utils import forge


MIXED = """
[tool.splent]
features = [
  "splent-io/splent_feature_auth@v1.2.0",
  "github.com/drorg/splent_feature_notes@v0.2.0",
  "gitlab.com/acme/splent_feature_billing@v1.0.0",
]
"""


@pytest.fixture
def product(tmp_path, monkeypatch):
    path = tmp_path / "pyproject.toml"
    path.write_text(MIXED)
    monkeypatch.setattr(forge, "_product_pyproject", lambda: str(path))
    monkeypatch.delenv("SPLENT_FORGE_HOST", raising=False)
    return path


# ---------------------------------------------------------------------------
# lookup
# ---------------------------------------------------------------------------


def test_lookup_reads_every_spelling(product):
    assert remote.lookup("github.com/drorg/splent_feature_notes@v0.2.0").path == (
        "drorg/splent_feature_notes"
    )
    assert remote.lookup("splent_feature_auth").path == "splent-io/splent_feature_auth"
    assert remote.lookup("acme", "splent_feature_billing").host == "gitlab.com"


def test_lookup_remembers_a_host_it_was_given(monkeypatch):
    monkeypatch.setattr(forge, "_product_pyproject", lambda: None)
    remote.lookup("gitlab.com/new/splent_feature_x@v1.0.0")
    assert remote.lookup("new", "splent_feature_x").host == "gitlab.com"


def test_repository_identity(product):
    repo = remote.lookup("drorg", "splent_feature_notes")
    assert repo.source == "github.com/drorg/splent_feature_notes"
    assert repo.web_url == "https://github.com/drorg/splent_feature_notes"
    assert repo.clone_urls()[0] == "git@github.com:drorg/splent_feature_notes.git"
    assert repo.account.name == "GitHub"


def test_a_bad_reference_raises_bad_reference():
    with pytest.raises(remote.BadReference):
        remote.lookup("notahost/a/b")


def test_from_url_notes_the_host(monkeypatch):
    monkeypatch.setattr(forge, "_product_pyproject", lambda: None)
    repo = remote.from_url("git@gitlab.com:acme/splent_feature_y.git")
    assert repo.path == "acme/splent_feature_y"
    assert repo.host == "gitlab.com"
    assert remote.from_url("not a url") is None


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------


def test_each_account_names_its_own_variable(product, monkeypatch):
    monkeypatch.setenv("SPLENT_TOKEN_gitlab_com", "gl")
    gitlab = remote.account("acme/splent_feature_billing")
    assert gitlab.token == "gl"
    assert gitlab.hint() == ""
    assert gitlab.write_scope == "api"
    assert gitlab.registry_host == "registry.gitlab.com"
    github = remote.account("drorg", "splent_feature_notes")
    assert github.token is None
    assert github.hint("release").startswith(f"Set {github.token_var} to release")
    assert github.registry_host == "ghcr.io"


def test_a_gitlab_of_ones_own_keeps_its_images_beside_it(monkeypatch):
    monkeypatch.setattr(forge, "_product_pyproject", lambda: None)
    assert (
        remote.account_for_host("gitlab.lab.example").registry_host
        == "registry.gitlab.lab.example"
    )
    said = forge.parse_forges_table(
        {"git.lab.example": {"kind": "gitlab", "registry": "git.lab.example:5050"}}
    )
    assert said["git.lab.example"].registry == "git.lab.example:5050"


def test_the_default_account(product):
    acct = remote.account()
    assert acct.host == "git.splent.io"
    assert acct.is_default
    assert acct.write_scope == "write:repository"


def test_accounts_lists_every_host_once(product):
    hosts = [a.host for a in remote.accounts()]
    assert sorted(hosts) == sorted(set(hosts))
    assert {"git.splent.io", "github.com", "gitlab.com"} <= set(hosts)


# ---------------------------------------------------------------------------
# Repositories delegate to registry with the right token
# ---------------------------------------------------------------------------


@pytest.fixture
def calls(monkeypatch):
    seen = []

    def record(name, result):
        def fake(*args, **kwargs):
            seen.append((name, args, kwargs))
            return result

        monkeypatch.setattr(registry, name, fake)

    record("list_tags", ["v1.0.0", "v0.9.0"])
    record("latest_semver_tag", "v1.0.0")
    record("fetch_file", "[project]\n")
    record("fetch_repo", {"html_url": "x", "permissions": {"push": True}})
    return seen


def test_repository_sends_its_own_token(product, monkeypatch, calls):
    monkeypatch.setenv("GITHUB_TOKEN", "gh")
    repo = remote.lookup("drorg", "splent_feature_notes")
    repo.tags()
    repo.read_file("pyproject.toml", "v1.0.0")
    assert calls[0][1] == ("drorg", "splent_feature_notes", "gh")
    assert calls[1][2] == {"ref": "v1.0.0", "token": "gh"}


def test_anonymous_requests_send_no_token(product, monkeypatch, calls):
    monkeypatch.setenv("GITHUB_TOKEN", "gh")
    remote.lookup("drorg", "splent_feature_notes").latest(anonymous=True)
    assert calls[0][1][2] == ""


def test_can_push_reads_the_permissions(product, monkeypatch, calls):
    repo = remote.lookup("drorg", "splent_feature_notes")
    assert repo.can_push() is None  # no token, nothing to ask
    monkeypatch.setenv("GITHUB_TOKEN", "gh")
    assert repo.can_push() is True


# ---------------------------------------------------------------------------
# Errors carry their remedy
# ---------------------------------------------------------------------------


def test_a_rate_limit_without_token_says_which_variable(product, monkeypatch):
    def limited(*a, **k):
        raise registry.RegistryError("rate limited", status=403, rate_limited=True)

    monkeypatch.setattr(registry, "list_tags", limited)
    repo = remote.lookup("drorg", "splent_feature_notes")
    with pytest.raises(remote.RemoteError) as exc:
        repo.tags()
    assert repo.account.token_var in str(exc.value)
    assert exc.value.rate_limited
    assert isinstance(exc.value, registry.RegistryError)


def test_a_refused_token_names_the_scope(product, monkeypatch):
    monkeypatch.setenv("SPLENT_TOKEN_gitlab_com", "gl")

    def refused(*a, **k):
        raise registry.RegistryError("forbidden", status=403)

    monkeypatch.setattr(registry, "fetch_repo", refused)
    with pytest.raises(remote.RemoteError, match="api scope"):
        remote.lookup("acme", "splent_feature_billing").info()


def test_publish_without_token_says_what_to_set(product):
    repo = remote.lookup("drorg", "splent_feature_notes")
    with pytest.raises(remote.RemoteError, match=repo.account.token_var):
        repo.publish("v1.0.0")


def test_fork_lands_in_the_token_account(product, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "gh")
    monkeypatch.setattr(
        registry, "create_fork", lambda *a, **k: {"owner": {"login": "me"}}
    )
    fork = remote.lookup("drorg", "splent_feature_notes").fork()
    assert (fork.path, fork.host) == ("me/splent_feature_notes", "github.com")


@pytest.mark.parametrize(
    ("ref", "field"),
    [
        ("github.com/drorg/splent_feature_notes", "organization"),
        ("gitlab.com/acme/splent_feature_billing", "namespace_path"),
        ("git.splent.io/splent-io/splent_feature_public", "organization"),
    ],
)
def test_every_host_forks_into_an_organization(product, monkeypatch, ref, field):
    sent = {}

    def urlopen(req, **_):
        sent.update(json.loads(req.data))
        raise registry.urllib.error.URLError("stop here")

    monkeypatch.setattr(registry.urllib.request, "urlopen", urlopen)
    repo = remote.lookup(ref)
    with pytest.raises(registry.RegistryError):
        registry.create_fork(repo.namespace, repo.name, "tok", into="my-team")
    assert sent[field] == "my-team"


# ---------------------------------------------------------------------------
# Processes
# ---------------------------------------------------------------------------


def test_git_env_and_redact_cover_every_host(product, monkeypatch):
    monkeypatch.setenv("SPLENT_FORGE_TOKEN", "s1")
    monkeypatch.setenv("SPLENT_TOKEN_gitlab_com", "s2")
    env = remote.git_env({})
    assert int(env["GIT_CONFIG_COUNT"]) >= 2
    assert remote.redact("s1 s2") == "*** ***"


class TestRemoteErrorText:
    def test_message_and_hint_read_as_two_sentences(self):
        e = remote.RemoteError("it cannot see it", hint="Set X to read it.")
        assert str(e) == "it cannot see it. Set X to read it."

    def test_a_message_that_ends_a_sentence_keeps_its_stop(self):
        e = remote.RemoteError("Not found.", hint="Set X.")
        assert str(e) == "Not found. Set X."

    def test_without_a_hint_the_message_is_unchanged(self):
        assert str(remote.RemoteError("it failed")) == "it failed"
