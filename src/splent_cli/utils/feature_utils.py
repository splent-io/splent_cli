# Shim — these utils live in splent_framework.utils.feature_utils.
# Kept here for backward compatibility with CLI commands that import from this module.
from splent_framework.utils.feature_utils import get_features_from_pyproject  # noqa: F401

import functools
import os
import re
import tomllib

from splent_cli.utils.proc import run
from splent_cli.utils.workspace_entities import package_of
from splent_cli.utils import project_toml
from splent_cli.utils.refs import FEATURE_LIST_KEYS
from splent_cli.utils.cache_utils import features_cache
from splent_cli.utils.refs import unpinned


def hot_reinstall(product_path: str, install_path: str, name: str):
    """Reinstall a feature via pip in the web container and trigger Flask reload.

    Parameters
    ----------
    product_path : str
        Absolute path to the product directory.
    install_path : str
        Container path to pip install -e from (e.g. /workspace/splent_feature_auth).
    name : str
        Feature package name (for logging).
    """
    import click
    from splent_cli.services import compose, context

    product = os.path.basename(product_path)
    env = context.resolve_env()
    docker_dir = os.path.join(product_path, "docker")

    compose_file = compose.resolve_file(product_path, env)
    if not compose_file:
        click.secho(
            f"    no compose file for '{product}' (env={env}); "
            "skipping hot reinstall in web container.",
            fg="yellow",
        )
        return

    pname = compose.project_name(product, env)
    container_id = compose.find_main_container(pname, compose_file, docker_dir)
    if not container_id:
        click.secho(
            f"    web container for '{product}' (env={env}) is not running; "
            "skipping hot reinstall.",
            fg="yellow",
        )
        return

    click.echo(click.style("    reinstalling in web container...", dim=True))
    # argv, not "bash -c": the path and the name reach pip as one argument
    # each, whatever characters they hold.
    pip_cmd = [
        "pip",
        "install",
        "--no-cache-dir",
        "--root-user-action=ignore",
        "-q",
        "-e",
        install_path,
    ]
    from splent_cli.utils.dependency_overrides import (
        container_install,
        overrides_for_env,
    )

    cmd, stdin = container_install(
        container_id,
        pip_cmd,
        install_path,
        overrides_for_env(os.path.dirname(product_path), product, env),
    )
    result = run(cmd, check=False, capture=True, input=stdin)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        msg = f"    pip install of '{name}' failed in web container (exit {result.returncode})."
        if detail:
            msg += f"\n{detail}"
        click.secho(msg, fg="red")
        raise SystemExit(1)

    _give_back_to_workspace_owner(container_id, install_path)

    # Touch the app's __init__.py to trigger watchmedo auto-restart
    init_py = f"/workspace/{product}/src/{package_of(product_path)}/__init__.py"
    touch = run(
        ["docker", "exec", container_id, "touch", init_py],
        check=False,
        capture=True,
    )
    if touch.returncode != 0:
        detail = (touch.stderr or touch.stdout or "").strip()
        msg = (
            "    could not touch __init__.py to trigger reload "
            f"(exit {touch.returncode}); restart the web container manually."
        )
        if detail:
            msg += f"\n{detail}"
        click.secho(msg, fg="yellow")


