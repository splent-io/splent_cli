"""Find the copy of a feature a command reads, by any name the CLI accepts.

``notes``, ``splent_feature_notes``, ``splent-io/notes`` and
``splent_io/splent_feature_notes`` all name the same feature, and
``name@v1.2.0`` names one of its snapshots. The editable copy at the
workspace root comes first, then a legacy editable copy in the cache, then a
snapshot in ``.splent_cache``: the version the reference names, else the one
the selected product pins, else the highest semantic version.

feature:contract, feature:drift and feature:sync-template resolve their
argument here. Snapshots are immutable, so a caller that writes refuses a
path whose name holds an ``@``.
"""

import os
import re
import tomllib
from pathlib import Path

from splent_cli.utils.feature_package import answers_to
from splent_cli.services import compose, context
from splent_cli.utils.feature_utils import (
    FEATURE_LIST_KEYS,
    editable_feature_dirs,
    get_normalize_feature_name_in_splent_format,
    parse_feature_entry,
    read_feature_list,
)
from splent_cli.utils import project_toml
from splent_cli.utils.cache_utils import features_cache


def product_pin(workspace: Path, ns_fs: str, feature_name: str) -> str | None:
    """The version the selected product pins for the feature, if any."""
    product = context.active_app()
    if not product:
        return None
    pyproject = workspace / product / "pyproject.toml"
    if not pyproject.is_file():
        return None
    try:
        with open(pyproject, "rb") as f:
            data = project_toml.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return None
    for key in FEATURE_LIST_KEYS:
        for entry in read_feature_list(data, key):
            ns, name, version = parse_feature_entry(entry)
            if name == feature_name and ns == ns_fs and version:
                return version
    return None


_SEMVER = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")


def snapshot_order(version: str) -> tuple:
    """Sort key for snapshot versions: semantic versions, highest last.

    v1.10.0 sorts after v1.9.0; a version that is not semantic sorts first.
    """
    m = _SEMVER.match(version)
    if not m:
        return (0, (0, 0, 0), version)
    return (1, tuple(int(g) for g in m.groups()), version)


def is_plain_name(name: str) -> bool:
    """True for a single directory name: no separator, not '.' or '..'.

    Namespaces and feature names become path components under the
    workspace, so anything else could point outside it.
    """
    if not name or name in (".", ".."):
        return False
    seps = {"/", "\\", os.sep} | ({os.altsep} if os.altsep else set())
    return not any(sep in name for sep in seps) and "\0" not in name


def _inside_cache_or_root(path: Path, ns_dir: Path, workspace: Path) -> bool:
    """True when *path* resolves to an entry of *ns_dir* or of the workspace.

    A legacy editable copy may be a symlink to the editable copy at the
    workspace root; anything that resolves elsewhere is not a feature copy.
    """
    try:
        real = path.resolve()
        if real.parent == ns_dir.resolve():
            return True
        return real.parent == workspace.resolve() and real.name.startswith(
            "splent_feature_"
        )
    except (OSError, RuntimeError):
        return False


def resolve_feature_dir(
    feature_identifier: str, workspace: Path
) -> tuple[Path, str, str] | None:
    """``(feature_dir, org_safe, feature_name)`` for a package identifier
    (``splent_feature_auth``, ``splent-io/splent_feature_auth@v1.2.0``), or
    None when there is no such copy.

    The name is taken as written. :func:`resolve_feature_ref` accepts the
    short names too.
    """
    workspace = Path(workspace)
    _, _, ns_fs, rest = compose.parse_feature_identifier(feature_identifier)
    feature_name, _, version = rest.partition("@")
    if not (is_plain_name(ns_fs) and is_plain_name(feature_name)):
        return None
    explicit_ns = "/" in feature_identifier
    cache_root = features_cache(workspace)

    if not version:
        for ns, leaf, path in editable_feature_dirs(workspace):
            if leaf == feature_name and answers_to(
                ns_fs if explicit_ns else None, ns, path
            ):
                return Path(path), ns, feature_name

        # Legacy editable copy inside the cache (no @version suffix)
        editable = cache_root / ns_fs / feature_name
        if editable.is_dir() and _inside_cache_or_root(
            editable, cache_root / ns_fs, workspace
        ):
            return editable, ns_fs, feature_name

    ns_dir = cache_root / ns_fs
    snapshots: dict[str, Path] = {}
    try:
        entries = list(ns_dir.iterdir()) if ns_dir.is_dir() else []
    except OSError:
        entries = []
    for d in entries:
        name, sep, ver = d.name.partition("@")
        if sep and name == feature_name and ver and d.is_dir():
            snapshots[ver] = d

    if version:
        found = snapshots.get(version)
        return (found, ns_fs, feature_name) if found else None

    pinned = product_pin(workspace, ns_fs, feature_name)
    if pinned and pinned in snapshots:
        return snapshots[pinned], ns_fs, feature_name

    if snapshots:
        newest = max(snapshots, key=snapshot_order)
        return snapshots[newest], ns_fs, feature_name

    return None


def package_identifier(feature_ref: str) -> str:
    """``feature_ref`` with the feature named by its package.

    ``auth`` becomes ``splent_feature_auth`` and ``splent-io/auth@v1.2.0``
    becomes ``splent-io/splent_feature_auth@v1.2.0``. The namespace and the
    version are kept as written.
    """
    base, at, version = feature_ref.partition("@")
    ns_raw, slash, name = base.rpartition("/")
    name = get_normalize_feature_name_in_splent_format(name)
    identifier = f"{ns_raw}/{name}" if slash else name
    return f"{identifier}@{version}" if at else identifier


def resolve_feature_ref(
    feature_ref: str, workspace: Path
) -> tuple[Path, str, str] | None:
    """:func:`resolve_feature_dir` for any name the CLI accepts, short names
    included: ``auth``, ``splent_feature_auth``, ``splent-io/auth``,
    ``splent_io/splent_feature_auth``, each with an optional ``@version``."""
    return resolve_feature_dir(package_identifier(feature_ref), Path(workspace))
