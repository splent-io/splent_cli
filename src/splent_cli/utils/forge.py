"""The git forges SPLENT talks to: host, API, transport and credentials.

SPLENT is not tied to any forge. A feature reference says where the feature
lives, the way a Go module path or a Terraform module address does::

    [tool.splent]
    features = [
      "github.com/drorganvidez/splent_feature_notes@v0.2.0",
      "gitlab.com/acme/splent_feature_billing@v1.0.0",
      "git.lab.example/lab/splent_feature_x@v0.1.0",
      "splent-io/splent_feature_auth@v1.4.0",
    ]

The host is only where the feature comes from: the cache, the symlinks and
the Python package are keyed by ``namespace/repository`` as always. A
reference without a host comes from the product's ``forge`` when it sets one
(``[tool.splent] forge = "github.com"``), else from the default forge, which
the SPLENT_FORGE_* variables describe and which is git.splent.io when nobody
set them, as ``registry.terraform.io`` is for Terraform.

The name of a host is usually enough. When it is not, the product details
it, as Renovate's ``hostRules`` do::

    [tool.splent.forges."git.lab.example"]
    kind = "gitea"          # github, gitlab, forgejo or gitea
    ssh_port = 2222
    api = "https://git.lab.example/api/v1"
    registry = "images.lab.example"   # where it keeps container images

Each host has its own token, read as Terraform reads ``TF_TOKEN_<host>``:
``SPLENT_TOKEN_github_com``, ``SPLENT_TOKEN_git_lab_example``. The variables
the vendors' own CLIs read are accepted too (``GITHUB_TOKEN``, ``GH_TOKEN``,
``GITLAB_TOKEN``), and the default forge keeps ``SPLENT_FORGE_TOKEN``. git
gets every token per command as a header scoped to its own host
(:func:`git_auth_env`), so a token never reaches another forge and never
lands in a ``.git/config``; without a token git uses its own credentials.

``kind`` matters because the APIs differ. Forgejo and Gitea are close to
GitHub but not equal (plural tag-ref path, raw bytes without a vendor media
type, smaller pages); GitLab addresses a repository as a URL-encoded project
path under ``/api/v4/projects``. Every endpoint is built here, so callers do
not branch on the kind.
"""

from __future__ import annotations

import base64
import dataclasses
import os
import re
import tomllib
from typing import Iterable, Mapping
from urllib.parse import quote, urlencode
from splent_cli.utils import project_toml

GITHUB_HOST = "github.com"
GITHUB_API = "https://api.github.com"
GITLAB_HOST = "gitlab.com"

# Where splent-io's features, framework and CLI live. Its SSH endpoint is not
# on 22, so the port is part of the default rather than left to each user.
# It answers SSH on 443, shared with HTTPS: 2223 only opens inside the
# university network, so outside it every probe waited for a timeout.
DEFAULT_HOST = "git.splent.io"
DEFAULT_SSH_PORT = 443

KIND_GITHUB = "github"
KIND_FORGEJO = "forgejo"
KIND_GITLAB = "gitlab"
KINDS = (KIND_GITHUB, KIND_FORGEJO, KIND_GITLAB)
#: The level that pushes, tags and releases in GitLab.
_GITLAB_DEVELOPER = 30
# Gitea is the API Forgejo forked from, and still answers it.
KIND_ALIASES = {"gitea": KIND_FORGEJO}

#: Where a product details the hosts its features come from.
FORGES_TABLE = "tool.splent.forges"


class ForgeConfigError(ValueError):
    """A ``[tool.splent.forges]`` entry the CLI cannot use."""


def _detect_kind(host: str) -> str:
    host = host.lower()
    if host == GITHUB_HOST:
        return KIND_GITHUB
    if host == GITLAB_HOST or host.startswith("gitlab."):
        return KIND_GITLAB
    return KIND_FORGEJO


def _normalize_kind(raw: str | None, host: str) -> str:
    if not raw:
        return _detect_kind(host)
    value = raw.strip().lower()
    value = KIND_ALIASES.get(value, value)
    if value not in KINDS:
        raise ForgeConfigError(
            f"unknown forge kind {raw!r} for {host}; use github, gitlab, forgejo or gitea"
        )
    return value


def _derived_registry(host: str, kind: str) -> str:
    """GitHub and GitLab keep images on a host of their own, which a GitLab
    of one's own usually calls ``registry.<host>``. Forgejo on the same."""
    if host == GITHUB_HOST:
        return "ghcr.io"
    if kind == KIND_GITHUB:
        return f"containers.{host}"
    return f"registry.{host}" if kind == KIND_GITLAB else host