def _give_back_to_workspace_owner(container_id: str, install_path: str) -> None:
    """Hand what pip wrote under *install_path* to the workspace's owner.

    ``pip install -e`` writes the egg-info into the source it installs from,
    the feature's snapshot or working copy, and the exec runs as the image's
    user, root in a development image. Those files stayed root's, and the
    owner could not rewrite them when releasing the feature or remove the
    snapshot. pip itself has to run as root, the image's site-packages are
    root's (installed as the owner, it would go to a user site the app does
    not read), so the exec that follows gives every file root owns there to
    the uid and gid that own the workspace, as feature:test runs as them.
    A workspace root owns is left as it is, a mount where the host already
    owns the files is left quiet, and any other failure warns in two lines.
    """
    import click
    from splent_cli.services import context

    workspace = context.workspace_in_reach()
    try:
        owner = workspace.stat() if workspace is not None else None
    except OSError:
        return
    if owner is None or owner.st_uid == 0:
        return
    # -H follows install_path itself, the product's link to the snapshot,
    # and chown -h changes a link inside the tree, never what it points to.
    result = run(
        [
            "docker",
            "exec",
            container_id,
            "find",
            "-H",
            install_path,
            "-user",
            "0",
            "-exec",
            "chown",
            "-h",
            f"{owner.st_uid}:{owner.st_gid}",
            "{}",
            "+",
        ],
        check=False,
        capture=True,
    )
    if result.returncode == 0:
        return
    if _mount_type(container_id, install_path) in _HOST_OWNED_MOUNTS:
        return
    lines = (result.stderr or result.stdout or "").strip().splitlines()
    msg = (
        f"    could not give {install_path} back to the workspace's owner "
        f"(exit {result.returncode}); files pip wrote there stay root's."
    )
    if lines:
        msg += f"\n    {lines[0]}"
        if len(lines) > 1:
            msg += f"\n    ...and {len(lines) - 1} more like it."
    click.secho(msg, fg="yellow")


# Mounts where a file the container sees as root's is the host user's on the
# host (Docker Desktop shares the host's folders this way). chown is refused
# there, and nothing needs handing back.
_HOST_OWNED_MOUNTS = frozenset({"fakeowner"})


def _mount_type(container_id: str, path: str) -> str:
    """The filesystem type of the mount holding PATH in the container, or ''."""
    result = run(
        ["docker", "exec", container_id, "cat", "/proc/mounts"],
        check=False,
        capture=True,
    )
    if result.returncode != 0:
        return ""
    best, kind = "", ""
    for line in (result.stdout or "").splitlines():
        fields = line.split()
        if len(fields) < 3:
            continue
        point = fields[1].rstrip("/") or "/"
        inside = point == "/" or path == point or path.startswith(point + "/")
        if inside and len(point) >= len(best):
            best, kind = point, fields[2]
    return kind


