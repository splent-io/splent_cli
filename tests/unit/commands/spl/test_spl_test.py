"""spl:test, from the command line to the report."""

import json

import click
import pytest
from click.testing import CliRunner

from splent_cli.commands.spl.spl_test import spl_test
from splent_cli.services import line_matrix, spl_store, test_lab
from splent_cli.services.test_lab import Result

UVL = """features
	shop
		mandatory
			auth {org 'splent-io', package 'splent_feature_auth'}
		optional
			cache {org 'splent-io', package 'splent_feature_cache'}
			mail {org 'splent-io', package 'splent_feature_mail'}
			digest {org 'splent-io', package 'splent_feature_digest'}
"""


def _released(short, **extra):
    return {
        "short": short,
        "repo": f"splent_feature_{short}",
        "org": "splent-io",
        "version": "v1.0.0",
        "env": None,
        "schema": {},
        **extra,
    }


INDEX = {
    "features": [_released(s) for s in ("auth", "cache", "digest")]
    + [_released("mail", env="dev")],
    "spls": [],
    "products": [],
}


class FakeLab:
    """Runs no container: BREAKS says how a set of features ends."""

    breaks = staticmethod(lambda features, spec: [])
    stops = staticmethod(lambda features: None)
    error = ""
    ran: list = []

    def __init__(self, logs, jobs):
        self.logs = logs

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def run_all(self, trials, on_done=None):
        return [self._one(t, on_done) for t in trials]

    def _one(self, trial, on_done):
        type(self).ran.append(trial)
        features = {
            e.split("splent_feature_")[1].split("@")[0]
            for entries in trial.spec["features"].values()
            for e in entries
        }
        result = Result(trial, seconds=61, error=self.error)
        stopped = self.stops(features)
        broken = self.breaks(features, trial.spec)
        for step in ("derive", "resolve", "validate", "install", "migrate", "tests"):
            ok = step != stopped and not (step == "tests" and broken)
            result.steps.append(
                {
                    "name": step,
                    "ok": ok,
                    "why": "" if ok else "it said no",
                    "seconds": 1,
                }
            )
            if step == stopped:
                break
        else:
            for feature in sorted(features):
                result.tests.append(
                    {
                        "feature": feature,
                        "level": "integration",
                        "test": "test_x.py::test_it",
                        "outcome": "failed" if feature in broken else "passed",
                        "why": "no cache here" if feature in broken else "",
                    }
                )
        if on_done:
            on_done(result)
        return result