def _derived_api(host: str, kind: str) -> str:
    if kind == KIND_GITHUB and host == GITHUB_HOST:
        return GITHUB_API
    if kind == KIND_GITHUB:
        # GitHub Enterprise Server serves its API under /api/v3.
        return f"https://{host}/api/v3"
    if kind == KIND_GITLAB:
        return f"https://{host}/api/v4"
    return f"https://{host}/api/v1"


def _parse_port(raw) -> int | None:
    if raw in (None, ""):
        return None
    try:
        port = int(raw)
    except (TypeError, ValueError):
        return None
    return None if port == 22 else port


@dataclasses.dataclass(frozen=True)
class Forge:
    """One forge: where its repositories are and how to talk to it."""

    host: str
    kind: str
    ssh_host: str
    ssh_port: int | None
    api: str
    token_envs: tuple[str, ...]
    user_envs: tuple[str, ...]
    #: Where it keeps container images.
    registry: str = ""

    # ── identity ──────────────────────────────────────────────────────

    @property
    def is_github(self) -> bool:
        return self.kind == KIND_GITHUB

    @property
    def is_gitlab(self) -> bool:
        return self.kind == KIND_GITLAB

    @property
    def label(self) -> str:
        """How messages name the forge: ``GitHub``, ``GitLab`` or the host."""
        if self.host == GITHUB_HOST:
            return "GitHub"
        if self.host == GITLAB_HOST:
            return "GitLab"
        return self.host

    def token(self) -> str | None:
        for name in self.token_envs:
            value = os.getenv(name)
            if value:
                return value
        return None

    def token_env_name(self) -> str:
        """The variable a user should set, for errors and hints: the default
        forge's own, else the vendor's familiar one, else the per-host one."""
        if "SPLENT_FORGE_TOKEN" in self.token_envs:
            return "GITHUB_TOKEN" if self.is_github else "SPLENT_FORGE_TOKEN"
        for name in _VENDOR_TOKENS.get(self.host, ()):
            return name
        return self.token_envs[0]

    def user(self) -> str | None:
        for name in self.user_envs:
            value = os.getenv(name)
            if value:
                return value
        return None

    def user_env_name(self) -> str:
        if "SPLENT_FORGE_USER" in self.user_envs:
            return "GITHUB_USER" if self.is_github else "SPLENT_FORGE_USER"
        for name in _VENDOR_USERS.get(self.host, ()):
            return name
        return self.user_envs[0]

    # ── git transport ─────────────────────────────────────────────────

    def web_url(self, namespace: str, repo: str) -> str:
        return f"https://{self.host}/{namespace}/{repo}"

    def ssh_url(self, namespace: str, repo: str) -> str:
        """``git@host:ns/repo.git``, or the ``ssh://`` form on another port."""
        if self.ssh_port is None:
            return f"git@{self.ssh_host}:{namespace}/{repo}.git"
        return f"ssh://git@{self.ssh_host}:{self.ssh_port}/{namespace}/{repo}.git"

    def https_url(self, namespace: str, repo: str) -> tuple[str, str]:
        """``(real_url, display_url)``, both credential-free."""
        url = f"https://{self.host}/{namespace}/{repo}.git"
        return url, url

    def basic_credential(self, token: str | None = None) -> str | None:
        """``base64(user:token)`` for HTTP Basic, or ``None`` without a token.

        *token* is one the user set for one repository, instead of the host's.

        Every forge reads the token from the password half. GitHub and Gitea
        ignore the user name; GitLab wants ``oauth2`` when it is not the
        account's own.
        """
        tok = token or self.token()
        if not tok:
            return None
        fallback = "oauth2" if self.is_gitlab else "x-access-token"
        raw = f"{self.user() or fallback}:{tok}"
        return base64.b64encode(raw.encode()).decode()

    def auth_header_key(self) -> str:
        return f"http.https://{self.host}/.extraHeader"

    # ── API ───────────────────────────────────────────────────────────

    def repo_api(self, org: str, repo: str) -> str:
        if self.is_gitlab:
            return f"{self.api}/projects/{quote(f'{org}/{repo}', safe='')}"
        return f"{self.api}/repos/{org}/{repo}"

    def tags_url(self, org: str, repo: str) -> str:
        if self.is_gitlab:
            return f"{self.repo_api(org, repo)}/repository/tags"
        return f"{self.repo_api(org, repo)}/tags"

    def tag_ref_url(self, org: str, repo: str, tag: str) -> str:
        """A single tag. GitHub's path is singular and answers an object,
        Gitea's is plural and answers a list, GitLab's names the tag."""
        if self.is_gitlab:
            return f"{self.repo_api(org, repo)}/repository/tags/{quote(tag, safe='')}"
        segment = "ref" if self.is_github else "refs"
        return f"{self.repo_api(org, repo)}/git/{segment}/tags/{tag}"

    def releases_url(self, org: str, repo: str) -> str:
        return f"{self.repo_api(org, repo)}/releases"

    def release_by_tag_url(self, org: str, repo: str, tag: str) -> str:
        if self.is_gitlab:
            return f"{self.releases_url(org, repo)}/{quote(tag, safe='')}"
        return f"{self.releases_url(org, repo)}/tags/{tag}"

    def raw_file_url(self, org: str, repo: str, ref: str, path: str) -> str:
        """A file's bytes at *ref*. GitHub wants its raw media type on
        ``/contents``; Gitea serves ``/raw`` as is; GitLab needs a ref, so
        the default branch is ``HEAD``."""
        if self.is_github:
            return f"{self.repo_api(org, repo)}/contents/{path}?ref={ref}"
        if self.is_gitlab:
            encoded = quote(path, safe="")
            return (
                f"{self.repo_api(org, repo)}/repository/files/{encoded}/raw"
                f"?ref={quote(ref or 'HEAD', safe='')}"
            )
        return f"{self.repo_api(org, repo)}/raw/{path}?ref={ref}"

    def wants_raw_media_type(self) -> bool:
        return self.is_github

    def org_repos_url(self, org: str) -> str:
        if self.is_gitlab:
            return f"{self.api}/groups/{quote(org, safe='')}/projects"
        return f"{self.api}/orgs/{org}/repos"

    def user_url(self) -> str:
        return f"{self.api}/user"

    def fork_url(self, org: str, repo: str) -> str:
        if self.is_gitlab:
            return f"{self.repo_api(org, repo)}/fork"
        return f"{self.repo_api(org, repo)}/forks"

    @property
    def page_size(self) -> int:
        # GitHub and GitLab honour 100; Gitea silently clamps at 50, so asking
        # for more would make a full page look like the last one.
        return 50 if self.kind == KIND_FORGEJO else 100

    @property
    def page_param(self) -> str:
        return "limit" if self.kind == KIND_FORGEJO else "per_page"

    def api_headers(self, token: str | None, *, raw: bool = False) -> dict:
        """Headers for one API request to this forge."""
        if raw and self.wants_raw_media_type():
            accept = "application/vnd.github.raw+json"
        elif self.is_github:
            accept = "application/vnd.github+json"
        else:
            accept = "application/json"
        headers = {"Accept": accept}
        if self.is_github:
            headers["X-GitHub-Api-Version"] = "2022-11-28"
        if token:
            headers["Authorization"] = (
                f"Bearer {token}" if self.is_gitlab else f"token {token}"
            )
        return headers

    def pull_requests_url(self, org: str, repo: str) -> str:
        name = "merge_requests" if self.is_gitlab else "pulls"
        return f"{self.repo_api(org, repo)}/{name}"

    def issues_url(self, org: str, repo: str, number: int | None = None) -> str:
        page = f"{self.repo_api(org, repo)}/issues"
        return page if number is None else f"{page}/{number}"

    @property
    def open_issues_query(self) -> str:
        if self.is_gitlab:
            return "state=opened"
        # Forgejo lists the pull requests too unless it is told not to.
        return "state=open" if self.is_github else "state=open&type=issues"

    def issue_payload(self, *, title: str, body: str) -> dict:
        return {"title": title, "description" if self.is_gitlab else "body": body}

    def issue_closing(self) -> tuple[str, dict]:
        """How an issue is closed: the HTTP method and what is sent."""
        if self.is_gitlab:
            return "PUT", {"state_event": "close"}
        return "PATCH", {"state": "closed"}

    def pull_request_ref(self, number: int) -> str:
        """The git ref that has the commits of a pull request."""
        name = "merge-requests" if self.is_gitlab else "pull"
        return f"refs/{name}/{number}/head"

    def new_pull_request_url(
        self, org: str, repo: str, *, branch: str, base: str
    ) -> str:
        """The page where a person opens the pull request of a branch."""
        page = self.web_url(org, repo)
        if self.is_gitlab:
            query = urlencode(
                {
                    "merge_request[source_branch]": branch,
                    "merge_request[target_branch]": base,
                }
            )
            return f"{page}/-/merge_requests/new?{query}"
        return f"{page}/compare/{base}...{quote(branch)}"

    def pull_request_payload(
        self, *, title: str, body: str, branch: str, base: str
    ) -> dict:
        if self.is_gitlab:
            return {
                "title": title,
                "description": body,
                "source_branch": branch,
                "target_branch": base,
            }
        return {"title": title, "body": body, "head": branch, "base": base}

    def release_payload(
        self, *, tag: str, name: str, body: str, draft: bool, prerelease: bool
    ) -> dict:
        if self.is_gitlab:
            return {"tag_name": tag, "name": name, "description": body}
        return {
            "tag_name": tag,
            "name": name,
            "body": body,
            "draft": draft,
            "prerelease": prerelease,
        }

    def normalize_repo(self, item: dict) -> dict:
        """A repository in GitHub's field names."""
        if not self.is_gitlab or not isinstance(item, dict):
            return item
        out = dict(item)
        # GitLab's name is a title, and its path is what the address has.
        out["name"] = item.get("path") or item.get("name")
        if "visibility" in item:
            out["private"] = item["visibility"] != "public"
        namespace = (item.get("namespace") or {}).get("full_path")
        if namespace:
            out["owner"] = {**(item.get("owner") or {}), "login": namespace}
        original = (item.get("forked_from_project") or {}).get("path_with_namespace")
        if original:
            out["parent"] = {"full_name": original}
        granted = item.get("permissions")
        if isinstance(granted, dict):
            # A level on the project and another on its group, the best counts.
            levels = [
                (granted.get(where) or {}).get("access_level") or 0
                for where in ("project_access", "group_access")
            ]
            out["permissions"] = {"push": max(levels) >= _GITLAB_DEVELOPER}
        out.setdefault("html_url", item.get("web_url"))
        out.setdefault("pushed_at", item.get("last_activity_at"))
        out.setdefault("default_branch", item.get("default_branch"))
        return out

    def normalize_user(self, item: dict | None) -> dict | None:
        """An account in GitHub's field names (``login``)."""
        if not self.is_gitlab or not isinstance(item, dict):
            return item
        return {"login": item.get("username"), **item}

    def normalize_release(self, item: dict | None) -> dict | None:
        """A release in GitHub's field names (``html_url``, ``body``)."""
        if not self.is_gitlab or not isinstance(item, dict):
            return item
        out = dict(item)
        links = item.get("_links") or {}
        out.setdefault("html_url", links.get("self"))
        out.setdefault("body", item.get("description"))
        return out


