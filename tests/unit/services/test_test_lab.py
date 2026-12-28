"""The containers product:test-matrix and feature:impact --products test in."""

import io
import subprocess
import tarfile
from types import SimpleNamespace

import pytest

from splent_cli.services import test_lab as lab
from splent_cli.services.test_lab import Result, Trial


def _names(data: bytes) -> dict:
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        return {m.name: tar.extractfile(m).read() for m in tar.getmembers()}


def _trial(**spec):
    return Trial("one", {"product": "shop", **spec})


# -- what is sent ---------------------------------------------------------------


def test_the_image_holds_the_cli_and_the_framework_running_here():
    files = _names(lab.build_context())
    assert "splent_cli/splent_cli/testing/lab_job.py" in files
    assert any(n.startswith("splent_framework/splent_framework/") for n in files)
    # Templates with a leading dot are what product:create writes from.
    assert "splent_cli/splent_cli/templates/product/product_.gitignore.j2" in files
    assert b"splent = " in files["splent_cli/pyproject.toml"]
    needs = files["requirements.txt"].decode()
    assert "flamapy-fw" in needs and "pytest" in needs
    assert "splent_" not in needs
    # Modules of their own, since a product may bring an older CLI.
    assert {"lab/splent_lab_job.py", "lab/splent_lab_outcomes.py"} <= set(files)


def test_the_same_sources_give_the_same_context():
    # Docker reuses the layers of an image only for the same bytes.
    assert lab.build_context() == lab.build_context()


def test_a_working_copy_goes_without_secrets_or_leftovers(tmp_path):
    for name in (
        "pyproject.toml",
        "docker/.env",
        "docker/.env.example",
        ".git/config",
        "node_modules/x/index.js",
        "src/__pycache__/a.pyc",
        "features/splent_io/link",
        "src/shop/features/kept.py",
    ):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")
    assert set(_names(lab.copy_archive("shop", tmp_path))) == {
        "shop/pyproject.toml",
        "shop/docker/.env.example",
        "shop/src/shop/features/kept.py",
    }


def _images(monkeypatch, *, there, build=0):
    """docker with the images in THERE, whose build ends with code BUILD."""
    calls = []

    def docker(*args, **kwargs):
        calls.append(args)
        code, out = 0, b""
        if args[:2] == ("image", "inspect"):
            code = 0 if there else 1
        elif args[0] == "build":
            code = build
            there.append(args[args.index("-t") + 1])
        elif args[0] == "images":
            out = b"older\n" + there[-1].partition(":")[2].encode()
        return SimpleNamespace(returncode=code, stdout=out, stderr=b"already exists")

    monkeypatch.setattr(lab, "_docker", docker)
    return calls


def test_an_image_already_built_is_not_built_again(monkeypatch):
    calls = _images(monkeypatch, there=["x"])
    assert lab.build_image().startswith("splent_test_lab:")
    assert not any(c[0] == "build" for c in calls)


def test_a_new_image_takes_the_place_of_older_ones(monkeypatch):
    calls = _images(monkeypatch, there=[])
    image = lab.build_image()
    assert [c for c in calls if c[:2] == ("image", "rm")] == [
        ("image", "rm", "splent_test_lab:older")
    ]
    assert image != "splent_test_lab:older"


def test_two_runs_building_the_same_image_do_not_fail(monkeypatch):
    _images(monkeypatch, there=[], build=1)
    assert lab.build_image()


# -- what a result says -----------------------------------------------------------


def _test(level, outcome):
    return {
        "feature": "a",
        "level": level,
        "test": "t",
        "outcome": outcome,
        "why": "",
    }


def _step(name, ok=True):
    return {"name": name, "ok": ok, "why": "", "seconds": 1}


def test_a_result_passes_only_when_its_tests_ran():
    assert not Result(_trial()).ok
    assert not Result(_trial(), steps=[_step("migrate")]).ok
    assert Result(_trial(), steps=[_step("tests")]).ok


def test_failing_tests_are_not_a_failed_step():
    result = Result(
        _trial(), steps=[_step("tests", ok=False)], tests=[_test("unit", "failed")]
    )
    assert result.failed_step is None
    assert not result.ok
    assert result.level("unit") == "FAIL"
    assert result.level("functional") == "-"


def test_tests_that_stop_without_a_failing_test_are_a_failed_step():
    result = Result(_trial(), steps=[_step("tests", ok=False)])
    assert result.failed_step["name"] == "tests"


# -- docker -----------------------------------------------------------------------


class FakeDocker:
    """Answers docker, and remembers what was asked."""

    def __init__(self, results=(), health="healthy"):
        self.calls = []
        self.results = list(results)
        self.health = health

    def __call__(self, *args, **kwargs):
        self.calls.append(args)
        out = b"box"
        if args[0] == "exec":
            out = self.results.pop(0)
        elif args[0] == "inspect":
            out = self.health.encode()
        elif args[0] in ("ps", "network") and "-q" in " ".join(args):
            out = b"left"
        return SimpleNamespace(returncode=0, stdout=out, stderr=b"")


