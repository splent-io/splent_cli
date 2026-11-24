"""
Shared Git URL + clone helpers for SPLENT CLI.

Where the repos live (host, SSH port, token) is not decided here: every URL
comes from :mod:`splent_cli.utils.forge`, so the same helpers drive github.com
(the default) or a self-hosted Forgejo on a non-standard SSH port.

Two related concerns live here:

1. clone(), preferred for fetching feature code into the workspace
   (feature:clone, and therefore product:resolve / product:sync / feature:fork).
   Always tries SSH first and, if SSH cannot reach the repo, falls back to HTTPS
   (authenticated with the forge token if set, otherwise anonymous). The token
   never goes into the URL: it reaches git per command through
   ``forge.git_auth_env()``, so no ``.git/config`` keeps it. The SSH-vs-HTTPS decision
   is made PER REPO from the actual clone result, NOT from a global probe.

   Why per-repo and not a global `ssh -T git@<forge host>` probe: that probe only
   proves the user can authenticate to the forge *at all*, not that their key can
   read a specific private repo (e.g. a feature in an org they are not a member
   of). The old global probe made splent commit to SSH and then fail, instead of
   trying HTTPS, exactly the "it worked for me, not for the room" failure mode.

   The one thing remembered across repos is the opposite case: a host whose SSH
   refused this machine's key outright (``Permission denied (publickey)``) or
   could not be connected to at all. That answer is the same for every repo of
   the host, so for the rest of the process its clones go straight to HTTPS and
   the user is told once, instead of once per repo of a 47-repo sync.

2. build_git_url() / _ssh_available(), legacy single-url builder still used by
   the release / install / upgrade / unlock paths. Kept for compatibility.
"""

import os
import shutil
import subprocess
import threading
from urllib.parse import urlsplit, urlunsplit

import click

from splent_cli.utils import forge
from splent_cli.utils.proc import CommandTimeout, run


# ---------------------------------------------------------------------------
# URL builders
# ---------------------------------------------------------------------------


def ssh_url(namespace: str, repo: str) -> str:
    """SSH clone URL on the forge serving *namespace*/*repo*."""
    return forge.ssh_url(namespace, repo)


def https_url(namespace: str, repo: str) -> tuple[str, str]:
    """Return (real_url, display_url). Neither contains the token."""
    return forge.https_url(namespace, repo)


def namespace_spellings(namespace: str) -> list[str]:
    """The namespace as written, then the hosting spelling of it.

    A feature entry carries the PYTHON namespace (``splent_io``) while the
    repository lives under the hosting org (``splent-io``), and the two are
    the same thing: normalize_namespace() turns one into the other for cache
    paths. A pinned entry therefore names an org that does not exist as
    written, so the underscore spelling is tried first, as given, and the
    hyphen spelling after it.
    """
    spellings = [namespace]
    hyphenated = namespace.replace("_", "-")
    if hyphenated != namespace:
        spellings.append(hyphenated)
    return spellings


#: Restricts clones to one transport. Unset tries SSH, then HTTPS. ``https``
#: is for machines with no SSH key (a CI runner, a server): every clone there
#: tried SSH twice and waited for it to fail first.
CLONE_TRANSPORT_ENV = "SPLENT_CLONE_TRANSPORT"


def clone_transports() -> tuple[str, ...]:
    """The transports clones may use, in order."""
    wanted = os.getenv(CLONE_TRANSPORT_ENV, "").strip().lower()
    if wanted in ("ssh", "https"):
        return (wanted,)
    return ("ssh", "https")


def candidate_urls(namespace: str, repo: str) -> list[tuple[str, str, str]]:
    """Ordered clone candidates: SSH first, then HTTPS, per namespace spelling.

    Each item is (real_url, display_url, transport). SPLENT_CLONE_TRANSPORT
    limits them to one transport.
    """
    allowed = clone_transports()
    candidates: list[tuple[str, str, str]] = []
    for spelling in namespace_spellings(namespace):
        ssh = ssh_url(spelling, repo)
        https_real, https_display = https_url(spelling, repo)
        if "ssh" in allowed:
            candidates.append((ssh, ssh, "ssh"))
        if "https" in allowed:
            candidates.append((https_real, https_display, "https"))
    return candidates


# ---------------------------------------------------------------------------
# git stderr classification
# ---------------------------------------------------------------------------


