"""spl:outdated compares against what the workspace itself holds (P12-07, D04-01, P12-21)."""

import click
import pytest
from click.testing import CliRunner

import splent_cli.commands.spl.spl_outdated as mod
from splent_cli.commands.spl.spl_outdated import latest_version_doi, spl_outdated
from splent_cli.services import spl_store
from tests.conftest import make_spl_cache_entry, make_spl_working_copy

UVL = "features\n\tdemo_spl\n"
CONCEPT = "10.5281/zenodo.100"


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.delenv("SPLENT_APP", raising=False)
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    return tmp_path


@pytest.fixture
def no_network(monkeypatch):
    import requests

    def _boom(*args, **kwargs):
        raise AssertionError("network call attempted")

    monkeypatch.setattr(requests, "get", _boom)


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


def _product(ws, name, doi, version, concept=CONCEPT, spl="demo_spl"):
    path = ws / name
    path.mkdir(parents=True, exist_ok=True)
    block = ""
    if doi is not None:
        block = (
            "\n[tool.splent.spl_model]\n"
            'mirror = "uvlhub.io"\n'
            f'doi = "{doi}"\n'
            f'concept_doi = "{concept}"\n'
            f'version = "{version}"\n'
        )
    (path / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\n\n[tool.splent]\nspl = "{spl}"\n{block}'
    )


def _line(output, product):
    return next(line for line in output.splitlines() if product in line)


# ---------------------------------------------------------------------------
# Local drift
# ---------------------------------------------------------------------------


def test_outdated_two_products_no_working_copy_flags_only_the_older(
    ws, runner, no_network
):
    # alpha_app sorts first but is the OLDER one. The cache holds both.
    _product(ws, "alpha_app", "10.1/two", "v2")
    _product(ws, "beta_app", "10.1/five", "v5")
    make_spl_cache_entry(ws, "demo_spl", UVL, version="v2", doi="10.1/two")
    make_spl_cache_entry(ws, "demo_spl", UVL, version="v5", doi="10.1/five")

    result = runner.invoke(spl_outdated, [])

    assert result.exit_code == 0, result.output
    assert "this workspace holds v5" in _line(result.output, "alpha_app")
    assert "up to date" in _line(result.output, "beta_app")
    assert "1 behind" in result.output


def test_spl_outdated_ignores_sibling_product_pins(ws, runner, no_network):
    """Only products, no working copy and no cache: they differ, nothing more."""
    _product(ws, "prod_a", "10.1/two", "v2")
    _product(ws, "prod_b", "10.1/three", "v3")

    result = runner.invoke(spl_outdated, [])

    assert result.exit_code == 0, result.output
    assert "this workspace holds" not in result.output
    assert "0 behind" in result.output
    assert "2 could not be determined" in result.output
    assert "up to date" not in result.output


def test_products_that_agree_without_a_reference_are_up_to_date(ws, runner, no_network):
    _product(ws, "prod_a", "10.1/two", "v2")
    _product(ws, "prod_b", "10.1/two", "v2")

    result = runner.invoke(spl_outdated, [])

    assert "0 behind" in result.output
    assert result.output.count("up to date") == 2


def test_a_product_newer_than_the_working_copy_is_not_behind(ws, runner, no_network):
    _product(ws, "app", "10.1/five", "v5")
    make_spl_working_copy(ws, "demo_spl", UVL, doi="10.1/three", version="v3")

    result = runner.invoke(spl_outdated, [])

    assert "0 behind" in result.output
    assert "this workspace holds" not in result.output


def test_versions_that_cannot_be_compared_are_not_called_behind(ws, runner, no_network):
    _product(ws, "app", "10.1/a", "stable")
    make_spl_working_copy(ws, "demo_spl", UVL, doi="10.1/b", version="beta")

    result = runner.invoke(spl_outdated, [])

    assert "0 behind" in result.output
    assert "1 could not be determined" in result.output


