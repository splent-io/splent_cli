"""Trying a set of feature versions on the running product, and undoing it.

product:upgrade proves an upgrade with everything the product can show: it
installs the new versions in the product's container, migrates the
database, validates the product and runs its tests. A set that fails is
undone the same way it was done, so the product always ends at versions it
was seen to pass with.

Each step is a ``splent`` command run as a subprocess, with its output in a
log of its own under ``.splent_cache/upgrade/<product>/<time>/``. The
commands are the ones a developer would type, so a failure reproduces by
hand from the log's first line.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from splent_cli.utils.cache_utils import cache_dir

#: The product files an upgrade changes, besides the feature links that
#: product:resolve rebuilds from the pins.
SNAPSHOT_FILES = ("pyproject.toml", "splent.line.toml", "splent.manifest.json")

#: Seconds each kind of step may take before it counts as failed.
TIMEOUTS = {
    "db:dump": 900,
    "db:restore": 1800,
    "product:resolve": 1800,
    "product:restart": 1800,
    "product:validate": 900,
    "db:status": 300,
    "product:test": 4 * 3600,
}
DEFAULT_TIMEOUT = 1800


@dataclass
class Step:
    """One command of a trial and how it ended."""

    label: str
    args: list[str]
    ok: bool
    returncode: int | None
    log: Path
    tail: list[str] = field(default_factory=list)
    started: float = 0.0


class StepFailed(Exception):
    def __init__(self, step: Step):
        super().__init__(step.label)
        self.step = step


def run_dir(workspace: Path, product: str) -> Path:
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    path = cache_dir(workspace, "upgrade", product, stamp)
    path.mkdir(parents=True, exist_ok=True)
    return path


class Interrupted(Exception):
    """A step was stopped by a signal, not by what it checks.

    Its exit says so: killed (a negative code), or 130, 137, 143 from a
    shell. Such a step says nothing about the upgrade, so it stops the
    command instead of counting as a failure.
    """

    def __init__(self, step: "Step"):
        super().__init__(step.label)
        self.step = step


#: Exit codes of a process a signal ended: 128 + SIGINT, SIGKILL, SIGTERM.
KILLED = frozenset({130, 137, 143})
#: Seconds a step's processes get to end on SIGTERM before SIGKILL.
GRACE = 10


def _stop_group(process: subprocess.Popen) -> None:
    """End *process* and everything it started: its whole process group.

    Killing only the child left its own children running, a feature:test
    and the docker exec it holds open in the product's container, whose
    tests then went on. Closing that docker exec ends them too: feature:test
    ties the run in the container to it.
    """
    for sig, wait in ((signal.SIGTERM, GRACE), (signal.SIGKILL, GRACE)):
        try:
            os.killpg(process.pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        try:
            process.wait(timeout=wait)
            return
        except subprocess.TimeoutExpired:
            continue


class Runner:
    """Runs ``splent`` commands for one product, each with its own log."""

    def __init__(self, directory: Path, name: str, folder: str):
        self.directory = directory
        self.env = {**os.environ, "SPLENT_APP": name, "SPLENT_APP_DIR": folder}
        self.count = 0

    def run(self, label: str, args: list[str]) -> Step:
        """Run one step. Raises Interrupted when a signal ended it, and lets a
        KeyboardInterrupt through after ending everything the step started."""
        self.count += 1
        slug = "".join(c if c.isalnum() else "_" for c in label).strip("_")[:60]
        log = self.directory / f"{self.count:03d}_{slug}.log"
        timeout = TIMEOUTS.get(args[0], DEFAULT_TIMEOUT)
        command = [sys.executable, "-m", "splent_cli", *args]
        started = time.time()
        with open(log, "w", encoding="utf-8") as out:
            out.write("$ splent " + " ".join(args) + "\n\n")
            out.flush()
            process = subprocess.Popen(
                command,
                stdout=out,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                env=self.env,
                cwd=self.directory,
                start_new_session=True,
            )
            try:
                returncode = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                _stop_group(process)
                out.write(f"\n\nTimed out after {timeout} seconds.\n")
                returncode = None
            except BaseException:
                _stop_group(process)
                out.write("\n\nInterrupted.\n")
                raise
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
        tail = [line for line in lines if line.strip()][-8:]
        step = Step(label, args, returncode == 0, returncode, log, tail, started)
        if returncode is not None and (returncode < 0 or returncode in KILLED):
            raise Interrupted(step)
        return step


class Snapshot:
    """The product files an upgrade changes, as they were."""

    def __init__(self, product_path: Path):
        self.product_path = product_path
        self.files: dict[str, bytes | None] = {}
        for name in SNAPSHOT_FILES:
            path = product_path / name
            self.files[name] = path.read_bytes() if path.is_file() else None

    def restore(self) -> None:
        for name, content in self.files.items():
            path = self.product_path / name
            if content is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(content)


#: product:test without its UI audit, which product:upgrade runs once, on
#: the set it keeps: each try costs the tests alone.
TESTS = ["product:test", "--no-ui-audit"]
#: The UI audit, on a running product. --if-up passes, with a warning, when
#: the product has no grid to measure with.
UI_AUDIT = ["product:ui-audit", "--if-up"]
TIMEOUTS["product:ui-audit"] = 4 * 3600


def checks(*, with_tests: bool) -> list[tuple[str, list[str]]]:
    """What proves a set of versions on the running product, in order."""
    steps = [
        ("validate", ["product:validate"]),
        ("migrations at head", ["db:status", "--check"]),
    ]
    if with_tests:
        steps.append(("tests", TESTS))
    return steps


def install_steps() -> list[tuple[str, list[str]]]:
    """What puts the pinned versions in the product's container and migrates.

    product:resolve makes the links of the pins; product:restart --full
    re-runs the entrypoint, which installs what the links point at and
    runs db:upgrade.
    """
    return [
        ("links", ["product:resolve"]),
        ("install and migrate", ["product:restart", "--dev", "--full"]),
    ]


# ── What a failed product:test failed on ──────────────────────────────

#: pytest's short summary: ``FAILED path::test - reason`` or ``ERROR path``.
_PYTEST_FAILURE = re.compile(r"^(?:FAILED|ERROR) (\S+)")


@dataclass(frozen=True)
class Failures:
    """What one run of product:test failed on, each thing by a stable name.

    ``tests`` are pytest node ids; ``audit`` the findings of product:ui-audit
    as ``(page, kind, element)``. ``unexplained`` is a failure neither names,
    such as a run that crashed before pytest: nothing to compare it with.
    ``unmeasured`` are the pages the audit could not measure (a browser that
    timed out): no finding about the page, and nothing to keep about it.
    """

    tests: frozenset[str] = frozenset()
    audit: frozenset[tuple[str, str, str]] = frozenset()
    unexplained: bool = False
    unmeasured: frozenset[str] = frozenset()

    @property
    def empty(self) -> bool:
        return (
            not self.tests
            and not self.audit
            and not self.unexplained
            and not self.unmeasured
        )

    def __sub__(self, other: "Failures") -> "Failures":
        return Failures(
            self.tests - other.tests,
            self.audit - other.audit,
            self.unexplained,
            self.unmeasured - other.unmeasured,
        )

    def lines(self, limit: int = 10) -> list[str]:
        found = [f"test {t}" for t in sorted(self.tests)]
        found += [
            f"audit {page}: {kind} {element}"
            for page, kind, element in sorted(self.audit)
        ]
        found += [
            f"audit {page}: could not be measured" for page in sorted(self.unmeasured)
        ]
        if self.unexplained:
            found.append("a failure that names no test and no audit finding")
        return found[:limit] + (
            [f"and {len(found) - limit} more"] if len(found) > limit else []
        )


def _audit_records(report: Path) -> list[dict]:
    try:
        records = json.loads(report.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return (
        [r for r in records if isinstance(r, dict)] if isinstance(records, list) else []
    )


def _page(record: dict) -> str:
    if record.get("path"):
        return str(record["path"])
    url = str(record.get("url") or "?")
    path = urllib.parse.urlsplit(url).path
    return path if path and " " not in url else url


def audit_unmeasured(report: Path) -> frozenset[str]:
    """The pages a product:ui-audit report could not measure.

    A browser that timed out says nothing about the page: it is no finding,
    and a run looks at it again rather than hold it against an upgrade.
    """
    return frozenset(_page(r) for r in _audit_records(report) if "error" in r)


def audit_findings(report: Path) -> frozenset[tuple[str, str, str]]:
    """The findings of a product:ui-audit report, without where they were seen.

    A finding is the page, the kind and the element: the theme and the width
    it showed at are left out, so one finding seen at one more width is not
    a new one. A page that could not be measured has none (audit_unmeasured).
    """
    found = set()
    for record in _audit_records(report):
        page = _page(record)
        for kind, entries in (record.get("found") or {}).items():
            for entry in entries or []:
                found.add((page, kind, str((entry or {}).get("key") or "")))
    return frozenset(found)


def failures_of(step: Step, audit_report: Path | None) -> Failures:
    """What the product:test of *step* failed on. Empty when it passed."""
    if step.ok:
        return Failures()
    tests = set()
    try:
        text = step.log.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    for line in text.splitlines():
        match = _PYTEST_FAILURE.match(line.strip())
        if match:
            tests.add(match.group(1))
    audit: frozenset = frozenset()
    unmeasured: frozenset = frozenset()
    if audit_report is not None and audit_report.is_file():
        # Only the report this run wrote: an older one is another run's.
        if audit_report.stat().st_mtime >= step.started:
            audit = audit_findings(audit_report)
            unmeasured = audit_unmeasured(audit_report)
    return Failures(
        frozenset(tests),
        audit,
        unexplained=not tests and not audit and not unmeasured,
        unmeasured=unmeasured,
    )