# ---------------------------------------------------------------------------
# Building forges
# ---------------------------------------------------------------------------

#: A token or user for one host, as Terraform's ``TF_TOKEN_<host>``:
#: ``SPLENT_TOKEN_github_com``, ``SPLENT_TOKEN_git_lab__x_org`` for git.lab-x.org.
TOKEN_PREFIX = "SPLENT_TOKEN_"
USER_PREFIX = "SPLENT_USER_"

# The variables each vendor's own CLI reads (gh, glab), accepted as well so a
# machine already set up for them needs nothing new.
_VENDOR_TOKENS = {
    GITHUB_HOST: ("GITHUB_TOKEN", "GH_TOKEN"),
    GITLAB_HOST: ("GITLAB_TOKEN",),
}
_VENDOR_USERS = {GITHUB_HOST: ("GITHUB_USER",), GITLAB_HOST: ("GITLAB_USER",)}


def host_slug(host: str) -> str:
    """*host* as an environment variable suffix, by Terraform's rule: dots
    become ``_`` and hyphens ``__``, so the mapping can be reversed."""
    slug = host.strip().lower().replace("-", "__")
    return re.sub(r"[^a-z0-9_]", "_", slug)


def token_env_for(host: str) -> str:
    return TOKEN_PREFIX + host_slug(host)


