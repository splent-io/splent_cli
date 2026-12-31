"""spl:show prints a model to be read, spl:check says what it rules out."""

import pytest
from click.testing import CliRunner

from splent_cli.commands.spl import spl_check as check_module
from splent_cli.commands.spl import spl_show as show_module
from splent_cli.services import context
from splent_cli.utils.uvl_text import readable

MODEL = """// What the line is about.
features
	shop
		mandatory
			auth {org 'splent-io', package 'splent_feature_auth'}
			// One at least.
			sells
				or
					books {org 'splent-io', package 'splent_feature_books'}
					talks {org 'splent-io', package 'splent_feature_talks'}
		optional
			seats {org 'splent-io', package 'splent_feature_seats'} // only talks
			tips {param 'SHOP_TIPS', value 'a, b // c'}
			news {org 'splent-io', package 'splent_feature_news'}
constraints
	/* Somebody sits
	   at a talk. */
	seats => talks
	books => auth
	tips => books | talks | news
	seats => auth
"""

CLEAN = """features
    shop
        mandatory
            auth
            sells
                or
                    books
                    talks
        optional
            seats
            tips {param 'SHOP_TIPS', value 'a, b // c'}
            news

constraints
    seats => talks
    books => auth
    tips => books | talks | news
    seats => auth
"""


@pytest.fixture
def run(tmp_path, monkeypatch):
    path = tmp_path / "shop.uvl"
    monkeypatch.setattr(context, "is_detached", lambda *a: True, raising=False)
    monkeypatch.delenv("SPLENT_APP", raising=False)
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    for module, name in (
        (show_module, "_resolve_source"),
        (check_module, "_resolve_spl"),
    ):
        monkeypatch.setattr(module, name, lambda spl: (spl, str(path)))

    def go(command, *args, model=MODEL):
        path.write_text(model, encoding="utf-8")
        return CliRunner().invoke(command.cli_command, ["shop", *args])

    return go


def test_it_prints_the_model_to_be_read(run):
    result = run(show_module)
    assert result.exit_code == 0 and result.output == CLEAN
    # It is UVL still, and reading it again changes nothing.
    assert readable(result.output) == CLEAN


def test_the_tree_alone_and_the_file_as_it_is(run):
    tree = run(show_module, "--tree").output
    assert tree == CLEAN[: CLEAN.index("\nconstraints")]
    assert run(show_module, "--raw").output == MODEL
    assert run(show_module, "--raw", "--tree").exit_code == 2


def _part(output, title):
    """The lines under a title."""
    block = output.split(f"  {title} (")[1].split("\n\n")[0]
    return [line.strip() for line in block.splitlines()[2:]]


def test_it_says_which_rules_matter(run):
    pytest.importorskip("flamapy.metamodels.pysat_metamodel")
    result = run(check_module)
    assert result.exit_code == 0, result.output
    assert "4, and 1 rule something out" in result.output
    assert _part(result.output, "Rules that matter") == ["seats => talks"]
    assert _part(result.output, "Rules that rule nothing out") == [
        "books => auth",
        "tips => (books | talks | news)",
        "seats => auth",
    ]
    assert _part(result.output, "Features on their own") == ["news", "tips"]
    # 3 ways to sell, tips and news or not, and seats only with talks.
    assert "Products : 20" in result.output


def test_a_dead_feature_and_a_line_without_products_fail(run):
    pytest.importorskip("flamapy.metamodels.pysat_metamodel")
    dead = run(check_module, model=MODEL + "\tseats => !talks\n")
    assert dead.exit_code == 1 and _part(dead.output, "Dead") == ["seats"]
    none = run(check_module, model=MODEL + "\t!auth\n")
    assert none.exit_code == 1 and "No product is valid" in none.output


def test_what_every_product_has_is_not_optional(run):
    pytest.importorskip("flamapy.metamodels.pysat_metamodel")
    result = run(check_module, model=MODEL + "\tauth => news\n")
    assert _part(result.output, "Never optional") == ["news"]
