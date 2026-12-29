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
import re
import stat
import tempfile
import tomllib
from pathlib import Path

import click
from splent_cli.utils import project_toml

# An escaped double quote or backslash inside a double-quoted .env value.
_ENV_ESCAPE_RE = re.compile(r'\\(["\\])')


def load_toml(path: str | os.PathLike, *, what: str | None = None) -> dict:
    """Load a TOML file, raising a clear ClickException on missing/invalid input."""
    p = Path(path)
    label = what or str(p)
    if not p.is_file():
        raise click.ClickException(f"{label} not found at: {p}")
    try:
        with p.open("rb") as f:
            if p.name == "pyproject.toml":
                return project_toml.load(f)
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


def backup_file(
    path: str | os.PathLike, suffix: str = ".bak", mode: int | None = None
) -> Path | None:
    """Copy ``path`` to ``path + suffix`` (preserving content). Returns the
    backup path, or None if the source does not exist.

    The backup keeps the source's permission bits, capped by ``mode`` when it
    is given: a backup of a secrets file that is about to be tightened must
    not stay more readable than the file will be. A symlink in the backup's
    place is replaced, never written through.
    """
    p = Path(path)
    if not p.exists():
        return None
    bak = p.with_name(p.name + suffix)
    final_mode = stat.S_IMODE(p.stat().st_mode)
    if mode is not None:
        final_mode &= mode
    if bak.is_symlink():
        bak.unlink()
    # Private while the content is written, so the copy is never readable by
    # others even for a moment, also when an older, looser backup is there.
    fd = os.open(
        bak,
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        os.write(fd, p.read_bytes())
    finally:
        os.close(fd)
    try:
        os.chmod(bak, final_mode)
    except OSError:
        pass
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


def _match_mode_and_owner(
    fd: int,
    target: Path,
    *,
    dir_owner: bool = False,
    mode: int | None = None,
    force_mode: bool = False,
) -> None:
    """Give the temp file behind ``fd`` the mode and owner ``target`` should
    end up with. Best effort: a filesystem that refuses chmod/chown still
    gets the content written.

    With ``dir_owner`` the owner is always the directory's, even when the file
    already exists: that is how a file an earlier run left owned by root goes
    back to the person whose directory it is.

    ``mode`` is the mode of a new file; ``force_mode`` applies it to an
    existing one as well."""
    existed = True
    try:
        st = target.stat()
        uid, gid = st.st_uid, st.st_gid
        if dir_owner:
            pst = target.parent.stat()
            uid, gid = pst.st_uid, pst.st_gid
    except OSError:
        existed = False
        umask = os.umask(0)
        os.umask(umask)
        current = 0o666 & ~umask
        try:
            pst = target.parent.stat()
            uid, gid = pst.st_uid, pst.st_gid
        except OSError:
            uid = gid = -1
    else:
        current = stat.S_IMODE(st.st_mode)
    if mode is not None and (force_mode or not existed):
        current = mode
    try:
        os.fchmod(fd, current)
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
    mode: int | None = None,
    force_mode: bool = False,
    newline: str | None = None,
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

    ``mode`` replaces the umask's mode for a new file, for files that hold
    secrets (``.env.deploy`` is 0600). ``force_mode`` applies it to an
    existing file too, which is how one written before this existed is
    tightened.

    ``newline=""`` writes ``content`` exactly as given, for a file whose
    line endings the caller has already chosen (CRLF kept as CRLF).
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=f".{p.name}.", suffix=".tmp")
    try:
        _match_mode_and_owner(
            fd, p, dir_owner=dir_owner, mode=mode, force_mode=force_mode
        )
        with os.fdopen(fd, "w", encoding=encoding, newline=newline) as f:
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


def give_tree_to_its_owner(
    root: str | os.PathLike, owner_of: str | os.PathLike | None = None
) -> None:
    """Hand everything under ``root`` to the owner of ``root`` itself.

    For commands that scaffold into a user's feature while running as root in
    the CLI container: a directory they create there is root's, and the user
    cannot add a file to it from the host, which is exactly what the next
    tutorial step asks. Only acts when running as root; best effort.

    With ``owner_of``, the tree (``root`` included) goes to the owner of that
    path instead, for a directory root has just recreated from scratch.
    """
    if not (hasattr(os, "geteuid") and os.geteuid() == 0):
        return
    try:
        st = os.stat(root if owner_of is None else owner_of)
    except OSError:
        return
    uid, gid = st.st_uid, st.st_gid
    if uid == 0:
        return
    if owner_of is not None:
        try:
            if os.lstat(root).st_uid != uid:
                os.lchown(root, uid, gid)
        except OSError:
            return
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            path = os.path.join(dirpath, name)
            try:
                if os.lstat(path).st_uid != uid:
                    os.lchown(path, uid, gid)
            except OSError:
                pass


