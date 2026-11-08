"""A feature model is parsed once, then read back from what was kept."""

import pytest

from splent_cli.commands.uvl import uvl_utils

pytest.importorskip("flamapy")

MODEL = """features
    shop
        mandatory
            auth
        optional
            notes
constraints
    notes => auth
"""


@pytest.fixture
def parses(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(uvl_utils, "_MODELS", {})
    calls = []
    real = uvl_utils._discover_metamodels

    def counting():
        discover = real()
        transform = discover.use_transformation_t2m

        def parse(path, dst):
            if dst == "fm":
                calls.append(path)
            return transform(path, dst)

        discover.use_transformation_t2m = parse
        return discover

    monkeypatch.setattr(uvl_utils, "_discover_metamodels", counting)
    return calls


def _names(model):
    return sorted(f.name for f in model.get_features())


def test_a_model_is_parsed_once(tmp_path, parses):
    uvl = tmp_path / "shop.uvl"
    uvl.write_text(MODEL)

    first = uvl_utils.read_feature_model(str(uvl))
    second = uvl_utils.read_feature_model(str(uvl))

    assert _names(first) == _names(second) == ["auth", "notes", "shop"]
    assert len(second.get_constraints()) == 1
    assert len(parses) == 1


def test_each_caller_gets_a_copy_of_its_own(tmp_path, parses):
    uvl = tmp_path / "shop.uvl"
    uvl.write_text(MODEL)
    uvl_utils.read_feature_model(str(uvl)).get_constraints().clear()

    assert len(uvl_utils.read_feature_model(str(uvl)).get_constraints()) == 1


def test_another_process_reads_what_was_kept(tmp_path, parses, monkeypatch):
    uvl = tmp_path / "shop.uvl"
    uvl.write_text(MODEL)
    uvl_utils.read_feature_model(str(uvl))
    monkeypatch.setattr(uvl_utils, "_MODELS", {})

    assert _names(uvl_utils.read_feature_model(str(uvl))) == ["auth", "notes", "shop"]
    assert len(parses) == 1


def test_an_edited_model_is_parsed_again(tmp_path, parses):
    uvl = tmp_path / "shop.uvl"
    uvl.write_text(MODEL)
    uvl_utils.read_feature_model(str(uvl))
    uvl.write_text(MODEL.replace("notes", "posts"))

    assert _names(uvl_utils.read_feature_model(str(uvl))) == ["auth", "posts", "shop"]
    assert len(parses) == 2


def test_a_damaged_entry_is_parsed_again(tmp_path, parses, monkeypatch):
    uvl = tmp_path / "shop.uvl"
    uvl.write_text(MODEL)
    uvl_utils.read_feature_model(str(uvl))
    for kept in (tmp_path / "cache" / "splent" / "feature-models").iterdir():
        kept.write_bytes(b"not a pickle")
    monkeypatch.setattr(uvl_utils, "_MODELS", {})

    assert _names(uvl_utils.read_feature_model(str(uvl))) == ["auth", "notes", "shop"]
    assert len(parses) == 2


def test_the_sat_interface_reads_the_kept_model(tmp_path, parses):
    uvl = tmp_path / "shop.uvl"
    uvl.write_text(MODEL)
    uvl_utils.read_feature_model(str(uvl))
    conf = uvl_utils.write_csvconf_full(["shop", "auth", "notes"], {"shop", "notes"})

    satisfiable = uvl_utils.flama_model(str(uvl)).satisfiable_configuration(conf)

    assert satisfiable is False
    assert len(parses) == 1
