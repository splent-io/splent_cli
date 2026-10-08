"""spl:pin writes one coherent pin into the product it names (P12-02, P12-11, D04-01)."""

import tomllib

import pytest
from click.testing import CliRunner

from splent_cli.commands.spl.spl_pin import spl_pin
from splent_cli.services import spl_store
from tests.conftest import make_spl_cache_entry, make_spl_working_copy

UVL = "features\n\tdemo_spl\n"


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    monkeypatch.setenv("SPLENT_APP", "app")

    import requests

    def _boom(*args, **kwargs):
        raise AssertionError("network call attempted")

    monkeypatch.setattr(requests, "get", _boom)
    return tmp_path


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


def _out(result):
    return result.output + (result.stderr or "")


def _product(ws, name="app", spl="demo_spl", model=None):
    path = ws / name
    path.mkdir(parents=True, exist_ok=True)
    head = f'[project]\nname = "{name}"\n\n[tool.splent]\n'
    if spl:
        head += f'spl = "{spl}"\n'
    body = head
    if model:
        body += "\n[tool.splent.spl_model]\n" + "".join(
            f'{key} = "{value}"\n' for key, value in model.items()
        )
    (path / "pyproject.toml").write_text(body)
    return path / "pyproject.toml"


def _model(ws, name="app"):
    return tomllib.loads((ws / name / "pyproject.toml").read_text())["tool"]["splent"]


def test_spl_pin_explicit_doi_drops_stale_version(ws, runner):
    _product(
        ws,
        model={"doi": "10.1/two", "version": "v2", "file": "old_name.uvl"},
    )

    result = runner.invoke(spl_pin, ["--doi", "10.1/three"])

    assert result.exit_code == 0, _out(result)
    model = _model(ws)["spl_model"]
    assert model["doi"] == "10.1/three"
    assert model["version"] == ""
    assert "file" not in model


def test_an_explicit_doi_inherits_from_a_source_with_that_doi(ws, runner):
    _product(ws, model={"doi": "10.1/two", "version": "v2"})
    make_spl_cache_entry(
        ws, "demo_spl", UVL, version="v3", doi="10.1/three", concept_doi="10.1/line"
    )

    result = runner.invoke(spl_pin, ["--doi", "10.1/three"])

    assert result.exit_code == 0, _out(result)
    model = _model(ws)["spl_model"]
    assert (model["doi"], model["version"], model["concept_doi"]) == (
        "10.1/three",
        "v3",
        "10.1/line",
    )


def test_spl_pin_never_adopts_a_sibling_products_pin(ws, runner):
    # alpha_app sorts first and pins v2; app pins v3. No working copy.
    _product(ws, name="alpha_app", model={"doi": "10.1/two", "version": "v2"})
    _product(ws, model={"doi": "10.1/three", "version": "v3"})

    result = runner.invoke(spl_pin, [])

    assert result.exit_code == 0, _out(result)
    assert _model(ws)["spl_model"]["doi"] == "10.1/three"


def test_spl_pin_keeps_a_pin_newer_than_the_workspace_model(ws, runner):
    _product(ws, model={"doi": "10.1/three", "version": "v3"})
    make_spl_working_copy(ws, "demo_spl", UVL, doi="10.1/two", version="v2")

    result = runner.invoke(spl_pin, [])

    assert result.exit_code == 0, _out(result)
    model = _model(ws)["spl_model"]
    assert (model["doi"], model["version"]) == ("10.1/three", "v3")
    assert "newer than" in result.output
    assert "was " not in result.output


def test_the_pin_the_cli_ships_never_overrides_a_product_pin(ws, runner, monkeypatch):
    # A fresh workspace: no working copy and no cache entry, only the pin the
    # CLI ships (the shared conftest empties it; this test restores it).
    builtin = spl_store.SplPin(
        name="sample_splent_spl",
        doi="10.5281/zenodo.23076870",
        concept_doi="10.5281/zenodo.18873371",
        version="v4",
        file="sample_splent_spl.uvl",
    )
    monkeypatch.setattr(spl_store, "BUILTIN_PINS", {builtin.name: builtin})
    for model in (
        {"doi": "10.1/five", "version": "v5"},
        {"doi": "10.5281/zenodo.20837624"},
    ):
        _product(ws, spl="sample_splent_spl", model=model)

        result = runner.invoke(spl_pin, [])

        assert result.exit_code == 0, _out(result)
        pinned = _model(ws)["spl_model"]
        assert pinned["doi"] == model["doi"]
        assert pinned.get("version", "") == model.get("version", "")
        assert builtin.doi not in result.output
        assert "this workspace holds" not in result.output


def test_spl_pin_refuses_when_it_cannot_tell_which_is_newer(ws, runner):
    _product(ws, model={"doi": "10.1/a", "version": "stable"})
    make_spl_working_copy(ws, "demo_spl", UVL, doi="10.1/b", version="beta")

    result = runner.invoke(spl_pin, [])

    assert result.exit_code != 0
    assert _model(ws)["spl_model"]["doi"] == "10.1/a"


def test_spl_pin_moves_forward_and_prints_old_and_new(ws, runner):
    _product(ws, model={"doi": "10.1/two", "version": "v2"})
    make_spl_working_copy(ws, "demo_spl", UVL, doi="10.1/five", version="v5")

    result = runner.invoke(spl_pin, [])

    assert result.exit_code == 0, _out(result)
    assert _model(ws)["spl_model"]["doi"] == "10.1/five"
    assert "v2" in result.output and "v5" in result.output


def test_with_nothing_newer_the_current_pin_is_kept(ws, runner):
    _product(ws, model={"doi": "10.1/two", "version": "v2", "concept_doi": "10.1/c"})

    result = runner.invoke(spl_pin, [])

    assert result.exit_code == 0, _out(result)
    model = _model(ws)["spl_model"]
    assert (model["doi"], model["version"], model["concept_doi"]) == (
        "10.1/two",
        "v2",
        "10.1/c",
    )


def test_pin_writes_the_spl_name_when_the_product_declares_none(ws, runner):
    _product(ws, spl=None)

    result = runner.invoke(spl_pin, ["demo_spl", "--doi", "10.1/x"])

    assert result.exit_code == 0, _out(result)
    splent = _model(ws)
    assert splent["spl"] == "demo_spl"
    assert splent["spl_model"]["doi"] == "10.1/x"


def test_pin_refuses_a_name_the_product_does_not_declare(ws, runner):
    path = _product(ws, spl="cms_spl", model={"doi": "10.1/cms"})
    before = path.read_text()

    result = runner.invoke(spl_pin, ["openwiki_spl", "--doi", "10.1/wiki"])

    assert result.exit_code != 0
    assert "--switch" in _out(result)
    assert path.read_text() == before


def test_switch_moves_the_product_to_the_other_line(ws, runner):
    _product(ws, spl="cms_spl", model={"doi": "10.1/cms", "version": "v3"})

    result = runner.invoke(spl_pin, ["openwiki_spl", "--doi", "10.1/wiki", "--switch"])

    assert result.exit_code == 0, _out(result)
    splent = _model(ws)
    assert splent["spl"] == "openwiki_spl"
    assert splent["spl_model"]["doi"] == "10.1/wiki"
    assert splent["spl_model"]["version"] == ""
    assert spl_store.read_product_pin(str(ws), "app").name == "openwiki_spl"
