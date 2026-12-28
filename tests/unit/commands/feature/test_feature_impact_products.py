"""feature:impact --products, from the command line to the report."""

import json

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature.feature_impact import feature_impact
from splent_cli.services import line_matrix, neutral_app, test_lab
from splent_cli.services.test_lab import Result


def _product(name, version):
    return {
        "name": name,
        "ref": f"splent-io/{name}",
        "host": "git.splent.io",
        "version": "v1.0.0",
        "features": [
            {"org": "splent-io", "package": "splent_feature_mail", "version": version}
        ],
    }


INDEX = {
    "features": [
        {"short": "mail", "repo": "splent_feature_mail", "org": "splent-io"},
    ],
    "products": [_product("wiki", "v1.0.0"), _product("hub", "v2.0.0")],
}


class FakeLab:
    #: Products that fail with the version, and as they are.
    after: tuple = ()
    before: tuple = ()
    ran: list = []

    def __init__(self, logs, jobs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def run_all(self, trials, on_done=None):
        type(self).ran += trials
        found = []
        for trial in trials:
            bad = self.after if trial.spec["replace"] else self.before
            fails = trial.label in bad
            result = Result(trial)
            for step in ("resolve", "validate", "install", "migrate", "tests"):
                ok = not (fails and step == "tests")
                result.steps.append({"name": step, "ok": ok, "why": "", "seconds": 1})
            result.tests = [
                {
                    "feature": "mail",
                    "level": "unit",
                    "test": "test_send",
                    "outcome": "failed" if fails else "passed",
                    "why": "",
                }
            ]
            found.append(result)
        return found


@pytest.fixture
def lab(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.delenv("SPLENT_APP", raising=False)
    monkeypatch.setattr(line_matrix, "index_for", lambda workspace: INDEX)
    monkeypatch.setattr(neutral_app, "published_version", lambda *a, **k: "v3.0.0")
    monkeypatch.setattr(test_lab, "Lab", FakeLab)
    for name, value in (("ran", []), ("after", ()), ("before", ())):
        monkeypatch.setattr(FakeLab, name, value)
    return FakeLab


def _run(*args):
    return CliRunner().invoke(feature_impact, ["mail", "--products", *args])


def test_every_product_safe_exits_0(lab):
    result = _run()
    assert result.exit_code == 0, result.output
    assert result.output.count(" safe\n") == 2
    # Nothing failed, so no product runs a second time.
    assert len(lab.ran) == 2
    assert lab.ran[0].spec["replace"] == {
        "splent_feature_mail": "splent-io/splent_feature_mail@v3.0.0"
    }


def test_a_product_the_version_breaks(lab, monkeypatch):
    monkeypatch.setattr(lab, "after", ("wiki",))
    result = _run()
    assert result.exit_code == 1
    assert "broken" in result.output
    assert "mail test_send" in result.output
    # As it is, to know whether it failed already, and once more to be sure.
    as_is, again = lab.ran[-2:]
    assert as_is.label == again.label == "wiki"
    assert as_is.spec["replace"] == {} and again.spec["replace"]


def test_a_product_that_failed_before_is_not_blamed_on_it(lab, monkeypatch):
    monkeypatch.setattr(lab, "after", ("wiki",))
    monkeypatch.setattr(lab, "before", ("wiki",))
    result = _run()
    assert "already failing" in result.output
    assert "broken" not in result.output


def test_a_product_already_on_the_version_is_left_out(lab):
    result = _run("--to", "2.0.0")
    assert "Already on it: hub" in result.output
    assert [t.label for t in lab.ran] == ["wiki"]


def test_one_product_only(lab):
    _run("--product", "hub")
    assert [t.label for t in lab.ran] == ["hub"]


def test_a_working_copy_is_what_is_tested_by_default(lab, tmp_path):
    copy = tmp_path / "splent_feature_mail"
    package = copy / "src" / "splent_io" / "splent_feature_mail"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    (copy / "pyproject.toml").write_text(
        '[project]\nname = "splent_feature_mail"\n[tool.splent.contract]\n'
    )
    result = _run()
    assert "your working copy" in result.output
    assert all(t.copies == {"splent_feature_mail": copy} for t in lab.ran)


def test_nobody_uses_it(lab, monkeypatch):
    monkeypatch.setattr(
        line_matrix, "index_for", lambda workspace: {**INDEX, "products": []}
    )
    result = _run()
    assert result.exit_code == 0
    assert "nothing to test" in result.output


def test_an_unknown_product_is_refused(lab):
    result = _run("--product", "nothing")
    assert result.exit_code == 1
    assert "nothing is not a product that uses" in result.output


@pytest.mark.parametrize("option", [["--to", "v1"], ["--product", "x"], ["--json"]])
def test_its_options_need_products(lab, option):
    result = CliRunner().invoke(feature_impact, ["mail", *option])
    assert result.exit_code == 2
    assert "go with --products" in result.output


def test_json_is_only_json(lab, monkeypatch):
    monkeypatch.setattr(lab, "after", ("wiki",))
    data = json.loads(_run("--json").output)
    assert data["version"] == "v3.0.0"
    verdicts = {p["product"]: p["verdict"] for p in data["products"]}
    assert verdicts == {"hub": "safe", "wiki": "broken"}


@pytest.mark.parametrize("fails", [True, False])
def test_a_version_that_changes_the_framework_says_so(lab, monkeypatch, fails):
    move = {
        "package": "splent_framework",
        "before": "1.18.2",
        "after": "1.38.0",
        "because": ["splent_feature_mail 3.0.0 needs >=1.30.0"],
    }
    run_all = lab.run_all

    def moving(self, trials, on_done=None):
        found = run_all(self, trials, on_done)
        for trial, result in zip(trials, found):
            if trial.spec["replace"] and trial.label == "wiki":
                result.moved = [move]
        return found

    monkeypatch.setattr(lab, "run_all", moving)
    monkeypatch.setattr(lab, "after", ("wiki",) if fails else ())
    result = _run()
    said = (
        "splent_framework moved from 1.18.2 to 1.38.0, "
        "splent_feature_mail 3.0.0 needs >=1.30.0"
    )
    assert result.output.count(said) == 1
    assert ("may come from that move" in result.output) is fails
    products = json.loads(_run("--json").output)["products"]
    assert {p["product"]: p["moved"] for p in products} == {"wiki": [said], "hub": []}
