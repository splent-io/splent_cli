"""The profile plugin measures what makes tests slow, whatever a feature uses.

A real pytest runs a small suite with the plugin loaded, in a feature laid
out as any feature is (src/<namespace>/<package>/tests/), under a name no
convention would guess.
"""

import subprocess
import sys
import textwrap

import pytest

from splent_cli.services import test_profile

SUITE = """
import hashlib, time
import pytest
from sqlalchemy import create_engine, text

@pytest.fixture
def engine():
    return create_engine("sqlite://")

def test_hash():
    hashlib.scrypt(b"x", salt=b"s" * 16, n=2**14, r=8, p=1)

def test_sleep():
    time.sleep(0.2)

def test_queries(engine):
    with engine.connect() as c:
        for _ in range(250):
            c.execute(text("select 1"))

def test_fails():
    assert False
"""


@pytest.fixture(scope="module")
def profile(tmp_path_factory):
    root = tmp_path_factory.mktemp("suite")
    tests = root / "src" / "acme" / "OFELIA" / "tests"
    tests.mkdir(parents=True)
    (tests / "test_demo.py").write_text(textwrap.dedent(SUITE))
    out = root / "out"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "splent_cli.testing.profile_plugin",
            "-p",
            "no:cacheprovider",
            str(root / "src"),
        ],
        cwd=root,
        env={"SPLENT_TEST_PROFILE_DIR": str(out), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        check=False,
    )
    return test_profile.load(out)


def _test(profile, name):
    return next(t for t in profile.tests if t.nodeid.endswith(name))


def test_every_test_is_measured_and_named_by_its_feature(profile):
    assert {t.nodeid.split("::")[-1] for t in profile.tests} == {
        "test_hash",
        "test_sleep",
        "test_queries",
        "test_fails",
    }
    assert {t.feature for t in profile.tests} == {"OFELIA"}


def test_password_hashing_is_charged_to_its_test(profile):
    assert _test(profile, "test_hash").causes["password hashing"] > 0


def test_sleeping_is_charged_to_its_test(profile):
    assert _test(profile, "test_sleep").causes["sleep"] >= 0.19


def test_database_statements_are_counted(profile):
    assert _test(profile, "test_queries").queries == 250
    assert "database" in _test(profile, "test_queries").causes


def test_a_failed_test_says_so(profile):
    assert _test(profile, "test_fails").outcome == "failed"


def test_fixtures_are_measured(profile):
    assert ("engine", "function") in profile.fixtures


def test_the_cause_that_dominates_comes_with_what_to_do(profile):
    advice = {cause: share for cause, share, _ in profile.advice()}
    assert "sleep" in advice


def test_without_the_variable_the_plugin_writes_nothing(tmp_path):
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_x.py").write_text("def test_x():\n    pass\n")
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "splent_cli.testing.profile_plugin",
            "-p",
            "no:cacheprovider",
            str(tests),
        ],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not list(tmp_path.rglob("run-*.json"))


@pytest.mark.parametrize(
    ("path", "feature"),
    [
        (
            "/workspace/splent_feature_auth/src/splent_io/splent_feature_auth/tests/unit/test_x.py",
            "auth",
        ),
        (
            "/workspace/.splent_cache/features/splent_io/splent_feature_dataset@v0.17.0/src/splent_io/splent_feature_dataset/tests/test_y.py",
            "dataset",
        ),
        ("/workspace/OFELIA/src/acme/ofelia/tests/test_z.py", "ofelia"),
        ("/workspace/uvlhub/tests/test_shell.py", "uvlhub (own tests)"),
    ],
)
def test_the_feature_comes_from_where_its_tests_live(path, feature):
    assert test_profile.feature_of(path, "uvlhub") == feature


def test_timings_per_file_are_kept_and_merged(tmp_path):
    first = test_profile.Profile(
        tests=[test_profile.TestTime("a.py::t", "x", "/w/a.py", 0, 1.0, 0, "passed")]
    )
    second = test_profile.Profile(
        tests=[test_profile.TestTime("b.py::t", "y", "/w/b.py", 0, 2.0, 0, "passed")]
    )
    path = tmp_path / "timings.json"

    test_profile.save_timings(first, path, root="/w")
    test_profile.save_timings(second, path, root="/w")

    import json

    assert json.loads(path.read_text()) == {"a.py": 1.0, "b.py": 2.0}
