"""A feature with most of the tests no longer holds every other worker back."""

import json
from pathlib import Path

from splent_cli.services import test_runs


def _feature(root, name, files, level="functional"):
    tests = root / name / "src" / "splent_io" / name / "tests" / level
    tests.mkdir(parents=True)
    for n in range(files):
        (tests / f"test_{n:02d}.py").write_text("def test(): pass\n")
    return test_runs.Unit(
        pkg=name, levels=(level,), dirs=[tests], cwd=root / name / "src", env={}
    )


def _files(units):
    return [f for u in units for f in u.dirs]


def test_a_run_much_longer_than_its_share_is_split_by_file(tmp_path):
    big = _feature(tmp_path, "splent_feature_dataset", 40)
    small = [_feature(tmp_path, f"splent_feature_s{n}", 2) for n in range(5)]

    runs = test_runs.balance([big, *small], workers=6, timings={})

    parts = [u for u in runs if u.pkg == "splent_feature_dataset"]
    assert len(parts) > 1
    assert [u.part for u in parts] == [(n + 1, len(parts)) for n in range(len(parts))]
    # every test file runs exactly once, each in one run
    original = test_runs.test_files(big.dirs[0])
    assert sorted(_files(parts)) == original
    # the small features are left as they were: whole level directories
    assert all(u.dirs == s.dirs and u.part is None for u, s in zip(runs[-5:], small))


def test_the_parts_are_about_the_same_length(tmp_path):
    big = _feature(tmp_path, "splent_feature_dataset", 12)
    files = test_runs.test_files(big.dirs[0])
    # one long file and many short ones
    timings = {test_runs.timing_key(files[0]): 60.0}
    timings |= {test_runs.timing_key(f): 5.0 for f in files[1:]}

    runs = test_runs.balance([big], workers=3, timings=timings)

    # 115 s over 3 workers: the long file alone, the short ones in two halves
    assert sorted((u.weight // 1000 for u in runs), reverse=True) == [60, 30, 25]
    alone = next(u for u in runs if u.weight == 60000)
    assert alone.dirs == [files[0]]


def test_the_times_of_another_version_count(tmp_path):
    cache = tmp_path / ".splent_cache" / "features" / "splent_io"
    old = cache / "splent_feature_x@v1.0.0" / "src" / "splent_io" / "splent_feature_x"
    new = cache / "splent_feature_x@v1.1.0" / "src" / "splent_io" / "splent_feature_x"
    working = tmp_path / "X" / "src" / "splent_io" / "splent_feature_x"
    file = "tests/unit/test_a.py"
    assert (
        test_runs.timing_key(old / file)
        == test_runs.timing_key(new / file)
        == test_runs.timing_key(working / file)
        == "splent_io/splent_feature_x/tests/unit/test_a.py"
    )

    kept = tmp_path / "hub_app.json"
    kept.write_text(json.dumps({str((old / file).relative_to(tmp_path)): 3.5}))
    assert test_runs.load_timings(kept) == {
        "splent_io/splent_feature_x/tests/unit/test_a.py": 3.5
    }


def test_what_is_not_split(tmp_path):
    one_file = _feature(tmp_path, "splent_feature_one", 1)
    e2e = _feature(tmp_path, "splent_feature_e2e", 30, level="e2e")
    quick = _feature(tmp_path, "splent_feature_quick", 5, level="unit")

    runs = test_runs.balance([one_file, e2e, quick], workers=8, timings={})

    assert [u.part for u in runs] == [None, None, None]


def test_one_worker_changes_nothing(tmp_path):
    big = _feature(tmp_path, "splent_feature_dataset", 40)
    assert test_runs.balance([big], workers=1, timings={}) == [big]


def test_the_longest_runs_start_first(tmp_path):
    big = _feature(tmp_path, "splent_feature_dataset", 40)
    small = _feature(tmp_path, "splent_feature_small", 2)

    runs = test_runs.balance([small, big], workers=4, timings={})
    order = test_runs.longest_first(runs)

    assert runs[order[0]].pkg == "splent_feature_dataset"
    assert runs[order[-1]].pkg == "splent_feature_small"


def test_unreadable_timings_are_none(tmp_path):
    assert test_runs.load_timings(tmp_path / "missing.json") == {}
    (tmp_path / "bad.json").write_text("{nope")
    assert test_runs.load_timings(tmp_path / "bad.json") == {}
    assert test_runs.timing_key(Path("/x/test_a.py")) is None


def test_each_part_keeps_the_order_the_whole_run_had(tmp_path):
    """Levels in turn, then the files of each: unit before functional, as
    one run of the feature had them, whatever the paths sort as."""
    root = (
        tmp_path / "splent_feature_auth" / "src" / "splent_io" / "splent_feature_auth"
    )
    dirs = []
    for level in ("unit", "functional"):
        d = root / "tests" / level
        d.mkdir(parents=True)
        for n in range(20):
            (d / f"test_{n:02d}.py").write_text("def test(): pass\n")
        dirs.append(d)
    unit = test_runs.Unit(
        pkg="splent_feature_auth",
        levels=("unit", "functional"),
        dirs=dirs,
        cwd=root,
        env={},
    )

    runs = test_runs.balance([unit], workers=4, timings={})

    assert len(runs) > 1
    for run in runs:
        levels = [f.parent.name for f in run.dirs]
        assert levels == sorted(levels, key=("unit", "functional").index)
