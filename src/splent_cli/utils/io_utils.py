"""
Safe filesystem helpers.

Two recurring "happy-path" hazards across the CLI:

  * parsing config (TOML/JSON) that is missing or malformed → raw
    ``FileNotFoundError`` / ``TOMLDecodeError`` / ``JSONDecodeError`` tracebacks
    that never say *which* file is broken.
  * rewriting config in place (pyproject.toml, .env, UVL) non-atomically and
    with no backup → a crash mid-write can corrupt or truncate the file.

These helpers give actionable errors and atomic, optionally-backed-up writes.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
import tomllib
from pathlib import Path

import click


def load_toml(path: str | os.PathLike, *, what: str | None = None) -> dict:
    """Load a TOML file, raising a clear ClickException on missing/invalid input."""
    p = Path(path)
    label = what or str(p)
    if not p.is_file():
        raise click.ClickException(f"{label} not found at: {p}")
    try:
        with p.open("rb") as f:
            return tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise click.ClickException(f"{label} is not valid TOML ({p}):\n  {e}")
    except OSError as e:
        raise click.ClickException(f"Could not read {label} ({p}): {e}")


def load_json(path: str | os.PathLike, *, what: str | None = None) -> dict:
    """Load a JSON file, raising a clear ClickException on missing/invalid input."""
    p = Path(path)
    label = what or str(p)
    if not p.is_file():
        raise click.ClickException(f"{label} not found at: {p}")
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise click.ClickException(f"{label} is not valid JSON ({p}):\n  {e}")
    except OSError as e:
        raise click.ClickException(f"Could not read {label} ({p}): {e}")


def backup_file(path: str | os.PathLike, suffix: str = ".bak") -> Path | None:
    """Copy ``path`` to ``path + suffix`` (preserving content). Returns the
    backup path, or None if the source does not exist."""
    p = Path(path)
    if not p.exists():
        return None
    bak = p.with_name(p.name + suffix)
    bak.write_bytes(p.read_bytes())
    # Same owner as the file it backs up: the CLI runs as root in its
    # container, and a root-owned .bak next to the user's file is one they
    # cannot remove from the host.
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        try:
            st = p.stat()
            os.chown(bak, st.st_uid, st.st_gid)
        except OSError:
            pass
    return bak


def _match_mode_and_owner(fd: int, target: Path, *, dir_owner: bool = False) -> None:
    """Give the temp file behind ``fd`` the mode and owner ``target`` should
    end up with. Best effort: a filesystem that refuses chmod/chown still
    gets the content written.

    With ``dir_owner`` the owner is always the directory's, even when the file
    already exists: that is how a file an earlier run left owned by root goes
    back to the person whose directory it is."""
    try:
        st = target.stat()
        mode = stat.S_IMODE(st.st_mode)
        uid, gid = st.st_uid, st.st_gid
        if dir_owner:
            pst = target.parent.stat()
            uid, gid = pst.st_uid, pst.st_gid
    except OSError:
        umask = os.umask(0)
        os.umask(umask)
        mode = 0o666 & ~umask
        try:
            pst = target.parent.stat()
            uid, gid = pst.st_uid, pst.st_gid
        except OSError:
            uid = gid = -1
    try:
        os.fchmod(fd, mode)
    except OSError:
        pass
    if hasattr(os, "geteuid") and os.geteuid() == 0 and uid != -1:
        try:
            os.fchown(fd, uid, gid)
        except OSError:
            pass


def atomic_write(
    path: str | os.PathLike,
    content: str,
    *,
    encoding: str = "utf-8",
    dir_owner: bool = False,
) -> None:
    """Write ``content`` to ``path`` atomically (temp file in the same dir +
    ``os.replace``), so a failure never leaves a half-written/truncated file.

    Critical for files like the workspace ``.env`` (holds credentials) and
    ``pyproject.toml`` that must never be corrupted.

    The temp file mkstemp creates is 0600 and owned by whoever runs the CLI,
    which inside the CLI container is root. Renaming it over the target as
    is turned the user's own ``pyproject.toml`` into a root-only file they
    could no longer open from the host. So the result keeps the mode and
    owner of the file it replaces, and a new file gets the umask's mode and
    the owner of the directory it lands in. ``dir_owner`` makes the directory's
    owner win over the existing file's, for files the CLI regenerates.
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=f".{p.name}.", suffix=".tmp")
    try:
        _match_mode_and_owner(fd, p, dir_owner=dir_owner)
        with os.fdopen(fd, "w", encoding=encoding) as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def give_tree_to_its_owner(root: str | os.PathLike) -> None:
    """Hand everything under ``root`` to the owner of ``root`` itself.

    For commands that scaffold into a user's feature while running as root in
    the CLI container: a directory they create there is root's, and the user
    cannot add a file to it from the host, which is exactly what the next
    tutorial step asks. Only acts when running as root; best effort.
    """
    if not (hasattr(os, "geteuid") and os.geteuid() == 0):
        return
    try:
        st = os.stat(root)
    except OSError:
        return
    uid, gid = st.st_uid, st.st_gid
    if uid == 0:
        return
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            path = os.path.join(dirpath, name)
            try:
                if os.lstat(path).st_uid != uid:
                    os.lchown(path, uid, gid)
            except OSError:
                pass


def env_line(key: str, value: str) -> str:
    """One ``KEY=value`` line for a generated .env file.

    A value with whitespace or a ``#`` must be quoted or a shell sourcing
    the file stops right there (``LABEL=Quiénes somos`` runs ``somos`` as a
    command), while docker compose and python-dotenv both strip matching
    double quotes. Values without those characters stay bare, so existing
    files do not churn.
    """
    if any(c.isspace() for c in value) or "#" in value:
        escaped = value.replace('"', '\\"')
        return f'{key}="{escaped}"\n'
    return f"{key}={value}\n"