def _is_ref_not_found(stderr_lc: str) -> bool:
    """The repo was reached but the requested tag/branch does not exist."""
    return (
        "remote branch" in stderr_lc and "not found" in stderr_lc
    ) or "could not find remote branch" in stderr_lc


def _is_access_or_network(stderr_lc: str) -> bool:
    """Auth / permission / network failure, a different transport may help."""
    return any(
        t in stderr_lc
        for t in (
            "authentication failed",
            "permission denied",
            "could not read from remote repository",
            "repository not found",
            "could not resolve host",
            "connection timed out",
            "connection refused",
            "network is unreachable",
            "failed to connect",
            "ssl",
            "tls",
        )
    )


def _ssh_refused_by_host(stderr_lc: str) -> bool:
    """SSH failed for the whole host, not for this one repo.

    The key was refused before any repo was asked for, or there was no
    connection at all. A key the host accepts but that cannot read one repo
    gets a different answer ("repository not found", "access denied"), which
    stays a per-repo failure.
    """
    return any(
        t in stderr_lc
        for t in (
            "permission denied (publickey",
            "host key verification failed",
            "could not resolve hostname",
            "connection refused",
            "connection timed out",
            "no route to host",
            "network is unreachable",
        )
    )


# ---------------------------------------------------------------------------
# SSH hosts this process has given up on
# ---------------------------------------------------------------------------

_ssh_down: set[str] = set()
_ssh_down_lock = threading.Lock()


def forget_ssh_hosts() -> None:
    """Try SSH again on every host. For tests and long-lived callers."""
    with _ssh_down_lock:
        _ssh_down.clear()


def _ssh_host(url: str) -> str:
    """``host`` or ``host:port`` of an SSH clone URL, in either spelling."""
    if "://" in url:
        return urlsplit(url).netloc.rsplit("@", 1)[-1]
    return url.rsplit("@", 1)[-1].split(":", 1)[0]


def _ssh_failed(url: str, stderr: str, *, https_next: bool) -> None:
    """Say that SSH could not clone *url*, once per host when the host refused it.

    A host-wide refusal is remembered only when HTTPS is there to take over;
    with SPLENT_CLONE_TRANSPORT=ssh every repo keeps its own attempt and error.
    """
    stderr_lc = stderr.lower()
    if https_next and _ssh_refused_by_host(stderr_lc):
        host = _ssh_host(url)
        with _ssh_down_lock:
            if host in _ssh_down:
                return
            _ssh_down.add(host)
        why = (
            "refused this machine's key"
            if "publickey" in stderr_lc
            else "cannot be reached"
        )
        click.secho(
            f"  SSH to {host} {why}: the clones of this run use HTTPS. "
            f"Set {CLONE_TRANSPORT_ENV}=https to skip SSH.",
            fg="yellow",
        )
        return
    if https_next:
        click.secho("  SSH could not reach the repo, trying HTTPS...", fg="yellow")


# ---------------------------------------------------------------------------
# Clone with SSH-first, HTTPS-fallback (decided per repo)
# ---------------------------------------------------------------------------

CLONE_SUCCESS = "success"  # cloned OK
CLONE_REF_NOT_FOUND = "ref_not_found"  # repo reachable, ref missing
CLONE_FAILED = "failed"  # no transport could reach the repo

# Upper bound for one clone attempt. git's own low-speed limit (below) catches
# a transfer that stalls; this catches a server that never answers at all.
CLONE_TIMEOUT = 600


def _non_interactive_env() -> dict:
    """An environment where git fails instead of asking.

    Every credential prompt git can raise is turned into an error:
    GIT_TERMINAL_PROMPT stops the username and password questions, and
    SSH_ASKPASS with a batch-mode command stops the host-key and passphrase
    ones. Trying several candidate URLs only works if a wrong one comes back
    quickly.

    It also carries the forge credential (``forge.git_auth_env()``), so an
    HTTPS candidate is authenticated without a token in its URL.
    """
    env = dict(os.environ)
    # Read git's own errors, not the user's locale. _is_ref_not_found() and
    # _is_access_or_network() below classify by matching English phrases, so on
    # a translated git ("No se pudo encontrar la rama remota") a missing tag was
    # read as an unreachable repo: clone() returned CLONE_FAILED instead of
    # CLONE_REF_NOT_FOUND and the caller never retried on the default branch.
    env["LC_ALL"] = "C"
    env["LANG"] = "C"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = ""
    env["SSH_ASKPASS"] = ""
    env.setdefault(
        "GIT_SSH_COMMAND",
        "ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10",
    )
    env.update(forge.git_auth_env(env))
    return env


