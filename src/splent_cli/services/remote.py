"""Where features live, behind one interface.

A command never asks which forge a feature is on, which API it speaks or
which variable holds its token. It looks the repository up and asks it what
it needs, the way ``go get`` calls ``modfetch.Lookup(path)`` and gets a
``Repo`` with ``Versions`` and ``Latest`` whether the module is on GitHub,
GitLab or a plain git server.

    repo = remote.lookup("github.com/acme/splent_feature_notes@v1.0.0")
    repo.latest()                   # "v1.0.0"
    repo.read_file("pyproject.toml", "v1.0.0")
    repo.publish("v1.1.0", notes="...")

What a repository needs to authenticate is its :class:`Account`. Errors say
what to do about them (``Set SPLENT_TOKEN_github_com to ...``), so no
command composes that sentence itself.

This module is the only public way in. ``utils.forge`` (which host, which
kind, which variables), ``utils.git_url`` (SSH or HTTPS) and the forge half
of ``services.registry`` (the HTTP calls) sit behind it, and an architecture
test keeps commands from reaching past it.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping

from splent_cli.services import registry
from splent_cli.utils import forge as _forge
from splent_cli.utils import git_url as _git_url

#: What a clone ends in. See :meth:`Repository.clone`.
CLONE_SUCCESS = _git_url.CLONE_SUCCESS
CLONE_REF_NOT_FOUND = _git_url.CLONE_REF_NOT_FOUND
CLONE_FAILED = _git_url.CLONE_FAILED

ReleaseResult = registry.ReleaseResult


class RemoteError(registry.RegistryError):
    """A request to the host of a repository failed.

    ``str()`` carries the remedy when there is one, so a command prints the
    error and is done. ``status`` and ``rate_limited`` say what happened.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        rate_limited: bool = False,
        hint: str = "",
    ):
        super().__init__(message, status=status, rate_limited=rate_limited)
        self.message = message
        self.hint = hint

    def __str__(self) -> str:
        if not self.hint:
            return self.message
        message = self.message.rstrip()
        if message and message[-1] not in ".!?":
            message += "."
        return f"{message} {self.hint}".strip()


#: A reference that names no host it can read, or a bad forges table.
BadReference = _forge.ForgeConfigError


