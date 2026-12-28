"""Names and versions from a pin never lead a write out of the cache (P12-05, P02-04)."""

import click
import pytest

from splent_cli.services import spl_store
from tests.conftest import make_spl_cache_entry, make_spl_working_copy


class _Response:
    def __init__(self, text, status_code=200):
        self.text = text
        self.status_code = status_code


@pytest.fixture
def downloads(monkeypatch):
    calls = []

    def _get(url, **kwargs):
        calls.append(url)
        return _Response("features\n\tdownloaded\n")

    import requests

    monkeypatch.setattr(requests, "get", _get)
    return calls


def _inside(path, root):
    return path.resolve().is_relative_to(root.resolve())


def test_ordinary_versions_keep_their_directory_names(tmp_path):
    assert spl_store.cache_dir(tmp_path, "demo_spl", "v4").name == "demo_spl@v4"
    assert spl_store.cache_dir(tmp_path, "demo_spl", "4").name == "demo_spl@4"
    assert spl_store.cache_dir(tmp_path, "demo_spl", "1.2.0").name == ("demo_spl@1.2.0")


def test_a_version_with_separators_stays_a_single_segment(tmp_path):
    leaf = spl_store.cache_dir(tmp_path, "demo_spl", "v1/../../../../escaped")
    assert leaf.parent == spl_store.cache_root(tmp_path)
    assert "/" not in leaf.name
    assert _inside(leaf, spl_store.cache_root(tmp_path))


@pytest.mark.parametrize(
    "name", ["../x", "a/b", "..", "a\\b", "", "bad\x00name", "tab\tname"]
)
def test_a_name_that_is_not_a_single_directory_is_refused(tmp_path, name):
    with pytest.raises(click.ClickException):
        spl_store.cache_dir(tmp_path, name, "v1")


def test_fetch_never_writes_outside_cache_for_traversal_version(tmp_path, downloads):
    copy = make_spl_working_copy(tmp_path, "demo_spl", "features\n\tmine\n")
    pin = spl_store.SplPin(
        name="demo_spl", doi="10.1/x", version="../../../splent_spl_demo"
    )

    path = spl_store.fetch_uvl(tmp_path, pin, force=True, quiet=True)

    assert _inside(__import__("pathlib").Path(path), spl_store.cache_root(tmp_path))
    assert (copy / "demo_spl.uvl").read_text() == "features\n\tmine\n"


def test_fetch_refuses_a_name_that_escapes_the_cache(tmp_path, downloads):
    pin = spl_store.SplPin(name="../../outside", doi="10.1/x", version="v1")
    with pytest.raises(click.ClickException):
        spl_store.fetch_uvl(tmp_path, pin, quiet=True)
    assert downloads == []
    assert not (tmp_path.parent / "outside.uvl").exists()


def test_fetch_refuses_a_cache_root_that_leads_elsewhere(tmp_path, downloads):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    ws = tmp_path / "ws"
    (ws / ".splent_cache").mkdir(parents=True)
    # A symlinked leaf pointing out of the cache must not be written through.
    root = spl_store.cache_root(ws)
    root.mkdir()
    (root / "demo_spl@v1").symlink_to(outside, target_is_directory=True)

    pin = spl_store.SplPin(name="demo_spl", doi="10.1/x", version="v1")
    with pytest.raises(click.ClickException):
        spl_store.fetch_uvl(ws, pin, force=True, quiet=True)
    assert list(outside.iterdir()) == []


def test_check_deps_refuses_pin_that_escapes_cache(tmp_path, downloads):
    """product_uvl(allow_fetch=True), the path product:validate takes."""
    product = tmp_path / "app"
    product.mkdir()
    (product / "pyproject.toml").write_text(
        '[tool.splent]\nspl = "demo_spl"\n\n[tool.splent.spl_model]\n'
        'doi = "10.1/x"\nversion = "v1/../../../../escaped_dir"\n'
    )

    path = spl_store.product_uvl(tmp_path, "app", allow_fetch=True)

    assert path is not None
    assert _inside(__import__("pathlib").Path(path), spl_store.cache_root(tmp_path))
    assert not (tmp_path.parent / "escaped_dir").exists()


def test_fetch_refuses_a_name_with_a_nul_character(tmp_path, downloads):
    pin = spl_store.SplPin(name="demo\x00spl", doi="10.1/x", version="v1")

    with pytest.raises(click.ClickException):
        spl_store.fetch_uvl(tmp_path, pin, force=True, quiet=True)
    assert downloads == []


def test_a_stray_cache_directory_is_not_taken_for_an_spl(tmp_path):
    make_spl_cache_entry(tmp_path, "demo_spl", "features\n\tdemo\n", version="v1")
    root = spl_store.cache_root(tmp_path)
    (root / ".trash").mkdir()
    (root / ".git@x").mkdir()
    (root / "has space").mkdir()
    bad_copy = tmp_path / "splent_spl_weird"
    bad_copy.mkdir()
    (bad_copy / "metadata.toml").write_text('name = "../escape"\n')

    names = spl_store.known_spls(tmp_path)

    assert "demo_spl" in names
    assert not {".trash", ".git", "has space", "../escape"} & set(names)
    for name in names:
        spl_store.cache_candidates(tmp_path, name)


def test_spl_list_survives_a_stray_cache_directory(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from splent_cli.commands.spl.spl_list import spl_list

    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.delenv("SPLENT_APP", raising=False)
    make_spl_cache_entry(tmp_path, "demo_spl", "features\n\tdemo\n", version="v1")
    (spl_store.cache_root(tmp_path) / ".trash").mkdir()

    result = CliRunner().invoke(spl_list, [])

    assert result.exit_code == 0, result.output
    assert "demo_spl" in result.output
    assert ".trash" not in result.output