def _remove_partial_clone(dest: str, existed_before: bool) -> None:
    """Remove what a failed clone attempt left at ``dest``, and nothing else.

    A directory that was there before the call is not ours to delete: git
    refuses to clone into a non-empty one, and an empty one is left empty.
    """
    if os.path.islink(dest):
        return
    if not existed_before:
        shutil.rmtree(dest, ignore_errors=True)
        return
    if not os.path.isdir(dest):
        return
    # It was an empty directory before the attempt, so whatever is in it now
    # came from git.
    for entry in os.listdir(dest):
        path = os.path.join(dest, entry)
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path, ignore_errors=True)
        else:
            try:
                os.unlink(path)
            except OSError:
                pass


def clone(
    namespace: str,
    repo: str,
    dest: str,
    ref: str | None = None,
    depth: int | None = 1,
) -> tuple[str, str, str]:
    """Clone <namespace>/<repo> into ``dest``, trying SSH then HTTPS.

    ``depth=None`` clones the whole history, for a checkout someone works in.

    Returns ``(outcome, display_url, stderr)``:
      * ``CLONE_SUCCESS``, cloned; ``display_url`` is the transport used.
      * ``CLONE_REF_NOT_FOUND``, a transport reached the repo but ``ref`` is
                                  missing; the caller may retry with ``ref=None``
                                  to get the default branch.
      * ``CLONE_FAILED``, neither SSH nor HTTPS could reach the repo
                                  (``stderr`` holds the last error).
    """
    last_stderr = ""
    existed_before = os.path.lexists(dest)
    if existed_before and (
        os.path.islink(dest) or not os.path.isdir(dest) or os.listdir(dest)
    ):
        # git cannot clone here, and what is there is not ours to clean up.
        return CLONE_FAILED, "", f"destination path '{dest}' already exists"
    candidates = candidate_urls(namespace, repo)
    for i, (real_url, display_url, transport) in enumerate(candidates):
        if transport == "ssh" and _ssh_host(real_url) in _ssh_down:
            continue  # the host refused SSH earlier in this process
        https_next = any(t == "https" for _, _, t in candidates[i + 1 :])
        cmd = [
            "git",
            "-c",
            "advice.detachedHead=false",
            # Give up on a transfer slower than 1000 bytes/s for 30 s, so a
            # forge that accepts the connection and then goes silent fails
            # this candidate instead of hanging the command.
            "-c",
            "http.lowSpeedLimit=1000",
            "-c",
            "http.lowSpeedTime=30",
            "clone",
        ]
        if depth:
            cmd += ["--depth", str(depth)]
        if ref:
            cmd += ["--branch", ref]
        cmd += ["--quiet", real_url, dest]

        # Never let git stop and ask. Over HTTPS, a forge cannot tell a
        # repository that does not exist from one that is private and
        # unauthenticated, so it answers both with a username prompt. A
        # candidate that is simply the wrong spelling would then hang the
        # command instead of failing and letting the next candidate run,
        # which is what happens on a machine with no SSH key.
        try:
            result = run(
                cmd,
                check=False,
                capture=True,
                timeout=CLONE_TIMEOUT,
                env=_non_interactive_env(),
            )
        except CommandTimeout as exc:
            # A stalled transport is an unreachable one: clean up and let the
            # next candidate run.
            last_stderr = exc.message
            _remove_partial_clone(dest, existed_before)
            if transport == "ssh":
                _ssh_failed(real_url, last_stderr, https_next=https_next)
            continue
        if result.returncode == 0:
            return CLONE_SUCCESS, display_url, ""

        stderr = (result.stderr or result.stdout or "").strip()
        last_stderr = stderr
        # Remove any partial checkout before retrying with another transport.
        _remove_partial_clone(dest, existed_before)

        stderr_lc = stderr.lower()
        if _is_ref_not_found(stderr_lc) and not _is_access_or_network(stderr_lc):
            # The repo IS reachable over this transport; the ref simply doesn't
            # exist. Another transport would hit the same missing ref → stop.
            return CLONE_REF_NOT_FOUND, display_url, stderr

        # Access / network / unknown failure → try the next transport (HTTPS).
        if transport == "ssh":
            _ssh_failed(real_url, stderr, https_next=https_next)

    return CLONE_FAILED, "", last_stderr


