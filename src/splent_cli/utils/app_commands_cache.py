"""The commands the product's app gives the CLI, listed without building it.

``splent --help`` lists the commands of the active product's features and
its own, and they are found by building its app, a second or more. What
the help shows of them (name, short help, whether hidden) is kept in the
user's cache once the app has been built, together with what it came from:
the CLI's own commands, the Python running it, the product, its
pyproject.toml and environment, and the source files of the features and
the product it was read from, with the folders that hold them. A change to
any of them makes the next help build the app again and keep what it finds.

Only the listing is kept. Running a feature's or the product's command
builds the app as always.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys

_VERSION = 1


def _stamp(path: str) -> str | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return f"{st.st_mtime_ns}:{st.st_size}"


def _path(product: str) -> str:
    from splent_cli.utils.user_cache import user_cache_path

    key = f"{sys.executable}\0{product}".encode()
    return user_cache_path("app-commands", hashlib.sha256(key).hexdigest()[:16])


def key(product: str, builtin_key: str) -> list:
    """What the listing of PRODUCT depends on besides its source files."""
    # Importing it reads the product's env files, where SPLENT_ENV comes from.
    from splent_cli.utils import dynamic_imports  # noqa: F401
    from splent_cli.services import context

    workspace = str(context.workspace_in_reach() or "")
    env = (os.getenv("SPLENT_ENV") or "").strip().lower()
    pyproject = os.path.join(workspace, product, "pyproject.toml")
    return [_VERSION, builtin_key, product, workspace, env, _stamp(pyproject)]


def sources(packages: list[str]) -> list[str]:
    """The folders of PACKAGES, their commands folders, and every module of
    theirs imported so far: what a change to the listing would touch."""
    roots = []
    for name in packages:
        module = sys.modules.get(name)
        init = getattr(module, "__file__", None)
        if init and os.path.basename(init) == "__init__.py":
            roots.append(os.path.dirname(os.path.realpath(init)))
    found = set()
    for root in roots:
        found.add(root)
        if os.path.isdir(os.path.join(root, "commands")):
            found.add(os.path.join(root, "commands"))
    for module in list(sys.modules.values()):
        file = getattr(module, "__file__", None)
        if not file or not file.endswith(".py"):
            continue
        real = os.path.realpath(file)
        if any(real.startswith(root + os.sep) for root in roots):
            found.add(real)
    return sorted(found)


def read(product: str, cache_key: list) -> dict | None:
    """The listing kept for PRODUCT, when nothing it depends on changed."""
    try:
        with open(_path(product), encoding="utf-8") as f:
            data = json.load(f)
        if data["key"] != cache_key:
            return None
        for path, stamp in data["sources"].items():
            if _stamp(path) != stamp:
                return None
        return data["listing"]
    except Exception:
        return None


def write(product: str, cache_key: list, packages: list[str], listing: dict) -> None:
    """Keep LISTING for PRODUCT, read from the app built from PACKAGES."""
    from splent_cli.utils.user_cache import write_atomically

    stamps = {path: _stamp(path) for path in sources(packages)}
    body = {"key": cache_key, "sources": stamps, "listing": listing}
    write_atomically(_path(product), json.dumps(body).encode())