@pytest.fixture
def docker(monkeypatch):
    fake = FakeDocker()
    monkeypatch.setattr(lab, "_docker", fake)
    monkeypatch.setattr(lab, "build_image", lambda: "image")
    monkeypatch.setattr("splent_cli.utils.proc.require_docker", lambda: None)
    fake.phases = []
    monkeypatch.setattr(
        lab.subprocess,
        "run",
        lambda args, **kw: fake.phases.append((args, kw)),
    )
    return fake


PREPARED = (
    b'{"steps": [{"name": "derive", "ok": true, "why": "", "seconds": 1}],'
    b' "servers": [{"name": "redis", "image": "redis:7", "env": {}, "options": ""}],'
    b' "env": {"REDIS_URL": "redis://redis:6379"}, "missing": []}'
)
TESTED = b'{"steps": [{"name": "tests", "ok": true, "why": "", "seconds": 1}]}'


def _run(docker, tmp_path, *trials, **kwargs):
    with lab.Lab(tmp_path / "logs", **kwargs) as running:
        return running.run_all(trials or [_trial()])


def test_a_trial_starts_the_servers_its_features_need(docker, tmp_path):
    docker.results = [PREPARED, TESTED]
    [result] = _run(docker, tmp_path)
    assert result.ok
    started = [c for c in docker.calls if c[0] == "run"]
    assert [c[c.index("--network-alias") + 1] for c in started] == [
        "db",
        "web",
        "redis",
    ]
    (prepare, _), (test, _) = docker.phases
    assert prepare[-1] == "prepare" and test[-1] == "test"
    assert "REDIS_URL=redis://redis:6379" in test


def test_a_server_the_lab_cannot_run_is_said_and_nothing_is_tested(docker, tmp_path):
    docker.results = [PREPARED.replace(b'"missing": []', b'"missing": ["x runs y"]')]
    [result] = _run(docker, tmp_path)
    assert result.missing == ["x runs y"]
    assert not result.ok
    assert len(docker.phases) == 1


def test_everything_is_removed_even_when_a_trial_breaks(docker, tmp_path):
    docker.results = [b"not json"]
    [result] = _run(docker, tmp_path)
    assert result.error
    removed = [c for c in docker.calls if c[:2] in (("rm", "-f"), ("network", "rm"))]
    # The trial's own, then the run's.
    assert len(removed) == 4


def test_the_token_reaches_the_clones_and_no_test(docker, tmp_path, monkeypatch):
    monkeypatch.setenv("SPLENT_FORGE_TOKEN", "s3cret")
    docker.results = [PREPARED, TESTED]
    _run(docker, tmp_path)
    (prepare, _), (test, _) = docker.phases
    assert "SPLENT_FORGE_TOKEN" in prepare
    assert "SPLENT_FORGE_TOKEN" not in test
    assert "s3cret" not in str([a for a, _ in docker.phases]) + str(docker.calls)


def test_a_phase_that_never_ends_is_an_error_of_the_lab(docker, tmp_path, monkeypatch):
    def slow(args, **kwargs):
        raise subprocess.TimeoutExpired(args, 1)

    monkeypatch.setattr(lab.subprocess, "run", slow)
    [result] = _run(docker, tmp_path)
    assert "did not finish" in result.error


def test_results_come_in_the_order_of_the_trials(docker, tmp_path):
    docker.results = [PREPARED, TESTED] * 3
    trials = [Trial(str(n), {"product": "shop"}) for n in range(3)]
    found = _run(docker, tmp_path, *trials)
    assert [r.trial.label for r in found] == ["0", "1", "2"]


def test_no_trials_is_no_work(docker, tmp_path):
    with lab.Lab(tmp_path / "logs") as running:
        assert running.run_all([]) == []


@pytest.mark.parametrize("trials", [1, 3, 100])
def test_there_is_always_a_worker(trials, monkeypatch):
    monkeypatch.setattr(lab.os, "cpu_count", lambda: 2)
    assert lab.test_jobs(trials) == 1
    assert lab.default_jobs() == 1


@pytest.mark.parametrize(
    "gigabytes, jobs", [(64, 4), (10, 3), (7, 2), (1, 1), (None, 4)]
)
def test_no_more_trials_than_the_memory_holds(monkeypatch, gigabytes, jobs):
    free = None if gigabytes is None else gigabytes * 1024**3
    monkeypatch.setattr(lab.os, "cpu_count", lambda: 32)
    monkeypatch.setattr(lab, "_free_memory", lambda: free)
    assert lab.default_jobs() == jobs
