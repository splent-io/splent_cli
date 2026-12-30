"""Nobody chooses a host for the workspace. What names none is looked up."""

import json

import pytest
from click.testing import CliRunner

from splent_cli.commands.check.check_forge import check_forge
from splent_cli.services import marketplace, remote, whereabouts
from splent_cli.utils import forge
from splent_cli.utils.feature_utils import split_ref


def _entry(host, name="acme/splent_feature_x"):
    return {"id": name, "host": host}


@pytest.fixture
def index(workspace, monkeypatch):
    """Writes what the marketplace has in the copy of the workspace."""
    monkeypatch.delenv("SPLENT_FORGE_HOST")

    def write(*features, products=()):
        path = marketplace.index_cache_path(str(workspace))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "schema": marketplace.INDEX_SCHEMA,
                    "features": list(features),
                    "products": list(products),
                }
            )
        )

    return write


def test_the_host_left_out_is_written(index):
    index(_entry("github.com"))
    said = split_ref("acme/splent_feature_x@v1.0.0", note=True)
    assert said == ("github.com", "acme/splent_feature_x@v1.0.0")
    assert remote.lookup("acme", "splent_feature_x").host == "github.com"


def test_two_features_of_one_workspace_live_on_two_hosts(index):
    index(_entry("github.com"), _entry("gitlab.com", "lab/splent_feature_y"))
    refs = [
        whereabouts.full_ref(r)
        for r in ("acme/splent_feature_x", "lab/splent_feature_y")
    ]
    assert refs == [
        "github.com/acme/splent_feature_x",
        "gitlab.com/lab/splent_feature_y",
    ]


def test_a_product_is_looked_up_too(index):
    index(products=[_entry("gitlab.com", "acme/shop")])
    assert whereabouts.full_ref("acme/shop") == "gitlab.com/acme/shop"


@pytest.mark.parametrize(
    "ref",
    [
        "gitlab.com/acme/splent_feature_x",
        "splent_feature_x",
        "splent-io/splent_feature_x",
        "other/splent_feature_x",
    ],
)
def test_what_needs_no_host_stays_as_it_came(index, ref):
    index(_entry("github.com"), _entry("github.com", "splent-io/splent_feature_x"))
    assert whereabouts.full_ref(ref) == ref


def test_one_on_splents_own_host_stays_short(index):
    index(_entry(forge.DEFAULT_HOST))
    assert whereabouts.full_ref("acme/splent_feature_x") == "acme/splent_feature_x"


def test_on_two_hosts_the_person_says_which(index):
    index(_entry("github.com"), _entry("gitlab.com"))
    with pytest.raises(remote.BadReference, match="github.com and on gitlab.com"):
        whereabouts.full_ref("acme/splent_feature_x")


def test_the_published_index_answers_when_the_copy_does_not(index, monkeypatch):
    index()
    monkeypatch.setattr(
        whereabouts, "_published_index", lambda: {"features": [_entry("github.com")]}
    )
    found = whereabouts.full_ref("acme/splent_feature_x")
    assert found == "github.com/acme/splent_feature_x"


@pytest.mark.parametrize(
    "declares",
    [
        'features = ["acme/splent_feature_x@v1.0.0"]',
        'features = ["gitlab.com/acme/splent_feature_x@v1.0.0"]',
        'forge = "gitlab.com"',
    ],
)
def test_what_the_product_says_wins(index, workspace, monkeypatch, declares):
    index(_entry("github.com"))
    (workspace / "shop").mkdir()
    (workspace / "shop/pyproject.toml").write_text(f"[tool.splent]\n{declares}\n")
    monkeypatch.setenv("SPLENT_APP", "shop")
    assert whereabouts.full_ref("acme/splent_feature_x") == "acme/splent_feature_x"


def test_the_variable_is_still_read_and_check_forge_says_it_goes(index, monkeypatch):
    index(_entry("github.com"))
    monkeypatch.setenv("SPLENT_FORGE_HOST", "gitlab.com")
    assert whereabouts.full_ref("acme/splent_feature_x") == "acme/splent_feature_x"
    assert remote.lookup("acme", "splent_feature_x").host == "gitlab.com"
    assert "stop being read" in CliRunner().invoke(check_forge).output


def test_the_variable_with_splents_own_host_chooses_nothing(index, monkeypatch):
    index(_entry("github.com"))
    monkeypatch.setenv("SPLENT_FORGE_HOST", forge.DEFAULT_HOST)
    assert whereabouts.full_ref("acme/splent_feature_x").startswith("github.com/")
    assert "stop being read" not in CliRunner().invoke(check_forge).output
