"""A model can compare numbers the product's features hold."""

import sys

import click
import pytest

pytest.importorskip("flamapy.metamodels.z3_metamodel")

from splent_framework.params.schema import read_pyproject  # noqa: E402

from splent_cli.commands.uvl import uvl_utils  # noqa: E402
from splent_cli.utils import uvl_params  # noqa: E402
from splent_cli.utils.uvl_diagnosis import why_not  # noqa: E402

MODEL = """features
	shop
		mandatory
			proxy {org 'o', package 'splent_feature_proxy'}
				mandatory
					Integer proxy_body_mb {param 'PROXY_BODY'}
		optional
			media {org 'o', package 'splent_feature_media'}
				mandatory
					Integer media_upload_mb {param 'MEDIA_UPLOAD'}
constraints
	media => proxy_body_mb >= media_upload_mb
"""


def _params(proxy=None, media=None):
    found = {}
    for short, key, front, value in (
        ("proxy", "PROXY_BODY", "request_limit", proxy),
        ("media", "MEDIA_UPLOAD", "request_size", media),
    ):
        splent = {
            "config_schema": {key: {"type": "size", "uvl": True, "front": front}},
            "config": {} if value is None else {key: value},
        }
        read = read_pyproject(f"splent_feature_{short}", {"tool": {"splent": splent}})
        found.update(read.params)
    return found


@pytest.fixture
def uvl(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    path = tmp_path / "shop.uvl"
    path.write_text(MODEL)
    return str(path)


def _check(uvl, config, has_media=True, **defaults):
    params = _params(**defaults)
    tree = uvl_utils.read_model_tree(uvl)
    selected = {"shop", "proxy"} | ({"media"} if has_media else set())
    held = {k: p for k, p in params.items() if p.short in selected}
    selected |= set(uvl_params.selection(tree, held, config))
    numbers = uvl_params.numbers(tree, held, config)
    universe, _ = uvl_utils.list_all_features_from_uvl(uvl)
    conf = uvl_utils.write_csvconf_full(universe, selected)
    ok = uvl_utils.flama_model(uvl).satisfiable_configuration(conf, numbers=numbers)
    return ok, why_not(uvl, selected, numbers), numbers


def test_a_limit_that_holds_the_size_is_valid(uvl):
    ok, reasons, numbers = _check(uvl, {"PROXY_BODY": "256M"}, media="100M")
    assert (ok, reasons) == (True, [])
    assert numbers == {"proxy_body_mb": 256, "media_upload_mb": 100}


def test_a_short_limit_is_refused_and_both_values_said(uvl):
    ok, reasons, _ = _check(uvl, {"PROXY_BODY": "50M"}, media="100M")
    assert ok is False
    assert reasons == [
        "the constraint media => proxy_body_mb >= media_upload_mb does not hold: "
        "media is selected, proxy_body_mb is 50, media_upload_mb is 100"
    ]


def test_a_number_of_a_feature_left_out_is_not_compared(uvl):
    ok, reasons, _ = _check(uvl, {"PROXY_BODY": "50M"}, has_media=False)
    assert (ok, reasons) == (True, [])


def test_a_limit_left_out_is_the_one_the_build_works_out(uvl):
    ok, _, numbers = _check(uvl, {}, media="100M")
    assert ok is True
    assert numbers["proxy_body_mb"] == 101


def test_a_size_without_limit_is_not_compared(uvl):
    ok, reasons, numbers = _check(uvl, {"PROXY_BODY": "50M"}, media="unlimited")
    assert (ok, reasons) == (True, [])
    assert numbers["media_upload_mb"] is None


def test_sizes_are_megabytes_rounded_up(uvl):
    _, _, numbers = _check(uvl, {"PROXY_BODY": 1024 * 1024 + 1}, media="1M")
    assert numbers["proxy_body_mb"] == 2


def test_without_z3_it_says_what_to_install(uvl, monkeypatch):
    model = uvl_utils.flama_model(uvl)
    names, _ = uvl_utils.list_all_features_from_uvl(uvl)
    conf = uvl_utils.write_csvconf_full(names, set(names))
    monkeypatch.setitem(sys.modules, "flamapy.metamodels.z3_metamodel", None)
    with pytest.raises(click.ClickException, match=r"splent_cli\[uvl\]"):
        model.satisfiable_configuration(conf)


def test_counting_says_what_it_leaves_out(uvl, recwarn):
    model = uvl_utils.flama_model(uvl)
    assert model.configurations_number() == 2
    assert len(model.without_numbers) == 1
    assert not [w for w in recwarn.list if "leaves out" in str(w.message)]


def test_the_drift_check_wants_an_integer_for_a_number(tmp_path, uvl):
    path = tmp_path / "plain.uvl"
    path.write_text(MODEL.replace("Integer proxy", "proxy").split("constraints")[0])
    tree = uvl_utils.read_model_tree(str(path))

    class Feature:
        short, has_schema = "proxy", True
        declared = type("D", (), {"params": _params(proxy="5M")})

    said = [f.message for f in uvl_params.check_model(tree, [Feature], {})]
    assert any("proxy_body_mb is not an Integer" in m for m in said)
    assert not any("media_upload_mb is" in m for m in said)


def test_the_marketplace_says_what_a_number_is_by_itself(uvl):
    tree = uvl_utils.read_model_tree(uvl)
    said = [n["says"] for n in uvl_params.defaults(tree, _params(media="100M"))]
    assert said == ["MEDIA_UPLOAD = 100M", "PROXY_BODY, worked out from the features"]


def test_the_sample_of_a_line_keeps_its_numbers(uvl):
    from splent_cli.services import line_sampling

    tree = uvl_utils.read_model_tree(uvl)
    nodes = uvl_params.defaults(tree, _params(proxy="256M", media="100M"))
    assert all(n["default"] for n in nodes)
    found = line_sampling.sample(line_sampling.load(uvl, nodes), "all")
    assert found.total == 2
    assert {len(c.features) for c in found.configurations} == {1, 2}
