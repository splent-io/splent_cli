"""pytest plugin of product:test-profile: where a test run spends its time.

Loaded with ``-p splent_cli.testing.profile_plugin`` (product:test-profile
puts it in PYTEST_ADDOPTS, which feature:test hands to the product's
container), it writes one JSON file per pytest process into
SPLENT_TEST_PROFILE_DIR, and does nothing without it.

For every test: the time of its setup, call and teardown, and the time its
code spent in what makes tests slow without testing anything, measured at
the lowest level every library goes through, so it holds whatever a feature
uses:

* ``password hashing``: hashlib.scrypt, hashlib.pbkdf2_hmac, bcrypt;
* ``sleep``: time.sleep;
* ``outbound HTTP``: http.client, under requests and urllib (Flask's test
  client does not use it, so a request to the app is not counted);
* ``database``: every statement SQLAlchemy sends, with the number of them.

For every fixture: how often it was set up and what that cost.
"""

from __future__ import annotations

import functools
import json
import os
import time

_OUT = os.environ.get("SPLENT_TEST_PROFILE_DIR", "").strip()

_state: dict = {"test": None}
_tests: dict[str, dict] = {}
_fixtures: dict[tuple[str, str], list[float]] = {}
_session_causes: dict[str, float] = {}


def _test_record(nodeid: str) -> dict:
    return _tests.setdefault(
        nodeid,
        {
            "nodeid": nodeid,
            "path": "",
            "setup": 0.0,
            "call": 0.0,
            "teardown": 0.0,
            "outcome": "",
            "causes": {},
            "queries": 0,
        },
    )


def _charge(cause: str, seconds: float, count: int = 0) -> None:
    test = _state["test"]
    if test is None:
        _session_causes[cause] = _session_causes.get(cause, 0.0) + seconds
        return
    record = _test_record(test)
    record["causes"][cause] = record["causes"].get(cause, 0.0) + seconds
    record["queries"] += count


def _wrap(owner, attr: str, cause: str) -> None:
    original = getattr(owner, attr, None)
    if original is None or getattr(original, "_splent_profiled", False):
        return

    @functools.wraps(original)
    def measured(*args, **kwargs):
        started = time.perf_counter()
        try:
            return original(*args, **kwargs)
        finally:
            _charge(cause, time.perf_counter() - started)

    measured._splent_profiled = True
    try:
        setattr(owner, attr, measured)
    except (AttributeError, TypeError):
        pass


def _instrument() -> None:
    import hashlib
    import http.client

    _wrap(hashlib, "scrypt", "password hashing")
    _wrap(hashlib, "pbkdf2_hmac", "password hashing")
    try:
        import bcrypt

        _wrap(bcrypt, "hashpw", "password hashing")
        _wrap(bcrypt, "checkpw", "password hashing")
    except ImportError:
        pass
    _wrap(time, "sleep", "sleep")
    _wrap(http.client.HTTPConnection, "request", "outbound HTTP")
    _wrap(http.client.HTTPConnection, "getresponse", "outbound HTTP")
    try:
        from sqlalchemy import event
        from sqlalchemy.engine import Engine
    except ImportError:
        return

    @event.listens_for(Engine, "before_cursor_execute")
    def _before(conn, cursor, statement, parameters, context, executemany):
        conn.info.setdefault("splent_started", []).append(time.perf_counter())

    @event.listens_for(Engine, "after_cursor_execute")
    def _after(conn, cursor, statement, parameters, context, executemany):
        stack = conn.info.get("splent_started")
        if stack:
            _charge("database", time.perf_counter() - stack.pop(), count=1)


def pytest_configure(config):
    if _OUT:
        _instrument()


def _hookwrapper(fn):
    """A hook wrapper, spelt for the pytest the product has (old or new)."""
    import pytest

    try:
        return pytest.hookimpl(wrapper=True)(fn)
    except TypeError:  # pragma: no cover, pytest < 8
        return pytest.hookimpl(hookwrapper=True)(fn)


def _runtest_protocol(item, nextitem):
    if not _OUT:
        return (yield)
    _state["test"] = item.nodeid
    _test_record(item.nodeid)["path"] = str(getattr(item, "path", "") or "")
    try:
        return (yield)
    finally:
        _state["test"] = None


def _fixture_setup(fixturedef, request):
    if not _OUT:
        return (yield)
    started = time.perf_counter()
    try:
        return (yield)
    finally:
        key = (fixturedef.argname, fixturedef.scope)
        slot = _fixtures.setdefault(key, [0, 0.0])
        slot[0] += 1
        slot[1] += time.perf_counter() - started


pytest_runtest_protocol = _hookwrapper(_runtest_protocol)
pytest_fixture_setup = _hookwrapper(_fixture_setup)


def pytest_runtest_logreport(report):
    if not _OUT:
        return
    record = _test_record(report.nodeid)
    record[report.when] = record.get(report.when, 0.0) + report.duration
    if report.when == "call" or report.outcome != "passed":
        record["outcome"] = report.outcome


def pytest_sessionfinish(session, exitstatus):
    if not _OUT:
        return
    os.makedirs(_OUT, exist_ok=True)
    data = {
        "pid": os.getpid(),
        "cwd": os.getcwd(),
        "tests": list(_tests.values()),
        "fixtures": [
            {"name": name, "scope": scope, "count": count, "seconds": seconds}
            for (name, scope), (count, seconds) in _fixtures.items()
        ],
        "session": _session_causes,
    }
    path = os.path.join(_OUT, f"run-{os.getpid()}-{time.time_ns()}.json")
    with open(path, "w", encoding="utf-8") as out:
        json.dump(data, out)
