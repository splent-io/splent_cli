"""fetch_uvl never serves a cached model that records another DOI (P12-01).

cache_candidates already refused such a directory, but fetch_uvl returned the
file in it before looking at metadata.toml, so resolve_uvl fell straight
through to it and a product derived from a model it does not pin.
"""

import pytest

from splent_cli.services import spl_store

RIGHT = "10.5281/zenodo.23076870"
OTHER = "10.5281/zenodo.20837624"


class _Response:
    def __init__(self, text, status_code=200):
        self.text = text
        self.status_code = status_code


@pytest.fixture
def downloads(monkeypatch):
    calls = []

    def _get(url, **kwargs):
        calls.append(url)
        return _Response("features\n\tright_model\n")

    import requests

    monkeypatch.setattr(requests, "get", _get)
    return calls


def _other_doi_entry(workspace):
    """demo_spl@v4 holding the model of a different DOI."""
    entry = spl_store.cache_dir(workspace, "demo_spl", "v4")
    entry.mkdir(parents=True)
    (entry / "demo_spl.uvl").write_text("features\n\tother_model\n")
    spl_store.write_metadata(
        entry, spl_store.SplPin(name="demo_spl", doi=OTHER, version="v4")
    )
    return entry


def test_fetch_uvl_ignores_cached_file_with_other_doi(tmp_path, downloads):
    other = _other_doi_entry(tmp_path)
    pin = spl_store.SplPin(name="demo_spl", doi=RIGHT, version="v4")

    path = spl_store.fetch_uvl(tmp_path, pin, quiet=True)

    assert len(downloads) == 1
    assert "right_model" in open(path).read()
    # The other DOI's copy is left alone for whoever pins it.
    assert "other_model" in (other / "demo_spl.uvl").read_text()
    assert spl_store.cached_doi(other) == OTHER
    assert spl_store.cached_doi(path.rsplit("/", 1)[0]) == RIGHT


def test_resolve_uvl_serves_the_pinned_doi_and_then_works_offline(tmp_path, downloads):
    _other_doi_entry(tmp_path)
    pin = spl_store.SplPin(name="demo_spl", doi=RIGHT, version="v4")

    first = spl_store.resolve_uvl(tmp_path, "demo_spl", pin=pin, quiet=True)
    second = spl_store.resolve_uvl(tmp_path, "demo_spl", pin=pin, quiet=True)

    assert "right_model" in open(first).read()
    assert first == second
    assert len(downloads) == 1


def test_a_cached_copy_recording_no_doi_is_still_served(tmp_path, downloads):
    """Same policy as cache_candidates: an empty record is accepted."""
    entry = spl_store.cache_dir(tmp_path, "demo_spl", "v4")
    entry.mkdir(parents=True)
    (entry / "demo_spl.uvl").write_text("features\n\tlegacy\n")
    pin = spl_store.SplPin(name="demo_spl", doi=RIGHT, version="v4")

    path = spl_store.fetch_uvl(tmp_path, pin, quiet=True)

    assert path == str(entry / "demo_spl.uvl")
    assert downloads == []


def test_a_cached_copy_with_the_same_doi_is_served_offline(tmp_path, downloads):
    pin = spl_store.SplPin(name="demo_spl", doi=RIGHT, version="v4")
    spl_store.fetch_uvl(tmp_path, pin, quiet=True)
    spl_store.fetch_uvl(tmp_path, pin, quiet=True)
    assert len(downloads) == 1
