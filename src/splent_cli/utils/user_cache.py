"""What the CLI keeps between runs for the user, outside any workspace.

It lives under ``$XDG_CACHE_HOME/splent`` (``~/.cache/splent`` without it).
Everything there can be deleted: it is rebuilt from what it was read from.
"""

import os


def user_cache_path(*parts: str) -> str:
    """The path PARTS under the user's splent cache."""
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(
        os.path.expanduser("~"), ".cache"
    )
    return os.path.join(base, "splent", *parts)


def write_atomically(path: str, data: bytes) -> bool:
    """Write DATA to PATH whole or not at all; False when it cannot be."""
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
        return True
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False
