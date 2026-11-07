"""feature:test with several jobs: which runs exist and where they go."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature import feature_test


def _feature(root: Path, name: str, files: list[str]) -> tuple[str, Path, Path]:
    src = root / name / "src" / name
    tests = src / "tests"
    for rel in files:
        path = tests / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")
    return (name, tests, src)


def _go(paths, levels, jobs, databases=None, problem=""):
    """Run _run_pytest with fakes; return (serial calls, parallel units, dbs asked)."""
    serial: list = []
    parallel: list = []
    asked: list = []

    def fake_prepare(env, workers):
        asked.append(workers)
        if databases is None:
            return [f"db{k}" for k in range(1, workers + 1)], ""
        return databases, problem

    def fake_parallel(units, dbs, command, show):
        parallel.append((units, dbs, [command(u) for u in units]))
        for i, u in enumerate(units):
            show(i, u, 0, "")
        return [0] * len(units)

    with (
        patch.object(feature_test, "feature_src_dirs", return_value=[]),
        patch.object(
            feature_test,
            "run",
            side_effect=lambda cmd, **k: serial.append(cmd)
            or SimpleNamespace(returncode=0),
        ),
        patch.object(feature_test.test_runs, "prepare_worker_databases", fake_prepare),
        patch.object(feature_test.test_runs, "run_parallel", fake_parallel),
    ):
        feature_test._run_pytest(paths, levels, None, False, jobs=jobs)
    return serial, parallel, asked


LEVELS = ("unit", "integration", "functional")


def test_many_features_run_one_pytest_each_in_parallel(tmp_path, capsys):
    paths = [
        _feature(tmp_path, f"f{i}", ["unit/test_u.py", "integration/test_i.py"])
        for i in range(5)
    ]

    serial, parallel, asked = _go(paths, LEVELS, jobs=4)

    assert serial == [] and asked == [4]
    units, dbs, commands = parallel[0]
    assert [u.pkg for u in units] == [f"f{i}" for i in range(5)]
    assert all(u.levels == ("unit", "integration") for u in units)
    assert dbs == ["db1", "db2", "db3", "db4"]
    assert "5 test runs on 4 workers" in capsys.readouterr().out


def test_fewer_features_than_workers_split_by_level(tmp_path):
    paths = [_feature(tmp_path, "f", ["unit/test_u.py", "integration/test_i.py"])]

    _, parallel, asked = _go(paths, LEVELS, jobs=4)

    units = parallel[0][0]
    assert [u.levels for u in units] == [("unit",), ("integration",)]
    assert asked == [2]  # no more workers than runs


def test_one_job_runs_in_this_terminal(tmp_path):
    paths = [
        _feature(tmp_path, f"f{i}", ["unit/test_u.py", "integration/test_i.py"])
        for i in range(3)
    ]

    serial, parallel, asked = _go(paths, LEVELS, jobs=1)

    assert parallel == [] and asked == [] and len(serial) == 3


@pytest.mark.parametrize("level", ["e2e", "load"])
def test_levels_that_drive_the_server_force_one_job(tmp_path, level):
    paths = [
        _feature(tmp_path, f"f{i}", ["unit/test_u.py", f"{level}/test_x.py"])
        for i in range(3)
    ]

    serial, parallel, asked = _go(paths, ("unit", level), jobs=4)

    assert parallel == [] and asked == []
    # Each feature: its unit tests, then the serial level on its own.
    assert len(serial) == 6
    assert serial[1][1].endswith(level)


def test_without_worker_databases_it_falls_back_to_one_at_a_time(tmp_path, capsys):
    paths = [_feature(tmp_path, f"f{i}", ["unit/test_u.py"]) for i in range(3)]

    serial, parallel, _ = _go(
        paths, LEVELS, jobs=4, databases=[], problem="no root password"
    )

    assert parallel == [] and len(serial) == 3
    assert "one at a time: no root password." in capsys.readouterr().out


def test_parallel_output_asks_for_color_only_on_a_terminal(tmp_path, monkeypatch):
    paths = [_feature(tmp_path, f"f{i}", ["unit/test_u.py"]) for i in range(2)]

    monkeypatch.setattr(feature_test.sys.stdout, "isatty", lambda: True, raising=False)
    _, parallel, _ = _go(paths, LEVELS, jobs=2)
    assert all("--color=yes" in c for c in parallel[0][2])


def test_a_failing_parallel_run_exits_1(tmp_path, capsys):
    paths = [_feature(tmp_path, f"f{i}", ["unit/test_u.py"]) for i in range(2)]

    def fake_parallel(units, dbs, command, show):
        for i, u in enumerate(units):
            show(i, u, i, "")  # f0 passes, f1 fails
        return list(range(len(units)))

    with (
        patch.object(feature_test, "feature_src_dirs", return_value=[]),
        patch.object(
            feature_test.test_runs,
            "prepare_worker_databases",
            lambda env, w: (["a", "b"], ""),
        ),
        patch.object(feature_test.test_runs, "run_parallel", fake_parallel),
        pytest.raises(SystemExit) as exc,
    ):
        feature_test._run_pytest(paths, LEVELS, None, False, jobs=2)

    assert exc.value.code == 1
    assert "Test runs: 1 passed, 1 failed." in capsys.readouterr().out


def test_jobs_are_passed_on_when_delegating():
    argv = feature_test._passthrough_args("notes", None, False, {}, jobs=3)
    assert argv[-2:] == ["-j", "3"]


def test_jobs_must_be_positive():
    result = CliRunner().invoke(feature_test.feature_test, ["-j", "0"])
    assert result.exit_code == 2