def user_env_for(host: str) -> str:
    return USER_PREFIX + host_slug(host)


def _names(*groups) -> tuple[str, ...]:
    out: list[str] = []
    for group in groups:
        for name in (group,) if isinstance(group, str) else group or ():
            if name and name not in out:
                out.append(name)
    return tuple(out)


def _clean_host(raw: str) -> str:
    value = (raw or "").strip().lower().rstrip("/")
    if not value or "/" in value or "@" in value or " " in value:
        raise ForgeConfigError(f"a forge host is a name like github.com, not {raw!r}")
    return value


def make(
    host: str,
    *,
    kind: str | None = None,
    ssh_host: str | None = None,
    ssh_port=None,
    api: str | None = None,
    token_env: str | None = None,
    user_env: str | None = None,
    registry: str | None = None,
) -> Forge:
    """A forge at *host*, everything not given derived from the name."""
    host = _clean_host(host)
    resolved_kind = _normalize_kind(kind, host)
    bare = host.split(":", 1)[0]
    if ssh_port in (None, "") and bare == DEFAULT_HOST and not ssh_host:
        ssh_port = DEFAULT_SSH_PORT
    return Forge(
        host=host,
        kind=resolved_kind,
        ssh_host=(ssh_host or bare).strip(),
        ssh_port=_parse_port(ssh_port),
        api=(api or _derived_api(host, resolved_kind)).rstrip("/"),
        token_envs=_names(token_env, token_env_for(host), _VENDOR_TOKENS.get(host)),
        user_envs=_names(user_env, user_env_for(host), _VENDOR_USERS.get(host)),
        registry=_clean_host(registry or _derived_registry(host, resolved_kind)),
    )


