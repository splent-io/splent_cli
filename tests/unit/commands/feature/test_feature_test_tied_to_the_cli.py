"""feature:test in the container stops when the CLI that started it stops.

A docker exec without a terminal forwards no signal. A Ctrl-C, or a release
stopped halfway, killed only the CLI: the tests went on in the container
against the product's test database, and the next run, started beside them,
failed four of its feature runs for no reason in the code.
"""

import os
import shutil
import subprocess
import time
from types import SimpleNamespace

import pytest

from splent_cli.commands.feature import feature_test

needs_bash = pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")


@pytest.fixture
def delegating(monkeypatch):
    monkeypatch.setattr(feature_test.context, "require_app", lambda: "app")
    monkeypatch.setattr(feature_test, "_container_running", lambda name: True)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    # Who the exec runs as has tests of its own (test_feature_test_user.py).
    monkeypatch.setattr(feature_test, "workspace_user", lambda container: [])


def test_the_exec_reads_a_pipe_this_process_keeps_open(monkeypatch, delegating):
    seen = {}

    def fake_run(cmd, **kwargs):
        fd = kwargs["stdin"]
        os.set_blocking(fd, False)
        try:
            os.read(fd, 1)
            seen["open"] = False  # an empty read means no writer is left
        except BlockingIOError:
            seen["open"] = True  # nothing to read yet, and a writer is there
        seen["fd"] = fd
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(feature_test, "run", fake_run)

    with pytest.raises(SystemExit):
        feature_test._delegate_to_web_container([])

    assert seen["open"] is True
    # Both ends are closed once the run is over.
    with pytest.raises(OSError):
        os.fstat(seen["fd"])


def _start(script):
    return subprocess.Popen(
        ["bash", "-c", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


@needs_bash
def test_the_run_stops_when_its_input_ends(tmp_path):
    marker = tmp_path / "finished"
    proc = _start(
        feature_test._tied_to_the_cli(
            f"sleep 30; touch {marker}", lock=str(tmp_path / "lock")
        )
    )
    time.sleep(0.5)

    proc.stdin.close()  # what the end of the CLI looks like from inside
    rc = proc.wait(timeout=10)

    assert rc != 0
    assert not marker.exists()


@needs_bash
def test_the_run_keeps_its_exit_code(tmp_path):
    proc = _start(feature_test._tied_to_the_cli("exit 3", lock=str(tmp_path / "l")))
    try:
        assert proc.wait(timeout=10) == 3
    finally:
        proc.stdin.close()


@pytest.mark.skipif(not shutil.which("flock"), reason="needs flock")
@needs_bash
def test_a_second_run_waits_for_the_first(tmp_path):
    lock = str(tmp_path / "lock")
    order = tmp_path / "order"
    first = _start(
        feature_test._tied_to_the_cli(f"sleep 1; echo first >> {order}", lock=lock)
    )
    time.sleep(0.3)
    second = _start(feature_test._tied_to_the_cli(f"echo second >> {order}", lock=lock))
    try:
        # Not communicate(): it closes stdin, which reads as the CLI gone, and
        # the watcher could stop the second run before it wrote anything.
        second.wait(timeout=15)
        first.wait(timeout=15)
        out = second.stdout.read()
    finally:
        for proc in (first, second):
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()

    assert "Another test run is using this product's test database" in out
    assert order.read_text().split() == ["first", "second"]
