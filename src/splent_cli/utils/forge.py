"""The git forge SPLENT talks to: host, API base, transport and credentials.

SPLENT was written against github.com and spelled it out as a literal in every
URL builder, every API call and every remote-URL parser. That made the whole
toolchain unusable the day the hosting account went away. This module is the
single place that answers "which forge, at which host, over which transport",
so a self-hosted Forgejo (or Gitea) drives the same CLI with no per-command
patch and no per-product workaround.

The project's own forge, git.splent.io, is the default: the splent-io
organisation on github.com is no longer reachable, so an unconfigured
workspace has to land where the features actually live. Point the CLI
somewhere else (github.com included) with:

    SPLENT_FORGE_HOST=git.example.org      # web + https host
    SPLENT_FORGE_SSH_HOST=git.example.org  # defaults to SPLENT_FORGE_HOST
    SPLENT_FORGE_SSH_PORT=2222             # omit for the default 22
    SPLENT_FORGE_API=https://git.example.org/api/v1   # derived if omitted
    SPLENT_FORGE_KIND=forgejo              # autodetected from the host
    SPLENT_FORGE_TOKEN=...                 # falls back to GITHUB_TOKEN

The token never goes into a URL. git stores the URL it clones from as
``remote.origin.url``, so a tokened URL left the secret in every cached
``.git/config`` and on every command line. :func:`git_auth_env` hands it to
git per command instead, as a host-scoped ``http.extraHeader``.

``kind`` matters because Forgejo's API is Gitea-compatible rather than
GitHub-compatible: it is close enough to share call sites but differs in a few
concrete places (the tag-ref path is plural, raw file content has no vendor
media type, pagination carries no Link header). Callers branch on
:func:`is_github` at exactly those points instead of guessing from the host.
"""

import base64
import os
import re
from typing import Mapping

GITHUB_HOST = "github.com"
GITHUB_API = "https://api.github.com"

# Where splent-io's features, framework and CLI live. Its SSH endpoint is not
# on 22, so the port is part of the default rather than left to each user.
DEFAULT_HOST = "git.splent.io"
DEFAULT_SSH_PORT = 2223

KIND_GITHUB = "github"
KIND_FORGEJO = "forgejo"


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def host() -> str:
    """The forge's web/HTTPS host, e.g. ``github.com`` or ``git.example.org``."""
    return os.getenv("SPLENT_FORGE_HOST") or DEFAULT_HOST


def ssh_host() -> str:
    """The forge's SSH host. Defaults to :func:`host`."""
    return os.getenv("SPLENT_FORGE_SSH_HOST") or host()


def ssh_port() -> int | None:
    """The forge's SSH port, or ``None`` for the default 22.

    Returned as ``None`` rather than 22 so URL builders can keep emitting the
    familiar ``git@host:org/repo.git`` form when no port is configured.
    """
    raw = os.getenv("SPLENT_FORGE_SSH_PORT")
    if not raw:
        return DEFAULT_SSH_PORT if ssh_host() == DEFAULT_HOST else None
    try:
        port = int(raw)
    except ValueError:
        return None
    return None if port == 22 else port


def build_settings() -> dict[str, str]:
    """The forge settings an image build of a product needs, by variable.

    What a deploy bundle records, so it has to be the same on every machine
    that uses the same forge, whichever of the variables each one spells
    out. The host is always there: a workspace that leaves
    SPLENT_FORGE_HOST empty for the default wrote a bundle without it, the
    product's CI, which sets it, wrote one with it, and the CI's check that
    the committed bundle is current failed until someone built again with
    the variable set by hand. The SSH host, the SSH port and the API only
    when they differ from what the build derives from the host, as above.
    """
    settings = {"SPLENT_FORGE_HOST": host()}
    if ssh_host() != host():
        settings["SPLENT_FORGE_SSH_HOST"] = ssh_host()
    default_port = DEFAULT_SSH_PORT if ssh_host() == DEFAULT_HOST else None
    raw_port = os.getenv("SPLENT_FORGE_SSH_PORT")
    if raw_port and ssh_port() != default_port:
        settings["SPLENT_FORGE_SSH_PORT"] = raw_port
    explicit_api = (os.getenv("SPLENT_FORGE_API") or "").rstrip("/")
    derived_api = GITHUB_API if host() == GITHUB_HOST else f"https://{host()}/api/v1"
    if explicit_api and explicit_api != derived_api:
        settings["SPLENT_FORGE_API"] = explicit_api
    return settings