# ---------------------------------------------------------------------------
# Accounts: who you are on a host
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Account:
    """Your credentials on one host, and what to say when they are missing."""

    _forge: _forge.Forge

    @property
    def host(self) -> str:
        return self._forge.host

    @property
    def name(self) -> str:
        """How a message names the host: ``GitHub``, ``GitLab`` or the host."""
        return self._forge.label

    @property
    def token_var(self) -> str:
        """The variable to set for a token here."""
        return self._forge.token_env_name()

    @property
    def user_var(self) -> str:
        return self._forge.user_env_name()

    @property
    def token(self) -> str | None:
        return self._forge.token()

    @property
    def user(self) -> str | None:
        return self._forge.user()

    @property
    def write_scope(self) -> str:
        """The token scope that allows pushing and creating releases."""
        if self._forge.is_github:
            return "repo"
        if self._forge.is_gitlab:
            return "api"
        return "write:repository"

    @property
    def token_page(self) -> str:
        """Where a user creates a token on this host."""
        if self._forge.is_github:
            return f"https://{self.host}/settings/tokens"
        if self._forge.is_gitlab:
            return f"https://{self.host}/-/user_settings/personal_access_tokens"
        return f"https://{self.host}/user/settings/applications"

    @property
    def token_example(self) -> str:
        """What a token looks like here, for setup instructions."""
        if self._forge.is_github:
            return "ghp_xxxxxxxxxxxxxxxxxxxxxxxxxxxx"
        if self._forge.is_gitlab:
            return "glpat-xxxxxxxxxxxxxxxxxxxx"
        return "x" * 40

    @property
    def token_scopes(self) -> tuple[str, ...]:
        """Every scope a token needs to release here, images included."""
        if self._forge.is_github:
            return ("repo", "write:packages")
        if self._forge.is_gitlab:
            return ("api", "write_registry")
        return ("write:repository", "write:organization", "write:package")

    @property
    def shadowing_vars(self) -> tuple[str, ...]:
        """Variables read before :attr:`user_var` and :attr:`token_var`.

        A value left in one of them wins over what a command writes to the
        variables a user is told to set.
        """
        f = self._forge
        users, tokens = f.user_envs, f.token_envs
        user_var, token_var = self.user_var, self.token_var
        before_user = users[: users.index(user_var)] if user_var in users else ()
        before_token = tokens[: tokens.index(token_var)] if token_var in tokens else ()
        return tuple(before_user) + tuple(before_token)

    @property
    def api(self) -> str:
        """The base URL of this host's API, for messages about it."""
        return self._forge.api

    @property
    def registry_host(self) -> str:
        """The container registry this host serves (``ghcr.io`` on GitHub)."""
        return self._forge.registry or self.host

    @property
    def files_images_in_projects(self) -> bool:
        """Whether an image belongs to a repository, not to its owner."""
        return self._forge.is_gitlab

    @property
    def is_default(self) -> bool:
        return self.host == _forge.default().host

    def hint(
        self, purpose: str = "raise the rate limit and read private repositories"
    ) -> str:
        """``Set <var> to <purpose>.``, or ``""`` when a token is set."""
        return "" if self.token else f"Set {self.token_var} to {purpose}."

    def missing(self, purpose: str = "") -> str:
        """The sentence for an operation that cannot run without a token."""
        tail = f" to {purpose}" if purpose else ""
        return f"{self.token_var} is not set{tail}."

    def scope_hint(self) -> str:
        """The sentence for a token the host refused."""
        return f"Set {self.token_var} to a token with the {self.write_scope} scope."

    def whoami(self) -> dict | None:
        """The account behind the token, ``None`` without one or on 404."""
        token = self.token
        if not token:
            return None
        return _call(self, registry.github_user, token, f=self._forge)

    def rate_limit(self) -> dict | None:
        """``{"limit", "remaining", "reset"}``, or ``None`` where hosts do not say."""
        return _call(self, registry.github_rate_limit, self.token, f=self._forge)


def account(ref: str | None = None, name: str | None = None) -> Account:
    """The account for a feature (``ref`` and optional ``name``), else the default host."""
    if ref is None:
        return Account(_forge.default())
    return lookup(ref, name).account


def accounts() -> list[Account]:
    """The default host and every host the active product uses, once each."""
    return [Account(f) for f in _forge.known()]


def account_for_host(host: str) -> Account:
    """The account on *host*, known to the product or not."""
    return Account(_forge.for_host(host))


def is_credential_var(name: str) -> bool:
    """Whether *name* is a variable some host reads a user or token from."""
    if name.startswith((_forge.TOKEN_PREFIX, _forge.USER_PREFIX)):
        return True
    if name in ("SPLENT_FORGE_TOKEN", "SPLENT_FORGE_USER"):
        return True
    vendor = {
        v
        for table in (_forge._VENDOR_TOKENS, _forge._VENDOR_USERS)
        for names in table.values()
        for v in names
    }
    if name in vendor:
        return True
    return any(name in a._forge.token_envs + a._forge.user_envs for a in accounts())


# ---------------------------------------------------------------------------
# Repositories
# ---------------------------------------------------------------------------


def _call(acct: Account, fn, *args, **kwargs):
    """Run a registry call and add the account's remedy to its failure."""
    try:
        return fn(*args, **kwargs)
    except RemoteError:
        raise
    except registry.RegistryError as e:
        hint = ""
        if not acct.token and (e.rate_limited or e.status in (401, 403, 404)):
            hint = acct.hint()
        elif acct.token and e.status in (401, 403) and not e.rate_limited:
            hint = acct.scope_hint()
        raise RemoteError(
            str(e), status=e.status, rate_limited=e.rate_limited, hint=hint
        ) from e


