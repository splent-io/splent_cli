"""A line that imports the models of its features is read as one model."""

import click
import pytest

from splent_cli.services import line_model, spl_store

LINE = """imports
	models.proxy as proxy
features
	shop_spl
		mandatory
			auth {org 'splent-io', package 'splent_feature_auth'}
		optional
			proxy.proxy
			media {org 'splent-io', package 'splent_feature_media'}
constraints
	media => auth
	media => proxy.proxy_body_mb >= 20
"""
PROXY = """features
	proxy {org 'splent-io', package 'splent_feature_proxy'}
		mandatory
			proxy_exposure {param 'PROXY_EXPOSURE'}
				alternative
					proxy_edge {value 'edge'}
					proxy_behind {value 'behind'}
			Integer proxy_body_mb {param 'PROXY_BODY'}
constraints
	proxy_body_mb >= 1
"""


@pytest.fixture
def line(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.delenv("SPLENT_CACHE_DIR", raising=False)
    folder = tmp_path / "ws" / "splent_spl_shop"
    (folder / "models").mkdir(parents=True)
    (folder / "shop_spl.uvl").write_text(LINE)
    (folder / "models" / "proxy.uvl").write_text(PROXY)
    return folder


def test_the_whole_model_has_the_nodes_and_rules_of_both(line):
    pytest.importorskip("flamapy.core")
    text = open(line_model.whole(str(line / "shop_spl.uvl"))).read()

    assert "imports" not in text and "proxy.proxy" not in text
    assert "proxy {org 'splent-io', package 'splent_feature_proxy'}" in text
    assert "proxy_edge {value 'edge'}" in text
    assert "proxy_body_mb >= 1" in text
    assert "media => auth" in text
    assert "proxy_body_mb >= 20" in text


def test_a_model_that_imports_nothing_is_read_where_it_is(line):
    alone = line / "models" / "proxy.uvl"
    assert line_model.whole(str(alone)) == str(alone)


def test_a_change_in_an_imported_model_is_seen(line):
    pytest.importorskip("flamapy.core")
    path = str(line / "shop_spl.uvl")
    before = line_model.whole(path)
    (line / "models" / "proxy.uvl").write_text(PROXY.replace(">= 1", ">= 7"))
    after = line_model.whole(path)
    assert before != after
    assert "proxy_body_mb >= 7" in open(after).read()


def test_readers_get_the_whole_and_editors_the_file_of_the_author(line):
    pytest.importorskip("flamapy.core")
    workspace = line.parent
    source = str(line / "shop_spl.uvl")
    assert spl_store.source_uvl(workspace, "shop_spl") == source
    found = spl_store.find_uvl(workspace, "shop_spl")
    assert found != source
    assert "splent_feature_proxy" in open(found).read()


def test_the_tree_of_the_line_has_the_imported_nodes(line):
    pytest.importorskip("flamapy.core")
    from splent_cli.commands.uvl.uvl_utils import read_model_tree

    tree = read_model_tree(str(line / "shop_spl.uvl"))
    assert tree.package("proxy") == "splent_feature_proxy"
    assert tree.parents["proxy"] == "shop_spl"
    assert tree.attributes["proxy_body_mb"] == {"param": "PROXY_BODY"}


def test_a_missing_import_says_which_file(line):
    (line / "models" / "proxy.uvl").unlink()
    with pytest.raises(click.ClickException, match="imports proxy"):
        line_model.whole(str(line / "shop_spl.uvl"))


def test_two_nodes_with_one_name_are_refused(line):
    pytest.importorskip("flamapy.core")
    path = line / "shop_spl.uvl"
    path.write_text(
        LINE.replace("\t\t\tmedia {", "\t\t\tproxy_edge {").replace(
            "media =>", "proxy_edge =>"
        )
    )
    with pytest.raises(click.ClickException, match="more than one node.*proxy_edge"):
        line_model.whole(str(path))


def test_rules_name_an_imported_node_with_its_namespace(line):
    path = line / "shop_spl.uvl"
    assert line_model.name_in(path, "proxy") == "proxy.proxy"
    assert line_model.name_in(path, "auth") == "auth"


def test_an_imported_feature_is_not_taken_out_by_halves(line, monkeypatch):
    pytest.importorskip("flamapy.core")
    from click.testing import CliRunner

    from splent_cli.commands.spl.spl_remove_feature import cli_command

    monkeypatch.setenv("WORKING_DIR", str(line.parent))
    monkeypatch.delenv("SPLENT_APP", raising=False)
    result = CliRunner().invoke(cli_command, ["shop_spl", "proxy"])
    assert result.exit_code == 1
    assert "comes from its own model, proxy.uvl" in result.output
    assert (line / "shop_spl.uvl").read_text() == LINE