def kind() -> str:
    """``github`` or ``forgejo``, autodetected from the host when not set."""
    explicit = os.getenv("SPLENT_FORGE_KIND")
    if explicit:
        return explicit.strip().lower()
    return KIND_GITHUB if host() == GITHUB_HOST else KIND_FORGEJO


def is_github() -> bool:
    return kind() == KIND_GITHUB


def api_base() -> str:
    """Base URL for API calls, without a trailing slash.

    GitHub serves its API from a separate hostname; every Gitea-compatible
    forge serves it from ``/api/v1`` on the same host as the web UI.
    """
    explicit = os.getenv("SPLENT_FORGE_API")
    if explicit:
        return explicit.rstrip("/")
    if is_github():
        return GITHUB_API
    return f"https://{host()}/api/v1"


def token() -> str | None:
    """The forge token.

    ``GITHUB_TOKEN`` remains a fallback so existing workspaces, CI secrets and
    docker envs keep working while they migrate to the host-neutral name.
    """
    return os.getenv("SPLENT_FORGE_TOKEN") or os.getenv("GITHUB_TOKEN") or None


def token_env_name() -> str:
    """The variable a user should set, for use in error messages and hints."""
    return "GITHUB_TOKEN" if is_github() else "SPLENT_FORGE_TOKEN"


def user() -> str | None:
    """The forge username the token belongs to.

    ``GITHUB_USER`` remains a fallback, as ``GITHUB_TOKEN`` does for the
    token, so a workspace set up before the forge moved keeps working.
    """
    return os.getenv("SPLENT_FORGE_USER") or os.getenv("GITHUB_USER") or None


def user_env_name() -> str:
    """The username variable a user should set, for messages and hints."""
    return "GITHUB_USER" if is_github() else "SPLENT_FORGE_USER"


def web_url(namespace: str, repo: str) -> str:
    """The browsable URL of a repository."""
    return f"https://{host()}/{namespace}/{repo}"


# ---------------------------------------------------------------------------
# URL builders
# ---------------------------------------------------------------------------


def ssh_url(namespace: str, repo: str) -> str:
    """SSH clone URL.

    Emits the scp-style ``git@host:ns/repo.git`` when the forge listens on the
    default port, because that is what users recognise and what existing
    remotes look like. A non-default port has no scp-style spelling, so the
    explicit ``ssh://`` form is used instead.
    """
    port = ssh_port()
    if port is None:
        return f"git@{ssh_host()}:{namespace}/{repo}.git"
    return f"ssh://git@{ssh_host()}:{port}/{namespace}/{repo}.git"


def https_url(namespace: str, repo: str) -> tuple[str, str]:
    """Return ``(real_url, display_url)``, both the same credential-free URL.

    The pair is kept for the callers that unpack it. Neither value carries
    the token any more: git authenticates through :func:`git_auth_env`.
    """
    url = f"https://{host()}/{namespace}/{repo}.git"
    return url, url


# ---------------------------------------------------------------------------
# Credentials for git over HTTPS
# ---------------------------------------------------------------------------


def _basic_credential() -> str | None:
    """``base64(user:token)`` for HTTP Basic, or ``None`` without a token.

    GitHub and Gitea-compatible forges both read the token from the password
    half and ignore the user name, so ``x-access-token`` stands in when no
    forge user is configured.
    """
    tok = token()
    if not tok:
        return None
    raw = f"{user() or 'x-access-token'}:{tok}"
    return base64.b64encode(raw.encode()).decode()


