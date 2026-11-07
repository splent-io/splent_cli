"""product:restart reinstalls a feature the container has from the wrong copy.

Its help said a feature switched to editable was installed again with
pip install -e, and the check only asked whether the feature was installed
at all: a feature switched between pinned and editable, or pinned at
another version, kept the copy it had.
"""

from unittest.mock import patch

from splent_cli.commands.product import product_restart as restart_mod

PRODUCT = "my_app"
LINKS = f"/workspace/{PRODUCT}/features/splent_io"


def _detect(installed, declared, tmp_path):
    (tmp_path / "splent_feature_notes").mkdir()
    with (
        patch.object(restart_mod, "_installed_features", return_value=installed),
        patch.object(restart_mod, "_declared_features", return_value=declared),
    ):
        return restart_mod._detect_changes("cid", str(tmp_path), PRODUCT, "dev")


def _feature(version=None):
    entry = "splent_io/splent_feature_notes" + (f"@{version}" if version else "")
    return {
        "entry": entry,
        "namespace": "splent_io",
        "name": "splent_feature_notes",
        "version": version,
        "editable": version is None,
    }


def _installed(version, location):
    return {"splent_feature_notes": {"version": version, "location": location}}


def test_an_editable_feature_from_either_editable_copy_stays(tmp_path):
    for location in (
        "/workspace/splent_feature_notes",
        f"{LINKS}/splent_feature_notes",
    ):
        assert _detect(_installed("1.0.0", location), [_feature()], tmp_path) == []
        (tmp_path / "splent_feature_notes").rmdir()


def test_a_feature_switched_to_editable_is_installed_again(tmp_path):
    installed = _installed("1.0.0", f"{LINKS}/splent_feature_notes@1.0.0")
    assert _detect(installed, [_feature()], tmp_path) == [
        ("splent_feature_notes", str(tmp_path / "splent_feature_notes"), True)
    ]


def test_a_feature_switched_to_pinned_is_installed_again(tmp_path):
    installed = _installed("1.0.0", f"{LINKS}/splent_feature_notes")
    assert _detect(installed, [_feature("1.0.0")], tmp_path) == [
        ("splent_feature_notes", "splent_io/splent_feature_notes@1.0.0", False)
    ]


def test_a_pinned_feature_at_another_version_is_installed_again(tmp_path):
    installed = _installed("1.0.0", f"{LINKS}/splent_feature_notes@1.0.0")
    assert _detect(installed, [_feature("1.1.0")], tmp_path) == [
        ("splent_feature_notes", "splent_io/splent_feature_notes@1.1.0", False)
    ]


def test_a_pinned_feature_as_pinned_stays(tmp_path):
    for location in (f"{LINKS}/splent_feature_notes@1.0.0", ""):
        installed = _installed("1.0.0", location)
        assert _detect(installed, [_feature("1.0.0")], tmp_path) == []
        (tmp_path / "splent_feature_notes").rmdir()


def test_a_missing_feature_is_installed(tmp_path):
    assert _detect({}, [_feature("1.0.0")], tmp_path) == [
        ("splent_feature_notes", "splent_io/splent_feature_notes@1.0.0", False)
    ]


def test_a_pin_tagged_with_v_matches_what_pip_reports(tmp_path):
    installed = _installed("1.28.0", f"{LINKS}/splent_feature_notes@v1.28.0")
    assert _detect(installed, [_feature("v1.28.0")], tmp_path) == []
