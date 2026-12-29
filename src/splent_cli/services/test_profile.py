"""Where a product's tests spend their time, from what the profile plugin wrote.

splent_cli/testing/profile_plugin.py writes one JSON file per pytest process.
This reads them all and answers what product:test-profile reports: the
time of each feature, the slowest tests, the fixtures that cost the most,
and the causes, operations that make tests slow without testing anything,
each with how to remove it.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from splent_cli.utils.refs import short_name

#: A feature's tests live in src/<namespace>/<package>/tests/, whether the
#: feature is an editable copy or a release in the cache.
_FEATURE_TESTS = re.compile(r"/src/[^/]+/([^/]+)/tests/")

#: A cause is worth a recommendation from this share of the time on.
SHARE_WORTH_IT = 0.05
#: Queries in one test from which the count itself is worth a look.
MANY_QUERIES = 200

ADVICE = {
    "password hashing": (
        "A password hash is slow on purpose (scrypt takes about 0.2 s and "
        "32 MB). Tests do not need that: hash with a fast method in testing "
        "(the framework's testing config), or give the fixture users a hash "
        "computed once."
    ),
    "sleep": (
        "A test that sleeps waits for nothing. Freeze or inject the clock, "
        "or poll for the condition with a short timeout."
    ),
    "outbound HTTP": (
        "A test reached the network. Stub the client or the provider "
        "(a fake transport, responses, requests-mock): the network is slow "
        "and makes the test depend on someone else's server."
    ),
    "database": (
        "Much of the time is in database statements. Look at the tests "
        "with the most queries: build fixtures in bulk, and check the code "
        "under test for one query per row (N+1)."
    ),
}


@dataclass
class TestTime:
    nodeid: str
    feature: str
    path: str
    setup: float
    call: float
    teardown: float
    outcome: str
    causes: dict[str, float] = field(default_factory=dict)
    queries: int = 0

    @property
    def total(self) -> float:
        return self.setup + self.call + self.teardown


@dataclass
class Profile:
    tests: list[TestTime] = field(default_factory=list)
    fixtures: dict[tuple[str, str], list[float]] = field(default_factory=dict)
    session: dict[str, float] = field(default_factory=dict)

    @property
    def total(self) -> float:
        return sum(t.total for t in self.tests)

    def by_feature(self) -> list[tuple[str, int, float]]:
        """``(feature, tests, seconds)``, the most expensive first."""
        found: dict[str, list] = {}
        for test in self.tests:
            slot = found.setdefault(test.feature, [0, 0.0])
            slot[0] += 1
            slot[1] += test.total
        return sorted(((f, n, s) for f, (n, s) in found.items()), key=lambda r: -r[2])

    def slowest(self, top: int) -> list[TestTime]:
        return sorted(self.tests, key=lambda t: -t.total)[:top]

    def costly_fixtures(self, top: int) -> list[tuple[str, str, int, float]]:
        rows = [(n, s, int(c), t) for (n, s), (c, t) in self.fixtures.items()]
        return sorted(rows, key=lambda r: -r[3])[:top]

    def causes(self) -> list[dict]:
        """Each cause: its seconds, the tests it touched and its features."""
        found: dict[str, dict] = {}
        for test in self.tests:
            for cause, seconds in test.causes.items():
                slot = found.setdefault(
                    cause, {"cause": cause, "seconds": 0.0, "tests": 0, "features": {}}
                )
                slot["seconds"] += seconds
                slot["tests"] += 1
                slot["features"][test.feature] = (
                    slot["features"].get(test.feature, 0.0) + seconds
                )
        for cause, seconds in self.session.items():
            slot = found.setdefault(
                cause, {"cause": cause, "seconds": 0.0, "tests": 0, "features": {}}
            )
            slot["seconds"] += seconds
        return sorted(found.values(), key=lambda c: -c["seconds"])

    def most_queries(self, top: int) -> list[TestTime]:
        busy = [t for t in self.tests if t.queries >= MANY_QUERIES]
        return sorted(busy, key=lambda t: -t.queries)[:top]

    def advice(self) -> list[tuple[str, float, str]]:
        """``(cause, share of the time, what to do)`` for the causes worth it."""
        total = self.total or 1.0
        out = []
        for cause in self.causes():
            share = cause["seconds"] / total
            if share >= SHARE_WORTH_IT and cause["cause"] in ADVICE:
                out.append((cause["cause"], share, ADVICE[cause["cause"]]))
        return out

    def file_times(self, root: str = "") -> dict[str, float]:
        """Seconds per test file, for planning the next runs."""
        times: dict[str, float] = {}
        for test in self.tests:
            path = test.path or test.nodeid.split("::", 1)[0]
            if root and path.startswith(root):
                path = path[len(root) :].lstrip("/")
            times[path] = round(times.get(path, 0.0) + test.total, 3)
        return times


def feature_of(path: str, product_folder: str | None = None) -> str:
    """The feature a test file belongs to, or the product for its own tests."""
    match = _FEATURE_TESTS.search(path.replace("\\", "/"))
    if match:
        return short_name(match.group(1))
    if product_folder and f"/{product_folder}/tests/" in path:
        return f"{product_folder} (own tests)"
    return "?"


def load(directory: Path, product_folder: str | None = None) -> Profile:
    """Everything the plugin wrote into *directory*."""
    profile = Profile()
    for path in sorted(Path(directory).glob("run-*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for raw in data.get("tests") or []:
            where = raw.get("path") or raw.get("nodeid", "")
            profile.tests.append(
                TestTime(
                    nodeid=raw.get("nodeid", ""),
                    feature=feature_of(where, product_folder),
                    path=where,
                    setup=float(raw.get("setup") or 0),
                    call=float(raw.get("call") or 0),
                    teardown=float(raw.get("teardown") or 0),
                    outcome=raw.get("outcome") or "",
                    causes={k: float(v) for k, v in (raw.get("causes") or {}).items()},
                    queries=int(raw.get("queries") or 0),
                )
            )
        for fixture in data.get("fixtures") or []:
            key = (fixture.get("name", "?"), fixture.get("scope", "?"))
            slot = profile.fixtures.setdefault(key, [0, 0.0])
            slot[0] += int(fixture.get("count") or 0)
            slot[1] += float(fixture.get("seconds") or 0)
        for cause, seconds in (data.get("session") or {}).items():
            profile.session[cause] = profile.session.get(cause, 0.0) + float(seconds)
    return profile


def save_timings(profile: Profile, path: Path, root: str = "") -> None:
    """Keep the seconds per test file, merged into what earlier runs kept."""
    try:
        known = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        known = {}
    known.update(profile.file_times(root))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(known, indent=1, sort_keys=True), encoding="utf-8")
