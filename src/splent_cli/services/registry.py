"""Single boundary for remote registry lookups: the git forge and PyPI.

Every command that needs "the latest tag of a feature", "all tags", "the
repos of an org", "a file at a ref" or "the PyPI releases of a package"
goes through this module, previously each command carried its own copy
of this logic (feature:clone, feature:install, marketplace:search,
feature:versions, feature:outdated/upgrade and the release pipeline all
diverged slightly).

Which forge is asked comes from :mod:`splent_cli.utils.forge`, per
repository: a feature referenced as ``github.com/acme/repo`` is looked up on
GitHub, one on ``gitlab.com`` on GitLab, a short reference on the product's or
the workspace's default forge. Every function that names a repository takes
``org, repo`` and resolves the forge from them; the endpoints and payloads
that differ between GitHub, GitLab and Gitea-compatible forges live on
:class:`forge.Forge`.

Helpers are quiet where the historical call sites were quiet (return
``None`` / ``[]`` on failure) and raise :class:`RegistryError` where the
caller decides how loud to be. ``RegistryError`` carries the HTTP status
and a ``rate_limited`` flag so commands can print an actionable message
(naming the forge's token variable) instead of a traceback.
"""

import base64
import dataclasses
import json
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request

from splent_cli.utils import forge

USER_AGENT = "splent-cli"

# Page sizes, kept for callers that import them. The size a listing asks for
# comes from the forge it talks to (Forge.page_size).
GITHUB_PAGE_SIZE = 100
FORGE_PAGE_SIZE = 50

PYPI_UPLOAD_URL = "https://upload.pypi.org/legacy/"
TEST_PYPI_UPLOAD_URL = "https://test.pypi.org/legacy/"

# Prefix match on purpose (no anchor): "v1.2.3-rc1" still sorts as 1.2.3,
# matching the historical behavior of every duplicated implementation.
SEMVER_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")


class RegistryError(Exception):
    """A forge API request failed (other than a plain 404)."""

    def __init__(
        self, message: str, *, status: int | None = None, rate_limited: bool = False
    ):
        super().__init__(message)
        self.status = status
        self.rate_limited = rate_limited


def github_token(namespace: str | None = None, repo: str | None = None) -> str | None:
    """The token for the forge serving *namespace*/*repo* (default forge without)."""
    return forge.of(namespace, repo).token()


def rate_limit_hint(
    token: str | None, namespace: str | None = None, repo: str | None = None
) -> str:
    """Actionable hint appended to rate-limit / forbidden errors."""
    if token:
        return ""
    name = forge.of(namespace, repo).token_env_name()
    return f" Set {name} to raise the limit and access private repos."


def _scoped_token(f: "forge.Forge", token: str | None) -> str | None:
    """The token to send to forge *f*.

    Callers written for one forge pass its token along. A token that belongs
    to another known forge is never sent to this one: *f*'s own token goes out
    instead, so a feature on GitHub never receives the token of the default
    forge. ``None`` stays anonymous, and any other explicit token is the
    caller's choice and is kept.
    """
    if token is None:
        return None
    own = f.token()
    if token == own:
        return token
    others = [g for g in [forge.default(), *forge.known()] if g.host != f.host]
    if any(g.token() == token for g in others):
        return own
    return token


def _github_headers(
    token: str | None, *, raw: bool = False, f: "forge.Forge | None" = None
) -> dict:
    """Headers for one API request to forge *f* (default forge without)."""
    f = f or forge.default()
    headers = f.api_headers(token, raw=raw)
    headers["User-Agent"] = USER_AGENT
    return headers


def _status_of(resp, default: int = 200) -> int:
    """The HTTP status of a response object, tolerant of stand-ins in tests."""
    status = getattr(resp, "status", None)
    return status if isinstance(status, int) else default


def _forge_request(url: str, headers: dict, **kwargs) -> urllib.request.Request:
    """A Request to the forge whose Authorization never follows a redirect.

    urllib copies every ordinary header into a redirected request, whatever
    host it now goes to, so a forge answering 30x elsewhere would hand the
    token over. An unredirected header stays with the original request.
    """
    headers = dict(headers)
    auth = headers.pop("Authorization", None)
    req = urllib.request.Request(url, headers=headers, **kwargs)
    if auth:
        req.add_unredirected_header("Authorization", auth)
    return req