def _env_forge() -> Forge:
    """The forge the SPLENT_FORGE_* variables describe (git.splent.io unset)."""
    host_ = (os.getenv("SPLENT_FORGE_HOST") or DEFAULT_HOST).strip().lower()
    ssh_host_ = os.getenv("SPLENT_FORGE_SSH_HOST") or host_
    raw_port = os.getenv("SPLENT_FORGE_SSH_PORT")
    if raw_port:
        port = _parse_port(raw_port)
    else:
        port = DEFAULT_SSH_PORT if ssh_host_ == DEFAULT_HOST else None
    explicit_kind = os.getenv("SPLENT_FORGE_KIND")
    kind_ = explicit_kind.strip().lower() if explicit_kind else _detect_kind(host_)
    kind_ = KIND_ALIASES.get(kind_, kind_)
    api_ = os.getenv("SPLENT_FORGE_API")
    api_ = api_.rstrip("/") if api_ else _derived_api(host_, kind_)
    tokens = _names(
        "SPLENT_FORGE_TOKEN", token_env_for(host_), _VENDOR_TOKENS.get(host_)
    )
    users = _names("SPLENT_FORGE_USER", user_env_for(host_), _VENDOR_USERS.get(host_))
    return Forge(
        host=host_,
        kind=kind_,
        ssh_host=ssh_host_,
        ssh_port=port,
        api=api_,
        token_envs=tokens,
        user_envs=users,
        registry=_derived_registry(host_, kind_),
    )


def default() -> Forge:
    """The forge for a feature whose reference names no host.

    The SPLENT_FORGE_* variables describe it, and git.splent.io is what is
    left when nobody set them, as ``registry.terraform.io`` is for a
    Terraform module address without a host. A product changes it for its
    own short references with ``[tool.splent] forge``.

    Read from the environment on every call, so a test or a command that
    changes SPLENT_FORGE_* sees it at once.
    """
    return _env_forge()


def for_host(host: str) -> Forge:
    """The forge at *host*: the default one when it is that host, the one the
    product details in ``[tool.splent.forges."<host>"]``, else derived."""
    wanted = _clean_host(host)
    env = _env_forge()
    if wanted in (env.host, env.ssh_host):
        return env
    detailed = _state().details.get(wanted)
    if detailed is not None:
        return detailed
    for forge in _state().details.values():
        if forge.ssh_host == wanted:
            return forge
    return make(wanted)


# ---------------------------------------------------------------------------
# Where a feature comes from: its reference
# ---------------------------------------------------------------------------


def _looks_like_host(part: str) -> bool:
    # Docker's rule for the first part of an image reference.
    return "." in part or ":" in part or part == "localhost"


def split_source(entry: str) -> tuple[str | None, str]:
    """``(host, local)`` for a feature reference, Go and Terraform style.

    ``github.com/acme/splent_feature_x@v1.0.0`` names its host;
    ``acme/splent_feature_x@v1.0.0`` and ``splent_feature_x`` do not and come
    from the default forge. ``local`` is the reference without the host, the
    form every local path (cache, symlinks, the Python package) is keyed by.
    A three-part reference whose first part is not a host is refused, and so
    is one with more parts: a feature is one repository under one namespace.
    """
    text = (entry or "").strip()
    base, at, version = text.partition("@")
    parts = base.split("/")
    if len(parts) < 3:
        return None, text
    if len(parts) > 3 or not _looks_like_host(parts[0]) or not all(parts):
        raise ForgeConfigError(
            f"{entry!r} is not a feature reference; use host/namespace/repository"
            "@version, namespace/repository@version or repository@version"
        )
    host_ = _clean_host(parts[0])
    return host_, "/".join(parts[1:]) + (at + version if at else "")


def join_source(host_: str | None, local: str) -> str:
    """The reference *local* written with *host_* in front, when there is one."""
    return f"{host_}/{local}" if host_ else local


def source_host(entry: str) -> str | None:
    """The host a reference names, or ``None``. Never raises."""
    try:
        return split_source(entry)[0]
    except ForgeConfigError:
        return None


def namespace_key(namespace: str, repo: str | None = None) -> str:
    """``splent_io``, ``splent-io`` and ``Splent-IO`` are one namespace.

    With *repo*, the key of one repository: ``splent_io/splent_feature_auth``.
    """
    key = (namespace or "").strip().lower().replace("-", "_").replace(".", "_")
    if repo:
        key = f"{key}/{repo.strip().lower().removesuffix('.git')}"
    return key


def _entry_key(local: str) -> tuple[str, str]:
    base = local.partition("@")[0]
    ns, slash, repo = base.rpartition("/")
    return (ns if slash else "splent-io"), repo


