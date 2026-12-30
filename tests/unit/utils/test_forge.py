"""Tests for the forge module: which git host SPLENT talks to.

Two properties matter more than any individual case.

The first is that github.com, when configured, behaves exactly as it always
did. SPLENT ran against it for its whole life, so every builder is asserted
against its historical output with SPLENT_FORGE_HOST=github.com. The default
is git.splent.io now, and TestDefaultForge covers that.

The second is that a remote URL parses no matter how it is spelled. The release
pipeline used to carry three github-only regexes, and a migrated checkout whose
origin is ssh://git@host:2222/org/repo.git matched none of them, which aborted
every release. The parser table below is that failure written down.
"""

import pytest

from splent_cli.utils import forge


FORGE_VARS = (
    "SPLENT_FORGE_HOST",
    "SPLENT_FORGE_SSH_HOST",
    "SPLENT_FORGE_SSH_PORT",
    "SPLENT_FORGE_API",
    "SPLENT_FORGE_KIND",
    "SPLENT_FORGE_TOKEN",
    "GITHUB_TOKEN",
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """No forge configuration leaks in from the developer's shell or a .env."""
    for name in FORGE_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SPLENT_FORGE_HOST", "github.com")


@pytest.fixture
def forgejo(monkeypatch):
    """The workspace's real Forgejo shape: custom host on a non-default SSH port."""
    monkeypatch.setenv("SPLENT_FORGE_HOST", "git.example.org")
    monkeypatch.setenv("SPLENT_FORGE_SSH_PORT", "2222")


# ---------------------------------------------------------------------------
# github.com, when configured, keeps its historical shapes
# ---------------------------------------------------------------------------


def test_github_when_configured():
    assert forge.host() == "github.com"
    assert forge.ssh_host() == "github.com"
    assert forge.ssh_port() is None
    assert forge.kind() == "github"
    assert forge.is_github() is True
    assert forge.api_base() == "https://api.github.com"


def test_default_url_builders_match_the_historical_literals():
    assert forge.ssh_url("splent-io", "x") == "git@github.com:splent-io/x.git"
    assert forge.https_url("splent-io", "x") == (
        "https://github.com/splent-io/x.git",
        "https://github.com/splent-io/x.git",
    )
    assert forge.web_url("splent-io", "x") == "https://github.com/splent-io/x"
    assert (
        forge.tag_ref_url("o", "r", "v1.0.0")
        == "https://api.github.com/repos/o/r/git/ref/tags/v1.0.0"
    )
    assert forge.raw_file_url("o", "r", "main", "pyproject.toml") == (
        "https://api.github.com/repos/o/r/contents/pyproject.toml?ref=main"
    )
    assert forge.wants_raw_media_type() is True


# ---------------------------------------------------------------------------
# Pointing the CLI at a Gitea-compatible forge
# ---------------------------------------------------------------------------


def test_forgejo_is_detected_from_the_host(forgejo):
    assert forge.kind() == "forgejo"
    assert forge.is_github() is False
    assert forge.api_base() == "https://git.example.org/api/v1"


def test_ssh_url_uses_the_scheme_form_only_when_a_port_is_set(monkeypatch, forgejo):
    # scp-style git@host:org/repo.git has nowhere to put a port.
    assert forge.ssh_url("splent-io", "x") == (
        "ssh://git@git.example.org:2222/splent-io/x.git"
    )
    monkeypatch.delenv("SPLENT_FORGE_SSH_PORT")
    assert forge.ssh_url("splent-io", "x") == "git@git.example.org:splent-io/x.git"


def test_port_22_is_treated_as_no_port(monkeypatch, forgejo):
    monkeypatch.setenv("SPLENT_FORGE_SSH_PORT", "22")
    assert forge.ssh_port() is None
    assert forge.ssh_url("splent-io", "x") == "git@git.example.org:splent-io/x.git"


def test_a_bad_port_does_not_crash_the_cli(monkeypatch, forgejo):
    monkeypatch.setenv("SPLENT_FORGE_SSH_PORT", "not-a-number")
    assert forge.ssh_port() is None


def test_ssh_host_can_differ_from_the_web_host(monkeypatch, forgejo):
    monkeypatch.setenv("SPLENT_FORGE_SSH_HOST", "ssh.example.org")
    assert forge.host() == "git.example.org"
    assert forge.ssh_url("splent-io", "x").startswith("ssh://git@ssh.example.org:2222/")


def test_api_base_can_be_overridden_outright(monkeypatch, forgejo):
    monkeypatch.setenv("SPLENT_FORGE_API", "https://elsewhere.test/api/v1/")
    assert forge.api_base() == "https://elsewhere.test/api/v1"


def test_forgejo_tag_ref_path_is_plural(forgejo):
    # Verified against Forgejo 16.0.2: the singular GitHub path answers 404.
    assert forge.tag_ref_url("o", "r", "v1.0.0") == (
        "https://git.example.org/api/v1/repos/o/r/git/refs/tags/v1.0.0"
    )


def test_forgejo_serves_raw_bytes_without_a_vendor_media_type(forgejo):
    assert forge.raw_file_url("o", "r", "main", "pyproject.toml") == (
        "https://git.example.org/api/v1/repos/o/r/raw/pyproject.toml?ref=main"
    )
    assert forge.wants_raw_media_type() is False


# ---------------------------------------------------------------------------
# Ref payloads differ in shape between the two forges
# ---------------------------------------------------------------------------


def test_normalize_ref_payload_unwraps_the_forgejo_list():
    ref = {"ref": "refs/tags/v1.0.0", "object": {"sha": "abc"}}
    assert forge.normalize_ref_payload([ref]) == ref
    assert forge.normalize_ref_payload(ref) == ref
    assert forge.normalize_ref_payload([]) is None
    assert forge.normalize_ref_payload(None) is None


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------


def test_github_token_remains_a_fallback(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "legacy")
    assert forge.token() == "legacy"
    monkeypatch.setenv("SPLENT_FORGE_TOKEN", "current")
    assert forge.token() == "current"


def test_token_hint_names_the_variable_that_fits_the_forge(monkeypatch, forgejo):
    assert forge.token_env_name() == "SPLENT_FORGE_TOKEN"
    monkeypatch.setenv("SPLENT_FORGE_HOST", "github.com")
    assert forge.token_env_name() == "GITHUB_TOKEN"


def test_https_url_never_carries_the_token(monkeypatch):
    """git stores the clone URL in .git/config, so the token stays out of it."""
    monkeypatch.setenv("SPLENT_FORGE_TOKEN", "s3cret")
    real, display = forge.https_url("splent-io", "x")
    assert real == display == "https://github.com/splent-io/x.git"


# ---------------------------------------------------------------------------
# Remote URL parsing: every spelling in the wild
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "git@github.com:splent-io/splent_feature_auth.git",
        "git@git.example.org:splent-io/splent_feature_auth.git",
        "https://github.com/splent-io/splent_feature_auth.git",
        "https://github.com/splent-io/splent_feature_auth",
        "https://git.example.org/splent-io/splent_feature_auth.git/",
        "https://ghp_tok3n@github.com/splent-io/splent_feature_auth.git",
        "git://github.com/splent-io/splent_feature_auth.git",
        "ssh://git@git.example.org/splent-io/splent_feature_auth.git",
        # The one that aborted every release after the migration.
        "ssh://git@git.example.org:2222/splent-io/splent_feature_auth.git",
    ],
)
def test_parse_remote_url_handles_every_spelling(url):
    assert forge.parse_remote_url(url) == ("splent-io", "splent_feature_auth")


