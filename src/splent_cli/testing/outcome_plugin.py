"""pytest plugin of the test lab: how each test ended, for a machine to read.

Loaded with ``-p splent_lab_outcomes`` (its name in the lab's image), it writes one JSON
file per pytest process into SPLENT_TEST_OUTCOMES_DIR, and does nothing
without it. A file that cannot be collected (an import that fails for want
of a feature is exactly what the lab looks for) is reported as a test of its
own, named after the file.
"""

from __future__ import annotations

import json
import os
import time

_OUT = os.environ.get("SPLENT_TEST_OUTCOMES_DIR", "").strip()
_LONGEST = 300

_tests: dict[str, dict] = {}
_paths: dict[str, str] = {}


def _why(report) -> str:
    """The line that says why it failed: pytest's own crash message, or the
    last error line of what it printed."""
    crash = getattr(getattr(report, "longrepr", None), "reprcrash", None)
    message = getattr(crash, "message", "") or ""
    if not message:
        lines = [x.strip() for x in str(report.longrepr or "").splitlines()]
        errors = [x[1:].strip() for x in lines if x.startswith("E ")]
        message = (errors or [x for x in lines if x] or [""])[-1]
    return message.strip().split("\n", 1)[0][:_LONGEST]


def pytest_collection_modifyitems(items):
    if _OUT:
        for item in items:
            _paths[item.nodeid] = str(getattr(item, "path", "") or "")


def pytest_collectreport(report):
    if _OUT and report.failed:
        _tests[report.nodeid] = {
            "nodeid": report.nodeid,
            "path": str(getattr(report, "fspath", "") or report.nodeid),
            "outcome": "failed",
            "why": _why(report),
        }


def pytest_runtest_logreport(report):
    if not _OUT:
        return
    record = _tests.setdefault(
        report.nodeid,
        {
            "nodeid": report.nodeid,
            "path": _paths.get(report.nodeid, ""),
            "outcome": "",
            "why": "",
        },
    )
    if report.outcome == "failed":
        # A teardown that fails after the test passed is a failure too.
        if record["outcome"] != "failed":
            record["why"] = _why(report)
        record["outcome"] = "failed"
    elif record["outcome"] != "failed" and (
        report.when == "call" or report.outcome == "skipped"
    ):
        record["outcome"] = report.outcome


def pytest_sessionfinish(session, exitstatus):
    if not _OUT:
        return
    os.makedirs(_OUT, exist_ok=True)
    path = os.path.join(_OUT, f"run-{os.getpid()}-{time.time_ns()}.json")
    with open(path, "w", encoding="utf-8") as out:
        json.dump(
            {
                "cwd": os.getcwd(),
                "exit": int(exitstatus),
                "tests": list(_tests.values()),
            },
            out,
        )
