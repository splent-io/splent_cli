"""A copy of a product, or of one of its instances: a single file with its
database and its files, which belong together.

``<name>_YYYYMMDD_HHMMSS.tar.gz`` holds, in this order, ``manifest.json``,
``database.sql`` and ``storage/``. The database goes first: a file that
arrives meanwhile is in the copy with nothing that points at it, and not the
other way round.
"""

from __future__ import annotations

import gzip
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import click
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

from splent_cli.utils import db_client
from splent_cli.utils.proc import run

FORMAT = 1
MANIFEST, DATABASE, STORAGE = "manifest.json", "database.sql", "storage"
#: Of a restore under way. Never of the product.
RESTORING, BEFORE = ".restoring", ".before_restore"
#: Of the instances, which have a copy of their own.
INSTANCES = "instances"
_NOT_OURS = {RESTORING, BEFORE, INSTANCES}
_STAMP = "%Y%m%d_%H%M%S"


# -- the database -------------------------------------------------------------


def _client(tool: str, uri: str) -> tuple[list[str], dict]:
    url = make_url(uri)
    if url.get_backend_name() not in ("mysql", "mariadb"):
        raise click.ClickException("Only a MariaDB database can be copied.")
    argv = [tool, f"-h{url.host}", f"-u{url.username}"]
    if url.port:
        argv.append(f"-P{url.port}")
    # In the environment, so that it is not in the list of processes.
    return argv, {**os.environ, "MYSQL_PWD": url.password or ""}


def dump_database(uri: str, path: Path) -> None:
    argv, env = _client(db_client.dump_tool(), uri)
    options = ["--single-transaction", "--quick", "--default-character-set=utf8mb4"]
    with open(path, "wb") as out:
        run(
            [argv[0], *options, *argv[1:], make_url(uri).database],
            stdout=out,
            text=False,
            env=env,
            tool_hint=db_client.INSTALL_HINT,
        )
    with open(path, "rb") as said:
        said.seek(max(os.path.getsize(path) - 200, 0))
        if b"Dump completed" not in said.read():
            raise click.ClickException("The dump of the database is cut short.")


def load_database(uri: str, path: Path) -> None:
    """Leave the database with what the dump has, and nothing else."""
    engine = create_engine(uri)
    try:
        with engine.begin() as connection:
            connection.execute(text("SET FOREIGN_KEY_CHECKS = 0"))
            for table in inspect(connection).get_table_names():
                connection.execute(text(f"DROP TABLE IF EXISTS `{table}`"))
            connection.execute(text("SET FOREIGN_KEY_CHECKS = 1"))
    finally:
        engine.dispose()
    argv, env = _client(db_client.client_tool(), uri)
    with open(path, "rb") as sql:
        run(
            [*argv, "--default-character-set=utf8mb4", make_url(uri).database],
            stdin=sql,
            env=env,
            tool_hint=db_client.INSTALL_HINT,
        )


def is_empty(uri: str) -> bool:
    engine = create_engine(uri)
    try:
        return not inspect(engine).get_table_names()
    finally:
        engine.dispose()


# -- writing one --------------------------------------------------------------


def write(folder: str, name: str, uri: str, storage: str, about: dict) -> Path:
    """The copy, under its name only once it is whole."""
    now = datetime.now(UTC)
    target = Path(folder) / f"{name}_{now:{_STAMP}}.tar.gz"
    about = {"format": FORMAT, "created_at": now.isoformat(), **about}
    # mkstemp and mkdtemp: a copy holds everybody's data, and only its owner
    # reads it.
    work = Path(tempfile.mkdtemp(prefix=".backup_", dir=folder))
    try:
        dump_database(uri, work / DATABASE)
        fd, partial = tempfile.mkstemp(dir=work)
        with os.fdopen(fd, "wb") as raw:
            # Most of it is documents and pictures, which are compressed.
            with tarfile.open(fileobj=raw, mode="w:gz", compresslevel=1) as tar:
                said = json.dumps(about, ensure_ascii=False).encode()
                entry = tarfile.TarInfo(MANIFEST)
                entry.size, entry.mtime = len(said), int(now.timestamp())
                tar.addfile(entry, io.BytesIO(said))
                tar.add(work / DATABASE, DATABASE)
                _add_storage(tar, Path(storage))
        check(partial)
        os.replace(partial, target)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return target