def git_auth_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Environment entries that authenticate git to the forge, or ``{}``.

    They set ``http.https://<host>/.extraHeader`` through git's
    ``GIT_CONFIG_COUNT``/``GIT_CONFIG_KEY_n``/``GIT_CONFIG_VALUE_n`` variables,
    so the token reaches git for this one process only: it is not written to
    ``.git/config``, it does not appear in the command line, and git sends it
    to the forge host and nowhere else. Entries already present in ``base``
    (``os.environ`` by default) are kept and the new one is appended after
    them; when ``base`` already sets this header, nothing is added.
    """
    credential = _basic_credential()
    if not credential:
        return {}
    base = os.environ if base is None else base
    try:
        index = int(base.get("GIT_CONFIG_COUNT") or 0)
    except ValueError:
        index = 0
    key = f"http.https://{host()}/.extraHeader"
    for i in range(index):
        if (base.get(f"GIT_CONFIG_KEY_{i}") or "").lower() == key.lower():
            return {}
    return {
        "GIT_CONFIG_COUNT": str(index + 1),
        f"GIT_CONFIG_KEY_{index}": key,
        f"GIT_CONFIG_VALUE_{index}": f"Authorization: Basic {credential}",
    }


_URL_USERINFO_RE = re.compile(r"(https?://)[^/\s@]+@", re.IGNORECASE)


def redact_credentials(text: str) -> str:
    """``text`` with every forge secret and any ``https://<cred>@`` masked.

    Masks the token whichever variable holds it (``forge.token()``,
    ``SPLENT_FORGE_TOKEN`` and ``GITHUB_TOKEN``), its Basic form, and the
    userinfo of any http(s) URL, so a credential from another source is
    hidden too.
    """
    if not text:
        return text
    secrets = {
        value
        for value in (
            token(),
            os.getenv("SPLENT_FORGE_TOKEN"),
            os.getenv("GITHUB_TOKEN"),
            _basic_credential(),
        )
        if value
    }
    for secret in sorted(secrets, key=len, reverse=True):
        text = text.replace(secret, "***")
    return _URL_USERINFO_RE.sub(r"\1***@", text)


# ---------------------------------------------------------------------------
# Remote URL parsing
# ---------------------------------------------------------------------------

# One parser for every spelling a remote can take, host-agnostic on purpose:
# after a forge migration the origin of a checkout is whatever the new host
# uses, and the old per-host regexes silently rejected all of them.
_REMOTE_RE = re.compile(
    r"""^
    (?:
        (?:ssh|git|https?)://           # scheme form: ssh://, https://, git://
        (?:[^@/]+@)?                    # optional user or token
        [^/:]+                          # host
        (?::\d+)?                       # optional port
        /
      |
        (?:[^@/]+@)?[^/:]+:             # scp form: git@host:
    )
    (?P<org>[^/]+)/(?P<repo>[^/]+?)(?:\.git)?
    /?$
    """,
    re.VERBOSE,
)


def parse_remote_url(url: str) -> tuple[str, str] | None:
    """Extract ``(org, repo)`` from any git remote URL, or ``None``.

    Handles every form in the wild: ``git@host:org/repo.git``,
    ``ssh://git@host:2222/org/repo.git``, ``https://host/org/repo``,
    ``https://token@host/org/repo.git`` and ``git://host/org/repo.git``.
    """
    if not url:
        return None
    match = _REMOTE_RE.match(url.strip())
    if not match:
        return None
    return match.group("org"), match.group("repo")


# ---------------------------------------------------------------------------
# API path compatibility
# ---------------------------------------------------------------------------


def tag_ref_url(org: str, repo: str, tag: str) -> str:
    """URL for a single tag ref.

    GitHub exposes ``/git/ref/tags/{tag}`` (singular); Gitea and Forgejo expose
    ``/git/refs/tags/{tag}`` (plural) and answer with a list rather than an
    object. Callers must therefore normalize the payload as well as the path.
    """
    segment = "ref" if is_github() else "refs"
    return f"{api_base()}/repos/{org}/{repo}/git/{segment}/tags/{tag}"


def normalize_ref_payload(data):
    """Return a single ref object from either forge's answer, or ``None``.

    GitHub returns the object directly; Gitea/Forgejo return a list of matching
    refs, which for an exact tag name is a single-element list.
    """
    if data is None:
        return None
    if isinstance(data, list):
        return data[0] if data else None
    return data


def raw_file_url(org: str, repo: str, ref: str, path: str) -> str:
    """URL that returns a file's bytes at a ref.

    GitHub needs the ``application/vnd.github.raw+json`` media type on the
    ``/contents`` endpoint; Gitea-compatible forges serve the bytes directly
    from ``/raw/{ref}/{path}`` with no special header.
    """
    if is_github():
        return f"{api_base()}/repos/{org}/{repo}/contents/{path}?ref={ref}"
    return f"{api_base()}/repos/{org}/{repo}/raw/{path}?ref={ref}"


def wants_raw_media_type() -> bool:
    """Whether :func:`raw_file_url` needs GitHub's raw vendor media type."""
    return is_github()