@dataclasses.dataclass(frozen=True)
class Repository:
    """One feature repository, on whichever host it lives."""

    namespace: str
    name: str
    _explicit_token: str | None = dataclasses.field(
        default=None, compare=False, repr=False
    )
    _pinned_host: str | None = dataclasses.field(default=None, repr=False)

    @property
    def _forge(self) -> _forge.Forge:
        if self._pinned_host:
            return _forge.for_host(self._pinned_host)
        return _forge.of(self.namespace, self.name)

    def _on(self) -> dict:
        # A pinned repository names its host to every call; the others let
        # the registry resolve it, as before.
        return {"f": self._forge} if self._pinned_host else {}

    def with_token(self, token: str | None) -> Repository:
        """This repository, asked with *token* instead of its account's.

        For a token the user set for one repository on purpose, such as a
        mirror's. ``None`` or ``""`` keeps the account's.
        """
        return dataclasses.replace(self, _explicit_token=token or None)

    @property
    def credential(self) -> str | None:
        """The token requests to this repository carry. Never printed."""
        return self._explicit_token or self.account.token

    @property
    def account(self) -> Account:
        return Account(self._forge)

    @property
    def host(self) -> str:
        return self._forge.host

    @property
    def path(self) -> str:
        return f"{self.namespace}/{self.name}"

    @property
    def source(self) -> str:
        """``host/namespace/name``, the reference that names where it lives."""
        return f"{self.host}/{self.path}"

    @property
    def ref(self) -> str:
        """The shortest reference that means this repository to anyone.

        ``namespace/name`` on SPLENT's own forge, ``host/namespace/name``
        anywhere else, the way Terraform writes ``hashicorp/aws`` for its
        public registry and the full address for every other one. It does
        not depend on the reader's ``SPLENT_FORGE_*``, so it can be
        published.
        """
        if self.host == _forge.DEFAULT_HOST:
            return self.path
        return self.source

    @property
    def web_url(self) -> str:
        return self._forge.web_url(self.namespace, self.name)

    @property
    def ssh_url(self) -> str:
        return self._forge.ssh_url(self.namespace, self.name)

    @property
    def https_url(self) -> str:
        """The HTTPS clone URL, with no credential in it."""
        return self._forge.https_url(self.namespace, self.name)[0]

    def git_env(self, url: str) -> dict[str, str]:
        """:func:`batch_env`, with this repository's own token for *url*.

        The empty header drops the ones git already holds for the host, which
        it would send as well.
        """
        env = batch_env()
        credential = self._explicit_token and self._forge.basic_credential(
            self._explicit_token
        )
        if credential:
            index = int(env.get("GIT_CONFIG_COUNT") or 0)
            for value in ("", f"Authorization: Basic {credential}"):
                env[f"GIT_CONFIG_KEY_{index}"] = f"http.{url}.extraHeader"
                env[f"GIT_CONFIG_VALUE_{index}"] = value
                index += 1
            env["GIT_CONFIG_COUNT"] = str(index)
        return env

    def _token(self, anonymous: bool) -> str | None:
        # An empty token is an anonymous request; None would let some calls
        # pick the host's token up on their own.
        return "" if anonymous else self.credential

    # ── reading ───────────────────────────────────────────────────────

    def info(self, *, anonymous: bool = False) -> dict | None:
        """Repository metadata (``html_url``, ``description``, ``permissions``...)."""
        return _call(
            self.account,
            registry.fetch_repo,
            self.namespace,
            self.name,
            self._token(anonymous),
            **self._on(),
        )

    def exists(self, *, anonymous: bool = False) -> bool:
        return self.info(anonymous=anonymous) is not None

    def forked_from(self) -> Repository | None:
        """The repository this one is a fork of, on the same host."""
        parent = ((self.info() or {}).get("parent") or {}).get("full_name") or ""
        namespace, _, name = parent.rpartition("/")
        return at(self.host, namespace, name) if namespace else None

    def has_code(self) -> bool:
        """Whether it is there and its code too. GitLab answers for a fork
        while it is still copying it, and git finds no repository then."""
        data = self.info()
        if data and data.get("import_status") == "failed":
            raise RemoteError(f"{self.account.name} could not copy {self.path}.")
        return data is not None and data.get("import_status") not in (
            "scheduled",
            "started",
        )

    def can_push(self) -> bool | None:
        """Whether the token may push here. ``None`` when the host does not say."""
        if not self.credential:
            return None
        try:
            data = self.info()
        except RemoteError:
            return None
        perms = (data or {}).get("permissions")
        if not isinstance(perms, dict) or "push" not in perms:
            return None
        return bool(perms["push"])

    def read_file(self, path: str, rev: str | None = None) -> str | None:
        """*path* at *rev* (the default branch when omitted). ``None`` if absent."""
        return _call(
            self.account,
            registry.fetch_file,
            self.namespace,
            self.name,
            path,
            ref=rev,
            token=self.credential,
        )

    def tags(self, *, max_pages: int = 50, anonymous: bool = False) -> list[str]:
        """Every tag name, newest first as the host lists them."""
        return _call(
            self.account,
            registry.list_tags,
            self.namespace,
            self.name,
            self._token(anonymous),
            max_pages=max_pages,
        )

    def versions(self, *, limit: int | None = None, quiet: bool = True) -> list[str]:
        """Semver tags, highest first. ``quiet`` turns failures into ``[]``."""
        return _call(
            self.account,
            registry.list_semver_tags,
            self.namespace,
            self.name,
            self.credential,
            limit=limit,
            quiet=quiet,
        )

    def latest(self, *, strict: bool = False, anonymous: bool = False) -> str | None:
        """The highest semver tag. ``strict`` raises instead of answering ``None``."""
        return _call(
            self.account,
            registry.latest_semver_tag,
            self.namespace,
            self.name,
            self._token(anonymous),
            strict=strict,
        )

    def has_tag(self, tag: str) -> bool:
        return _call(
            self.account,
            registry.github_tag_exists,
            self.namespace,
            self.name,
            tag,
            self.credential,
            **self._on(),
        )

    def release(self, tag: str) -> dict | None:
        """The release published for *tag* (``html_url``, ``body``...), or ``None``."""
        return _call(
            self.account,
            registry.github_release_by_tag,
            self.namespace,
            self.name,
            tag,
            self.credential,
            **self._on(),
        )

    def released_tags(self) -> set[str]:
        """Every tag that has a published release."""
        return _call(
            self.account,
            registry.list_release_tags,
            self.namespace,
            self.name,
            self.credential,
        )

    # ── writing ───────────────────────────────────────────────────────

    def publish(
        self,
        tag: str,
        *,
        name: str | None = None,
        notes: str = "",
        draft: bool = False,
        prerelease: bool = False,
        generate_notes: bool = False,
        timeout: int = 30,
    ) -> ReleaseResult:
        """Create the release for *tag*. The result says created, already there or why not."""
        token = self.credential
        if not token:
            raise RemoteError(
                self.account.missing(f"create releases on {self.account.name}")
            )
        return registry.github_create_release(
            self.namespace,
            self.name,
            tag=tag,
            name=name or tag,
            body=notes,
            token=token,
            draft=draft,
            prerelease=prerelease,
            timeout=timeout,
            generate_notes=generate_notes,
            **self._on(),
        )

    def run_workflow(
        self, workflow: str, *, ref: str = "main", timeout: int = 15
    ) -> int:
        """Ask the host to run CI *workflow* (a file name) on *ref*. The HTTP status.

        Raises :class:`RemoteError` without a token, when refused, or where
        the host cannot be asked to run one.
        """
        token = self.credential
        if not token:
            raise RemoteError(
                self.account.missing(f"run workflows on {self.account.name}")
            )
        return _call(
            self.account,
            registry.dispatch_workflow,
            self.namespace,
            self.name,
            workflow,
            ref=ref,
            token=token,
            timeout=timeout,
        )

    def pull_request(self, number: int) -> dict | None:
        """A pull request of this repository, ``None`` when it has no such one."""
        return _call(
            self.account,
            registry.fetch_pull_request,
            self.namespace,
            self.name,
            number,
            self.credential,
            f=self._forge,
        )

    def pull_request_ref(self, number: int) -> str:
        return self._forge.pull_request_ref(number)

    def new_pull_request_url(self, branch: str, base: str) -> str:
        return self._forge.new_pull_request_url(
            self.namespace, self.name, branch=branch, base=base
        )

    def open_pull_request(
        self, *, title: str, body: str, branch: str, base: str
    ) -> str | None:
        """Open the pull request of *branch*, a branch of this repository. Its
        page, or ``None`` when that branch has one already."""
        if not self.credential:
            raise RemoteError(self.account.missing("open the pull request"))
        return _call(
            self.account,
            registry.create_pull_request,
            self.namespace,
            self.name,
            title=title,
            body=body,
            branch=branch,
            base=base,
            token=self.credential,
            f=self._forge,
        )

    def keep_issue(self, marker: str, *, title: str, body: str) -> str | None:
        """Leave one open issue with *marker*, a text nobody sees, saying this.
        Its page."""
        if not self.credential:
            raise RemoteError(self.account.missing("open the issue"))
        return _call(
            self.account,
            registry.keep_issue,
            self.namespace,
            self.name,
            marker,
            title=title,
            body=body,
            token=self.credential,
            f=self._forge,
        )

    def close_issue(self, marker: str) -> bool:
        """Close the issue :meth:`keep_issue` left. Whether there was one."""
        if not self.credential:
            raise RemoteError(self.account.missing("close the issue"))
        return _call(
            self.account,
            registry.close_issue,
            self.namespace,
            self.name,
            marker,
            token=self.credential,
            f=self._forge,
        )

    def fork(self, org: str | None = None) -> Repository:
        """Fork into the token's account, or into *org*. The fork may take a
        moment to fill."""
        acct = self.account
        if not acct.token:
            raise RemoteError(acct.missing("fork"))
        into = {"into": org} if org else {}
        data = _call(
            acct, registry.create_fork, self.namespace, self.name, acct.token, **into
        )
        owner = ((data or {}).get("owner") or {}).get("login") or org or acct.user
        if not owner:
            raise RemoteError(f"{acct.name} did not say where the fork is.")
        _forge.note_origin(acct.host, owner, self.name)
        return Repository(owner, self.name)

    # ── git ───────────────────────────────────────────────────────────

    def clone(
        self, dest: str, rev: str | None = None, depth: int | None = 1
    ) -> tuple[str, str, str]:
        """Clone into *dest* over SSH, else HTTPS with the token, never storing it.

        ``depth=None`` clones the whole history.

        Returns ``(outcome, url, stderr)`` with outcome ``CLONE_SUCCESS``,
        ``CLONE_REF_NOT_FOUND`` (reachable, *rev* missing) or ``CLONE_FAILED``.
        """
        return _git_url.clone(self.namespace, self.name, dest, ref=rev, depth=depth)

    def clone_urls(self) -> list[str]:
        """The URLs a clone may use, in order, without credentials."""
        return [self.ssh_url, self.https_url]

    def git_url(self) -> tuple[str, str]:
        """``(url, transport)`` to set as a remote or install from."""
        return _git_url.build_git_url(self.namespace, self.name)