def _add_storage(tar, root: Path) -> None:
    for folder, folders, files in os.walk(root):
        here = Path(folder)
        if here == root:
            folders[:] = [one for one in folders if one not in _NOT_OURS]
        folders.sort()
        for one in sorted(files):
            path = here / one
            try:
                tar.add(path, f"{STORAGE}/{path.relative_to(root).as_posix()}")
            except FileNotFoundError:
                continue  # Deleted meanwhile.


def check(path) -> dict:
    """Read it all, as a restore would, and say what it is."""
    try:
        with gzip.open(path) as raw, tarfile.open(fileobj=raw, mode="r:") as tar:
            first = tar.next()
            if first is None or first.name != MANIFEST:
                raise click.ClickException(f"{path} is not a copy of a product.")
            about = json.load(tar.extractfile(first))
            names = {entry.name for entry in tar}
            # To the very end, where the checksum of it all is.
            while raw.read(1 << 20):
                pass
    except (tarfile.TarError, OSError, EOFError, ValueError) as error:
        raise click.ClickException(f"{path} cannot be read: {error}") from None
    if about.get("format") != FORMAT:
        raise click.ClickException(f"{path} is of another version of splent.")
    if DATABASE not in names:
        raise click.ClickException(f"{path} has no database.")
    return about


def about(path) -> dict | None:
    """Only what it says of itself, without reading the rest."""
    try:
        with tarfile.open(path, "r:gz") as tar:
            return json.load(tar.extractfile(tar.next()))
    except (tarfile.TarError, OSError, EOFError, ValueError, AttributeError):
        return None


# -- the ones there are -------------------------------------------------------


def copies(folder: str, name: str) -> list[Path]:
    """Those of that name, the latest first. Nothing else is ever deleted."""
    shape = re.compile(re.escape(name) + r"_\d{8}_\d{6}\.tar\.gz")
    found = [one for one in Path(folder).iterdir() if shape.fullmatch(one.name)]
    return sorted(found, key=lambda one: one.name, reverse=True)


def prune(folder: str, name: str, keep: int) -> list[Path]:
    old = copies(folder, name)[keep:] if keep else []
    for one in old:
        one.unlink()
    return old


# -- bringing one back --------------------------------------------------------


def restore(path, uri: str, storage: str) -> None:
    """Its database and its files take the place of those there are. The
    files of before go only when everything else is in."""
    root = Path(storage)
    root.mkdir(parents=True, exist_ok=True)
    new, old = root / RESTORING, root / BEFORE
    if old.exists():
        raise click.ClickException(
            f"{old} has the files from before a restore that did not finish. "
            "Look at them, and move them away or delete them."
        )
    shutil.rmtree(new, ignore_errors=True)
    new.mkdir()
    try:
        with tarfile.open(path, "r:gz") as tar:
            tar.extractall(new, filter="data")
        load_database(uri, new / DATABASE)
        # The root may be where a volume is mounted, so what it has moves.
        old.mkdir()
        for one in list(root.iterdir()):
            if one.name not in _NOT_OURS:
                one.rename(old / one.name)
        if (new / STORAGE).is_dir():
            for one in list((new / STORAGE).iterdir()):
                one.rename(root / one.name)
        shutil.rmtree(old)
    finally:
        shutil.rmtree(new, ignore_errors=True)


def failure(error: BaseException) -> str:
    if isinstance(error, click.ClickException):
        return error.format_message()
    if isinstance(error, subprocess.SubprocessError):
        return type(error).__name__
    return str(error)
