"""read_pin treats a pin as one unit (P12-02, D04-01).

It used to merge field by field, so the DOI of one source travelled with the
version, file and concept DOI of another, and a sibling product's pin passed
for what the workspace holds.
"""

import pytest

from splent_cli.services import spl_store
from tests.conftest import make_spl_cache_entry, make_spl_working_copy

UVL = "features\n\tdemo_spl\n"
BUILTIN = spl_store.SplPin(
    name="demo_spl",
    doi="10.5281/zenodo.23076870",
    concept_doi="10.5281/zenodo.18873371",
    version="v4",
    file="demo_spl.uvl",
    description="Shipped",
)


def _product(workspace, name, doi, version="", concept="", file=None, spl="demo_spl"):
    path = workspace / name
    path.mkdir(parents=True, exist_ok=True)
    extra = f'file = "{file}"\n' if file else ""
    (path / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\n\n[tool.splent]\nspl = "{spl}"\n\n'
        "[tool.splent.spl_model]\n"
        'mirror = "uvlhub.io"\n'
        f'doi = "{doi}"\n'
        f'concept_doi = "{concept}"\n'
        f'version = "{version}"\n' + extra
    )
    return path


@pytest.fixture
def builtin(monkeypatch):
    monkeypatch.setattr(spl_store, "BUILTIN_PINS", {"demo_spl": BUILTIN})


def test_read_pin_does_not_mix_version_from_other_doi(tmp_path, builtin):
    _product(tmp_path, "app", doi="10.5281/zenodo.20837624", file="old_name.uvl")

    pin = spl_store.read_pin(tmp_path, "demo_spl", product="app")

    assert pin.doi == "10.5281/zenodo.20837624"
    assert pin.version is None
    assert pin.concept_doi is None
    assert pin.file == "old_name.uvl"
    # So the cache is keyed on the DOI, not on the builtin's v4.
    assert spl_store.cache_dir(
        tmp_path, "demo_spl", pin.version, pin.doi
    ).name.endswith("10.5281_zenodo.20837624")


def test_a_source_with_the_same_doi_fills_the_gaps(tmp_path, builtin):
    _product(tmp_path, "app", doi=BUILTIN.doi)

    pin = spl_store.read_pin(tmp_path, "demo_spl", product="app")

    assert (pin.doi, pin.version, pin.concept_doi, pin.file) == (
        BUILTIN.doi,
        "v4",
        BUILTIN.concept_doi,
        "demo_spl.uvl",
    )


def test_a_cache_entry_of_another_doi_contributes_nothing(tmp_path):
    _product(tmp_path, "app", doi="10.1/a")
    make_spl_cache_entry(
        tmp_path, "demo_spl", UVL, version="v9", doi="10.1/b", concept_doi="10.1/c"
    )

    pin = spl_store.read_pin(tmp_path, "demo_spl")

    assert pin.doi == "10.1/a"
    assert pin.version is None
    assert pin.concept_doi is None


def test_a_sibling_product_is_not_what_the_workspace_holds(tmp_path):
    _product(tmp_path, "alpha_app", doi="10.1/two", version="v2")

    assert spl_store.read_pin(tmp_path, "demo_spl").doi == "10.1/two"
    assert spl_store.read_pin(tmp_path, "demo_spl", include_products=False).doi is None


def test_include_products_false_still_reads_the_asking_product(tmp_path):
    _product(tmp_path, "alpha_app", doi="10.1/two", version="v2")
    _product(tmp_path, "beta_app", doi="10.1/three", version="v3")

    pin = spl_store.read_pin(
        tmp_path, "demo_spl", product="beta_app", include_products=False
    )

    assert (pin.doi, pin.version) == ("10.1/three", "v3")


def test_include_products_false_keeps_working_copy_cache_and_builtin(tmp_path, builtin):
    _product(tmp_path, "alpha_app", doi="10.1/two", version="v2")
    assert (
        spl_store.read_pin(tmp_path, "demo_spl", include_products=False).doi
        == BUILTIN.doi
    )

    make_spl_working_copy(tmp_path, "demo_spl", UVL, doi="10.1/five", version="v5")
    pin = spl_store.read_pin(tmp_path, "demo_spl", include_products=False)
    assert (pin.doi, pin.version) == ("10.1/five", "v5")
    # The builtin pin belongs to another DOI and lends nothing.
    assert pin.concept_doi is None


def test_an_explicit_doi_takes_fields_only_from_matching_sources(tmp_path, builtin):
    _product(tmp_path, "app", doi="10.1/two", version="v2", concept="10.1/line")

    pin = spl_store.read_pin(tmp_path, "demo_spl", product="app", doi=BUILTIN.doi)
    assert (pin.doi, pin.version, pin.file) == (BUILTIN.doi, "v4", "demo_spl.uvl")

    unknown = spl_store.read_pin(tmp_path, "demo_spl", product="app", doi="10.1/new")
    assert (unknown.doi, unknown.version, unknown.file) == ("10.1/new", None, None)


def test_the_newest_cache_entry_is_the_one_read(tmp_path):
    make_spl_cache_entry(tmp_path, "demo_spl", UVL, version="v1", doi="10.1/one")
    make_spl_cache_entry(tmp_path, "demo_spl", UVL, version="v2", doi="10.1/two")

    pin = spl_store.read_pin(tmp_path, "demo_spl")

    assert (pin.doi, pin.version) == ("10.1/two", "v2")

    make_spl_cache_entry(tmp_path, "demo_spl", UVL, version="v10", doi="10.1/ten")
    assert spl_store.read_pin(tmp_path, "demo_spl").version == "v10"
