"""Test runs in parallel: one pytest per unit, each worker on its own database.

feature:test used to run one pytest per feature and level, one after the
other. Every run builds the app again (seconds each), and a product of
thirty features waited for a hundred of them in a row. Here a feature's
levels share one pytest when their modules cannot clash, and the runs are
spread over workers. Each worker has a test database of its own, so the
runs never reset each other's tables.

Worker 1 uses the test database the product names (MARIADB_TEST_DATABASE);
worker k uses ``<that name>_<k>``, created on first use with the same
character set and kept for the next run. Each run also gets
SPLENT_TEST_WORKER=k, for anything else a suite needs to keep apart.
"""

from __future__ import annotations

import heapq
import json
import math
import os
import queue
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable

#: The most runs started at once without being asked. Each run is one
#: pytest with the app built and a test database of its own, so the machine,
#: not the suite, sets the limit: every CPU but two, which stay for the
#: database and the containers.
MAX_AUTO_JOBS = 12
JOBS_VARIABLE = "SPLENT_TEST_JOBS"
WORKER_VARIABLE = "SPLENT_TEST_WORKER"

# How much a test file of each level usually costs next to a unit test's.
# Only the order of the runs depends on it: the longest start first.
_LEVEL_WEIGHT = {"unit": 1}
_DEFAULT_WEIGHT = 3


@dataclass
class Unit:
    """One pytest run: some levels of one feature."""

    pkg: str
    levels: tuple[str, ...]
    dirs: list[Path]
    cwd: Path
    env: dict
    weight: int = 0
    notes: list[str] = field(default_factory=list)
    #: ``(n, of)`` when the feature's tests were split over several runs.
    part: tuple[int, int] | None = None


