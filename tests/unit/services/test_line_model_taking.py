"""A line takes the models its features publish, and joins what they ask."""

import click
import pytest

pytest.importorskip("flamapy.core")

from splent_framework.params.schema import parse_schema  # noqa: E402

from splent_cli.commands.uvl.uvl_utils import read_model_tree  # noqa: E402
from splent_cli.services.line_model import Sources  # noqa: E402

LINE = """// The shop.
features
	shop_spl
		mandatory
			auth {org 'o', package 'splent_feature_auth'}
		optional
			proxy {org 'o', package 'splent_feature_proxy'}
			media {org 'o', package 'splent_feature_media'}
constraints
	media => auth
	proxy => auth  // proxy asks for it
"""
PROXY = """features
	proxy {org 'o', package 'splent_feature_proxy'}
		mandatory
			Integer proxy_body_mb {param 'PROXY_BODY'}
"""
MEDIA = """features
	media {org 'o', package 'splent_feature_media'}
		mandatory
			Integer media_upload_mb {param 'MEDIA_UPLOAD'}
"""
RULE = "proxy.proxy & media.media => proxy.proxy_body_mb >= media.media_upload_mb"


@pytest.fixture(autouse=True)
def cache(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))


@pytest.fixture
def params():
    schema = {
        "PROXY_BODY": {"type": "size", "uvl": True, "front": "request_limit"},
        "MEDIA_UPLOAD": {"type": "size", "uvl": True, "front": "request_size"},
    }
    return parse_schema("splent_feature_x", schema).params


def test_the_line_joins_what_one_asks_with_what_the_other_gives(params):
    line = Sources("shop_spl.uvl", LINE).taking(
        {"proxy": PROXY, "media": MEDIA}, params
    )
    assert (
        line.text
        == """// The shop.
imports
	models.media as media
	models.proxy as proxy
features
	shop_spl
		mandatory
			auth {org 'o', package 'splent_feature_auth'}
		optional
			proxy.proxy
			media.media
constraints
	media.media => auth
	proxy.proxy => auth  // proxy asks for it
	// What the features ask of each other. Written by splent spl:release.
	proxy.proxy & media.media => proxy.proxy_body_mb >= media.media_upload_mb
	// End of what spl:release writes.
"""
    )
    whole = open(line.whole()).read()
    assert "(proxy & media) => (proxy_body_mb >= media_upload_mb)" in whole
    assert read_model_tree(line.whole()).numbers == {"proxy_body_mb", "media_upload_mb"}


def test_taking_them_again_changes_nothing(params):
    models = {"proxy": PROXY, "media": MEDIA}
    line = Sources("shop_spl.uvl", LINE).taking(models, params)
    assert line.taking(models, params) == line


def test_a_rule_goes_with_the_one_that_asked(params):
    line = Sources("shop_spl.uvl", LINE).taking(
        {"proxy": PROXY, "media": MEDIA}, params
    )
    plain = "features\n\tmedia {org 'o', package 'splent_feature_media'}\n"
    after = line.taking({"media": plain}, params)
    assert RULE in line.text and RULE not in after.text
    assert "spl:release" not in after.text


def test_the_files_come_back_as_they_were(params, tmp_path):
    line = Sources("shop_spl.uvl", LINE).taking({"proxy": PROXY}, params)
    folder = tmp_path / "line"
    folder.mkdir()
    path = line.write(folder)
    assert (folder / "models" / "proxy.uvl").read_text() == PROXY
    assert Sources.read(path) == line


def test_a_line_without_rules_gets_the_section_when_it_has_one(params):
    plain = LINE.split("constraints")[0]
    one = Sources("shop_spl.uvl", plain).taking({"proxy": PROXY}, params)
    assert "constraints" not in one.text
    both = one.taking({"media": MEDIA}, params)
    assert RULE in both.text
    assert read_model_tree(both.whole()).package("media") == "splent_feature_media"


def test_nodes_written_by_hand_are_not_thrown_away(params):
    by_hand = LINE.replace(
        "'splent_feature_proxy'}\n",
        "'splent_feature_proxy'}\n\t\t\t\toptional\n\t\t\t\t\tmine\n",
    )
    with pytest.raises(click.ClickException, match="nodes written below proxy"):
        Sources("shop_spl.uvl", by_hand).taking({"proxy": PROXY}, params)
