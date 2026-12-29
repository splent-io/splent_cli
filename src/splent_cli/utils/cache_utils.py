"""
Utilities for managing the .splent_cache directory.

Provides helpers to protect versioned (pinned) features from accidental
modification by removing their write permissions, to delete cached trees
safely, and to compare cache entries with the features products declare.

Symlinks are never followed: a feature may ship a link pointing outside its
own tree, and changing the permissions of (or deleting) that target would
touch files the cache does not own. ``os.lchmod`` is not available on Linux,
so links are simply skipped.
"""

import os
import shutil
import stat
import sys
from pathlib import Path


CACHE_DIR = ".splent_cache"


def cache_dir(workspace: str | os.PathLike, *parts: str) -> Path:
    """The workspace's cache, or what *parts* name inside it."""
    return Path(workspace, CACHE_DIR, *parts)


def features_cache(workspace: str | os.PathLike, *parts: str) -> Path:
    """Where the released features are, ``<namespace>/<name>@<version>``."""
    return cache_dir(workspace, "features", *parts)


_WRITE_BITS = stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH


def _chmod(path: str, mode_fn) -> None:
    """chmod a non-symlink entry to ``mode_fn(current_mode)``; ignore errors."""
    try:
        st = os.lstat(path)
    except OSError:
        return
    if stat.S_ISLNK(st.st_mode):
        return
    try:
        os.chmod(path, mode_fn(stat.S_IMODE(st.st_mode)))
    except OSError:
        pass


def make_feature_readonly(path: str) -> None:
    """Remove write permissions from all files in a cached feature.

    Only the write bits are cleared, so executable scripts stay executable.
    Skips the .git directory so that git internals remain functional, and
    skips symlinks so nothing outside the feature tree is touched.
    Directories keep their permissions so they remain traversable.
    """
    if os.path.islink(path):
        return
    for root, dirs, files in os.walk(path):
        # Skip .git internals
        if ".git" in root.split(os.sep):
            continue
        # Remove .git from dirs to avoid descending into it
        if ".git" in dirs:
            dirs.remove(".git")

        for name in files:
            _chmod(os.path.join(root, name), lambda m: m & ~_WRITE_BITS)


def restore_snapshot(path: str) -> list[str]:
    """Put back what in a cached feature differs from its tag; the paths restored.

    A snapshot is its tag, read-only, but files can still drift: a CLI that
    copied snapshots without their modes left nginx 1.2.0's entrypoint script
    without its exec bit, and nginx restarted in a loop while every check
    said the release was in place. Untracked files (the docker/.env a product
    generates) are left alone. Only the restored files are made read-only
    again, so that .env stays writable for product:env.
    """
    from splent_cli.utils.git import git

    if not os.path.isdir(os.path.join(path, ".git")):
        return []
    status = git(path, "status", "--porcelain", "--untracked-files=no")
    if status.returncode != 0:
        return []
    changed = [line[3:] for line in status.stdout.splitlines() if line.strip()]
    if not changed:
        return []
    git(path, "checkout", "--", *changed)
    for rel in changed:
        _chmod(os.path.join(path, rel), lambda m: m & ~_WRITE_BITS)
    return changed


def make_feature_writable(path: str) -> None:
    """Restore write permissions across a cached feature so it can be edited
    or deleted.

    Used before deleting a cached feature (e.g. --force reclone)
    or when forking a pinned feature into editable mode.

    Unlike :func:`make_feature_readonly`, this does NOT skip the ``.git``
    directory: git writes read-only pack files under ``.git/objects`` and a
    subsequent ``rmtree`` would otherwise die with ``PermissionError`` on
    them. Directories are made writable+traversable for the owner so their
    entries can be unlinked during deletion. Existing bits (exec, group,
    other) are kept, and symlinks (including ``path`` itself) are skipped.
    """
    if os.path.islink(path) or not os.path.exists(path):
        return

    # Make the top-level dir writable too (rmtree must unlink entries in it).
    _chmod(path, lambda m: m | stat.S_IRWXU)

    for root, dirs, files in os.walk(path):
        for name in dirs:
            _chmod(os.path.join(root, name), lambda m: m | stat.S_IRWXU)

        for name in files:
            _chmod(
                os.path.join(root, name),
                lambda m: m | stat.S_IRUSR | stat.S_IWUSR,
            )


