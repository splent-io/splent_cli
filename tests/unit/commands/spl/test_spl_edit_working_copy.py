"""spl:* commands never edit the cache; they edit the working copy.

The cache (.splent_cache/spls/<name>@<version>/) is derived data. A model
that only exists there is copied to splent_spl_<name>/ first, the edit goes
to the copy, and the cache is left exactly as it was downloaded.
"""

import pytest
from click.testing import CliRunner

from splent_cli.commands.spl.spl_add_feature import spl_add_feature
from splent_cli.commands.spl.spl_remove_feature import spl_remove_feature
from splent_cli.services import spl_store

SPL = "sample_splent_spl"
UVL = """\
features
\tSamplePlatform
\t\tmandatory
\t\t\tauth {org 'splent-io', package 'splent_feature_auth'}
\t\toptional
\t\t\tprofile {org 'splent-io', package 'splent_feature_profile'}
"""
META = """[spl]
name = "sample_splent_spl"
description = ""

[spl.uvl]
mirror = "uvlhub.io"
doi = "10.5281/zenodo.23076870"
concept_doi = "10.5281/zenodo.18873371"
version = "v4"
file = "sample_splent_spl.uvl"
"""


def assert_uvl_parses(path) -> set[str]:
    """Parse *path* with the real UVL parser, not the regex the commands use."""
    pytest.importorskip("flamapy")
    from splent_cli.commands.uvl.uvl_utils import list_all_features_from_uvl

    names, _ = list_all_features_from_uvl(str(path))
    return set(names)


def _cached(workspace):
    d = workspace / ".splent_cache" / "spls" / f"{SPL}@v4"
    d.mkdir(parents=True)
    (d / f"{SPL}.uvl").write_text(UVL)
    (d / "metadata.toml").write_text(META)
    return d / f"{SPL}.uvl"


def _feature(workspace):
    src = (
        workspace
        / "splent_feature_notes"
        / "src"
        / "splent_io"
        / "splent_feature_notes"
    )
    src.mkdir(parents=True)
    (src / "models.py").write_text(
        "class Notes(db.Model):\n    user_id = db.Column(db.ForeignKey('user.id'))\n"
    )


def test_add_feature_creates_the_working_copy_and_leaves_the_cache(workspace):
    cached = _cached(workspace)
    _feature(workspace)
    result = CliRunner().invoke(
        spl_add_feature, [SPL, "splent_feature_notes"], input="y\n"
    )
    assert result.exit_code == 0, result.output

    assert cached.read_text() == UVL
    copy = workspace / "splent_spl_sample_splent" / f"{SPL}.uvl"
    assert copy.is_file()
    assert "package 'splent_feature_notes'" in copy.read_text()
    assert "notes" in assert_uvl_parses(copy)
    assert (copy.parent / "metadata.toml").read_text() == META
    assert "came from the cache" in result.output
    assert "splent_spl_sample_splent/" in result.output
    # From now on the line resolves to the working copy.
    assert spl_store.find_uvl(str(workspace), SPL, version="v4") == str(copy)


def test_an_existing_working_copy_is_edited_in_place(workspace):
    _cached(workspace)
    _feature(workspace)
    copy_dir = workspace / "splent_spl_sample_splent"
    copy_dir.mkdir()
    (copy_dir / f"{SPL}.uvl").write_text(UVL)
    result = CliRunner().invoke(
        spl_add_feature, [SPL, "splent_feature_notes"], input="y\n"
    )
    assert result.exit_code == 0, result.output
    assert "came from the cache" not in result.output
    assert "splent_feature_notes" in (copy_dir / f"{SPL}.uvl").read_text()


def test_cancelling_creates_nothing(workspace):
    cached = _cached(workspace)
    _feature(workspace)
    CliRunner().invoke(spl_add_feature, [SPL, "splent_feature_notes"], input="n\n")
    assert not (workspace / "splent_spl_sample_splent").exists()
    assert cached.read_text() == UVL


def test_remove_feature_goes_to_the_working_copy_too(workspace):
    cached = _cached(workspace)
    result = CliRunner().invoke(spl_remove_feature, [SPL, "profile"])
    assert result.exit_code == 0, result.output
    assert cached.read_text() == UVL
    copy = workspace / "splent_spl_sample_splent" / f"{SPL}.uvl"
    assert "profile" not in copy.read_text()
    assert assert_uvl_parses(copy) == {"SamplePlatform", "auth"}
    assert copy.with_name(copy.name + ".bak").read_text() == UVL


def test_working_copy_and_fetched_cache_go_to_the_workspace_owner(
    workspace, monkeypatch
):
    """The CLI runs as root in its container; these live in the user's workspace."""
    import os
    from types import SimpleNamespace

    import requests

    chowned = []
    monkeypatch.setattr(spl_store.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(
        spl_store.os, "lchown", lambda p, u, g: chowned.append((str(p), u, g))
    )
    real_stat = os.stat
    monkeypatch.setattr(
        spl_store.os,
        "stat",
        lambda p, *a, **k: SimpleNamespace(st_uid=1000, st_gid=1000)
        if str(p) == str(workspace)
        else real_stat(p, *a, **k),
    )
    monkeypatch.setattr(
        "splent_cli.commands.uvl.uvl_utils.resolve_uvlhub_raw_url",
        lambda *a: "https://example.invalid/model.uvl",
    )
    monkeypatch.setattr(
        requests, "get", lambda *a, **k: SimpleNamespace(status_code=200, text=UVL)
    )
    pin = spl_store.SplPin(name=SPL, doi="10.1/x", version="v4")
    cached = spl_store.fetch_uvl(str(workspace), pin, quiet=True)
    assert any(p == os.path.dirname(cached) for p, _, _ in chowned)

    chowned.clear()
    copy = spl_store.create_working_copy(str(workspace), SPL, cached)
    assert any(p == str(copy) for p, _, _ in chowned)
    assert all((u, g) == (1000, 1000) for _, u, g in chowned)