def default_jobs() -> int:
    """SPLENT_TEST_JOBS, or every CPU but two, up to MAX_AUTO_JOBS."""
    raw = os.environ.get(JOBS_VARIABLE, "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    return max(1, min(MAX_AUTO_JOBS, (os.cpu_count() or 1) - 2))


def test_files(level_dir: Path) -> list[Path]:
    """The test files pytest collects under LEVEL_DIR."""
    return sorted(
        p
        for pattern in ("test_*.py", "*_test.py")
        for p in level_dir.rglob(pattern)
        if "__pycache__" not in p.parts
    )


def weight(level: str, level_dir: Path) -> int:
    return len(test_files(level_dir)) * _LEVEL_WEIGHT.get(level, _DEFAULT_WEIGHT)


def _module_name(path: Path) -> str:
    """The name pytest gives the module at PATH (its default import mode)."""
    parts = [path.stem]
    folder = path.parent
    while (folder / "__init__.py").is_file():
        parts.insert(0, folder.name)
        folder = folder.parent
    return ".".join(parts)


def share_a_run(level_dirs: list[Path]) -> bool:
    """Whether one pytest can collect all LEVEL_DIRS.

    Two test files of the same name in folders without ``__init__.py``
    become the same module, and pytest refuses the second one.
    """
    seen: set[str] = set()
    for level_dir in level_dirs:
        names = {_module_name(p) for p in test_files(level_dir)}
        if names & seen:
            return False
        seen |= names
    return True


# ── Spreading the work ────────────────────────────────────────────────

#: A run expected to take less than this is never split: each run builds the
#: app again, which costs seconds of its own.
MIN_RUN_SECONDS = 15.0
#: What a test file of each level is guessed to take, in seconds, when no
#: run has timed it. Only how the files are spread depends on it.
_GUESS_SECONDS = {"unit": 0.5}
_DEFAULT_GUESS_SECONDS = 2.0
#: Levels never split: they drive something one run uses at a time.
_UNSPLIT_LEVELS = ("e2e", "load")


def timing_key(path: str | os.PathLike) -> str | None:
    """``<namespace>/<package>/tests/...``: the same file in any copy of the
    feature, the working copy or any release in the cache."""
    parts = Path(path).parts
    if "tests" not in parts:
        return None
    i = len(parts) - 1 - parts[::-1].index("tests")
    if i < 2:
        return None
    return "/".join(parts[i - 2 :])


def load_timings(path: Path) -> dict[str, float]:
    """The seconds per test file product:test-profile kept, by timing_key."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    found: dict[str, float] = {}
    for file, seconds in raw.items() if isinstance(raw, dict) else ():
        key = timing_key(file)
        if key and isinstance(seconds, (int, float)):
            found[key] = float(seconds)
    return found


def _costs(unit: Unit, timings: dict[str, float]) -> list[tuple[Path, float]]:
    costs = []
    for level, level_dir in zip(unit.levels, unit.dirs):
        guess = _GUESS_SECONDS.get(level, _DEFAULT_GUESS_SECONDS)
        for file in test_files(level_dir):
            costs.append((file, timings.get(timing_key(file) or "", guess)))
    return costs


def balance(units: list[Unit], workers: int, timings: dict[str, float]) -> list[Unit]:
    """The runs for WORKERS workers, the long ones split by test file.

    One feature with most of the tests made every other worker wait for
    it: the suite took as long as its longest run. A run expected to take
    much more than its share (the total over the workers) is split into
    runs of about that share, each test file whole, the longest files
    spread first. Every run's weight is then its expected seconds, so the
    longest start first. A split run keeps its feature's levels together,
    so no two of its modules can clash.
    """
    if workers <= 1:
        return units
    planned = [(u, _costs(u, timings) if u.dirs else []) for u in units]
    total = sum(c for _, files in planned for _, c in files)
    share = max(total / workers, MIN_RUN_SECONDS)
    out: list[Unit] = []
    for unit, files in planned:
        cost = sum(c for _, c in files)
        splittable = (
            len(files) > 1
            and not any(lv in _UNSPLIT_LEVELS for lv in unit.levels)
            and cost > share * 1.25
        )
        if not splittable:
            out.append(replace(unit, weight=int(cost * 1000)) if unit.dirs else unit)
            continue
        parts = min(len(files), math.ceil(cost / share))
        position = {file: i for i, (file, _) in enumerate(files)}
        bins: list[tuple[float, int]] = [(0.0, n) for n in range(parts)]
        chosen: list[list[Path]] = [[] for _ in range(parts)]
        spent = [0.0] * parts
        for file, c in sorted(files, key=lambda fc: (-fc[1], str(fc[0]))):
            _, n = heapq.heappop(bins)
            chosen[n].append(file)
            spent[n] += c
            heapq.heappush(bins, (spent[n], n))
        for n in range(parts):
            out.append(
                replace(
                    unit,
                    # In the order the whole run had: its levels in turn,
                    # each level's files sorted. A suite can depend on it
                    # (unit tests on a bare app before any test builds the
                    # product's, which connects every feature's signals).
                    dirs=sorted(chosen[n], key=position.__getitem__),
                    weight=int(spent[n] * 1000),
                    notes=unit.notes if n == 0 else [],
                    part=(n + 1, parts),
                )
            )
    return out


# ── Worker databases ──────────────────────────────────────────────────


def worker_database(base: str, worker: int) -> str:
    return base if worker == 1 else f"{base}_{worker}"


def _quoted_name(name: str) -> str:
    if "`" in name or not name:
        raise ValueError(f"unusable database name {name!r}")
    return f"`{name}`"


def prepare_worker_databases(env: dict, workers: int) -> tuple[list[str], str]:
    """The test databases of WORKERS workers, created when missing.

    Returns the names and an empty string, or no names and why they could
    not be made. ENV holds the connection (MARIADB_HOSTNAME, MARIADB_PORT,
    MARIADB_ROOT_PASSWORD) and the base name (MARIADB_TEST_DATABASE), as
    the product's container has them.
    """
    base = env.get("MARIADB_TEST_DATABASE", "")
    names = [worker_database(base, k) for k in range(1, workers + 1)]
    if workers <= 1:
        return names, ""
    if "test" not in base.lower() or any(
        n == env.get("MARIADB_DATABASE") or len(n) > 64 for n in names
    ):
        return [], f"the test database name {base!r} does not allow more of them"
    if not env.get("MARIADB_ROOT_PASSWORD"):
        return [], "MARIADB_ROOT_PASSWORD is not set, so no database can be created"
    try:
        import pymysql

        conn = pymysql.connect(
            # The tests' own server when the product has one.
            host=env.get("MARIADB_TEST_HOSTNAME")
            or env.get("MARIADB_HOSTNAME")
            or "localhost",
            port=int(env.get("MARIADB_PORT") or 3306),
            user="root",
            password=env["MARIADB_ROOT_PASSWORD"],
            connect_timeout=10,
        )
    except Exception as e:  # driver missing, server down, wrong password
        return [], f"the database server refused the connection ({e})"
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT DEFAULT_CHARACTER_SET_NAME, DEFAULT_COLLATION_NAME "
                "FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = %s",
                (base,),
            )
            row = cur.fetchone() or ("utf8mb4", "utf8mb4_unicode_ci")
            user = env.get("MARIADB_USER") or ""
            for name in names[1:]:
                cur.execute(
                    f"CREATE DATABASE IF NOT EXISTS {_quoted_name(name)} "
                    f"CHARACTER SET {row[0]} COLLATE {row[1]}"
                )
                if user and user != "root":
                    cur.execute(
                        f"GRANT ALL PRIVILEGES ON {_quoted_name(name)}.* TO %s@'%%'",
                        (user,),
                    )
        conn.commit()
    except Exception as e:
        return [], f"the worker databases could not be created ({e})"
    finally:
        conn.close()
    return names, ""


# ── Running ───────────────────────────────────────────────────────────


def longest_first(units: list[Unit]) -> list[int]:
    """The indexes of UNITS, heaviest first, plan order among equals."""
    return sorted(range(len(units)), key=lambda i: (-units[i].weight, i))


def run_parallel(
    units: list[Unit],
    databases: list[str],
    command: Callable[[Unit], list[str]],
    show: Callable[[int, Unit, int, str], None],
) -> list[int]:
    """Run UNITS on one worker per database; return their exit codes.

    Each run's output is captured and handed to SHOW (index, unit, exit
    code, output) as soon as that run ends, so a long run never holds back
    the report of the short ones. The codes come back in plan order.
    """
    free: queue.Queue[int] = queue.Queue()
    for worker in range(1, len(databases) + 1):
        free.put(worker)

    def one(unit: Unit) -> tuple[int, str]:
        worker = free.get()
        try:
            env = dict(unit.env)
            env["MARIADB_TEST_DATABASE"] = databases[worker - 1]
            env[WORKER_VARIABLE] = str(worker)
            try:
                done = subprocess.run(
                    command(unit),
                    cwd=unit.cwd,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    text=True,
                    errors="replace",
                )
            except FileNotFoundError as e:
                return 1, f"{e}\n"
            return done.returncode, done.stdout
        finally:
            free.put(worker)

    codes: list[int | None] = [None] * len(units)
    with ThreadPoolExecutor(max_workers=len(databases)) as pool:
        futures = {pool.submit(one, units[i]): i for i in longest_first(units)}
        for future in as_completed(futures):
            i = futures[future]
            code, output = future.result()
            codes[i] = code
            show(i, units[i], code, output)
    return [c if c is not None else 1 for c in codes]