def _request(
    url: str, headers: dict, timeout: int = 10, label: str | None = None
) -> bytes | None:
    """GET *url*. Returns the body, ``None`` on 404, raises RegistryError otherwise.

    What a token cannot see is asked for again without it. The one a forge
    puts in a CI job reaches that job's repository alone, and with it every
    other repository answers 404, the public ones included.
    """
    req = _forge_request(url, headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            if "Authorization" not in headers:
                return None
            public = {k: v for k, v in headers.items() if k != "Authorization"}
            try:
                return _request(url, public, timeout, label)
            except RegistryError:
                # The 404 is the answer. This was only a second try.
                return None
        remaining = e.headers.get("X-RateLimit-Remaining") if e.headers else None
        rate_limited = e.code == 429 or (e.code == 403 and remaining == "0")
        raise RegistryError(
            f"{label or urllib.parse.urlsplit(url).hostname} API error (HTTP {e.code})",
            status=e.code,
            rate_limited=rate_limited,
        )
    except urllib.error.URLError as e:
        raise RegistryError(f"Network error: {e.reason}")
    except TimeoutError:
        raise RegistryError("Network error: request timed out")


def _forge_for_url(url: str) -> "forge.Forge":
    """The known forge whose API *url* belongs to, else the default one."""
    for f in [forge.default(), *forge.known()]:
        if url.startswith(f.api.rstrip("/") + "/"):
            return f
    return forge.default()


def github_json(
    url: str,
    token: str | None = None,
    timeout: int = 10,
    *,
    f: "forge.Forge | None" = None,
):
    """GET a forge API URL as parsed JSON. ``None`` on 404, RegistryError on failure.

    The forge is *f*, or the known forge whose API the URL is on.
    """
    f = f or _forge_for_url(url)
    token = _scoped_token(f, token)
    body = _request(url, _github_headers(token, f=f), timeout, label=f.label)
    if body is None:
        return None
    return json.loads(body.decode())


def _page_size(f: "forge.Forge | None" = None) -> int:
    """How many items to ask for per page on forge *f*."""
    return (f or forge.default()).page_size


def _paged(url: str, page: int, f: "forge.Forge | None" = None) -> str:
    """*url* with the pagination query forge *f* understands.

    GitHub and GitLab spell the page size ``per_page``, a Gitea-compatible
    forge spells it ``limit``, and no answer can be trusted to carry a Link
    header. So every listing loops until a page comes back shorter than what
    it asked for.
    """
    f = f or forge.default()
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}{f.page_param}={f.page_size}&page={page}"


# ── Repos ─────────────────────────────────────────────────────────────


def list_org_repos(org: str, token: str | None = None) -> list[dict] | None:
    """All public/accessible repos of *org* (paginated). ``None`` if the org 404s."""
    f = forge.of(org)
    repos: list[dict] = []
    size = _page_size(f)
    page = 1
    while True:
        url = _paged(f.org_repos_url(org), page, f)
        batch = github_json(url, token, f=f)
        if batch is None:
            return None if page == 1 else repos
        if not batch:
            break
        repos.extend(f.normalize_repo(item) for item in batch)
        if len(batch) < size:
            break
        page += 1
    return repos


def fetch_repo(
    org: str, repo: str, token: str | None = None, *, f: "forge.Forge | None" = None
) -> dict | None:
    """Repo metadata (description, html_url, pushed_at, archived…). ``None`` on 404.

    On forge *f* when given, else the one serving *org*/*repo*.
    """
    f = f or forge.of(org, repo)
    return f.normalize_repo(github_json(f.repo_api(org, repo), token, f=f))


def fetch_file(
    org: str, repo: str, path: str, ref: str | None = None, token: str | None = None
) -> str | None:
    """Raw contents of *path* in the repo at *ref* (default branch when omitted).

    ``None`` when the file, ref or repo does not exist.
    """
    f = forge.of(org, repo)
    url = f.raw_file_url(org, repo, ref or "", path)
    if not ref:
        # No ref means the default branch, which GitHub and Gitea spell as an
        # absent query parameter rather than an empty one (GitLab says HEAD).
        url = url.removesuffix("?ref=")
    token = _scoped_token(f, token)
    body = _request(url, _github_headers(token, raw=True, f=f), label=f.label)
    if body is None:
        return None
    return body.decode("utf-8", errors="replace")


# ── Tags & versions ───────────────────────────────────────────────────