def scrub_remote_credentials(repo_path: str, remote: str = "origin") -> bool:
    """Drop any credential from ``remote``'s URL in the checkout at ``repo_path``.

    Checkouts cloned before the token moved out of URLs keep it in
    ``.git/config``. This rewrites such a remote to the same URL without its
    userinfo (host, port and path are kept) and returns True when it changed
    something. SSH remotes and credential-free URLs are left alone, and so is
    a directory that is not a git checkout.
    """
    if not os.path.exists(os.path.join(repo_path, ".git")):
        return False
    # The stored value, not `remote get-url`, which applies url.insteadOf
    # rewrites and would write them into the config.
    current = run(
        ["git", "-C", repo_path, "config", "--get", f"remote.{remote}.url"],
        check=False,
        capture=True,
    )
    url = (current.stdout or "").strip()
    if current.returncode != 0 or not url:
        return False
    parts = urlsplit(url)
    if parts.scheme.lower() not in ("http", "https") or "@" not in parts.netloc:
        return False
    if forge.parse_remote_url(url) is None:
        return False
    clean = urlunsplit(parts._replace(netloc=parts.netloc.rsplit("@", 1)[1]))
    run(
        ["git", "-C", repo_path, "remote", "set-url", remote, clean],
        check=True,
        capture=True,
    )
    return True


# ---------------------------------------------------------------------------
# Legacy single-url builder (release / install / upgrade / unlock)
# ---------------------------------------------------------------------------

# Cache the SSH probe for the lifetime of the process, per SSH endpoint: the
# probe spawns `ssh -T git@<host>` (up to ~10s when offline) and can otherwise
# run on every git op. None = nothing probed yet.
_ssh_available_cache: dict[tuple[str, int | None], bool] | None = None


def _ssh_available(f: "forge.Forge | None" = None) -> bool:
    """Check if SSH access to forge *f* works (key loaded, agent running).

    *f* defaults to the default forge. A product mixing forges probes each
    SSH endpoint once.

    NOTE: this only proves the user can authenticate to the forge at all, not
    that they can read a specific private repo. For fetching features prefer
    ``clone()`` above, which falls back to HTTPS per repo. This helper remains
    for the push-oriented paths (release/unlock) where HTTPS-anonymous is not a
    meaningful fallback.
    """
    global _ssh_available_cache
    f = f or forge.default()
    endpoint = (f.ssh_host, f.ssh_port)
    if _ssh_available_cache is None:
        _ssh_available_cache = {}
    if endpoint in _ssh_available_cache:
        return _ssh_available_cache[endpoint]

    cmd = [
        "ssh",
        "-T",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "ConnectTimeout=5",
    ]
    port = f.ssh_port
    if port is not None:
        # A forge on a non-default port answers nowhere else: without -p the
        # probe always fails and every caller silently degrades to HTTPS.
        cmd += ["-p", str(port)]
    cmd.append(f"git@{f.ssh_host}")

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=10,
        )
        # GitHub greets on stderr, Gitea-compatible forges may greet on either
        # stream, and both spell the same marker in their banner.
        banner = f"{result.stderr or ''} {result.stdout or ''}".lower()
        available = "successfully authenticated" in banner
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        available = False

    _ssh_available_cache[endpoint] = available
    return available


def build_git_url(namespace: str, repo: str) -> tuple[str, str]:
    """Build a single Git URL, trying SSH first with HTTPS fallback.

    Returns (real_url, display_url); neither contains a token. Over HTTPS
    the token reaches git through ``proc.run``, which authenticates every git
    command that inherits the environment (``forge.git_auth_env``).
    Prefer ``clone()`` for fetching feature code; this is kept for callers that
    need a single URL string (release/install/upgrade/unlock).
    """
    f = forge.of(namespace, repo)
    if _ssh_available(f):
        url = ssh_url(namespace, repo)
        return url, url

    if f.token():
        click.secho(
            f"  SSH not available, using HTTPS authenticated with the {f.label} token.",
            fg="yellow",
        )
        return https_url(namespace, repo)

    click.secho(
        f"  SSH not available and no {f.token_env_name()} found, "
        "using HTTPS (read-only).",
        fg="yellow",
    )
    return https_url(namespace, repo)