@dataclasses.dataclass(frozen=True)
class _ProductState:
    origins: dict  # namespace/repo key, or namespace key, to host
    details: dict  # host to Forge from [tool.splent.forges]
    default_host: str | None  # [tool.splent] forge
    declared: frozenset = frozenset()  # namespace/repo keys, host or not

    @property
    def hosts_in_use(self) -> set[str]:
        hosts = set(self.origins.values()) | set(self.details)
        if self.default_host:
            hosts.add(self.default_host)
        return hosts


_EMPTY = _ProductState({}, {}, None)
_cache: dict[str, tuple[float, _ProductState]] = {}
# Origins a command learnt from a reference it was given (``feature:add
# github.com/acme/x``) before any product declares them.
_noted: dict[str, str] = {}


def parse_forges_table(table) -> dict[str, Forge]:
    """``[tool.splent.forges]`` as host to :class:`Forge`, like Renovate's
    ``hostRules``: the details of a host the name alone does not give.

    Raises :class:`ForgeConfigError` on an entry it cannot use, naming it.
    """
    if not table:
        return {}
    if not isinstance(table, dict):
        raise ForgeConfigError(f"[{FORGES_TABLE}] must be a table of hosts")
    allowed = {
        "kind",
        "ssh_host",
        "ssh_port",
        "api",
        "token_env",
        "user_env",
        "registry",
    }
    out: dict[str, Forge] = {}
    for host_, value in table.items():
        try:
            if not isinstance(value, dict):
                raise ForgeConfigError(
                    f'use a table, for example [{FORGES_TABLE}."{host_}"] kind = "gitea"'
                )
            unknown = set(value) - allowed
            if unknown:
                raise ForgeConfigError(
                    f"unknown keys {', '.join(sorted(unknown))}; "
                    f"allowed are {', '.join(sorted(allowed))}"
                )
            forge = make(host_, **value)
        except ForgeConfigError as exc:
            raise ForgeConfigError(f'[{FORGES_TABLE}."{host_}"] {exc}') from None
        out[forge.host] = forge
    return out


def product_state(data: dict) -> _ProductState:
    """Where each feature of a parsed product pyproject.toml comes from.

    Raises :class:`ForgeConfigError` on a reference or a table it cannot use.
    """
    splent = (data.get("tool") or {}).get("splent") or {}
    default_host = splent.get("forge")
    if default_host is not None:
        if not isinstance(default_host, str):
            raise ForgeConfigError("[tool.splent] forge must be a host like github.com")
        default_host = _clean_host(default_host)
    details = parse_forges_table(splent.get("forges"))
    origins: dict[str, str] = {}
    by_namespace: dict[str, set[str]] = {}
    declared: set[str] = set()
    for key, entries in splent.items():
        if not (key == "features" or key.startswith("features_")):
            continue
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, str):
                continue
            host_, local = split_source(entry)
            host_ = host_ or default_host
            ns, repo = _entry_key(local)
            declared.add(namespace_key(ns, repo))
            if host_:
                origins[namespace_key(ns, repo)] = host_
            by_namespace.setdefault(namespace_key(ns), set()).add(host_ or "")
    for ns_key, hosts in by_namespace.items():
        if len(hosts) == 1 and "" not in hosts:
            origins[ns_key] = next(iter(hosts))
    return _ProductState(origins, details, default_host, frozenset(declared))


def _product_pyproject() -> str | None:
    # Imported here: context imports click and dotenv, and forge is imported
    # by modules that must stay light.
    from splent_cli.services import context

    root = context.workspace_in_reach()
    if root is None:
        return None
    product = context.active_app(root)
    if not product or "/" in product or product in (".", ".."):
        return None
    path = os.path.join(root, product, "pyproject.toml")
    return path if os.path.isfile(path) else None


def _state() -> _ProductState:
    """The active product's state, read again only when its file changes.

    A product the CLI cannot read maps nothing here; ``check:features``
    reports why.
    """
    path = _product_pyproject()
    if path is None:
        return _EMPTY
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return _EMPTY
    cached = _cache.get(path)
    if cached and cached[0] == mtime:
        return cached[1]
    try:
        with open(path, "rb") as fh:
            state = product_state(project_toml.load(fh))
    except (OSError, tomllib.TOMLDecodeError, ForgeConfigError):
        state = _EMPTY
    _cache[path] = (mtime, state)
    return state


def note_origin(host_: str | None, namespace: str, repo: str | None = None) -> None:
    """Remember for this process that *namespace/repo* lives at *host_*.

    Without *repo*, the whole namespace does."""
    if host_:
        _noted[namespace_key(namespace, repo)] = _clean_host(host_)