def lookup(ref: str, name: str | None = None) -> Repository:
    """The repository of a feature.

    *ref* is a feature reference (``host/ns/repo@v``, ``ns/repo``, ``repo``)
    or, with *name*, a namespace. A host in the reference is remembered, so
    later calls for the same repository go to the same place.
    """
    if name is not None:
        return Repository(ref, name)
    local = _forge.note_source(ref).split("@", 1)[0]
    if "/" in local:
        namespace, repo = local.split("/", 1)
    else:
        namespace, repo = "splent-io", local
    return Repository(namespace, repo)


def at(host: str, namespace: str, name: str) -> Repository:
    """The repository *namespace/name* on *host*, without remembering it.

    For a copy kept somewhere else, such as a mirror, which may share its
    namespace and name with the repository a command is working on.
    :meth:`Repository.info`, :meth:`~Repository.has_tag`,
    :meth:`~Repository.release` and
    :meth:`~Repository.publish` go to *host*.
    """
    return Repository(namespace, name, _pinned_host=host)


def from_url(url: str) -> Repository | None:
    """The repository a git remote URL points at, or ``None``."""
    parsed = _forge.parse_remote_url(url)
    if parsed is None:
        return None
    namespace, repo = parsed
    found = _forge.of_remote(url)
    if found is not None:
        _forge.note_origin(found.host, namespace, repo)
    return Repository(namespace, repo)