def hot_uninstall(product_path: str, name: str):
    """Uninstall a feature via pip in the web container and trigger Flask reload.

    Parameters
    ----------
    product_path : str
        Absolute path to the product directory.
    name : str
        Feature package name (e.g. splent_feature_auth).
    """
    import click
    from splent_cli.services import compose, context

    product = os.path.basename(product_path)
    env = context.resolve_env()
    docker_dir = os.path.join(product_path, "docker")

    compose_file = compose.resolve_file(product_path, env)
    if not compose_file:
        click.secho(
            f"    no compose file for '{product}' (env={env}); "
            "skipping hot uninstall from web container.",
            fg="yellow",
        )
        return

    pname = compose.project_name(product, env)
    container_id = compose.find_main_container(pname, compose_file, docker_dir)
    if not container_id:
        click.secho(
            f"    web container for '{product}' (env={env}) is not running; "
            "skipping hot uninstall.",
            fg="yellow",
        )
        return

    click.echo(click.style("    uninstalling from web container...", dim=True))
    result = run(
        ["docker", "exec", container_id, "pip", "uninstall", "-y", "-q", name],
        check=False,
        capture=True,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        msg = f"    pip uninstall of '{name}' failed in web container (exit {result.returncode})."
        if detail:
            msg += f"\n{detail}"
        click.secho(msg, fg="red")
        raise SystemExit(1)

    # Touch the app's __init__.py to trigger watchmedo auto-restart
    init_py = f"/workspace/{product}/src/{package_of(product_path)}/__init__.py"
    touch = run(
        ["docker", "exec", container_id, "touch", init_py],
        check=False,
        capture=True,
    )
    if touch.returncode != 0:
        detail = (touch.stderr or touch.stdout or "").strip()
        msg = (
            "    could not touch __init__.py to trigger reload "
            f"(exit {touch.returncode}); restart the web container manually."
        )
        if detail:
            msg += f"\n{detail}"
        click.secho(msg, fg="yellow")


DEFAULT_NAMESPACE = "splent-io"

# What a namespace, a feature name and a version may look like. Each one
# becomes a single path component under features/<ns>/ or .splent_cache, and
# the name a Python package, so anything else ('..', '/', '-', '@') is refused
# before it reaches the filesystem.
_NAMESPACE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
_FEATURE_NAME_RE = re.compile(r"splent_feature_[a-z][a-z0-9_]*")
_VERSION_RE = re.compile(r"[A-Za-z0-9._-]+")


def feature_ref_error(
    namespace: str | None = None,
    name: str | None = None,
    version: str | None = None,
) -> str | None:
    """Why a namespace, feature name or version is not acceptable, or None.

    Only the parts passed are checked. Shared by every command that turns
    them into paths (create, remove, detach, delete).
    """
    if namespace is not None and not _NAMESPACE_RE.fullmatch(namespace):
        return (
            f"Invalid namespace '{namespace}'. Use letters, digits, '-' and '_', "
            "starting with a letter or a digit."
        )
    if name is not None and not _FEATURE_NAME_RE.fullmatch(name):
        return (
            f"Invalid feature name '{name}'. Use splent_feature_<name>, where "
            "<name> starts with a lowercase letter and holds only lowercase "
            "letters, digits and '_'."
        )
    if version is not None and (not _VERSION_RE.fullmatch(version) or ".." in version):
        return (
            f"Invalid version '{version}'. Use letters, digits, '.', '-' and '_' "
            "only, as in v1.2.0."
        )
    return None


def require_valid_feature_ref(
    namespace: str | None = None,
    name: str | None = None,
    version: str | None = None,
) -> None:
    """Print why the reference is invalid and exit 1, or return quietly."""
    import click

    error = feature_ref_error(namespace, name, version)
    if error:
        click.secho(f"  {error}", fg="red")
        raise SystemExit(1)


def get_normalize_feature_name_in_splent_format(name: str) -> str:
    """The feature *name* stands for: itself when a feature is called that,
    else ``splent_feature_<name>``, the short form SPLENT's own features use.

    A feature may be called anything (``ofelia``), so the prefix is only a
    guess for a name no feature in reach has: the editable copies, the cache
    and what the active product declares.
    """
    if name.startswith("splent_feature_") or name in known_feature_names():
        return name
    return f"splent_feature_{name}"


def known_feature_names() -> frozenset[str]:
    """Every feature name in reach of the workspace, for :func:`get_normalize_feature_name_in_splent_format`."""
    root = os.getenv("WORKING_DIR", "")
    if not root or not os.path.isdir(root):
        return frozenset()
    cache = str(features_cache(root))
    stamps = []
    for path in (root, cache):
        try:
            stamps.append(os.stat(path).st_mtime_ns)
        except OSError:
            stamps.append(0)
    product = os.getenv("SPLENT_APP_DIR") or os.getenv("SPLENT_APP") or ""
    pyproject = os.path.join(root, product, "pyproject.toml") if product else ""
    try:
        stamps.append(os.stat(pyproject).st_mtime_ns if pyproject else 0)
    except OSError:
        stamps.append(0)
    return _known_feature_names(root, pyproject, tuple(stamps))


@functools.lru_cache(maxsize=8)
def _known_feature_names(root: str, pyproject: str, _stamps: tuple) -> frozenset[str]:
    from splent_cli.utils.workspace_entities import editable_features

    names = {f.name for f in editable_features(root)}
    cache = str(features_cache(root))
    if os.path.isdir(cache):
        for ns in os.listdir(cache):
            ns_dir = os.path.join(cache, ns)
            if os.path.isdir(ns_dir):
                names.update(unpinned(d) for d in os.listdir(ns_dir))
    if pyproject and os.path.isfile(pyproject):
        try:
            with open(pyproject, "rb") as f:
                data = project_toml.load(f)
            for key in FEATURE_LIST_KEYS:
                for entry in read_feature_list(data, key):
                    names.add(parse_feature_entry(entry)[1])
        except (OSError, tomllib.TOMLDecodeError, ValueError):
            pass
    return frozenset(names)


def normalize_namespace(ns: str) -> str:
    """Normalize a namespace to a filesystem-safe Python identifier.

    ``"splent-io"`` → ``"splent_io"``
    ``"my.org"``    → ``"my_org"``
    """
    return ns.replace("-", "_").replace(".", "_")


def local_ref(entry: str, *, note: bool = False) -> str:
    """*entry* without the host it may start with, Go-style.

    ``github.com/acme/splent_feature_x@v1`` is ``acme/splent_feature_x@v1``;
    anything without a host comes back as is. Never raises: a malformed
    reference is returned untouched for the caller's own validation. With
    ``note``, the host is remembered as that feature's forge.
    """
    from splent_cli.utils import forge

    try:
        return forge.note_source(entry) if note else forge.split_source(entry)[1]
    except forge.ForgeConfigError:
        return entry


def entry_host(entry: str) -> str | None:
    """The host *entry* names, or ``None`` when it comes from the default forge."""
    from splent_cli.utils import forge

    return forge.source_host(entry)


def split_ref(entry: str, *, note: bool = False) -> tuple[str | None, str]:
    """``(host, local)`` for *entry*; ``host`` is ``None`` for the default forge.

    Unlike :func:`local_ref` it refuses a malformed reference, raising
    ``remote.BadReference`` (a ``ValueError``). With ``note``, for what a
    person typed, the marketplace says the host they left out, and it is
    remembered as that feature's forge.
    """
    from splent_cli.utils import forge

    if note:
        from splent_cli.services import whereabouts

        entry = whereabouts.full_ref(entry)
    host = forge.split_source(entry)[0]
    local = forge.note_source(entry) if note else forge.split_source(entry)[1]
    return host, local


def with_host(host: str | None, local: str) -> str:
    """*local* written with *host* in front, or as is when *host* is ``None``."""
    from splent_cli.utils import forge

    return forge.join_source(host, local)


def namespace_spellings(namespace: str) -> list[str]:
    """*namespace* as written, then its hosting spelling (``splent_io``, ``splent-io``)."""
    from splent_cli.utils import git_url

    return git_url.namespace_spellings(namespace)


def with_version(entry: str, version: str | None) -> str:
    """*entry* pinned to *version* (or unpinned with ``None``), host kept."""
    from splent_cli.utils import forge

    host = entry_host(entry)
    base = unpinned(local_ref(entry))
    return forge.join_source(host, f"{base}@{version}" if version else base)


def parse_feature_entry(entry: str) -> tuple[str, str, str | None]:
    """Parse a feature entry from pyproject.toml into (namespace_safe, name, version | None).

    Accepted formats::

        splent-io/splent_feature_auth@v1.2.7  →  ("splent_io", "splent_feature_auth", "v1.2.7")
        splent-io/splent_feature_auth         →  ("splent_io", "splent_feature_auth", None)
        splent_feature_auth@v1.2.7            →  ("splent_io", "splent_feature_auth", "v1.2.7")
        splent_feature_auth                   →  ("splent_io", "splent_feature_auth", None)
        github.com/acme/splent_feature_x@v1   →  ("acme", "splent_feature_x", "v1")

    A host in front says which forge the feature comes from; it is noted for
    :mod:`splent_cli.utils.forge` and left out of the answer, because nothing
    local depends on it.
    """
    base, _, version = local_ref(entry, note=True).partition("@")
    if "/" in base:
        ns_raw, name = base.split("/", 1)
    else:
        ns_raw = DEFAULT_NAMESPACE
        name = base
    return normalize_namespace(ns_raw), name, version or None


def editable_feature_dirs(workspace: str | os.PathLike) -> list[tuple[str, str, str]]:
    """The editable features at the workspace root, as ``(namespace, name, path)``.

    A folder is a feature when its pyproject.toml has a
    ``[tool.splent.contract]``, whatever the folder is called; its name and
    namespace are those of its package, ``src/<namespace>/<name>/``. Sorted
    by name.
    """
    from splent_cli.utils.workspace_entities import editable_features

    return [(f.namespace, f.name, str(f.path)) for f in editable_features(workspace)]


def editable_feature_dir(
    workspace: str | os.PathLike, name: str, namespace: str | None = None
) -> str | None:
    """Path of the editable copy of *name* at the workspace root, or None.

    *namespace* is the organization a reference names: the copy's package
    is under it, or the copy was cloned from it (a fork).
    """
    from splent_cli.utils.feature_package import answers_to

    for ns, leaf, path in editable_feature_dirs(workspace):
        if leaf == name and answers_to(namespace or None, ns, path):
            return path
    return None


def read_feature_list(data: dict, key: str = "features") -> list[str]:
    """Return a single feature list from a parsed pyproject dict (no env merge).

    Unlike read_features_from_data(), this never merges the base list with an
    env-specific one, callers that edit one list need to see it in isolation.
    """
    return _read_list(data, key)


def entry_matches_feature(entry: str, name: str, namespace: str | None = None) -> bool:
    """Return True when *entry* declares the feature (namespace, name).

    The namespace spelling is normalized on both sides, so ``splent-io`` (the
    GitHub org) and ``splent_io`` (the Python namespace) are the same namespace.
    The pinned version is ignored, so ``x``, ``ns/x`` and ``ns/x@v1`` all match
    the same feature.  Pass ``namespace=None`` to match on the name alone.
    """
    entry_ns, entry_name, _ = parse_feature_entry(entry)
    if entry_name != name:
        return False
    if namespace is None:
        return True
    return entry_ns == normalize_namespace(namespace)


def find_feature_entries(
    data: dict,
    name: str,
    namespace: str | None = None,
    keys: tuple[str, ...] = FEATURE_LIST_KEYS,
) -> list[tuple[str, str]]:
    """Return every declaration of a feature as ``(features_key, entry)`` pairs.

    A feature is expected to be declared exactly once; more than one pair means
    the product declares it twice (e.g. once per namespace spelling).
    """
    found: list[tuple[str, str]] = []
    for key in keys:
        for entry in _read_list(data, key):
            if entry_matches_feature(entry, name, namespace):
                found.append((key, entry))
    return found


def drop_feature_entries(
    data: dict,
    name: str,
    namespace: str | None = None,
    keys: tuple[str, ...] = FEATURE_LIST_KEYS,
) -> list[tuple[str, str]]:
    """Remove every declaration of a feature from *data* (modified in-place).

    Returns the removed ``(features_key, entry)`` pairs so the caller can also
    clean up whatever each declaration created (symlink, manifest entry).
    """
    removed: list[tuple[str, str]] = []
    for key in keys:
        entries = _read_list(data, key)
        kept = [e for e in entries if not entry_matches_feature(e, name, namespace)]
        if kept != entries:
            removed.extend((key, e) for e in entries if e not in kept)
            write_features_to_data(data, kept, key=key)
    return removed


def remove_feature_link(
    product_path: str,
    namespace: str,
    name: str,
    version: str | None = None,
) -> bool:
    """Remove the product symlink created for one feature declaration.

    Returns True when a symlink was removed.  Real directories and regular
    files are left alone, they are not ours to delete, and so is anything
    whose parent is not ``<product>/features/<namespace>`` itself (a name
    holding ``..`` or ``/``).
    """
    leaf = f"{name}@{version}" if version else name
    links_dir = os.path.join(product_path, "features", normalize_namespace(namespace))
    link_path = os.path.join(links_dir, leaf)
    if not os.path.islink(link_path):
        return False
    if os.path.realpath(os.path.dirname(link_path)) != os.path.realpath(links_dir):
        return False
    os.unlink(link_path)
    return True


def product_namespace_spelling(data: dict, namespace: str, default: str) -> str:
    """How this product already spells that namespace, or ``default``.

    ``splent-io`` and ``splent_io`` name the same namespace, one being the
    hosting org and the other the Python package, and both are accepted
    everywhere. A product that carries the two spellings at once reads as if
    it depended on two different orgs, and product:validate says so. Since the
    spelling comes from whatever the person typed, a command that adds an
    entry should adopt what is already there rather than create the condition
    the CLI then warns about.

    A product that already mixes them gets its majority spelling, so
    re-attaching converges on the one it mostly uses instead of on whichever
    happens to be declared first. Ties keep the earlier one.
    """
    target = normalize_namespace(namespace)
    counts: dict[str, int] = {}
    for key in FEATURE_LIST_KEYS:
        for entry in read_feature_list(data, key):
            if "/" not in entry:
                continue
            spelling = entry.split("/")[0]
            if normalize_namespace(spelling) == target:
                counts[spelling] = counts.get(spelling, 0) + 1
    if not counts:
        return default
    return max(counts, key=lambda spelling: counts[spelling])


def prune_feature_links(
    product_path: str,
    namespace: str,
    name: str,
    keep: str | None = None,
) -> list[str]:
    """Leave one symlink for a feature and remove the rest.

    A product runs one version of a feature, so two links for the same one
    put two copies of the same package on the path and which wins is down to
    directory order.  Removing what the previous declaration created is not
    enough to guarantee that: a link whose version is no longer declared
    anywhere, left behind by an interrupted command or by hand-editing, is
    invisible to that bookkeeping and survives every later attach.

    ``keep`` is the leaf to preserve, normally ``name@version`` for a pinned
    feature or ``name`` for an editable one.  Real directories are left
    alone, they are not ours to delete.  Returns the leaves removed.
    """
    links_dir = os.path.join(product_path, "features", normalize_namespace(namespace))
    if not os.path.isdir(links_dir):
        return []

    removed = []
    for leaf in sorted(os.listdir(links_dir)):
        if leaf == keep:
            continue
        if leaf != name and not leaf.startswith(f"{name}@"):
            continue
        path = os.path.join(links_dir, leaf)
        if os.path.islink(path):
            os.unlink(path)
            removed.append(leaf)
    return removed


def load_product_pyproject(product_dir: str) -> dict:
    """Load and return the parsed pyproject.toml dict for a product directory.

    Raises FileNotFoundError if the file does not exist.
    """
    import os

    path = os.path.join(product_dir, "pyproject.toml")
    if not os.path.isfile(path):
        raise FileNotFoundError(f"pyproject.toml not found: {path}")
    with open(path, "rb") as f:
        return project_toml.load(f)


def load_product_features(product_dir: str, env: str | None = None) -> list[str]:
    """Read and return the merged feature list from a product's pyproject.toml.

    Convenience wrapper around load_product_pyproject + read_features_from_data.
    """
    data = load_product_pyproject(product_dir)
    return read_features_from_data(data, env)


def _read_list(data: dict, key: str) -> list[str]:
    """Read a features list from [tool.splent.<key>], fallback to legacy location."""
    raw = data.get("tool", {}).get("splent", {}).get(key)
    # Legacy fallback only for the base "features" key
    if raw is None and key == "features":
        raw = (
            data.get("project", {}).get("optional-dependencies", {}).get("features", [])
        )
    if not isinstance(raw, (list, type(None))):
        return []
    return [x.strip() for x in (raw or []) if isinstance(x, str) and x.strip()]


def read_features_from_data(data: dict, env: str | None = None) -> list[str]:
    """Extract the merged features list from a parsed pyproject.toml dict.

    Reads from ``[tool.splent.features]`` (always included), then appends
    env-specific entries from ``[tool.splent.features_dev]`` or
    ``[tool.splent.features_prod]`` when ``env`` is provided.

    Args:
        data: Parsed pyproject.toml dict.
        env: ``"dev"``, ``"prod"``, ``"test"``, one of their long spellings
            (``production`` is ``prod``, as the framework reads SPLENT_ENV),
            or ``None`` (base features only).

    Returns:
        Deduplicated list of feature entries preserving declaration order.
    """
    from splent_cli.services.context import normalize_env

    base = _read_list(data, "features")
    env = normalize_env(env)

    if env:
        env_key = f"features_{env}"
        env_features = _read_list(data, env_key)
        if env_features:
            # Merge: base first, then env-specific (dedup preserving order)
            seen = set(base)
            for f in env_features:
                if f not in seen:
                    base.append(f)
                    seen.add(f)

    return base


def read_all_feature_entries(data: dict) -> list[str]:
    """Every feature entry a product declares, whatever the environment.

    Merges ``[tool.splent]`` ``features``, ``features_dev`` and
    ``features_prod`` (legacy ``[project.optional-dependencies].features``
    included through ``_read_list``), deduplicated in declaration order. For
    cache bookkeeping a feature only used in prod is still in use.
    """
    merged: list[str] = []
    seen: set[str] = set()
    for key in FEATURE_LIST_KEYS:
        for entry in _read_list(data, key):
            if entry not in seen:
                merged.append(entry)
                seen.add(entry)
    return merged


def workspace_feature_entries(workspace: str | os.PathLike) -> dict[str, list[str]]:
    """``{product_name: entries}`` for every product directory in the workspace.

    A product is a non-hidden directory holding a pyproject.toml; one that
    cannot be parsed is skipped. Products that declare no feature are left
    out, so the cache commands can treat an empty dict as "nothing declared".
    """
    import tomllib

    products: dict[str, list[str]] = {}
    try:
        children = sorted(os.scandir(workspace), key=lambda e: e.name)
    except OSError:
        return products
    for child in children:
        if not child.is_dir() or child.name.startswith("."):
            continue
        try:
            data = load_product_pyproject(child.path)
        except (FileNotFoundError, OSError, tomllib.TOMLDecodeError):
            continue
        entries = read_all_feature_entries(data)
        if entries:
            products[child.name] = entries
    return products


def write_features_to_data(
    data: dict,
    features: list[str],
    key: str = "features",
) -> None:
    """Write a features list into a parsed pyproject.toml dict.

    Writes to ``[tool.splent.<key>]``. When writing the base ``features``
    key, also removes the legacy ``[project.optional-dependencies].features``.

    Args:
        data: Parsed pyproject.toml dict (modified in-place).
        features: Feature entries to write.
        key: ``"features"``, ``"features_dev"``, or ``"features_prod"``.
    """
    data.setdefault("tool", {}).setdefault("splent", {})[key] = features
    # Remove legacy location if present
    if key == "features":
        opt_deps = data.get("project", {}).get("optional-dependencies", {})
        opt_deps.pop("features", None)


# ── PyPI distribution names ───────────────────────────────────────────
#
# A feature's PyPI name is usually its directory name, but it does not have
# to be: someone publishing their own release of splent_feature_notes needs a
# PyPI name nobody else owns (splent-feature-notes-alice), while the import
# package, the pin and everything else keep saying splent_feature_notes. The
# product records the exception in [tool.splent.distributions], which
# feature:attach fills from the pinned version's [project].name, and which the
# production image reads to install the feature from PyPI by that name.

DISTRIBUTIONS_KEY = "distributions"


def _canonical_dist(name: str) -> str:
    import re

    return re.sub(r"[-_.]+", "-", name).lower()


def feature_distribution(data: dict, feature_name: str) -> str:
    """The name PyPI knows *feature_name* by, in a product's parsed pyproject."""
    table = data.get("tool", {}).get("splent", {}).get(DISTRIBUTIONS_KEY) or {}
    name = table.get(feature_name) if isinstance(table, dict) else None
    return name.strip() if isinstance(name, str) and name.strip() else feature_name


def set_feature_distribution(
    data: dict, feature_name: str, distribution: str | None
) -> bool:
    """Record (or forget) a feature's PyPI name in a parsed pyproject.

    Only a name that differs from the feature's own is stored. Returns whether
    anything changed.
    """
    splent = data.setdefault("tool", {}).setdefault("splent", {})
    table = splent.get(DISTRIBUTIONS_KEY)
    if not isinstance(table, dict):
        table = {}
    before = dict(table)
    if distribution and _canonical_dist(distribution) != _canonical_dist(feature_name):
        table[feature_name] = distribution
    else:
        table.pop(feature_name, None)
    if table:
        splent[DISTRIBUTIONS_KEY] = table
    else:
        splent.pop(DISTRIBUTIONS_KEY, None)
    return table != before


def read_project_name(feature_dir: str) -> str | None:
    """``[project].name`` of the feature checked out at *feature_dir*."""
    import tomllib

    try:
        with open(os.path.join(feature_dir, "pyproject.toml"), "rb") as f:
            data = project_toml.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return None
    name = data.get("project", {}).get("name")
    return name if isinstance(name, str) and name.strip() else None
