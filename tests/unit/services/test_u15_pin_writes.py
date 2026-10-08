"""Pins and metadata are validated before they touch the disk (P12-03, P12-15)."""

import tomllib

import click
import pytest

from splent_cli.services import spl_store

DOI = "10.5281/zenodo.21610307"


def _pyproject(tmp_path, body):
    product = tmp_path / "app"
    product.mkdir()
    path = product / "pyproject.toml"
    path.write_text(body)
    return path


BASE = '[project]\nname = "app"\n\n[tool.splent]\nspl = "demo_spl"\n'


def test_values_with_quotes_are_escaped_and_read_back(tmp_path):
    path = _pyproject(tmp_path, BASE)

    spl_store.write_product_pin(
        path,
        spl_store.SplPin(
            name="demo_spl", doi=DOI, version='v2 "beta"', file='a\\b "x".uvl'
        ),
    )

    model = tomllib.loads(path.read_text())["tool"]["splent"]["spl_model"]
    assert model["version"] == 'v2 "beta"'
    assert model["file"] == 'a\\b "x".uvl'


def test_a_newline_in_a_value_cannot_inject_a_table(tmp_path):
    path = _pyproject(tmp_path, BASE)

    spl_store.write_product_pin(
        path,
        spl_store.SplPin(name="demo_spl", doi='10.1/x"\n[tool.evil]\nk = "v'),
    )

    data = tomllib.loads(path.read_text())
    assert "evil" not in data["tool"]


def test_write_product_pin_restores_the_file_when_validation_fails(tmp_path):
    # An inline spl_model table: the appended block would declare it twice,
    # so the new text does not parse and nothing may reach the disk.
    path = _pyproject(tmp_path, BASE + 'spl_model = { doi = "10.1/old" }\n')
    before = path.read_text()

    with pytest.raises(click.ClickException):
        spl_store.write_product_pin(path, spl_store.SplPin(name="demo_spl", doi=DOI))

    assert path.read_text() == before
    tomllib.loads(path.read_text())


def test_an_unparseable_pyproject_is_left_untouched(tmp_path):
    path = _pyproject(tmp_path, BASE + "broken = \n")
    before = path.read_text()

    with pytest.raises(click.ClickException):
        spl_store.write_product_pin(path, spl_store.SplPin(name="demo_spl", doi=DOI))

    assert path.read_text() == before


def test_repin_with_commented_header_replaces_block(tmp_path):
    path = _pyproject(
        tmp_path,
        BASE + "\n[tool.splent.spl_model]  # managed by spl:pin\n"
        'mirror = "uvlhub.io"\ndoi = "10.1/old"\n',
    )

    spl_store.write_product_pin(path, spl_store.SplPin(name="demo_spl", doi=DOI))

    text = path.read_text()
    assert text.count("[tool.splent.spl_model]") == 1
    assert tomllib.loads(text)["tool"]["splent"]["spl_model"]["doi"] == DOI


def test_write_metadata_escapes_all_fields(tmp_path):
    pin = spl_store.SplPin(
        name="demo_spl",
        doi='10.1/"q"',
        concept_doi='10.1/"c"',
        version='v1 "rc"',
        file='cms "v1".uvl',
        mirror="uvlhub.io",
        description='say "hi"',
    )

    meta = spl_store.write_metadata(tmp_path, pin)

    data = tomllib.loads(meta.read_text())
    assert data["spl"]["description"] == 'say "hi"'
    assert data["spl"]["uvl"]["doi"] == '10.1/"q"'
    assert data["spl"]["uvl"]["file"] == 'cms "v1".uvl'
    assert data["spl"]["uvl"]["version"] == 'v1 "rc"'
    assert spl_store.cached_doi(tmp_path) == '10.1/"q"'


def test_control_characters_are_escaped_not_written_raw(tmp_path):
    path = _pyproject(tmp_path, BASE)
    pin = spl_store.SplPin(name="demo_spl", doi="10.1/\x01x")

    spl_store.write_product_pin(path, pin)
    spl_store.write_metadata(tmp_path, pin)

    assert spl_store.read_product_pin(tmp_path, "app").doi == "10.1/\x01x"
    assert spl_store.cached_doi(tmp_path) == "10.1/\x01x"


def test_an_unparseable_metadata_counts_as_contradicting(tmp_path):
    entry = spl_store.cache_dir(tmp_path, "demo_spl", "v1")
    entry.mkdir(parents=True)
    (entry / "demo_spl.uvl").write_text("features\n\tbroken\n")
    (entry / spl_store.METADATA_FILENAME).write_text('[spl.uvl]\ndoi = "10.1/a\n')

    assert entry not in spl_store.cache_candidates(
        tmp_path, "demo_spl", "v1", "10.1/other"
    )
    assert spl_store.find_uvl(tmp_path, "demo_spl", doi="10.1/other") is None
    # With no DOI to defend, the copy is still usable.
    assert spl_store.find_uvl(tmp_path, "demo_spl") is not None