@pytest.mark.parametrize("url", ["", "not a url", "https://github.com/onlyorg"])
def test_parse_remote_url_rejects_what_it_cannot_read(url):
    assert forge.parse_remote_url(url) is None


class TestDefaultForge:
    """An unconfigured workspace talks to git.splent.io, where splent-io lives."""

    def test_the_default_host_is_git_splent_io(self, monkeypatch):
        monkeypatch.delenv("SPLENT_FORGE_HOST", raising=False)
        assert forge.host() == "git.splent.io"
        assert not forge.is_github()
        assert forge.api_base() == "https://git.splent.io/api/v1"

    def test_the_default_host_brings_its_ssh_port(self, monkeypatch):
        monkeypatch.delenv("SPLENT_FORGE_HOST", raising=False)
        assert forge.ssh_port() == 443

    def test_another_host_keeps_port_22(self, monkeypatch):
        monkeypatch.setenv("SPLENT_FORGE_HOST", "git.example.org")
        assert forge.ssh_port() is None

    def test_an_explicit_port_wins(self, monkeypatch):
        monkeypatch.delenv("SPLENT_FORGE_HOST", raising=False)
        monkeypatch.setenv("SPLENT_FORGE_SSH_PORT", "22")
        assert forge.ssh_port() is None


@pytest.mark.parametrize("host", ["git.splent.io", "git.example.org"])
def test_the_github_token_is_never_another_hosts(monkeypatch, host):
    monkeypatch.setenv("SPLENT_FORGE_HOST", host)
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_x")
    monkeypatch.setenv("GITHUB_USER", "alice")
    assert forge.default().token() is None
    assert forge.default().user() is None
    assert forge.for_host("github.com").token() == "ghp_x"
