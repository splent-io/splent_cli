"""feature:test --cov: every run measures its feature's code into a data
file of its own, and one report per feature follows the runs.

No test run measured coverage, so nobody could say how much of a product's
code its thousands of tests reached.
"""

import subprocess
import sys
from pathlib import Path

import pytest

from splent_cli.commands.feature import feature_test as ft
from splent_cli.services.test_runs import Unit


def _unit(tmp_path):
    return Unit(
        pkg="splent_feature_x",
        levels=("unit",),
        dirs=[tmp_path / "tests" / "unit"],
        cwd=tmp_path,
        env={},
    )


def test_a_measured_run_covers_its_feature_and_writes_no_report_of_its_own(
    tmp_path,
):
    cmd = ft._pytest_command(_unit(tmp_path), None, False, None, cov_rc="/c/rc")

    assert f"--cov={tmp_path}" in cmd
    assert "--cov-config=/c/rc" in cmd
    assert "--cov-report=" in cmd


def test_an_unmeasured_run_is_as_before(tmp_path):
    cmd = ft._pytest_command(_unit(tmp_path), None, False, None)

    assert not [arg for arg in cmd if arg.startswith("--cov")]


def test_the_web_container_is_asked_to_measure_too():
    assert "--cov" in ft._passthrough_args("uvl", None, False, (), cov=True)
    assert "--cov" not in ft._passthrough_args("uvl", None, False, ())


def test_an_earlier_runs_data_is_cleared(tmp_path):
    (tmp_path / ".coverage.7").write_text("old")
    (tmp_path / ".coverage").write_text("old")

    rc = ft._prepare_coverage(tmp_path)

    assert not list(tmp_path.glob(".coverage*"))
    assert "*/tests/*" in rc.read_text()


def test_files_count_for_the_feature_whatever_copy_they_come_from():
    report = {
        "files": {
            "/workspace/.splent_cache/features/splent_io/splent_feature_uvl@v0.7.1"
            "/src/splent_io/splent_feature_uvl/services.py": {
                "summary": {"num_statements": 100, "missing_lines": 20}
            },
            "/workspace/splent_feature_uvl/src/splent_io/splent_feature_uvl/tasks.py": {
                "summary": {"num_statements": 50, "missing_lines": 5}
            },
            "/workspace/splent_feature_auth/src/splent_io/splent_feature_auth/routes.py": {
                "summary": {"num_statements": 10, "missing_lines": 10}
            },
            "/usr/lib/python3/site.py": {
                "summary": {"num_statements": 9, "missing_lines": 9}
            },
        }
    }

    assert ft.coverage_by_feature(report) == {
        "splent_feature_uvl": (150, 25),
        "splent_feature_auth": (10, 10),
    }


def test_the_runs_are_combined_into_one_report_per_feature(tmp_path, capsys):
    pytest.importorskip("coverage")
    source = tmp_path / "src" / "splent_io" / "splent_feature_x"
    source.mkdir(parents=True)
    (source / "mod.py").write_text(
        "def used():\n    return 1\n\n\ndef unused():\n    return 2\n"
    )
    folder = tmp_path / "coverage"
    rc = ft._prepare_coverage(folder)
    script = tmp_path / "run.py"
    script.write_text(
        f"import sys\nsys.path.insert(0, {str(source)!r})\nimport mod\nmod.used()\n"
    )
    subprocess.run(
        [
            sys.executable,
            "-m",
            "coverage",
            "run",
            f"--rcfile={rc}",
            f"--data-file={folder / '.coverage.1'}",
            f"--source={source}",
            str(script),
        ],
        check=True,
    )

    ft._report_coverage(folder, None)

    out = capsys.readouterr().out
    # Two definitions and the body of one of them: 3 of 4 statements.
    assert "75.0%  3/4 lines" in out
    assert Path(folder / "html" / "index.html").is_file()


def test_each_run_writes_a_data_file_of_its_own(tmp_path):
    # pytest-cov writes where the rc file says, not where COVERAGE_FILE does.
    first, second = ft._run_rc(tmp_path, 1), ft._run_rc(tmp_path, 2)

    assert f"data_file = {tmp_path / '.coverage.1'}" in first.read_text()
    assert f"data_file = {tmp_path / '.coverage.2'}" in second.read_text()