# ---------------------------------------------------------------------------
# Namespaces
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Namespace:
    """An organization, group or user on its host."""

    name: str

    @property
    def account(self) -> Account:
        return Account(_forge.of(self.name))

    @property
    def host(self) -> str:
        return self.account.host

    def repositories(self) -> list[dict] | None:
        """Every repository the token can see. ``None`` if the namespace is not there."""
        return _call(
            self.account, registry.list_org_repos, self.name, self.account.token
        )

    def repository(self, name: str) -> Repository:
        return Repository(self.name, name)


def check_sources(data: dict) -> list[str]:
    """What is wrong with where a parsed product says its features come from.

    Reports a ``[tool.splent] forge`` or ``[tool.splent.forges]`` entry the
    CLI cannot use, a reference it cannot read, and one repository declared
    from two hosts: the cache and the package are keyed by namespace and
    repository, so the product could only ever hold one of them. Like
    ``go mod verify``, it reports and changes nothing.
    """
    problems: list[str] = []
    try:
        _forge.product_state(data)
    except _forge.ForgeConfigError as exc:
        problems.append(str(exc))
    splent = (data.get("tool") or {}).get("splent") or {}
    declared = splent.get("forge")
    try:
        fallback = _forge._clean_host(declared) if isinstance(declared, str) else None
    except _forge.ForgeConfigError:
        fallback = None
    fallback = fallback or _forge.default().host
    seen: dict[str, tuple[str, str]] = {}
    reported: set[str] = set()
    for key, entries in splent.items():
        if not (key == "features" or key.startswith("features_")):
            continue
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, str):
                continue
            try:
                host, local = _forge.split_source(entry)
            except _forge.ForgeConfigError:
                continue  # already reported by product_state
            ns, repo = _forge._entry_key(local)
            origin = host or fallback
            k = _forge.namespace_key(ns, repo)
            if k not in seen:
                seen[k] = (origin, entry)
                continue
            first_origin, first_entry = seen[k]
            if first_origin != origin and k not in reported:
                reported.add(k)
                problems.append(
                    f"{ns}/{repo} is declared from two hosts ({first_entry} and "
                    f"{entry}); a product can hold only one of them"
                )
    return problems