def _force_writable_onerror(func, path, exc_info):
    """``shutil.rmtree`` error handler: clear the read-only bit and retry.

    Compatible with both the legacy ``onerror`` signature (Python < 3.12,
    ``exc_info`` is a ``(type, value, tb)`` tuple) and the ``onexc``
    signature (Python >= 3.12, ``exc_info`` is the exception instance).
    Without this, the first read-only file/dir aborts the whole deletion and
    leaves the cache folder in a partial state.

    ``shutil.rmtree`` refuses to delete through a symlink and reports it with
    ``func=os.path.islink``; that error is re-raised instead of being
    swallowed. A symlink is never chmodded (that would change its target):
    its parent directory is made writable instead.
    """
    exc = exc_info[1] if isinstance(exc_info, tuple) else exc_info
    if func is os.path.islink:
        raise exc
    target = os.path.dirname(path) if os.path.islink(path) else path
    try:
        os.chmod(target, stat.S_IRWXU)
    except OSError:
        raise exc
    func(path)


def rmtree_force(path) -> None:
    """Delete a directory tree, surviving read-only files/dirs.

    Reusable replacement for ``shutil.rmtree`` on cache trees that may
    contain read-only entries (pinned features, git pack files). Makes the
    tree writable up front and installs a chmod-and-retry error handler so
    cleanup never dies with ``PermissionError`` leaving partial state.

    A symlink (dangling or not) is unlinked without touching its target.
    Missing paths are a no-op. Errors that chmod cannot fix (for example
    root-owned files written by a container) raise ``OSError``. Use this from
    any command that needs to remove a cached feature so cleanup logic is not
    re-implemented per call site.
    """
    if os.path.islink(path):
        os.unlink(path)
        return
    if not os.path.exists(path):
        return

    make_feature_writable(str(path))

    # Python 3.12 deprecated ``onerror`` in favour of ``onexc`` (different
    # final argument). Pick the right keyword so a single handler works on
    # both without triggering a DeprecationWarning.
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_force_writable_onerror)
    else:
        shutil.rmtree(path, onerror=_force_writable_onerror)


# ── Cache entries versus product references ──────────────────────────────
#
# What an orphan is for cache:prune is decided on the comparison keys built
# here. A key is ``(namespace, name, version)``
# with the namespace normalised (``splent-io`` and ``splent_io`` are the
# same) and ``version`` None for an editable entry.


def cache_entries(cache_root: Path) -> list[dict]:
    """Every ``<namespace>/<name>[@<version>]`` directory under ``cache_root``.

    Returns dicts with ``namespace`` (the directory name), ``name``,
    ``version`` (None for editable entries), ``is_versioned`` and ``path``.
    Files and symlinks are ignored.
    """
    entries: list[dict] = []
    cache_root = Path(cache_root)
    if not cache_root.is_dir():
        return entries
    for ns_dir in sorted(cache_root.iterdir()):
        if ns_dir.is_symlink() or not ns_dir.is_dir():
            continue
        for feat_dir in sorted(ns_dir.iterdir()):
            if feat_dir.is_symlink() or not feat_dir.is_dir():
                continue
            name, sep, version = feat_dir.name.partition("@")
            entries.append(
                {
                    "namespace": ns_dir.name,
                    "name": name,
                    "version": version if sep else None,
                    "is_versioned": bool(sep),
                    "path": feat_dir,
                }
            )
    return entries


def cache_entry_key(entry: dict) -> tuple[str, str, str | None]:
    """Comparison key of a :func:`cache_entries` item."""
    from splent_cli.utils.feature_utils import normalize_namespace

    return (normalize_namespace(entry["namespace"]), entry["name"], entry["version"])


def product_ref_keys(
    entries_by_product: dict[str, list[str]],
) -> set[tuple[str, str, str | None]]:
    """Comparison keys of every feature entry the products declare.

    A bare entry (no ``namespace/``) belongs to the default namespace, as
    :func:`parse_feature_entry` decides everywhere else.
    """
    from splent_cli.utils.feature_utils import parse_feature_entry

    return {
        parse_feature_entry(entry)
        for entries in entries_by_product.values()
        for entry in entries
    }
