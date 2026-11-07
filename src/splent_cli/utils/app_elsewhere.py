"""Whether the product's app cannot be built where the CLI runs.

A product's features may need a package its image installs and the CLI's
does not. Building the app here then fails, a second or more into it, and
the command runs in the product's web container instead. That failure is
written down, with the package it lacked, so the next command goes there
at once.

What is written down holds for an hour, while the package is still missing
here and the product's pyproject.toml is the one it was written for.
Installing the package, changing the product, or the hour going by makes
the next command build the app here again, and writes down what comes of
it: a feature whose code stopped importing the package is noticed then.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
import time

MAX_AGE = 3600


def missing_module(exc: BaseException | None) -> str | None:
    """The module whose absence made building the app fail, if that is why."""
    while exc is not None:
        if isinstance(exc, ModuleNotFoundError) and exc.name:
            return exc.name
        exc = exc.__cause__ or exc.__context__
    return None


def _mark(product: str) -> str:
    from splent_cli.utils.user_cache import user_cache_path

    key = f"{sys.executable}\0{product}".encode()
    return user_cache_path("app-elsewhere", hashlib.sha256(key).hexdigest()[:16])


def _pyproject_stamp(product: str) -> int | None:
    from splent_cli.services import context

    workspace = context.workspace_in_reach()
    try:
        return os.stat(
            os.path.join(str(workspace), product, "pyproject.toml")
        ).st_mtime_ns
    except (OSError, TypeError):
        return None


def remember(product: str, missing: str) -> None:
    """Write down that the app of PRODUCT lacks MISSING here."""
    from splent_cli.utils.user_cache import write_atomically

    body = {"missing": missing, "pyproject": _pyproject_stamp(product)}
    write_atomically(_mark(product), json.dumps(body).encode())


def forget(product: str) -> None:
    """The app of PRODUCT was built here."""
    try:
        os.remove(_mark(product))
    except OSError:
        pass


def lacks_packages(product: str | None) -> bool:
    """True when the app of PRODUCT could not be built here last time, for
    a package that is still missing, and the product has not changed."""
    if not product:
        return False
    try:
        with open(_mark(product), encoding="utf-8") as f:
            if time.time() - os.fstat(f.fileno()).st_mtime > MAX_AGE:
                return False
            body = json.load(f)
        missing = str(body["missing"]).partition(".")[0]
        if body.get("pyproject") != _pyproject_stamp(product):
            return False
        return importlib.util.find_spec(missing) is None
    except Exception:
        return False