def chosen_by_variable() -> str | None:
    """The host SPLENT_FORGE_HOST puts in the place of SPLENT's own, if any."""
    return _forge.chosen_by_variable()


def namespace(name: str) -> Namespace:
    """An organization, as ``acme`` (the default host) or ``github.com/acme``."""
    host, _, rest = name.partition("/")
    if rest and "/" not in rest and _forge._looks_like_host(host):
        _forge.note_origin(host, rest)
        return Namespace(rest)
    return Namespace(name)


# ---------------------------------------------------------------------------
# Credentials for processes
# ---------------------------------------------------------------------------


def git_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Environment entries that let git and pip reach every host with a token.

    Each token goes to its own host only, for this process only.
    """
    return _forge.git_auth_env(base)


def batch_env() -> dict[str, str]:
    """This process's environment for a git that fails instead of asking.

    No credential prompt, SSH in batch mode, English messages, and every
    host's token for HTTPS, so an unreachable remote errors at once.
    """
    return _git_url._non_interactive_env()


def transports() -> tuple[str, ...]:
    """``ssh`` and ``https``, in the order git tries them on this machine."""
    return _git_url.clone_transports()


def redact(text: str) -> str:
    """*text* with every token of every host masked."""
    return _forge.redact_credentials(text)


def image_build_args() -> dict[str, str]:
    """What an image build needs to know about the default host."""
    return _forge.build_settings()
