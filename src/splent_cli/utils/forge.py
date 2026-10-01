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

``kind`` matters because Forgejo's API is Gitea-compatible rather than
GitHub-compatible: it is close enough to share call sites but differs in a few
concrete places (the tag-ref path is plural, raw file content has no vendor
media type, pagination carries no Link header). Callers branch on
:func:`is_github` at exactly those points instead of guessing from the host.
"""

import os
import re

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
    """Return ``(real_url, display_url)``. ``display_url`` never carries a token."""
    display = f"https://{host()}/{namespace}/{repo}.git"
    tok = token()
    if tok:
        return f"https://{tok}@{host()}/{namespace}/{repo}.git", display
    return display, display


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