def _tags_from_git(org: str, repo: str, f: "forge.Forge") -> list[str] | None:
    """The tags as git lists them, highest version first, or ``None`` when git
    does not get an answer either.

    An API gives few requests to who has no token, sixty an hour on GitHub,
    and git has no such limit.
    """
    from splent_cli.services import remote
    from splent_cli.utils.git import GIT_NETWORK_TIMEOUT, git

    url = f.https_url(org, repo)[0]
    try:
        listed = git(
            None,
            "ls-remote",
            "--tags",
            "--refs",
            url,
            env=remote.batch_env(),
            timeout=GIT_NETWORK_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if listed.returncode:
        return None
    names = [line.rpartition("refs/tags/")[2] for line in listed.stdout.splitlines()]
    ordered = semver_sorted(names)
    return ordered + [name for name in names if name not in ordered]


def list_tags(
    org: str, repo: str, token: str | None = None, max_pages: int = 50
) -> list[str]:
    """All tag names of the repo, newest first as the forge returns them.

    Raises RegistryError on network/API failure, and on a repository that does
    not exist or the token cannot see (status 404). ``[]`` means the repository
    answered and has no tags, which is a different fact from "no answer" and
    must never collapse into it.
    """
    f = forge.of(org, repo)
    tags: list[str] = []
    size = _page_size(f)
    for page in range(1, max_pages + 1):
        url = _paged(f.tags_url(org, repo), page, f)
        try:
            batch = github_json(url, token, f=f)
        except RegistryError as e:
            found = _tags_from_git(org, repo, f) if e.rate_limited else None
            if found is None:
                raise
            return found
        if batch is None:
            if page == 1:
                raise RegistryError(
                    f"{org}/{repo} does not exist or this token cannot see it",
                    status=404,
                )
            break
        if not batch:
            break
        tags.extend(t.get("name", "") for t in batch if t.get("name"))
        if len(batch) < size:
            break
    return tags


def semver_sorted(tags: list[str]) -> list[str]:
    """Semver tags from *tags*, highest first. Non-semver tags are dropped."""
    versions = []
    for name in tags:
        m = SEMVER_RE.match(name)
        if m:
            versions.append((int(m.group(1)), int(m.group(2)), int(m.group(3)), name))
    versions.sort(reverse=True)
    return [v[3] for v in versions]


def list_semver_tags(
    org: str,
    repo: str,
    token: str | None = None,
    limit: int | None = None,
    quiet: bool = True,
) -> list[str]:
    """Semver tags of the repo, highest first. Quiet ``[]`` on failure by default."""
    try:
        tags = list_tags(org, repo, token)
    except RegistryError:
        if quiet:
            return []
        raise
    ordered = semver_sorted(tags)
    return ordered[:limit] if limit else ordered


def latest_semver_tag(
    org: str, repo: str, token: str | None = None, *, strict: bool = False
) -> str | None:
    """Highest semver tag of the repo (first page of tags), or ``None``.

    Falls back to the newest tag when none parse as semver, the exact
    behavior of the historical per-command implementations. Quiet by default;
    with ``strict=True`` a failure raises instead of answering ``None``, so
    "this repo has no tags" is never invented out of "the forge did not
    answer".
    """
    f = forge.of(org, repo)
    if token is None:
        token = f.token()
    try:
        url = _paged(f.tags_url(org, repo), 1, f)
        batch = github_json(url, token, f=f)
    except RegistryError as e:
        found = _tags_from_git(org, repo, f) if e.rate_limited else None
        if found is not None:
            return found[0] if found else None
        if strict:
            raise
        return None
    if batch is None and strict:
        raise RegistryError(
            f"{org}/{repo} does not exist or this token cannot see it", status=404
        )
    if not batch:
        return None
    tags = [t.get("name", "") for t in batch if t.get("name")]
    ordered = semver_sorted(tags)
    if ordered:
        return ordered[0]
    return tags[0] if tags else None


# ── Forge: identity, limits, refs and releases ────────────────────────


def github_user(
    token: str, namespace: str | None = None, *, f: "forge.Forge | None" = None
) -> dict | None:
    """The account behind *token* on forge *f* (the one serving *namespace*).

    ``None`` on 404, RegistryError on 401/403/429. The token is sent as given:
    the question is precisely whether this forge accepts it.
    """
    f = f or forge.of(namespace)
    body = _request(f.user_url(), _github_headers(token, f=f), label=f.label)
    return None if body is None else f.normalize_user(json.loads(body.decode()))


def github_rate_limit(
    token: str | None = None,
    namespace: str | None = None,
    *,
    f: "forge.Forge | None" = None,
) -> dict | None:
    """Core rate-limit budget as ``{"limit", "remaining", "reset"}``.

    ``reset`` is the UNIX epoch second at which the window rolls over, which is
    what lets a caller report a real window instead of guessing one. Querying
    this endpoint does not itself consume budget. ``None`` when the forge does
    not answer with a recognizable payload, which is also the answer from a
    Gitea-compatible forge: it rate limits nothing and serves no such endpoint.
    """
    f = f or forge.of(namespace)
    if f.is_gitlab:
        return None
    data = github_json(f"{f.api}/rate_limit", token, f=f)
    if not data:
        return None
    core = (data.get("resources") or {}).get("core") or data.get("rate") or {}
    if not core:
        return None
    return {
        "limit": core.get("limit"),
        "remaining": core.get("remaining"),
        "reset": core.get("reset"),
    }


def create_fork(
    org: str, repo: str, token: str, *, into: str | None = None, timeout: int = 30
) -> dict | None:
    """Fork *org*/*repo* into the token's account, or into the organization
    *into*. The new repository, or ``None``.

    Raises RegistryError when the forge refuses (HTTP 403, 409, 429...).
    """
    f = forge.of(org, repo)
    # GitHub copies every branch only when asked; the other forges do it anyway.
    fields: dict = {"default_branch_only": False} if f.is_github else {}
    if into:
        fields["namespace_path" if f.is_gitlab else "organization"] = into
    req = _forge_request(
        f.fork_url(org, repo),
        {
            **_github_headers(_scoped_token(f, token), f=f),
            "Content-Type": "application/json",
        },
        data=json.dumps(fields).encode(),
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
    except urllib.error.HTTPError as e:
        remaining = e.headers.get("X-RateLimit-Remaining") if e.headers else None
        raise RegistryError(
            f"{f.label} refused the fork (HTTP {e.code})",
            status=e.code,
            rate_limited=e.code == 429 or (e.code == 403 and remaining == "0"),
        )
    except urllib.error.URLError as e:
        raise RegistryError(f"Network error: {e.reason}")
    except TimeoutError:
        raise RegistryError("Network error: request timed out")
    data = json.loads(body.decode()) if body else None
    return f.normalize_repo(data) if data else None


def github_tag_exists(
    org: str,
    repo: str,
    tag: str,
    token: str | None = None,
    *,
    f: "forge.Forge | None" = None,
) -> bool:
    """Whether ``refs/tags/<tag>`` exists on the remote."""
    f = f or forge.of(org, repo)
    data = github_json(f.tag_ref_url(org, repo, tag), token, f=f)
    if f.is_gitlab:
        # GitLab answers the tag itself, by name, or 404.
        return isinstance(data, dict) and data.get("name") == tag
    wanted = f"refs/tags/{tag}"
    # A list is the normal answer on Forgejo and what GitHub sends when the ref
    # is only a prefix match, so an exact ref anywhere in it is the tag.
    if isinstance(data, list):
        return any((item or {}).get("ref") == wanted for item in data)
    ref = forge.normalize_ref_payload(data)
    return ref is not None and ref.get("ref") == wanted


def github_release_by_tag(
    org: str,
    repo: str,
    tag: str,
    token: str | None = None,
    *,
    f: "forge.Forge | None" = None,
) -> dict | None:
    """The release published for *tag*, or ``None`` when there is none."""
    f = f or forge.of(org, repo)
    data = github_json(f.release_by_tag_url(org, repo, tag), token, f=f)
    return f.normalize_release(data)


def list_release_tags(
    org: str, repo: str, token: str | None = None, max_pages: int = 20
) -> set[str]:
    """Every tag name that has a published release, as a set.

    One paginated call answers the question for ALL tags of the repository,
    instead of one request per tag. Raises RegistryError on failure (including
    a repository that does not exist), because "no releases" and "no answer"
    are different facts.
    """
    f = forge.of(org, repo)
    names: set[str] = set()
    size = _page_size(f)
    for page in range(1, max_pages + 1):
        url = _paged(f.releases_url(org, repo), page, f)
        batch = github_json(url, token, f=f)
        if batch is None:
            if page == 1:
                raise RegistryError(
                    f"{org}/{repo} does not exist or this token cannot see it",
                    status=404,
                )
            break
        if not batch:
            break
        names.update(r.get("tag_name", "") for r in batch if r.get("tag_name"))
        if len(batch) < size:
            break
    return names


@dataclasses.dataclass(frozen=True)
class ReleaseResult:
    """Outcome of creating a release on the forge."""

    status: int
    created: bool = False
    already_exists: bool = False
    rate_limited: bool = False
    url: str | None = None
    detail: str = ""


def github_create_release(
    org: str,
    repo: str,
    *,
    tag: str,
    name: str,
    body: str,
    token: str,
    draft: bool = False,
    prerelease: bool = False,
    timeout: int = 30,
    generate_notes: bool = False,
    f: "forge.Forge | None" = None,
) -> ReleaseResult:
    """Create a release for *tag* on the forge serving *org*/*repo*.

    Returns the outcome instead of raising for HTTP failures, so the caller can
    tell "already there" (idempotent rerun) from "refused" (a divergence, since
    the tag exists by the time this runs). Raises :class:`RegistryError` only
    when the forge cannot be reached at all.

    ``generate_notes`` asks GitHub to append what changed since the last release
    to *body*. Only GitHub knows it.

    The forge is *f* when given, else the one serving *org*/*repo*.
    """
    f = f or forge.of(org, repo)
    fields = f.release_payload(
        tag=tag, name=name, body=body, draft=draft, prerelease=prerelease
    )
    if generate_notes and f.is_github:
        fields["generate_release_notes"] = True
    payload = json.dumps(fields).encode()
    headers = _github_headers(_scoped_token(f, token), f=f)
    headers["Content-Type"] = "application/json"
    req = _forge_request(
        f.releases_url(org, repo),
        data=payload,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = _status_of(resp)
            try:
                data = json.loads(resp.read().decode())
            except (ValueError, UnicodeDecodeError):
                data = {}
            data = f.normalize_release(data) or {}
            return ReleaseResult(status=status, created=True, url=data.get("html_url"))
    except urllib.error.HTTPError as e:
        try:
            detail = (e.read() or b"").decode("utf-8", errors="replace")
        except Exception:
            detail = ""
        remaining = e.headers.get("X-RateLimit-Remaining") if e.headers else None
        already_exists = e.code == 422 and "already_exists" in detail
        if not f.is_github:
            # Forgejo and GitLab refuse a duplicate release with a plain 409
            # instead of GitHub's 422 payload, and a rerun must still be quiet.
            already_exists = already_exists or e.code == 409
        return ReleaseResult(
            status=e.code,
            already_exists=already_exists,
            rate_limited=e.code == 429 or (e.code == 403 and remaining == "0"),
            detail=detail[:300].strip(),
        )
    except (urllib.error.URLError, TimeoutError) as e:
        raise RegistryError(f"Network error: {getattr(e, 'reason', e)}")


def fetch_pull_request(
    org: str,
    repo: str,
    number: int,
    token: str | None = None,
    *,
    f: "forge.Forge | None" = None,
) -> dict | None:
    """A pull request, or a merge request. ``None`` on 404."""
    f = f or forge.of(org, repo)
    return github_json(f"{f.pull_requests_url(org, repo)}/{number}", token, f=f)


def create_pull_request(
    org: str,
    repo: str,
    *,
    title: str,
    body: str,
    branch: str,
    base: str,
    token: str,
    timeout: int = 30,
    f: "forge.Forge | None" = None,
) -> str | None:
    """Open the pull request of *branch*. Its page, or ``None`` when that
    branch has one open already.

    Raises RegistryError when the forge refuses.
    """
    f = f or forge.of(org, repo)
    headers = _github_headers(_scoped_token(f, token), f=f)
    headers["Content-Type"] = "application/json"
    fields = f.pull_request_payload(title=title, body=body, branch=branch, base=base)
    req = _forge_request(
        f.pull_requests_url(org, repo),
        headers,
        data=json.dumps(fields).encode(),
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        detail = (e.read() or b"").decode("utf-8", errors="replace")
        # GitHub says it with a 422, which it uses for every other mistake too.
        if e.code == 409 or (e.code == 422 and "already exists" in detail):
            return None
        remaining = e.headers.get("X-RateLimit-Remaining") if e.headers else None
        raise RegistryError(
            f"{f.label} refused the pull request (HTTP {e.code})",
            status=e.code,
            rate_limited=e.code == 429 or (e.code == 403 and remaining == "0"),
        )
    except (urllib.error.URLError, TimeoutError) as e:
        raise RegistryError(f"Network error: {getattr(e, 'reason', e)}")
    return data.get("html_url") or data.get("web_url")


def _send(f: "forge.Forge", method: str, url: str, fields: dict, token: str) -> dict:
    """Send *fields* to the API of *f*. What it answers."""
    headers = _github_headers(_scoped_token(f, token), f=f)
    headers["Content-Type"] = "application/json"
    req = _forge_request(url, headers, data=json.dumps(fields).encode(), method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        raise RegistryError(f"{f.label} API error (HTTP {e.code})", status=e.code)
    except (urllib.error.URLError, TimeoutError) as e:
        raise RegistryError(f"Network error: {getattr(e, 'reason', e)}")


def _marked_issue(
    f: "forge.Forge", org: str, repo: str, marker: str, token: str
) -> dict | None:
    """The open issue whose text has *marker*."""
    url = f"{f.issues_url(org, repo)}?{f.open_issues_query}"
    page = 1
    while True:
        found = github_json(_paged(url, page, f), token, f=f) or []
        for issue in found:
            if marker in (issue.get("body") or issue.get("description") or ""):
                return issue
        if len(found) < f.page_size:
            return None
        page += 1


def keep_issue(
    org: str,
    repo: str,
    marker: str,
    *,
    title: str,
    body: str,
    token: str,
    f: "forge.Forge",
) -> str | None:
    """One open issue with *marker*, saying *title* and *body*. Its page."""
    issue = _marked_issue(f, org, repo, marker, token)
    fields = f.issue_payload(title=title, body=f"{marker}\n{body}")
    if issue is None:
        issue = _send(f, "POST", f.issues_url(org, repo), fields, token)
    else:
        method, _ = f.issue_closing()
        url = f.issues_url(org, repo, issue.get("iid") or issue["number"])
        _send(f, method, url, fields, token)
    return issue.get("html_url") or issue.get("web_url")


def close_issue(
    org: str, repo: str, marker: str, *, token: str, f: "forge.Forge"
) -> bool:
    """Close the open issue with *marker*. Whether there was one."""
    issue = _marked_issue(f, org, repo, marker, token)
    if issue is None:
        return False
    method, fields = f.issue_closing()
    url = f.issues_url(org, repo, issue.get("iid") or issue["number"])
    _send(f, method, url, fields, token)
    return True


def dispatch_workflow(
    org: str,
    repo: str,
    workflow: str,
    *,
    ref: str,
    token: str,
    timeout: int = 15,
) -> int:
    """Ask the forge serving *org*/*repo* to run *workflow* on *ref*.

    Returns the HTTP status of an accepted request. Raises
    :class:`RegistryError` when the forge refuses, cannot be reached, or has
    no such endpoint (GitLab runs pipelines, not workflow files).
    """
    f = forge.of(org, repo)
    if f.is_gitlab:
        raise RegistryError(f"{f.label} cannot be asked to run a workflow file")
    url = f"{f.repo_api(org, repo)}/actions/workflows/{workflow}/dispatches"
    headers = _github_headers(_scoped_token(f, token), f=f)
    headers["Content-Type"] = "application/json"
    req = _forge_request(
        url, headers, data=json.dumps({"ref": ref}).encode(), method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return _status_of(resp, 204)
    except urllib.error.HTTPError as e:
        remaining = e.headers.get("X-RateLimit-Remaining") if e.headers else None
        raise RegistryError(
            f"{f.label} API error (HTTP {e.code})",
            status=e.code,
            rate_limited=e.code == 429 or (e.code == 403 and remaining == "0"),
        )
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise RegistryError(f"Network error: {getattr(e, 'reason', e)}")


# ── PyPI ──────────────────────────────────────────────────────────────


@dataclasses.dataclass(frozen=True)
class PyPIProbe:
    """Outcome of a credential probe against the PyPI upload endpoint.

    ``named`` records whether the probe carried the project name and version.
    A nameless probe can only prove that the credentials are accepted by the
    endpoint; a named one additionally exercises the upload form validation.

    Neither reaches the project-creation rate limiter: warehouse refuses a
    fileless upload before it looks the project up (forklift/legacy.py, "Upload
    payload does not have a file"), so creation is paced from the local ledger
    in :mod:`splent_cli.services.pypi_quota` instead.

    ``ratelimit`` is the raw ``RateLimit`` response header, when PyPI sent one.
    """

    status: int
    rate_limited: bool
    retry_after: str | None = None
    detail: str = ""
    named: bool = False
    ratelimit: str | None = None


def _multipart_body(fields: dict, boundary: str) -> bytes:
    parts = []
    for key, value in fields.items():
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
            f"{value}\r\n"
        )
    parts.append(f"--{boundary}--\r\n")
    return "".join(parts).encode()


def pypi_upload_probe(
    username: str,
    password: str,
    *,
    package: str | None = None,
    version: str | None = None,
    test: bool = False,
    timeout: int = 10,
) -> PyPIProbe:
    """Ask the upload endpoint what it thinks of this upload, right now.

    Publishes nothing: the request carries ``:action=file_upload`` and no
    distribution file, so the request is refused before any artifact can be
    stored, and the refusal is the answer we are after.

    Without *package* only the credentials are exercised (this is what
    ``check:pypi`` needs). With *package* and *version* the form carries the
    project metadata, so the upload form is validated for this name and
    version. It does NOT reach the project-creation rate limiter: warehouse
    (8e4dc6d, forklift/legacy.py) refuses the missing file before it looks the
    project up, and creation is metered after that lookup. Creation is paced
    from the local ledger in :mod:`splent_cli.services.pypi_quota` instead.

    Status codes:

      * ``400`` accepted this far, refused only for the missing file
      * ``401`` / ``403`` credentials rejected, or not allowed for this project
      * ``429`` the endpoint is rate limiting this account or this project name

    Raises :class:`RegistryError` when PyPI cannot be reached at all, so a dead
    network is never mistaken for a verdict.
    """
    upload_url = TEST_PYPI_UPLOAD_URL if test else PYPI_UPLOAD_URL
    boundary = "splentclicheck"

    fields = {":action": "file_upload", "protocol_version": "1"}
    named = bool(package)
    if named:
        # Enough valid metadata for the upload form to validate, so the request
        # reaches the project name resolution instead of being turned away for a
        # malformed form. No file is attached, so nothing can be published.
        fields.update(
            {
                "metadata_version": "2.1",
                "name": package,
                "version": (version or "0.0.0").lstrip("v"),
                "filetype": "sdist",
                "pyversion": "source",
                "md5_digest": "0" * 32,
            }
        )

    body = _multipart_body(fields, boundary)
    credentials = base64.b64encode(f"{username}:{password}".encode()).decode()

    req = urllib.request.Request(
        upload_url,
        data=body,
        headers={
            "Authorization": f"Basic {credentials}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return PyPIProbe(status=_status_of(resp), rate_limited=False, named=named)
    except urllib.error.HTTPError as e:
        headers = e.headers or {}
        retry_after = headers.get("Retry-After") if hasattr(headers, "get") else None
        ratelimit = headers.get("RateLimit") if hasattr(headers, "get") else None
        try:
            detail = (e.read() or b"").decode("utf-8", errors="replace")[:200].strip()
        except Exception:
            detail = ""
        return PyPIProbe(
            status=e.code,
            rate_limited=e.code == 429,
            retry_after=retry_after,
            detail=detail,
            named=named,
            ratelimit=ratelimit,
        )
    except (urllib.error.URLError, TimeoutError) as e:
        raise RegistryError(f"Network error: {getattr(e, 'reason', e)}")


def pypi_project_exists(package: str, timeout: int = 10) -> bool:
    """Whether *package* is already a project on PyPI.

    ``False`` means this upload would CREATE the project, which PyPI rate limits
    far more strictly than a new version of an existing project. Raises
    :class:`RegistryError` (``rate_limited`` set on 429) rather than guessing,
    because "unknown" and "new project" must never collapse into one answer.
    """
    url = f"https://pypi.org/pypi/{package}/json"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= _status_of(resp) < 300
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False
        raise RegistryError(
            f"PyPI API error (HTTP {e.code})",
            status=e.code,
            rate_limited=e.code == 429,
        )
    except (urllib.error.URLError, TimeoutError) as e:
        raise RegistryError(f"Network error: {getattr(e, 'reason', e)}")


def pypi_versions(package: str, *, strict: bool = False) -> list[str]:
    """All PyPI release versions of *package*, newest upload first.

    Quiet ``[]`` on any failure by default, which is what the historical call
    sites expect. With ``strict=True`` only a 404 (the project does not exist)
    answers ``[]``; every other failure raises :class:`RegistryError`, so a 429
    or a dead network is never rendered as "nothing is published".
    """
    url = f"https://pypi.org/pypi/{package}/json"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        if e.code == 404 or not strict:
            return []
        raise RegistryError(
            f"PyPI API error (HTTP {e.code})",
            status=e.code,
            rate_limited=e.code == 429,
        )
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        if strict:
            raise RegistryError(f"PyPI could not be read ({getattr(e, 'reason', e)})")
        return []
    releases = data.get("releases", {})

    def _latest_upload(v):
        files = releases.get(v) or []
        if not files:
            return ""
        return max(f.get("upload_time", "") for f in files)

    return sorted(releases.keys(), key=_latest_upload, reverse=True)


DOCKERHUB_API = "https://hub.docker.com/v2"


@dataclasses.dataclass(frozen=True)
class DockerProbe:
    """Outcome of a credential probe against Docker Hub."""

    status: int
    rate_limited: bool
    detail: str = ""


def dockerhub_login_probe(
    username: str, password: str, timeout: int = 10
) -> DockerProbe:
    """Ask Docker Hub whether these credentials are usable, right now.

    Pushes nothing: it only exchanges the credentials for a token. ``200`` means
    the login works, ``401`` means it does not, ``429`` means Docker Hub is
    rate limiting, which is not a credential problem.
    """
    payload = json.dumps({"username": username, "password": password}).encode()
    req = urllib.request.Request(
        f"{DOCKERHUB_API}/users/login/",
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return DockerProbe(status=_status_of(resp), rate_limited=False)
    except urllib.error.HTTPError as e:
        try:
            detail = (e.read() or b"").decode("utf-8", errors="replace")[:200].strip()
        except Exception:
            detail = ""
        return DockerProbe(status=e.code, rate_limited=e.code == 429, detail=detail)
    except (urllib.error.URLError, TimeoutError) as e:
        raise RegistryError(f"Network error: {getattr(e, 'reason', e)}")


def dockerhub_tag_exists(
    namespace: str, repo: str, tag: str, timeout: int = 10
) -> bool:
    """Whether ``namespace/repo:tag`` is already on Docker Hub.

    Raises :class:`RegistryError` rather than guessing, so "not published" is
    never invented out of a failed read.
    """
    url = f"{DOCKERHUB_API}/repositories/{namespace}/{repo}/tags/{tag}"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= _status_of(resp) < 300
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False
        raise RegistryError(
            f"Docker Hub API error (HTTP {e.code})",
            status=e.code,
            rate_limited=e.code == 429,
        )
    except (urllib.error.URLError, TimeoutError) as e:
        raise RegistryError(f"Network error: {getattr(e, 'reason', e)}")


# ── A forge's container registry (Forgejo, Gitea) ─────────────────────

#: What a manifest request accepts, so a multi-arch index answers too.
_MANIFEST_TYPES = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)


@dataclasses.dataclass(frozen=True)
class RegistryLogin:
    """Outcome of exchanging credentials for a container registry token."""

    status: int
    token: str = ""
    detail: str = ""

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300 and bool(self.token)


_CHALLENGE_RE = re.compile(r'(\w+)="([^"]*)"')


def _registry_realm(host: str, timeout: int) -> tuple[str, str]:
    """Where a registry gives its tokens, and the name it goes by there.

    ``GET /v2/`` answers it in ``WWW-Authenticate``: ghcr.io, GitLab and a
    Forgejo each name another address. Forgejo's when it does not say.
    """
    fallback = f"https://{host}/v2/token", "container_registry"
    req = urllib.request.Request(
        f"https://{host}/v2/", headers={"User-Agent": USER_AGENT}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout):
            return fallback
    except urllib.error.HTTPError as e:
        asked = dict(
            _CHALLENGE_RE.findall((e.headers or {}).get("WWW-Authenticate", ""))
        )
    except (urllib.error.URLError, TimeoutError):
        return fallback
    realm = asked.get("realm", "")
    # The credentials go there, so never in the clear.
    if not realm.startswith("https://"):
        return fallback
    return realm, asked.get("service") or host


def registry_login(
    host: str,
    username: str,
    secret: str,
    *,
    scope: str | None = None,
    timeout: int = 10,
) -> RegistryLogin:
    """Exchange credentials for a token where *host* says to.

    The Docker token flow every registry speaks. It pushes nothing. ``200``
    with a token means ``docker login`` would work, ``401`` means the
    credentials are wrong.
    """
    realm, service = _registry_realm(host, timeout)
    query = "service=" + urllib.parse.quote(service)
    if scope:
        query += "&scope=" + urllib.parse.quote(scope, safe=":,/")
    basic = base64.b64encode(f"{username}:{secret}".encode()).decode()
    req = urllib.request.Request(
        f"{realm}?{query}",
        headers={"Authorization": f"Basic {basic}", "User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = _status_of(resp)
            try:
                data = json.loads(resp.read() or b"{}")
            except ValueError:
                data = {}
            token = str(data.get("token") or data.get("access_token") or "")
            return RegistryLogin(status=status, token=token)
    except urllib.error.HTTPError as e:
        try:
            detail = (e.read() or b"").decode("utf-8", errors="replace")[:200].strip()
        except Exception:
            detail = ""
        return RegistryLogin(status=e.code, detail=detail)
    except (urllib.error.URLError, TimeoutError) as e:
        raise RegistryError(f"Network error: {getattr(e, 'reason', e)}")


def registry_tag_exists(
    host: str, repository: str, tag: str, token: str, timeout: int = 10
) -> bool:
    """Whether ``<host>/<repository>:<tag>`` is already in the registry.

    Raises :class:`RegistryError` rather than guessing, so "not published" is
    never invented out of a failed read.
    """
    req = urllib.request.Request(
        f"https://{host}/v2/{repository}/manifests/{tag}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": _MANIFEST_TYPES,
            "User-Agent": USER_AGENT,
        },
        method="HEAD",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= _status_of(resp) < 300
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False
        raise RegistryError(
            f"registry error (HTTP {e.code})",
            status=e.code,
            rate_limited=e.code == 429,
        )
    except (urllib.error.URLError, TimeoutError) as e:
        raise RegistryError(f"Network error: {getattr(e, 'reason', e)}")


def pypi_version_exists(package: str, version: str, *, strict: bool = False) -> bool:
    """Check one version against the per-version endpoint (not CDN-cached).

    Quiet by default (the historical behavior every call site relies on): any
    non-404 error counts as "exists" and a dead network counts as "does not".
    With ``strict=True`` the ambiguity is raised as a :class:`RegistryError`
    instead, a 429 must never be reported as "already published".
    """
    url = f"https://pypi.org/pypi/{package}/{version}/json"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status == 200
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False
        if strict:
            raise RegistryError(
                f"PyPI API error (HTTP {e.code})",
                status=e.code,
                rate_limited=e.code == 429,
            )
        return True
    except (urllib.error.URLError, TimeoutError) as e:
        if strict:
            raise RegistryError(f"Network error: {getattr(e, 'reason', e)}")
        return False
