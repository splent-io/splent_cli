"""services/test_runs: how feature:test groups, orders and spreads its runs."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from splent_cli.services import test_runs


def _tree(root: Path, files: list[str]) -> Path:
    for rel in files:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")
    return root


# ── default_jobs ──────────────────────────────────────────────────────


def test_jobs_come_from_the_variable(monkeypatch):
    monkeypatch.setenv(test_runs.JOBS_VARIABLE, "7")
    assert test_runs.default_jobs() == 7


@pytest.mark.parametrize("raw", ["", "0", "-2", "many"])
def test_an_unusable_variable_falls_back_to_the_cpus(monkeypatch, raw):
    monkeypatch.setenv(test_runs.JOBS_VARIABLE, raw)
    monkeypatch.setattr(test_runs.os, "cpu_count", lambda: 16)
    assert test_runs.default_jobs() == test_runs.MAX_AUTO_JOBS


@pytest.mark.parametrize(
    "cpus, jobs", [(None, 1), (1, 1), (2, 1), (4, 2), (8, 6), (14, 12), (64, 12)]
)
def test_every_cpu_but_two_up_to_the_cap(monkeypatch, cpus, jobs):
    monkeypatch.delenv(test_runs.JOBS_VARIABLE, raising=False)
    monkeypatch.setattr(test_runs.os, "cpu_count", lambda: cpus)
    assert test_runs.default_jobs() == jobs


# ── test files, weights, module names ─────────────────────────────────


def test_test_files_follow_pytest_patterns(tmp_path):
    _tree(
        tmp_path,
        [
            "test_a.py",
            "deep/b_test.py",
            "helpers.py",
            "conftest.py",
            "__pycache__/test_c.py",
        ],
    )
    names = [p.name for p in test_runs.test_files(tmp_path)]
    assert names == ["b_test.py", "test_a.py"]


def test_unit_tests_weigh_less_than_the_others(tmp_path):
    _tree(tmp_path, ["test_a.py", "test_b.py"])
    assert test_runs.weight("unit", tmp_path) == 2
    assert test_runs.weight("integration", tmp_path) == 6


def test_module_name_climbs_the_packages(tmp_path):
    _tree(
        tmp_path,
        ["tests/__init__.py", "tests/unit/__init__.py", "tests/unit/test_a.py"],
    )
    assert test_runs._module_name(tmp_path / "tests/unit/test_a.py") == (
        "tests.unit.test_a"
    )


def test_module_name_without_packages_is_the_basename(tmp_path):
    _tree(tmp_path, ["unit/test_a.py"])
    assert test_runs._module_name(tmp_path / "unit/test_a.py") == "test_a"


def test_levels_with_different_files_share_a_run(tmp_path):
    _tree(tmp_path, ["unit/test_a.py", "integration/test_b.py"])
    assert test_runs.share_a_run([tmp_path / "unit", tmp_path / "integration"])


def test_the_same_basename_without_packages_cannot_share(tmp_path):
    _tree(tmp_path, ["unit/test_a.py", "integration/test_a.py"])
    assert not test_runs.share_a_run([tmp_path / "unit", tmp_path / "integration"])


def test_the_same_basename_inside_packages_can_share(tmp_path):
    _tree(
        tmp_path,
        [
            "unit/__init__.py",
            "unit/test_a.py",
            "integration/__init__.py",
            "integration/test_a.py",
        ],
    )
    assert test_runs.share_a_run([tmp_path / "unit", tmp_path / "integration"])


# ── worker databases ──────────────────────────────────────────────────


def test_worker_one_keeps_the_base_name():
    assert test_runs.worker_database("app_test", 1) == "app_test"
    assert test_runs.worker_database("app_test", 3) == "app_test_3"


def _env(**extra):
    env = {
        "MARIADB_TEST_DATABASE": "app_test",
        "MARIADB_DATABASE": "app",
        "MARIADB_ROOT_PASSWORD": "secret",
        "MARIADB_HOSTNAME": "db",
        "MARIADB_USER": "app_user",
    }
    env.update(extra)
    return env


def test_one_worker_needs_no_server():
    with patch.dict(sys.modules, {"pymysql": None}):
        names, problem = test_runs.prepare_worker_databases(_env(), 1)
    assert names == ["app_test"] and problem == ""


@pytest.mark.parametrize(
    "extra",
    [
        {"MARIADB_TEST_DATABASE": "app"},  # not a test database
        {"MARIADB_TEST_DATABASE": "app_test", "MARIADB_DATABASE": "app_test_2"},
        {"MARIADB_TEST_DATABASE": "test_" + "x" * 60},  # too long with _2
    ],
)
def test_names_that_could_hit_real_data_are_refused(extra):
    names, problem = test_runs.prepare_worker_databases(_env(**extra), 2)
    assert names == [] and "does not allow" in problem


def test_without_the_root_password_nothing_is_created():
    names, problem = test_runs.prepare_worker_databases(
        _env(MARIADB_ROOT_PASSWORD=""), 2
    )
    assert names == [] and "MARIADB_ROOT_PASSWORD" in problem


def test_an_unreachable_server_is_reported():
    fake = SimpleNamespace(connect=MagicMock(side_effect=OSError("down")))
    with patch.dict(sys.modules, {"pymysql": fake}):
        names, problem = test_runs.prepare_worker_databases(_env(), 2)
    assert names == [] and "refused the connection" in problem


def _fake_server(fail_on: str | None = None):
    executed: list[tuple] = []
    cursor = MagicMock()
    cursor.fetchone.return_value = ("utf8mb4", "utf8mb4_bin")

    def execute(sql, params=None):
        if fail_on and fail_on in sql:
            raise RuntimeError("denied")
        executed.append((sql, params))

    cursor.execute.side_effect = execute
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cursor
    return SimpleNamespace(connect=MagicMock(return_value=conn)), conn, executed


def test_missing_worker_databases_are_created_like_the_base():
    fake, conn, executed = _fake_server()
    with patch.dict(sys.modules, {"pymysql": fake}):
        names, problem = test_runs.prepare_worker_databases(_env(), 3)

    assert names == ["app_test", "app_test_2", "app_test_3"] and problem == ""
    assert fake.connect.call_args.kwargs["user"] == "root"
    creates = [s for s, _ in executed if s.startswith("CREATE")]
    assert creates == [
        "CREATE DATABASE IF NOT EXISTS `app_test_2` "
        "CHARACTER SET utf8mb4 COLLATE utf8mb4_bin",
        "CREATE DATABASE IF NOT EXISTS `app_test_3` "
        "CHARACTER SET utf8mb4 COLLATE utf8mb4_bin",
    ]
    grants = [(s, p) for s, p in executed if s.startswith("GRANT")]
    assert len(grants) == 2 and all(p == ("app_user",) for _, p in grants)
    conn.commit.assert_called_once()
    conn.close.assert_called_once()


def test_root_as_the_app_user_needs_no_grant():
    fake, _, executed = _fake_server()
    with patch.dict(sys.modules, {"pymysql": fake}):
        test_runs.prepare_worker_databases(_env(MARIADB_USER="root"), 2)
    assert not [s for s, _ in executed if s.startswith("GRANT")]


def test_a_refused_create_is_reported_and_closes():
    fake, conn, _ = _fake_server(fail_on="CREATE")
    with patch.dict(sys.modules, {"pymysql": fake}):
        names, problem = test_runs.prepare_worker_databases(_env(), 2)
    assert names == [] and "could not be created" in problem
    conn.close.assert_called_once()


# ── running ───────────────────────────────────────────────────────────


def _unit(name: str, weight: int, tmp_path: Path) -> test_runs.Unit:
    return test_runs.Unit(
        pkg=name,
        levels=("unit",),
        dirs=[tmp_path],
        cwd=tmp_path,
        env={"KEEP": "1", "MARIADB_TEST_DATABASE": "app_test"},
        weight=weight,
    )


def test_longest_first_keeps_plan_order_among_equals(tmp_path):
    units = [_unit(n, w, tmp_path) for n, w in [("a", 1), ("b", 5), ("c", 1), ("d", 5)]]
    assert test_runs.longest_first(units) == [1, 3, 0, 2]


def test_runs_are_shown_as_they_end_each_with_its_own_database(tmp_path):
    units = [_unit(n, w, tmp_path) for n, w in [("a", 1), ("b", 9), ("c", 3)]]
    seen_env: dict[str, dict] = {}
    busy: set[str] = set()
    clashes: list[str] = []
    lock = threading.Lock()

    def fake_run(cmd, **kwargs):
        name, env = cmd[0], kwargs["env"]
        worker = env[test_runs.WORKER_VARIABLE]
        with lock:
            seen_env[name] = env
            if worker in busy:
                clashes.append(worker)
            busy.add(worker)
        # The first unit in plan order finishes last.
        time.sleep({"a": 0.2, "b": 0.05, "c": 0.1}[name])
        with lock:
            busy.discard(worker)
        return SimpleNamespace(returncode={"a": 0, "b": 1, "c": 5}[name], stdout=name)

    shown: list[tuple] = []
    with patch.object(test_runs.subprocess, "run", side_effect=fake_run):
        codes = test_runs.run_parallel(
            units,
            ["app_test", "app_test_2"],
            lambda u: [u.pkg],
            lambda i, u, code, out: shown.append((i, u.pkg, code, out)),
        )

    assert codes == [0, 1, 5]
    # b and c start first (heaviest) and end before a, which waits for them.
    assert shown[-1] == (0, "a", 0, "a")
    assert sorted(shown) == [(0, "a", 0, "a"), (1, "b", 1, "b"), (2, "c", 5, "c")]
    assert clashes == []  # two runs at once never share a worker
    for env in seen_env.values():
        assert env["KEEP"] == "1"
        worker = int(env[test_runs.WORKER_VARIABLE])
        assert env["MARIADB_TEST_DATABASE"] == ["app_test", "app_test_2"][worker - 1]
    assert units[0].env["MARIADB_TEST_DATABASE"] == "app_test"  # not mutated


def test_a_missing_interpreter_fails_that_run(tmp_path):
    units = [_unit("a", 1, tmp_path)]
    with patch.object(
        test_runs.subprocess, "run", side_effect=FileNotFoundError("no pytest")
    ):
        out: list[str] = []
        codes = test_runs.run_parallel(
            units, ["app_test"], lambda u: ["pytest"], lambda *a: out.append(a[3])
        )
    assert codes == [1] and "no pytest" in out[0]


def test_worker_databases_go_to_the_tests_own_server_when_there_is_one():
    fake, _conn, _executed = _fake_server()
    with patch.dict(sys.modules, {"pymysql": fake}):
        test_runs.prepare_worker_databases(_env(MARIADB_TEST_HOSTNAME="db_test"), 2)

    assert fake.connect.call_args.kwargs["host"] == "db_test"


def test_without_it_they_go_to_the_development_server():
    fake, _conn, _executed = _fake_server()
    with patch.dict(sys.modules, {"pymysql": fake}):
        test_runs.prepare_worker_databases(_env(), 2)

    assert fake.connect.call_args.kwargs["host"] == "db"
