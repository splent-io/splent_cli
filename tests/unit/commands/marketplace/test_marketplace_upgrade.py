"""marketplace:upgrade: what is behind, and the CI that brings it up to date."""

import pytest
from click.testing import CliRunner

from splent_cli.commands.marketplace import marketplace_upgrade as command
from splent_cli.services import remote
from tests.unit.services.test_published_status import index  # noqa: F401


@pytest.fixture
def run(index, tmp_path, monkeypatch):  # noqa: F811
    for product in index["products"]:
        product["id"] = f"acme/{product['name']}"
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setattr(command.line_matrix, "index_for", lambda workspace: index)
    versions = {"splent_framework": "1.47.0", "splent_cli": "1.95.0"}
    monkeypatch.setattr(command, "newest", versions.get)
    started = []

    def start(self, workflow, **_):
        if self.name in run.refuses:
            raise remote.RemoteError("no token")
        started.append((self.name, workflow))
        return 204

    monkeypatch.setattr(remote.Repository, "run_workflow", start)

    def run(*args):
        return CliRunner().invoke(command.marketplace_upgrade, args)

    run.refuses, run.started, run.index = set(), started, index
    return run


def test_without_yes_it_only_says_what_it_would_do(run):
    result = run()
    assert result.exit_code == 0, result.output
    assert "mail v1.9.0 -> v1.10.0" in result.output
    assert "wiki_spl 1.0.0 -> 1.1.0" in result.output
    assert run.started == []


def test_it_starts_the_line_and_the_products_behind(run):
    assert run("--yes").exit_code == 0
    # shop_spl and good are up to date, and alone follows no release.
    assert run.started == [
        ("splent_spl_wiki", "splent-line.yml"),
        ("late", "splent-upgrade.yml"),
    ]


def test_a_feature_brings_its_lines_and_their_products(run):
    output = run("mail").output
    assert "wiki_spl" in output and "late" in output and "shop_spl" not in output
    assert run("nothing").exit_code == 1


def test_what_was_left_out_is_said_and_not_started_again(run):
    wiki = run.index["spls"][0]
    wiki["held"] = {"mail": {"version": "v1.10.0", "tests": ["mail unit t.py::x"]}}
    wiki["releases"][0]["framework"] = "1.47.0"
    del wiki["model"]
    result = run("--yes")
    assert "does not pass mail unit t.py::x" in result.output
    assert run.started == [("late", "splent-upgrade.yml")]


def test_one_that_cannot_be_started_is_said_and_the_others_go_on(run):
    run.refuses.add("splent_spl_wiki")
    result = run("--yes")
    assert result.exit_code == 1 and "no token" in result.output
    assert run.started == [("late", "splent-upgrade.yml")]