def root_owned(root: str | os.PathLike) -> list[str]:
    """Every path under ``root``, ``root`` included, that root owns."""
    found = []
    try:
        if os.lstat(root).st_uid == 0:
            found.append(str(root))
    except OSError:
        return found
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            path = os.path.join(dirpath, name)
            try:
                if os.lstat(path).st_uid == 0:
                    found.append(path)
            except OSError:
                pass
    return found


def give_back_what_root_left(root: str | os.PathLike) -> tuple[int, bool]:
    """Hand what root owns under ``root`` to the owner of ``root``'s parent.

    A container that runs as root (an exec without ``-u``, a development
    server) leaves its bytecode, its .pytest_cache and pip's egg-info in the
    working copies, and a release run as their owner then cannot rewrite
    them: the build stops at "Cannot update time stamp of directory ...
    egg-info". Root does it itself. Anyone else in the CLI's container asks
    that container, which the Docker socket reaches by its hostname, to do
    it as root.

    Returns ``(how many root owned, whether they were given back)``. Nothing
    is done when the owner is root itself, or the tree holds nothing of
    root's.
    """
    root = os.path.abspath(root)
    try:
        owner = os.stat(os.path.dirname(root))
    except OSError:
        return 0, True
    uid, gid = owner.st_uid, owner.st_gid
    if uid == 0:
        return 0, True
    found = root_owned(root)
    if not found:
        return 0, True
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        for path in found:
            try:
                os.lchown(path, uid, gid)
            except OSError:
                return len(found), False
        return len(found), True
    if os.getenv("SPLENT_CONTAINER") != "cli":
        return len(found), False
    import socket
    import subprocess

    try:
        result = subprocess.run(
            [
                "docker",
                "exec",
                "-u",
                "root",
                socket.gethostname(),
                "find",
                "-H",
                root,
                "-user",
                "0",
                "-exec",
                "chown",
                "-h",
                f"{uid}:{gid}",
                "{}",
                "+",
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError):
        return len(found), False
    return len(found), result.returncode == 0 and not root_owned(root)


# Characters a shell sourcing a .env reads as syntax rather than as part of a
# bare value. Double quotes make every one of them literal.
_SHELL_SYNTAX = frozenset("<>|&;()")


def env_line(key: str, value: str) -> str:
    """One ``KEY=value`` line for a generated .env file.

    A value with whitespace or a ``#`` must be quoted or a shell sourcing
    the file stops right there (``LABEL=Quiénes somos`` runs ``somos`` as a
    command), while docker compose and python-dotenv both strip matching
    double quotes. Values without those characters stay bare, so existing
    files do not churn. A value that starts or ends with a quote is quoted
    too, or a reader would take its own quotes for the file's.

    So is a value with a character the shell reads as syntax. ``product:restart``
    sources the file with bash, and a bare ``AUTODEPLOY_SECRET=<SET>`` is a
    redirection there: the source fails, and the app never starts.

    Inside the quotes backslashes are escaped before double quotes, so
    :func:`parse_env_value` (and dotenv) give back exactly ``value``.
    """
    if (
        any(c.isspace() for c in value)
        or "#" in value
        or any(c in _SHELL_SYNTAX for c in value)
        or value[:1] in ("'", '"')
        or value[-1:] in ("'", '"')
    ):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'{key}="{escaped}"\n'
    return f"{key}={value}\n"


def parse_env_value(raw: str) -> str:
    """The value of a ``KEY=value`` line, as docker compose and dotenv read it.

    The inverse of :func:`env_line`: one layer of double quotes is removed
    and the ``\\"`` and ``\\\\`` escapes inside it are undone. Single quotes
    are removed and the text between them is taken literally. A bare value is
    kept as written, ``#`` included.
    """
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        return _ENV_ESCAPE_RE.sub(r"\1", value[1:-1])
    if len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1]
    return value


def read_env_file(path: str | os.PathLike, *, errors: str = "strict") -> dict:
    """The variables a .env file sets, ``{}`` when there is no such file."""
    if not os.path.isfile(path):
        return {}
    text = Path(path).read_text(encoding="utf-8", errors=errors)
    return dict(pair for line in text.splitlines() if (pair := parse_env_line(line)))


def parse_env_line(line: str) -> tuple[str, str] | None:
    """Tolerantly parse a single .env line into a ``(key, value)`` pair.

    Returns None for blanks, comments and otherwise invalid lines so callers
    can skip them instead of writing a malformed env. Handles:

      * leading/trailing whitespace and full-line comments (``# ...``)
      * an optional ``export `` prefix (``export X=1``)
      * quoted values, through :func:`parse_env_value`
      * empty keys (skipped) and keys with no ``=`` (skipped)

    Note: ``#`` is treated as part of the value, since unquoted ``#`` is not a
    reliable comment delimiter in real .env files (values often contain ``#``).
    """
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    if "=" not in stripped:
        return None

    if stripped.startswith("export ") or stripped.startswith("export\t"):
        stripped = stripped[len("export") :].lstrip()

    key, value = stripped.split("=", 1)
    key = key.strip()
    if not key or not all(c.isalnum() or c == "_" for c in key):
        return None

    return key, parse_env_value(value)