def note_source(entry: str) -> str:
    """Note where *entry* comes from, when it says, and return it without
    the host. What a command does with a reference it was given."""
    host_, local = split_source(entry)
    if host_:
        ns, repo = _entry_key(local)
        note_origin(host_, ns, repo)
    return local


def origin(namespace: str | None, repo: str | None = None) -> str | None:
    """The host *namespace/repo* comes from when something says so, else
    ``None`` (the default forge)."""
    if not namespace:
        return None
    state = _state()
    keys = ([namespace_key(namespace, repo)] if repo else []) + [
        namespace_key(namespace)
    ]
    for key in keys:
        for table in (_noted, state.origins):
            if key in table:
                return table[key]
    return None


def declared(namespace: str, repo: str) -> bool:
    """Whether something says already where *namespace/repo* lives: the
    product has it, with a host or without, or gives one for its short
    references, or a command was told."""
    state = _state()
    return bool(
        state.default_host
        or namespace_key(namespace, repo) in state.declared
        or origin(namespace, repo)
    )


def chosen_by_variable() -> str | None:
    """The host SPLENT_FORGE_HOST puts in the place of SPLENT's own, if any.

    It is read for the workspaces that have it. A repository says where it
    lives, and one host for all of them cannot be right.
    """
    host_ = (os.getenv("SPLENT_FORGE_HOST") or "").strip().lower()
    return host_ if host_ not in ("", DEFAULT_HOST) else None


def of(namespace: str | None, repo: str | None = None) -> Forge:
    """The forge that serves *namespace/repo*: the host its reference names,
    else the product's ``forge``, else the default.

    With a namespace alone, the host all of that namespace's features share
    in the product, when they share one.
    """
    host_ = origin(namespace, repo)
    return for_host(host_) if host_ else default()


def known() -> list[Forge]:
    """The default forge and every forge the product uses, each host once."""
    state = _state()
    seen: dict[str, Forge] = {}
    default_forge = default()
    seen[default_forge.host] = default_forge
    for host_ in sorted(state.hosts_in_use | set(_noted.values())):
        forge = for_host(host_)
        seen.setdefault(forge.host, forge)
    return list(seen.values())


_REMOTE_HOST_RE = re.compile(
    r"^(?:(?:ssh|git|https?)://(?:[^@/]+@)?(?P<h1>[^/:]+)(?::(?P<port>\d+))?/"
    r"|(?:[^@/]+@)?(?P<h2>[^/:]+):)"
)


def of_remote(url: str) -> Forge | None:
    """The forge a git remote URL points at, or ``None`` when it is not one.

    What a checkout's origin says wins for the commands that work on that
    checkout (release, push), since that is where it lives.
    """
    if not url or os.path.isabs(url):
        return None
    match = _REMOTE_HOST_RE.match(url.strip())
    if not match:
        return None
    host_ = (match.group("h1") or match.group("h2") or "").lower()
    if not host_ or host_ == "localhost":
        return None
    forge = for_host(host_)
    port = match.group("port")
    if port and url.startswith("ssh://") and _parse_port(port) != forge.ssh_port:
        forge = dataclasses.replace(forge, ssh_port=_parse_port(port))
    return forge


# ---------------------------------------------------------------------------
# Module-level helpers: the default forge, or the one a namespace maps to
# ---------------------------------------------------------------------------


def host(namespace: str | None = None) -> str:
    """The forge's web/HTTPS host, e.g. ``github.com`` or ``git.example.org``."""
    return of(namespace).host


def ssh_host(namespace: str | None = None) -> str:
    return of(namespace).ssh_host


def ssh_port(namespace: str | None = None) -> int | None:
    """The forge's SSH port, or ``None`` for the default 22."""
    return of(namespace).ssh_port


def kind(namespace: str | None = None) -> str:
    return of(namespace).kind


def is_github(namespace: str | None = None) -> bool:
    return of(namespace).is_github


def is_gitlab(namespace: str | None = None) -> bool:
    return of(namespace).is_gitlab


def label(namespace: str | None = None) -> str:
    return of(namespace).label


def api_base(namespace: str | None = None) -> str:
    """Base URL for API calls, without a trailing slash."""
    return of(namespace).api


def token(namespace: str | None = None) -> str | None:
    return of(namespace).token()


def token_env_name(namespace: str | None = None) -> str:
    return of(namespace).token_env_name()


def user(namespace: str | None = None) -> str | None:
    return of(namespace).user()


def user_env_name(namespace: str | None = None) -> str:
    return of(namespace).user_env_name()


def web_url(namespace: str, repo: str) -> str:
    return of(namespace, repo).web_url(namespace, repo)


def ssh_url(namespace: str, repo: str) -> str:
    return of(namespace, repo).ssh_url(namespace, repo)


