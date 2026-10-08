"""spl:create validates the name and never shadows a published line.

The name is joined onto the workspace for the directory, written into
metadata.toml and used as the root feature of the model, all unchecked:
'../escaped' wrote outside the workspace, a quote broke metadata.toml and a
hyphen gave a root feature UVL rejects. And a name that already has a DOI got
an empty working copy, which wins over the cache for every product of the
line, so all of them saw only the root.
"""

import pytest
from click.testing import CliRunner

from splent_cli.commands.spl.spl_create import spl_create
from splent_cli.services import spl_store


@pytest.fixture
def nested_workspace(tmp_path, monkeypatch):
    """A workspace two levels down, so an escape still lands under tmp_path."""
    ws = tmp_path / "base" / "ws"
    ws.mkdir(parents=True)
    monkeypatch.setenv("WORKING_DIR", str(ws))
    monkeypatch.delenv("SPLENT_APP", raising=False)
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    return ws


@pytest.fixture
def no_network(monkeypatch):
    import requests

    def _boom(*args, **kwargs):
        raise AssertionError(f"network call attempted: {args}")

    monkeypatch.setattr(requests, "get", _boom)
    monkeypatch.setattr(requests, "post", _boom)


def _out(result):
    return result.output + (result.stderr or "")


@pytest.mark.parametrize(
    "name",
    [
        "../../escaped",
        "../escaped",
        "a/b",
        'my"spl',
        "my-spl",
        "My_Spl",
        "1spl",
        "",
        "features",
    ],
)
def test_spl_create_rejects_unsafe_names(nested_workspace, tmp_path, no_network, name):
    result = CliRunner(mix_stderr=False).invoke(spl_create, [name])

    assert result.exit_code == 1
    out = _out(result)
    assert "is not a valid SPL name" in out
    assert "Traceback" not in out
    # Nothing was created, inside the workspace or anywhere above it.
    assert list(nested_workspace.iterdir()) == []
    assert sorted(p.name for p in tmp_path.rglob("*")) == ["base", "ws"]


def test_a_valid_name_still_creates_a_parseable_model(nested_workspace, no_network):
    result = CliRunner(mix_stderr=False).invoke(spl_create, ["my_spl"])

    assert result.exit_code == 0, _out(result)
    uvl = nested_workspace / "splent_spl_my" / "my_spl.uvl"
    assert uvl.is_file()
    pytest.importorskip("flamapy")
    from splent_cli.commands.uvl.uvl_utils import list_all_features_from_uvl

    assert list_all_features_from_uvl(str(uvl)) == (["my_spl"], "my_spl")


SAMPLE_PIN = spl_store.SplPin(
    name="sample_splent_spl",
    doi="10.5281/zenodo.23076870",
    version="v4",
    file="sample_splent_spl.uvl",
)


def test_spl_create_refuses_known_published_line(
    nested_workspace, no_network, monkeypatch
):
    """The sample line has a DOI built in, so a fresh workspace already knows it."""
    # tests/conftest.py empties the built-in pins for every test.
    monkeypatch.setattr(spl_store, "BUILTIN_PINS", {"sample_splent_spl": SAMPLE_PIN})
    result = CliRunner(mix_stderr=False).invoke(spl_create, ["sample_splent_spl"])

    assert result.exit_code == 1
    out = _out(result)
    assert "already published" in out
    assert SAMPLE_PIN.doi in out
    assert "splent spl:fetch sample_splent_spl" in out
    assert "splent spl:add-feature sample_splent_spl" in out
    assert spl_store.working_copy(str(nested_workspace), "sample_splent_spl") is None
    assert list(nested_workspace.iterdir()) == []


def test_a_line_a_product_pins_by_doi_is_refused_too(nested_workspace, no_network):
    product = nested_workspace / "demo_app"
    product.mkdir()
    (product / "pyproject.toml").write_text(
        '[project]\nname = "demo_app"\n\n[tool.splent]\nspl = "demo_spl"\n\n'
        '[tool.splent.spl_model]\ndoi = "10.5281/zenodo.1"\nversion = "v1"\n'
    )

    result = CliRunner(mix_stderr=False).invoke(spl_create, ["demo_spl"])

    assert result.exit_code == 1
    assert "10.5281/zenodo.1" in _out(result)
    assert not (nested_workspace / "splent_spl_demo").exists()