def test_the_builtin_pin_is_never_what_the_workspace_holds(
    ws, runner, no_network, monkeypatch
):
    monkeypatch.setattr(
        spl_store,
        "BUILTIN_PINS",
        {"demo_spl": spl_store.SplPin(name="demo_spl", doi="10.1/nine", version="v9")},
    )
    _product(ws, "app", "10.1/two", "v2")

    result = runner.invoke(spl_outdated, [])

    assert "this workspace holds" not in result.output
    assert "up to date" in _line(result.output, "app")


def test_outdated_product_without_doi_says_run_spl_pin(ws, runner, no_network):
    _product(ws, "app", None, None)

    result = runner.invoke(spl_outdated, [])

    assert result.exit_code == 0, result.output
    assert "no DOI recorded, run splent spl:pin" in _line(result.output, "app")
    assert "1 could not be determined" in result.output


def test_remote_uses_each_products_own_concept_doi(ws, runner, monkeypatch):
    _product(ws, "app", "10.1/two", "v2", concept="10.1/line")
    asked = []

    def _latest(mirror, concept_doi):
        asked.append((mirror, concept_doi))
        return ("10.1/five", "v5")

    monkeypatch.setattr(mod, "latest_version_doi", _latest)

    result = runner.invoke(spl_outdated, ["--remote"])

    assert asked == [("uvlhub.io", "10.1/line")]
    assert "the line is on v5" in result.output


# ---------------------------------------------------------------------------
# latest_version_doi, with the transport replaced
# ---------------------------------------------------------------------------


class _Response:
    def __init__(self, payload=None, status_code=200, json_error=False):
        self._payload = payload
        self.status_code = status_code
        self._json_error = json_error

    def json(self):
        if self._json_error:
            raise ValueError("not json")
        return self._payload


@pytest.fixture
def uvlhub(monkeypatch):
    import requests

    import splent_cli.commands.uvl.uvl_utils as uvl_utils

    monkeypatch.setattr(uvl_utils, "uvlhub_base_url", lambda: "https://hub.test")
    state = {"response": _Response({}), "urls": []}

    def _get(url, **kwargs):
        state["urls"].append(url)
        if isinstance(state["response"], Exception):
            raise state["response"]
        return state["response"]

    monkeypatch.setattr(requests, "get", _get)
    return state


def test_latest_version_doi_non_200_raises(uvlhub):
    uvlhub["response"] = _Response({}, status_code=500)
    with pytest.raises(click.ClickException) as exc:
        latest_version_doi("uvlhub.io", CONCEPT)
    assert "500" in str(exc.value.message)


def test_latest_version_doi_unreachable_raises(uvlhub):
    import requests

    uvlhub["response"] = requests.ConnectionError("down")
    with pytest.raises(click.ClickException) as exc:
        latest_version_doi("uvlhub.io", CONCEPT)
    assert "Could not reach" in exc.value.message


@pytest.mark.parametrize(
    "response",
    [
        _Response(json_error=True),
        _Response(["not", "a", "dict"]),
        _Response({"title": "no doi here"}),
        _Response({"doi": CONCEPT}),
    ],
)
def test_latest_version_doi_unreadable_shapes_return_none(uvlhub, response):
    uvlhub["response"] = response
    assert latest_version_doi("uvlhub.io", CONCEPT) is None


def test_latest_version_doi_reads_version_doi_and_label(uvlhub):
    uvlhub["response"] = _Response({"version_doi": "10.1/five", "version": "v5"})

    assert latest_version_doi("uvlhub.io", CONCEPT) == ("10.1/five", "v5")
    assert uvlhub["urls"] == [f"https://hub.test/doi/{CONCEPT}/"]


def test_latest_version_doi_does_not_ask_a_foreign_mirror(uvlhub):
    assert latest_version_doi("elsewhere.example", CONCEPT) is None
    assert latest_version_doi("uvlhub.io", "") is None
    assert uvlhub["urls"] == []
