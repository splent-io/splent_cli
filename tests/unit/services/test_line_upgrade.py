"""A product that starts to follow its line, and then moves with it."""

import tomllib
from types import SimpleNamespace

import click
import pytest

from splent_cli.services import line_upgrade, remote
from splent_cli.utils.project_toml import loads

AUTH, MAIL, SEARCH, ENGINE = (
    f"splent_io/splent_feature_{n}" for n in ("auth", "mail", "search", "engine")
)


def _release(version="1.0.0", **versions):
    of = {"auth": "v1.0.0", "engine": "v1.0.0", "mail": "v1.0.0", "search": "v1.0.0"}
    of.update(versions)
    extra = {"auth": "always = true", "search": 'needs = ["engine"]'}
    return (
        f'[line]\nname = "wiki_spl"\nversion = "{version}"\n'
        '[model]\ndoi = "10.5281/zenodo.1"\n'
        '[runtime]\nsplent_framework = "1.47.0"\ngunicorn = ">=23,<24"\n'
        + "".join(
            f'[features.{n}]\npackage = "splent_io/splent_feature_{n}"\n'
            f'version = "{v}"\n{extra.get(n, "")}\n'
            for n, v in of.items()
        )
    )


BEFORE = f"""\
[project]
name = "my_wiki"

[tool.splent]
spl = "wiki_spl"
features = [
    "{AUTH}@v0.9.0",
    "{SEARCH}@v1.0.0",
    "{ENGINE}@v1.0.0",
]
features_dev = []

[tool.splent.spl_model]
doi = "10.5281/zenodo.1"

[tool.splent.runtime]
splent_framework = "1.46.0"
gunicorn = ">=23,<24"

[tool.splent.config]
SITE_NAME = "My wiki"  # shown in the header
"""


def _splent(text):
    return tomllib.loads(text)["tool"]["splent"]


def test_a_product_that_starts_to_follow_keeps_two_lines():
    text = line_upgrade.followed(BEFORE, _release())
    splent = _splent(text)
    assert splent.pop("config") == {"SITE_NAME": "My wiki"}
    assert splent == {"line": "wiki_spl@1.0.0", "select": ["search"]}
    assert "# shown in the header" in text


def test_it_has_the_features_it_had(tmp_path):
    text = line_upgrade.followed(BEFORE, _release())
    (tmp_path / "splent.line.toml").write_text(_release())
    features = loads(text, tmp_path)["tool"]["splent"]["features"]
    assert sorted(features) == [
        f"{AUTH}@v1.0.0",
        f"{ENGINE}@v1.0.0",
        f"{SEARCH}@v1.0.0",
    ]


def test_moving_on_changes_the_number_and_nothing_else():
    first = line_upgrade.followed(BEFORE, _release())
    second = line_upgrade.followed(first, _release("1.1.0", mail="v1.1.0"))
    assert second == first.replace("@1.0.0", "@1.1.0")


@pytest.mark.parametrize(
    "own, left",
    [
        (f"{AUTH}@v1.0.1", []),
        (f"{AUTH}@v1.0.2", [f"{AUTH}@v1.0.2"]),
        (AUTH, [AUTH]),
        ("acme/splent_feature_own@v1.0.0", ["acme/splent_feature_own@v1.0.0"]),
    ],
)
def test_a_fix_the_product_had_goes_when_the_line_has_it(own, left):
    text = (
        f'[tool.splent]\nline = "wiki_spl@1.0.0"\nselect = []\nfeatures = ["{own}"]\n'
    )
    splent = _splent(line_upgrade.followed(text, _release("1.0.1", auth="v1.0.1")))
    assert splent == {"line": "wiki_spl@1.0.1", "select": [], "features": left}


def test_a_product_without_what_every_product_has_is_told():
    text = BEFORE.replace(f'    "{AUTH}@v0.9.0",\n', "")
    with pytest.raises(click.ClickException, match="every product of wiki_spl has it"):
        line_upgrade.followed(text, _release())


def test_the_plan_is_one_upgrade_and_applies_whole(tmp_path, monkeypatch):
    releases = {"v1.0.0": _release(), "v1.1.0": _release("1.1.0", mail="v1.1.0")}
    monkeypatch.setattr(
        remote,
        "lookup",
        lambda ref: SimpleNamespace(
            path=ref,
            latest=lambda strict: "v1.1.0",
            read_file=lambda path, rev: releases.get(rev),
        ),
    )
    (tmp_path / "pyproject.toml").write_text(BEFORE)

    first = line_upgrade.plan(tmp_path, tmp_path, "wiki_spl@1.0.0")
    assert [(i.pinned, i.target) for i in first.upgrades] == [("-", "1.0.0")]
    assert first.apply(first.upgrades)
    assert (tmp_path / "splent.line.toml").read_text() == releases["v1.0.0"]

    second = line_upgrade.plan(tmp_path, tmp_path, None)
    assert [(i.pinned, i.target) for i in second.upgrades] == [("1.0.0", "1.1.0")]
    second.apply(second.upgrades)
    text = (tmp_path / "pyproject.toml").read_text()
    assert _splent(text)["line"] == "wiki_spl@1.1.0"

    assert line_upgrade.plan(tmp_path, tmp_path, None) is None
    with pytest.raises(click.ClickException, match="no splent.line.toml at v9.0.0"):
        line_upgrade.plan(tmp_path, tmp_path, "wiki_spl@9.0.0")
    with pytest.raises(click.ClickException, match="is of wiki_spl, not of shop_spl"):
        line_upgrade.plan(tmp_path, tmp_path, "shop_spl")


@pytest.mark.parametrize("valid", [True, False])
def test_feature_upgrade_leaves_it_on_the_newest_release(tmp_path, monkeypatch, valid):
    """The scheduled workflow of a product runs feature:upgrade, with no
    product running."""
    from click.testing import CliRunner

    from splent_cli.commands.feature import feature_upgrade as command
    from splent_cli.services import context

    product = tmp_path / "my_wiki"
    product.mkdir()
    text = line_upgrade.followed(BEFORE, _release())
    (product / "pyproject.toml").write_text(text)
    (product / "splent.line.toml").write_text(_release())
    monkeypatch.setattr(context, "workspace", lambda: tmp_path)
    monkeypatch.setattr(context, "require_app", lambda: "my_wiki")
    monkeypatch.setattr(line_upgrade, "published", lambda *a: _release("1.1.0"))
    monkeypatch.setattr(line_upgrade.LinePlan, "fetch", lambda self, item: None)
    monkeypatch.setattr(command, "validates", lambda name: (valid, ["it breaks"]))

    result = CliRunner().invoke(command.feature_upgrade, ["--yes"])
    now = (product / "pyproject.toml").read_text()
    if valid:
        assert result.exit_code == 0, result.output
        assert _splent(now)["line"] == "wiki_spl@1.1.0"
        assert (product / "splent.line.toml").read_text() == _release("1.1.0")
    else:
        assert result.exit_code == 1 and "it breaks" in result.output
        assert now == text
        assert (product / "splent.line.toml").read_text() == _release()
