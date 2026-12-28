"""A feature that takes another framework or CLI along is said, and why."""

import pytest

from splent_cli.utils import core_moves


@pytest.fixture
def site(tmp_path, monkeypatch):
    """A real site-packages folder, the only one importlib.metadata sees."""
    monkeypatch.setattr(core_moves.md.sys, "path", [str(tmp_path)])

    def install(name, version, *needs):
        for old in tmp_path.glob(f"{name}-*.dist-info"):
            (old / "METADATA").unlink()
            old.rmdir()
        folder = tmp_path / f"{name}-{version}.dist-info"
        folder.mkdir()
        lines = ["Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}"]
        lines += [f"Requires-Dist: {n}" for n in needs]
        (folder / "METADATA").write_text("\n".join(lines) + "\n")

    return install


def test_nothing_moved(site):
    site("splent_framework", "1.18.2")
    before = core_moves.installed()
    site("splent_feature_a", "1.0.0", "splent_framework>=1.10")
    assert before == {"splent_framework": "1.18.2"}
    assert core_moves.moves(before) == []


def test_the_feature_that_asked_for_it_is_named(site):
    site("splent_framework", "1.18.2")
    site("splent_cli", "1.70.0")
    before = core_moves.installed()
    site("splent_framework", "1.38.0")
    site("splent_feature_session", "1.3.1", "splent-framework>=1.30.0")
    site("splent_feature_a", "1.0.0", "splent_framework>=1.10")
    site("splent_feature_b", "1.0.0", 'splent_framework>=1.35; extra == "dev"')
    [move] = core_moves.moves(before)
    assert (move.package, move.before, move.after) == (
        "splent_framework",
        "1.18.2",
        "1.38.0",
    )
    assert move.because == ["splent_feature_session 1.3.1 needs >=1.30.0"]
    assert core_moves.sentence(move.as_dict()) == (
        "splent_framework moved from 1.18.2 to 1.38.0, "
        "splent_feature_session 1.3.1 needs >=1.30.0"
    )


def test_a_move_nobody_asked_for_is_said_without_a_reason(site):
    site("splent_framework", "1.18.2")
    before = core_moves.installed()
    site("splent_framework", "1.19.0")
    [move] = core_moves.moves(before)
    assert core_moves.sentence(move.as_dict()) == (
        "splent_framework moved from 1.18.2 to 1.19.0"
    )


def test_a_package_that_was_not_there_did_not_move(site):
    before = core_moves.installed()
    site("splent_framework", "1.38.0")
    assert before == {} and core_moves.moves(before) == []