@pytest.fixture
def lab(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.delenv("SPLENT_APP", raising=False)
    folder = tmp_path / spl_store.working_copy_dirname("shop_spl")
    folder.mkdir()
    (folder / "shop_spl.uvl").write_text(UVL)
    spl_store.write_metadata(folder, spl_store.SplPin(name="shop_spl"))
    monkeypatch.setattr(line_matrix, "index_for", lambda workspace: INDEX)
    monkeypatch.setattr(test_lab, "Lab", FakeLab)
    monkeypatch.setattr(FakeLab, "ran", [])
    return FakeLab


def _run(*args):
    return CliRunner().invoke(spl_test, ["shop_spl", *args])


def _needs_cache(features, spec):
    return ["digest"] if "digest" in features and "cache" not in features else []


def test_a_line_that_works_exits_0(lab):
    result = _run()
    assert result.exit_code == 0, result.output
    assert "Every configuration has auth" in result.output
    assert "What fails" not in result.output


def test_a_hidden_dependency_is_found_confirmed_and_fixed(lab, monkeypatch):
    monkeypatch.setattr(lab, "breaks", staticmethod(_needs_cache))
    result = _run()
    assert result.exit_code == 1
    assert "digest, 1 integration test(s)" in result.output
    assert "no cache here" in result.output
    assert "Fails without cache" in result.output
    assert "Confirmed" in result.output
    assert "digest => cache" in result.output
    # The confirmation runs the tests that failed and nothing else.
    assert lab.ran[-1].spec["only"] == ["digest"]
    assert lab.ran[-1].spec["levels"] == ["integration"]


def test_a_cause_the_extra_run_does_not_prove_is_not_called_confirmed(lab, monkeypatch):
    monkeypatch.setattr(
        lab,
        "breaks",
        staticmethod(
            lambda f, spec: ["digest"] if spec["only"] else _needs_cache(f, spec)
        ),
    )
    result = _run()
    assert "Confirmed" not in result.output
    assert "What they share: without cache" in result.output


def test_no_confirm_runs_only_the_sample(lab, monkeypatch):
    monkeypatch.setattr(lab, "breaks", staticmethod(_needs_cache))
    result = _run("--no-confirm")
    assert "Confirmed" not in result.output
    assert not any(t.spec["only"] for t in lab.ran)


def test_a_failure_everywhere_is_not_blamed_on_a_feature(lab, monkeypatch):
    monkeypatch.setattr(lab, "breaks", staticmethod(lambda f, s: ["auth"]))
    result = _run()
    assert "Fails in every configuration" in result.output
    assert "=>" not in result.output


def test_a_product_that_does_not_validate_names_the_step(lab, monkeypatch):
    monkeypatch.setattr(
        lab, "stops", staticmethod(lambda f: "validate" if "mail" in f else None)
    )
    result = _run()
    assert result.exit_code == 1
    assert "validate failed, it said no" in result.output
    assert "Fails with mail" in result.output
    assert "!mail" in result.output


def test_a_run_the_lab_could_not_finish_is_not_a_failure_of_the_line(lab, monkeypatch):
    monkeypatch.setattr(lab, "error", "docker went away")
    result = _run()
    assert result.exit_code == 1
    assert "not tested, docker went away" in result.output
    assert " failed" not in result.output.splitlines()[-2]
    assert "What fails" not in result.output


def test_list_tests_nothing(lab):
    result = _run("--list")
    assert result.exit_code == 0
    assert lab.ran == []


def test_the_lists_follow_where_each_feature_runs(lab):
    _run("--feature", "mail")
    for trial in lab.ran:
        assert trial.spec["features"]["features_dev"] == [
            "splent-io/splent_feature_mail@v1.0.0"
        ]


def test_a_working_copy_takes_the_place_of_the_release(lab, tmp_path):
    copy = tmp_path / "splent_feature_digest"
    package = copy / "src" / "splent_io" / "splent_feature_digest"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    (copy / "pyproject.toml").write_text(
        '[project]\nname = "splent_feature_digest"\n[tool.splent.contract]\n'
    )
    assert _run("--with", "digest", "--feature", "digest").exit_code == 0
    for trial in lab.ran:
        assert trial.copies == {"splent_feature_digest": copy}
        assert "splent-io/splent_feature_digest" in trial.spec["features"]["features"]


@pytest.mark.parametrize(
    "args, said",
    [
        (["--with", "digest"], "no working copy of splent_feature_digest"),
        (["--feature", "nothing"], "no feature nothing"),
        (["--max", "0"], "Invalid value"),
    ],
)
def test_what_is_refused(lab, args, said):
    result = _run(*args)
    assert result.exit_code != 0
    assert said in result.output


def test_a_feature_without_a_release_says_what_to_do(lab, monkeypatch):
    index = {**INDEX, "features": INDEX["features"][:-1]}
    monkeypatch.setattr(line_matrix, "index_for", lambda workspace: index)
    result = _run()
    assert "splent_feature_mail has no release" in result.output
    assert "--with mail" in result.output


def test_without_a_line_or_a_product_it_asks_for_one(lab):
    result = CliRunner().invoke(spl_test, [])
    assert result.exit_code == 2
    assert "Name the line" in result.output


def test_json_is_only_json(lab, monkeypatch):
    monkeypatch.setattr(lab, "breaks", staticmethod(_needs_cache))
    result = _run("--json")
    data = json.loads(result.output)
    assert data["pairs"]["possible"] == data["pairs"]["covered"]
    [failure] = data["failures"]
    assert failure["confirmed"] == [{"feature": "cache", "present": False}]
    assert failure["constraint"] == "digest => cache"
    assert json.loads(_run("--json", "--list").output)["failures"] == []


def test_random_with_every_product_says_what_part_fails(lab, monkeypatch):
    monkeypatch.setattr(lab, "breaks", staticmethod(_needs_cache))
    result = _run("--strategy", "random", "--max", "50")
    assert "8 configurations of 8, uniform random" in result.output
    assert "Every one of the products of the line was tested, and 25.0% fail." in (
        result.output
    )


def test_random_gives_the_part_of_the_line_that_fails_with_its_margin(lab, monkeypatch):
    monkeypatch.setattr(lab, "breaks", staticmethod(lambda features, spec: []))
    result = _run("--strategy", "random", "--max", "4")
    assert result.exit_code == 0, result.output
    assert "None failed. At most 37.5% of the products of the line fail" in (
        result.output
    )
    assert "with 95% confidence" in result.output


def test_failing_works_out_how_many_to_test(lab):
    result = _run("--strategy", "random", "--failing", "25", "--list")
    assert "6 configurations of 8, uniform random" in result.output
    less = _run(
        *("--strategy", "random", "--failing", "25"),
        *("--confidence", "80", "--list"),
    )
    assert "5 configurations of 8, uniform random" in less.output
    assert "25.0% of the products or more, with 80% confidence" in less.output


def test_the_estimate_of_a_feature_is_of_the_products_with_it(lab):
    result = _run("--strategy", "random", "--feature", "splent_feature_digest")
    assert "4 configurations of 4" in result.output
    assert "Every one of the products with digest was tested, and 0% fail." in (
        result.output
    )


def test_what_the_lab_could_not_test_is_not_in_the_estimate(lab, monkeypatch):
    monkeypatch.setattr(lab, "error", "the lab stopped")
    result = _run("--strategy", "random", "--json")
    assert json.loads(result.output)["estimate"] is None


def test_json_has_the_estimate_of_random_only(lab):
    args = ("--strategy", "random", "--max", "4", "--json")
    estimate = json.loads(_run(*args).output)["estimate"]
    assert estimate == {
        "confidence": 95,
        "tested": 4,
        "failed": 0,
        "from": 0,
        "to": 0.375,
    }
    assert json.loads(_run("--json").output)["estimate"] is None


@pytest.mark.parametrize(
    "args, said",
    [
        (["--failing", "5"], "go with --strategy random"),
        (["--confidence", "90"], "go with --strategy random"),
        (["--strategy", "random", "--failing", "5", "--max", "3"], "one of the two"),
        (["--strategy", "random", "--failing", "0"], "0"),
        (["--strategy", "random", "--confidence", "100"], "100"),
    ],
)
def test_options_of_random_that_do_not_fit_are_refused(lab, args, said):
    result = _run(*args)
    assert result.exit_code == 2
    assert said in result.output
    assert not lab.ran


def test_the_line_is_tested_by_a_command_of_spl():
    from splent_cli.cli import cli

    context = click.Context(cli)
    assert cli.get_command(context, "spl:test") is not None
    assert cli.get_command(context, "product:test-matrix") is None
