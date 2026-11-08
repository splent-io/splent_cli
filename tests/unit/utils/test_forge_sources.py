"""Features from several forges in one product.

A feature reference may name its host, as a Go module path or a Terraform
module address does: ``github.com/acme/splent_feature_x@v1.0.0``. A short
reference (``ns/repo@v``, ``repo@v``) keeps meaning the default forge. These
tests pin that contract: where each feature is fetched from, which API shape
is used for it, and that each host only ever receives its own token.
"""

import base64
import json
import subprocess

import pytest

from splent_cli.services import registry
from splent_cli.utils import forge, git_url


MIXED = """
[tool.splent]
features = [
  "splent-io/splent_feature_auth@v1.2.0",
  "github.com/drorg/splent_feature_notes@v0.2.0",
  "gitlab.com/acme/splent_feature_billing@v1.0.0",
  "git.lab.example/lab/splent_feature_wiki",
]
features_dev = ["github.com/drorg/splent_feature_debug@v0.1.0"]

[tool.splent.forges."git.lab.example"]
kind = "gitea"
ssh_port = 2222
"""


@pytest.fixture
def product(tmp_path, monkeypatch):
    """An active product whose pyproject is MIXED (or what a test writes)."""
    path = tmp_path / "pyproject.toml"
    path.write_text(MIXED)
    monkeypatch.setattr(forge, "_product_pyproject", lambda: str(path))
    monkeypatch.delenv("SPLENT_FORGE_HOST", raising=False)
    return path


# ---------------------------------------------------------------------------
# References
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "entry, expected",
    [
        ("splent_feature_auth@v1", (None, "splent_feature_auth@v1")),
        (
            "splent-io/splent_feature_auth@v1",
            (None, "splent-io/splent_feature_auth@v1"),
        ),
        ("github.com/a/b@v1", ("github.com", "a/b@v1")),
        ("GitHub.com/a/b", ("github.com", "a/b")),
        ("localhost/a/b", ("localhost", "a/b")),
        ("git.example.org:3000/a/b@v2", ("git.example.org:3000", "a/b@v2")),
    ],
)
def test_split_source(entry, expected):
    assert forge.split_source(entry) == expected


@pytest.mark.parametrize("entry", ["notahost/a/b", "gitlab.com/group/sub/repo"])
def test_split_source_refuses_what_it_cannot_read(entry):
    with pytest.raises(forge.ForgeConfigError):
        forge.split_source(entry)


def test_join_source_round_trips():
    assert forge.join_source("github.com", "a/b@v1") == "github.com/a/b@v1"
    assert forge.join_source(None, "a/b@v1") == "a/b@v1"


@pytest.mark.parametrize(
    "host, slug",
    [
        ("github.com", "github_com"),
        ("git.lab-x.org", "git_lab__x_org"),
        ("Git.Splent.IO", "git_splent_io"),
    ],
)
def test_host_slug_follows_terraform(host, slug):
    assert forge.host_slug(host) == slug
    assert forge.token_env_for(host) == f"SPLENT_TOKEN_{slug}"


# ---------------------------------------------------------------------------
# One product, four forges
# ---------------------------------------------------------------------------


def test_each_feature_resolves_to_its_own_forge(product):
    assert forge.of("splent_io", "splent_feature_auth").host == "git.splent.io"
    assert forge.of("drorg", "splent_feature_notes").host == "github.com"
    assert forge.of("drorg", "splent_feature_debug").is_github
    assert forge.of("acme", "splent_feature_billing").is_gitlab
    wiki = forge.of("lab", "splent_feature_wiki")
    assert (wiki.host, wiki.kind, wiki.ssh_port) == ("git.lab.example", "forgejo", 2222)


def test_a_namespace_alone_resolves_when_its_features_agree(product):
    assert forge.of("drorg").host == "github.com"
    assert forge.of("unknown_ns").host == "git.splent.io"


def test_the_product_can_change_the_default_for_short_refs(product):
    product.write_text(
        '[tool.splent]\nforge = "github.com"\nfeatures = ["acme/splent_feature_x@v1"]\n'
    )
    assert forge.of("acme", "splent_feature_x").host == "github.com"


def test_urls_follow_the_feature(product):
    assert forge.ssh_url("drorg", "splent_feature_notes") == (
        "git@github.com:drorg/splent_feature_notes.git"
    )
    assert forge.ssh_url("lab", "splent_feature_wiki") == (
        "ssh://git@git.lab.example:2222/lab/splent_feature_wiki.git"
    )
    assert forge.ssh_url("splent-io", "splent_feature_auth") == (
        "ssh://git@git.splent.io:2223/splent-io/splent_feature_auth.git"
    )


def test_a_noted_reference_resolves_before_any_product_declares_it(monkeypatch):
    monkeypatch.setattr(forge, "_product_pyproject", lambda: None)
    local = forge.note_source("gitlab.com/acme/splent_feature_new@v1.0.0")
    assert local == "acme/splent_feature_new@v1.0.0"
    assert forge.of("acme", "splent_feature_new").is_gitlab


def test_a_bad_forges_table_names_the_host():
    with pytest.raises(forge.ForgeConfigError, match="git.x.org"):
        forge.parse_forges_table({"git.x.org": {"colour": "red"}})


# ---------------------------------------------------------------------------
# GitLab API shapes
# ---------------------------------------------------------------------------


