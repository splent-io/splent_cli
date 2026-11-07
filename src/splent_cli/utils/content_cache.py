"""What a pure function of a file's bytes gave, kept between runs.

A scan that reads every source of every feature (the security sinks, the
imports of other features) gives the same for the same bytes, and most
bytes do not change between runs: a pinned feature's snapshot never does,
and a working copy changes a file at a time. Around such a scan::

    with content_cache.keeping("imports", __file__):
        for data in files:
            found = content_cache.remembered("imports", data, lambda: scan(data))

What is kept lives under the user's cache, one JSON file per name and
stamp. The stamp is the bytes of the SOURCES given to keeping(), the code
the values come from, and the Python version, so another version of that
code starts afresh and the old file is removed. The values must be JSON.
Outside keeping(), remembered() just computes.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sys
from collections.abc import Callable
from typing import Any

# How many values a name keeps. Past it, only those this run used stay.
MOST = 20000

_OPEN: dict[str, _Kept] = {}


class _Kept:
    def __init__(self, path: str):
        self.path = path
        try:
            with open(path, "rb") as f:
                values = json.load(f)
        except (OSError, ValueError):
            values = None
        self.values: dict[str, Any] = values if isinstance(values, dict) else {}
        self.known = len(self.values)
        self.used: set[str] = set()

    def save(self) -> None:
        from splent_cli.utils.user_cache import write_atomically

        if len(self.values) == self.known:
            return
        values = self.values
        if len(values) > MOST:
            values = {key: values[key] for key in self.used}
        if not write_atomically(self.path, json.dumps(values).encode()):
            return
        folder, own = os.path.split(self.path)
        name = own.rpartition("-")[0]
        for other in os.listdir(folder):  # the same name, older code
            if other != own and other.rpartition("-")[0] == name:
                with contextlib.suppress(OSError):
                    os.remove(os.path.join(folder, other))


def _stamp(sources) -> str:
    digest = hashlib.sha256(repr(sys.version_info[:2]).encode())
    for source in sources:
        with open(source, "rb") as f:
            digest.update(f.read())
    return digest.hexdigest()[:16]


@contextlib.contextmanager
def keeping(name: str, *sources: str):
    """Keep what remembered(NAME, ...) computes inside this block, its
    values coming from the code in the files SOURCES. A block inside
    another of the same name is part of it."""
    if name in _OPEN:
        yield
        return
    from splent_cli.utils.user_cache import user_cache_path

    try:
        stamp = _stamp(sources)
    except OSError:  # the code cannot be read, so nothing can be trusted
        yield
        return
    kept = _Kept(user_cache_path("content", f"{name}-{stamp}.json"))
    _OPEN[name] = kept
    try:
        yield
    finally:
        del _OPEN[name]
        kept.save()


def remembered(name: str, data: bytes, compute: Callable[[], Any]) -> Any:
    """What COMPUTE gave for the bytes DATA, from what keeping(NAME) kept
    when it has it. COMPUTE must depend on DATA alone."""
    kept = _OPEN.get(name)
    if kept is None:
        return compute()
    key = hashlib.sha256(data).hexdigest()
    kept.used.add(key)
    if key in kept.values:
        return kept.values[key]
    value = compute()
    kept.values[key] = value
    return value
