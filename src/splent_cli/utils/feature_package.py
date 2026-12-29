"""Where a feature is kept and what it is imported as: two different names.

A feature is stored under the organization its reference names: the cache,
the product's link and the manifest all say ``my_team/splent_feature_x``. Its
code is a package, ``src/<namespace>/<feature>/``. In a feature an
organization wrote both are the same word. In a fork they are not:
``my-team/splent_feature_x`` still holds ``src/splent_io/splent_feature_x``,
and everything that imports it says ``splent_io``, so a change made in the
fork can go back to the original.

So nothing here deduces the namespace from the organization. It is read from
the code.
"""

import configparser
import os
from pathlib import Path

from splent_cli.utils.feature_utils import normalize_namespace


def code_namespace(root: str | os.PathLike, name: str, org: str) -> str:
    """The namespace of the package *name* in the feature at *root*.

    *org*'s when the package is there, or when nothing says otherwise: no
    such package, or several.
    """
    expected = normalize_namespace(org)
    src = Path(root) / "src"
    if (src / expected / name).is_dir():
        return expected
    found = {path.parent.name for path in src.glob(f"*/{name}") if path.is_dir()}
    return found.pop() if len(found) == 1 else expected


def package_dir(root: str | os.PathLike, name: str, org: str) -> Path:
    """The folder of the package *name* in the feature at *root*, which may
    not exist: then it is where *org*'s would be."""
    return Path(root) / "src" / code_namespace(root, name, org) / name


def import_namespace(
    product_dir: str | os.PathLike, org: str, name: str, version: str | None
) -> str:
    """The namespace a product imports *name* from: read from the copy it
    links or, in an image, where no link resolves, from what is installed."""
    org_safe = normalize_namespace(org)
    leaf = f"{name}@{version}" if version else name
    link = Path(product_dir) / "features" / org_safe / leaf
    if (link / "src").is_dir():
        return code_namespace(link, name, org_safe)
    return installed_namespace(name, org_safe)


def installed_namespace(name: str, org: str) -> str:
    """The namespace *name* is installed under, *org*'s when not found."""
    org_safe = normalize_namespace(org)
    try:
        from splent_framework.utils.feature_package import (
            installed_namespace as framework_answer,
        )
    except ImportError:  # a framework that only knows the organization's
        return org_safe
    return framework_answer(name, org_safe) or org_safe


def owner_of(path: str | os.PathLike) -> str | None:
    """The organization the checkout at *path* comes from, normalized, read
    from its origin without running git. None without one."""
    config = configparser.RawConfigParser(strict=False, allow_no_value=True)
    try:
        config.read_string(
            "\n".join(
                line.strip()
                for line in (Path(path) / ".git" / "config")
                .read_text(encoding="utf-8")
                .splitlines()
            )
        )
        url = config.get('remote "origin"', "url")
    except (OSError, UnicodeDecodeError, configparser.Error):
        return None
    parts = (url or "").rstrip("/").removesuffix(".git").replace(":", "/").split("/")
    return normalize_namespace(parts[-2]) if len(parts) > 2 and parts[-2] else None


def answers_to(org: str | None, namespace: str, path: str | os.PathLike) -> bool:
    """Whether the working copy at *path*, whose package is under
    *namespace*, is *org*'s: by its package or by where it comes from. Any
    copy is when *org* is None."""
    if org is None:
        return True
    wanted = normalize_namespace(org)
    return wanted == namespace or wanted == owner_of(path)