def https_url(namespace: str, repo: str) -> tuple[str, str]:
    return of(namespace, repo).https_url(namespace, repo)


def tag_ref_url(org: str, repo: str, tag: str) -> str:
    return of(org, repo).tag_ref_url(org, repo, tag)


def raw_file_url(org: str, repo: str, ref: str, path: str) -> str:
    return of(org, repo).raw_file_url(org, repo, ref, path)


def wants_raw_media_type(namespace: str | None = None) -> bool:
    return of(namespace).wants_raw_media_type()


def build_settings() -> dict[str, str]:
    """The default forge's settings an image build of a product needs.

    The host is always there, so the bundle is the same on every machine
    that uses the same forge. The SSH host, the SSH port and the API only
    when they differ from what the build derives from the host. Mapped
    forges need nothing here: the image reads them from the product's
    pyproject.toml.
    """
    current = default()
    settings = {"SPLENT_FORGE_HOST": current.host}
    if current.ssh_host != current.host:
        settings["SPLENT_FORGE_SSH_HOST"] = current.ssh_host
    default_port = DEFAULT_SSH_PORT if current.ssh_host == DEFAULT_HOST else None
    raw_port = os.getenv("SPLENT_FORGE_SSH_PORT")
    if raw_port and current.ssh_port != default_port:
        settings["SPLENT_FORGE_SSH_PORT"] = raw_port
    explicit_api = (os.getenv("SPLENT_FORGE_API") or "").rstrip("/")
    derived_api = _derived_api(current.host, _detect_kind(current.host))
    if explicit_api and explicit_api != derived_api:
        settings["SPLENT_FORGE_API"] = explicit_api
    return settings


# ---------------------------------------------------------------------------
# Credentials for git over HTTPS
# ---------------------------------------------------------------------------


def _basic_credential() -> str | None:
    """The default forge's Basic credential (kept for older callers)."""
    return default().basic_credential()


def git_auth_env(
    base: Mapping[str, str] | None = None, forges: Iterable[Forge] | None = None
) -> dict[str, str]:
    """Environment entries that authenticate git to every forge with a token.

    Each forge gets ``http.https://<host>/.extraHeader`` through git's
    ``GIT_CONFIG_COUNT``/``GIT_CONFIG_KEY_n``/``GIT_CONFIG_VALUE_n``, so a
    token reaches git for this one process only, never the command line or
    ``.git/config``, and git sends it to its own host and nowhere else.
    Entries already present in ``base`` (``os.environ`` by default) are
    kept, and a header ``base`` already sets is not added twice.
    """
    base = os.environ if base is None else base
    try:
        index = int(base.get("GIT_CONFIG_COUNT") or 0)
    except ValueError:
        index = 0
    present = {(base.get(f"GIT_CONFIG_KEY_{i}") or "").lower() for i in range(index)}
    out: dict[str, str] = {}
    for forge in forges if forges is not None else known():
        credential = forge.basic_credential()
        if not credential:
            continue
        key = forge.auth_header_key()
        if key.lower() in present:
            continue
        present.add(key.lower())
        out[f"GIT_CONFIG_KEY_{index}"] = key
        out[f"GIT_CONFIG_VALUE_{index}"] = f"Authorization: Basic {credential}"
        index += 1
    if out:
        out["GIT_CONFIG_COUNT"] = str(index)
    return out


_URL_USERINFO_RE = re.compile(r"(https?://)[^/\s@]+@", re.IGNORECASE)


def redact_credentials(text: str) -> str:
    """``text`` with every forge secret and any ``https://<cred>@`` masked."""
    if not text:
        return text
    secrets: set[str] = {
        value
        for value in (os.getenv("SPLENT_FORGE_TOKEN"), os.getenv("GITHUB_TOKEN"))
        if value
    }
    for forge in known():
        for value in (forge.token(), forge.basic_credential()):
            if value:
                secrets.add(value)
    for secret in sorted(secrets, key=len, reverse=True):
        text = text.replace(secret, "***")
    return _URL_USERINFO_RE.sub(r"\1***@", text)


# ---------------------------------------------------------------------------
# Remote URL parsing
# ---------------------------------------------------------------------------

# One parser for every spelling a remote can take, host-agnostic on purpose.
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
    """Extract ``(org, repo)`` from any git remote URL, or ``None``."""
    if not url:
        return None
    match = _REMOTE_RE.match(url.strip())
    if not match:
        return None
    return match.group("org"), match.group("repo")


def normalize_ref_payload(data):
    """A single ref object from any forge's answer, or ``None``.

    GitHub and GitLab return the object; Gitea returns a list of matching
    refs, which for an exact tag name is a single-element list.
    """
    if data is None:
        return None
    if isinstance(data, list):
        return data[0] if data else None
    return data