def test_gitlab_endpoints():
    gl = forge.make("gitlab.com")
    project = "https://gitlab.com/api/v4/projects/acme%2Fsplent_feature_billing"
    assert gl.repo_api("acme", "splent_feature_billing") == project
    assert gl.tags_url("acme", "splent_feature_billing") == f"{project}/repository/tags"
    assert gl.release_by_tag_url("acme", "splent_feature_billing", "v1.0.0") == (
        f"{project}/releases/v1.0.0"
    )
    assert gl.raw_file_url("acme", "splent_feature_billing", "", "pyproject.toml") == (
        f"{project}/repository/files/pyproject.toml/raw?ref=HEAD"
    )
    assert gl.org_repos_url("acme") == "https://gitlab.com/api/v4/groups/acme/projects"
    assert gl.api_headers("t")["Authorization"] == "Bearer t"
    assert "body" not in gl.release_payload(
        tag="v1", name="v1", body="notes", draft=False, prerelease=False
    )


# ---------------------------------------------------------------------------
# Credentials: each host gets its own token and nothing else
# ---------------------------------------------------------------------------


@pytest.fixture
def tokens(monkeypatch):
    monkeypatch.setenv("SPLENT_FORGE_TOKEN", "splent-secret")
    monkeypatch.setenv("GITHUB_TOKEN", "github-secret")
    monkeypatch.setenv("SPLENT_TOKEN_gitlab_com", "gitlab-secret")


def _headers(env):
    count = int(env["GIT_CONFIG_COUNT"])
    return {
        env[f"GIT_CONFIG_KEY_{i}"]: base64.b64decode(
            env[f"GIT_CONFIG_VALUE_{i}"].split()[-1]
        ).decode()
        for i in range(count)
    }


def test_git_auth_env_scopes_each_token_to_its_host(product, tokens):
    headers = _headers(forge.git_auth_env(base={}))
    assert headers["http.https://git.splent.io/.extraHeader"].endswith(":splent-secret")
    assert headers["http.https://github.com/.extraHeader"].endswith(":github-secret")
    assert headers["http.https://gitlab.com/.extraHeader"] == "oauth2:gitlab-secret"
    # No token for the lab host: git uses its own credential helper there.
    assert "http.https://git.lab.example/.extraHeader" not in headers


def test_github_token_is_not_the_default_forge_fallback_when_github_is_used(
    product, monkeypatch
):
    monkeypatch.setenv("GITHUB_TOKEN", "github-secret")
    assert forge.default().token() is None
    assert forge.of("drorg", "splent_feature_notes").token() == "github-secret"


def test_redaction_masks_every_forge(product, tokens):
    text = "splent-secret github-secret gitlab-secret"
    assert forge.redact_credentials(text) == "*** *** ***"


# ---------------------------------------------------------------------------
# registry talks to the forge of each repository
# ---------------------------------------------------------------------------


class _Resp:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def requests(monkeypatch):
    seen = []

    def fake_urlopen(req, timeout=None):
        auth = req.unredirected_hdrs.get("Authorization")
        seen.append((req.full_url, auth))
        return _Resp([{"name": "v1.0.0"}])

    monkeypatch.setattr(registry.urllib.request, "urlopen", fake_urlopen)
    return seen


def test_registry_lists_tags_on_each_forge(product, tokens, requests):
    registry.list_tags("drorg", "splent_feature_notes")
    registry.list_tags("acme", "splent_feature_billing")
    registry.list_tags("lab", "splent_feature_wiki")
    urls = [url for url, _ in requests]
    assert urls[0].startswith(
        "https://api.github.com/repos/drorg/splent_feature_notes/tags?per_page=100"
    )
    assert urls[1].startswith(
        "https://gitlab.com/api/v4/projects/acme%2Fsplent_feature_billing/"
        "repository/tags?per_page=100"
    )
    assert urls[2].startswith(
        "https://git.lab.example/api/v1/repos/lab/splent_feature_wiki/tags?limit=50"
    )


def test_registry_never_sends_one_forge_the_token_of_another(product, tokens, requests):
    # A caller written for the default forge passes its token along.
    registry.list_tags("drorg", "splent_feature_notes", token="splent-secret")
    registry.list_tags("acme", "splent_feature_billing", token="splent-secret")
    registry.list_tags("lab", "splent_feature_wiki", token="github-secret")
    sent = [auth for _, auth in requests]
    assert sent == ["token github-secret", "Bearer gitlab-secret", None]


def test_registry_keeps_anonymous_calls_anonymous(product, tokens, requests):
    registry.list_tags("drorg", "splent_feature_notes")
    assert requests[0][1] is None


# ---------------------------------------------------------------------------
# The SSH probe runs once per endpoint
# ---------------------------------------------------------------------------


def test_ssh_probe_is_per_endpoint(product, monkeypatch):
    monkeypatch.setattr(git_url, "_ssh_available_cache", None)
    probed = []

    def fake_run(cmd, **kwargs):
        probed.append(cmd[-1])
        ok = cmd[-1] == "git@github.com"
        stderr = "Hi! You've successfully authenticated" if ok else "denied"
        return subprocess.CompletedProcess(cmd, 1, "", stderr)

    monkeypatch.setattr(git_url.subprocess, "run", fake_run)
    github = forge.of("drorg", "splent_feature_notes")
    assert git_url._ssh_available(github) is True
    assert git_url._ssh_available(github) is True
    assert git_url._ssh_available(forge.default()) is False
    assert probed == ["git@github.com", "git@git.splent.io"]
