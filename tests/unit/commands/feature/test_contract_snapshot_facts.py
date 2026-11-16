"""What the workspace maps read from a release snapshot is kept between runs.

A snapshot is a tag checked out and never edited, and scanning the hundreds
a workspace gathers was most of a contract.
"""

import subprocess
import sys

from splent_cli.commands.feature import feature_release as fr


def _slot(name):
    return f'{{{{ render_template_hooks("{name}") }}}}'


def _feature(root, short, slot):
    name = f"splent_feature_{short}"
    templates = root / "src" / "splent_io" / name / "templates"
    templates.mkdir(parents=True)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\n\n[tool.splent.contract]\n'
    )
    (templates / "page.html").write_text(_slot(slot))
    return templates / "page.html"


def _snapshot(ws, short, slot, version="v1.0.0"):
    root = ws / ".splent_cache" / "features" / "splent_io"
    return _feature(root / f"splent_feature_{short}@{version}", short, slot)


def _editable(ws, short, slot):
    return _feature(ws / f"splent_feature_{short}", short, slot)


def _scans(monkeypatch):
    scanned = []
    real = fr._feature_facts

    def counting(feature_dir):
        scanned.append(feature_dir.name)
        return real(feature_dir)

    monkeypatch.setattr(fr, "_feature_facts", counting)
    return scanned


def test_a_snapshot_is_scanned_once(tmp_path, monkeypatch):
    _snapshot(tmp_path, "auth", "auth.extra")
    scanned = _scans(monkeypatch)

    for _ in range(2):
        assert fr.build_slot_map(str(tmp_path)) == {"auth.extra": "auth"}

    assert scanned == ["splent_feature_auth@v1.0.0"]


def test_a_snapshot_checked_out_again_is_scanned_again(tmp_path, monkeypatch):
    page = _snapshot(tmp_path, "auth", "auth.extra")
    fr.build_slot_map(str(tmp_path))
    page.write_text(_slot("auth.other"))
    pyproject = page.parents[4] / "pyproject.toml"
    pyproject.write_text(pyproject.read_text() + 'version = "1.0.0"\n')
    scanned = _scans(monkeypatch)

    assert fr.build_slot_map(str(tmp_path)) == {"auth.other": "auth"}
    assert scanned == ["splent_feature_auth@v1.0.0"]


def test_a_new_scanner_scans_the_snapshots_again(tmp_path, monkeypatch):
    _snapshot(tmp_path, "auth", "auth.extra")
    fr.build_slot_map(str(tmp_path))
    monkeypatch.setattr(fr, "_scanner_stamp", lambda: "another scanner")
    scanned = _scans(monkeypatch)

    fr.build_slot_map(str(tmp_path))

    assert scanned == ["splent_feature_auth@v1.0.0"]


def test_an_editable_feature_is_scanned_every_time(tmp_path, monkeypatch):
    page = _editable(tmp_path, "notes", "notes.extra")
    scanned = _scans(monkeypatch)

    assert fr.build_slot_map(str(tmp_path)) == {"notes.extra": "notes"}
    page.write_text(_slot("notes.other"))
    assert fr.build_slot_map(str(tmp_path)) == {"notes.other": "notes"}

    assert scanned == ["splent_feature_notes", "splent_feature_notes"]


def test_a_cache_that_cannot_be_written_still_maps(tmp_path, monkeypatch):
    _snapshot(tmp_path, "auth", "auth.extra")

    def refuse(*args, **kwargs):
        raise PermissionError("read-only workspace")

    monkeypatch.setattr(fr.os, "replace", refuse)

    assert fr.build_slot_map(str(tmp_path)) == {"auth.extra": "auth"}
    assert fr.build_slot_map(str(tmp_path)) == {"auth.extra": "auth"}
    assert not list((tmp_path / ".splent_cache").glob("*.tmp"))


def test_the_maps_of_one_process_share_one_scan(tmp_path, monkeypatch):
    _editable(tmp_path, "notes", "notes.extra")
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setattr(fr, "_workspace_in_reach", lambda: str(tmp_path))
    fr.clear_default_maps()
    scanned = _scans(monkeypatch)

    try:
        fr._default_map(fr.build_slot_map)
        fr._default_map(fr.build_signal_map)
        fr._default_service_map()
        fr._default_table_map()
    finally:
        fr.clear_default_maps()

    assert scanned == ["splent_feature_notes"]


# A fresh interpreter: the test's own process has threads, and _scan_all
# forks only from one without.
_SCAN_IN_PROCESSES = """
import os, sys
from splent_cli.commands.feature import feature_release as fr
fr._SCAN_IN_PROCESSES_FROM = 2
forks = []
real_fork = os.fork
os.fork = lambda: forks.append(1) or real_fork()
dirs = fr._feature_dirs_in_reach(sys.argv[1])
alone = {d: fr._feature_facts(d) for d in dirs}
assert fr._scan_all(dirs) == alone
assert forks, "scanned in one process"
"""


def test_many_snapshots_scanned_in_processes_find_the_same(tmp_path):
    for i in range(4):
        _snapshot(tmp_path, f"f{i}", f"f{i}.extra")

    subprocess.run(
        [sys.executable, "-c", _SCAN_IN_PROCESSES, str(tmp_path)], check=True
    )
