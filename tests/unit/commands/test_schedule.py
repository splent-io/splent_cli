"""The periodic jobs features declare: carried into the image, checked
before a release and by product:validate, listed and run by schedule:list
and schedule:run (splent_framework.schedule).

The features' periodic commands ran from a crontab written by hand on each
host, which only one product had and nobody checked. A feature now declares
them, the product decides about them, and the app runs them.
"""

import json
import sys
import textwrap

import click
import pytest
from click.testing import CliRunner
from flask import Flask

from splent_framework import schedule
from splent_framework.managers.feature_loader import FeatureEntryParser
from splent_framework.managers.feature_manager import FeatureManager
from splent_framework.managers.schedule_manager import ScheduleManager
from splent_framework.schedule import runner

from splent_cli.commands.feature import feature_contract
from splent_cli.commands.product.product_build import product_build
from splent_cli.commands.schedule.schedule import schedule_list, schedule_run
from splent_cli.utils.schedule_check import feature_problems, product_problems
from tests.conftest import link_pinned_feature

APP = "test_app"

NOTES = """
[tool.splent.contract.provides]
commands = ["purge", "digest"]

[tool.splent.schedule]
purge = { command = "purge --older-than 90", cron = "30 4 * * *", timeout = 600, help = "Delete old notes." }
"""


def _cached_feature(ws, name, version, body=""):
    root = ws / ".splent_cache" / "features" / "splent_io" / f"{name}@{version}"
    root.mkdir(parents=True)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\nversion = "{version.lstrip("v")}"\n' + body
    )
    link_pinned_feature(ws, APP, f"{name}@{version}")
    return root


def _product(ws, features, extra=""):
    listed = ", ".join(f'"{f}"' for f in features)
    (ws / APP / "pyproject.toml").write_text(
        f'[project]\nname = "{APP}"\nversion = "1.0.0"\n\n'
        f"[tool.splent]\nfeatures = [{listed}]\n" + extra
    )


def _data(ws):
    import tomllib

    return tomllib.loads((ws / APP / "pyproject.toml").read_text())


# ── carried into the image ─────────────────────────────────────────────


def test_the_image_carries_each_features_jobs(product_workspace):
    ws = product_workspace
    _cached_feature(ws, "splent_feature_notes", "v1.0.0", NOTES)
    _product(ws, ["splent-io/splent_feature_notes@v1.0.0"])

    result = CliRunner().invoke(product_build, ["--skip-preflight", "--no-image"])
    assert result.exit_code == 0, result.output

    snapshot = json.loads((ws / APP / "splent.contracts.json").read_text())
    assert snapshot["features"]["splent_feature_notes"]["schedule"] == {
        "purge": {
            "command": "purge --older-than 90",
            "cron": "30 4 * * *",
            "timeout": 600,
            "help": "Delete old notes.",
        }
    }
    # And the framework reads them from there, as in an image.
    manager = FeatureManager(Flask(__name__), strict=True)
    found = manager._read_feature_declarations(
        str(ws / APP / "no_features_here"),
        FeatureEntryParser().parse("splent-io/splent_feature_notes@v1.0.0"),
        manager._read_contracts_snapshot(str(ws / APP)),
    )
    assert found[4]["purge"]["cron"] == "30 4 * * *"


# ── checked ─────────────────────────────────────────────────────────────


def test_a_job_with_a_command_the_feature_lacks_is_a_problem():
    splent = {
        "contract": {"provides": {"commands": ["digest"]}},
        "schedule": {"purge": {"command": "purge", "cron": "@daily"}},
    }

    (problem,) = feature_problems("splent_feature_notes", splent)

    assert "'purge', which is not one of the feature's commands (digest)" in problem


def test_product_validate_checks_the_jobs_and_the_products_decisions(product_workspace):
    ws = product_workspace
    _cached_feature(ws, "splent_feature_notes", "v1.0.0", NOTES)
    _product(
        ws,
        ["splent-io/splent_feature_notes@v1.0.0"],
        '\n[tool.splent.schedule]\n"notes.purge" = "off"\n"notes.vacuum" = "@daily"\n',
    )

    problems = product_problems(str(ws), _data(ws))

    assert problems == [
        "The product's [tool.splent.schedule] names 'notes.vacuum', which no "
        "feature declares (the jobs are: notes.purge)."
    ]


def test_product_validate_refuses_a_time_zone_nobody_knows(product_workspace):
    ws = product_workspace
    _cached_feature(ws, "splent_feature_notes", "v1.0.0", NOTES)
    _product(
        ws,
        ["splent-io/splent_feature_notes@v1.0.0"],
        '\n[tool.splent.config]\nSCHEDULE_TIMEZONE = "Madrid"\n',
    )

    (problem,) = product_problems(str(ws), _data(ws))

    assert problem.startswith("SCHEDULE_TIMEZONE in [tool.splent.config]")
    assert "IANA name" in problem


def test_product_validate_takes_a_time_zone_it_knows(product_workspace):
    ws = product_workspace
    _cached_feature(ws, "splent_feature_notes", "v1.0.0", NOTES)
    _product(
        ws,
        ["splent-io/splent_feature_notes@v1.0.0"],
        '\n[tool.splent.config]\nSCHEDULE_TIMEZONE = "Europe/Madrid"\n',
    )

    assert product_problems(str(ws), _data(ws)) == []


def test_a_release_refuses_a_job_that_cannot_run(tmp_path):
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "splent_feature_notes"\nversion = "1.0.0"\n'
        "[tool.splent.schedule]\n"
        'purge = { command = "purge", cron = "61 * * * *" }\n'
    )

    with pytest.raises(click.ClickException, match="goes from 0 to 59"):
        feature_contract._refuse_unusable_jobs(
            str(pyproject), "splent_feature_notes", ["purge"]
        )
    feature_contract._refuse_unusable_jobs(  # nothing to say without the table
        str(tmp_path / "missing.toml"), "splent_feature_notes", ["purge"]
    )


# ── listed and run ───────────────────────────────────────────────────


class _Command:
    def __init__(self, name):
        self.name = name


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("SPLENT_APP", APP)
    monkeypatch.delenv("SPLENT_SCHEDULER", raising=False)
    script = tmp_path / "splent.py"
    script.write_text(
        textwrap.dedent(
            """
            import sys
            print("ran", " ".join(sys.argv[1:]))
            sys.exit(2 if "digest" in sys.argv else 0)
            """
        )
    )
    monkeypatch.setattr(runner, "splent_command", lambda: [sys.executable, str(script)])
    app = Flask(__name__)
    app.config["SCHEDULE_DIR"] = str(tmp_path / "state")
    app.extensions[schedule.DECLARED] = {
        "splent_feature_notes": {
            "purge": {"command": "purge", "cron": "30 4 * * *"},
            "digest": {"command": "digest", "cron": "0 8 * * mon"},
        }
    }
    app.extensions[schedule.DECLARED_BY_PRODUCT] = {"notes.digest": "off"}
    app.extensions["splent_feature_commands"] = {
        "notes": [_Command("purge"), _Command("digest")]
    }
    ScheduleManager.init_app(app, "development")
    return app


def _invoke(app, command, args=()):
    with app.app_context():
        return CliRunner().invoke(command, list(args))


def test_schedule_list_shows_each_job_and_the_ones_turned_off(app):
    result = _invoke(app, schedule_list)

    assert result.exit_code == 0, result.output
    assert "Scheduler off" in result.output
    assert "notes.purge" in result.output and "30 4 * * *" in result.output
    assert "splent feature:notes purge" in result.output
    assert "notes.digest" in result.output and "off (the product's" in result.output


def test_schedule_run_runs_a_job_now_and_records_it(app):
    result = _invoke(app, schedule_run, ["notes.purge"])

    assert result.exit_code == 0, result.output
    assert "ran feature:notes purge" in result.output
    shown = json.loads(_invoke(app, schedule_list, ["--json"]).output)
    assert shown["jobs"][0]["last"]["status"] == "ok"


def test_a_failed_run_fails_the_command_and_the_check(app, monkeypatch):
    # Turned off by the product, it still runs when asked for by name.
    result = _invoke(app, schedule_run, ["notes.digest"])
    assert result.exit_code == 1 and "failed" in result.output

    assert _invoke(app, schedule_run, ["notes.nothing"]).exit_code != 0


def test_the_check_fails_when_the_scheduler_is_on_and_nobody_leads(app, monkeypatch):
    monkeypatch.setenv("SPLENT_SCHEDULER", "on")
    ScheduleManager.init_app(app, "development")

    result = _invoke(app, schedule_list, ["--check"])

    assert result.exit_code == 1
    assert "No scheduler has led" in result.output


def test_an_older_framework_is_named_not_a_traceback(app, monkeypatch):
    import builtins

    real = builtins.__import__

    def without_schedule(name, *args, **kwargs):
        if name == "splent_framework" and "schedule" in (args[2] or ()):
            raise ImportError("no schedule")
        return real(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_schedule)
    result = _invoke(app, schedule_list)

    assert result.exit_code != 0
    assert "came with splent_framework 1.36.0" in result.output


def test_schedule_list_says_which_clock_the_times_are_on(app):
    app.config["SCHEDULE_TIMEZONE"] = "America/New_York"
    ScheduleManager.init_app(app, "development")

    result = _invoke(app, schedule_list)

    assert result.exit_code == 0, result.output
    assert "times on America/New_York" in result.output


def test_the_last_run_is_on_the_same_clock_as_the_next_one():
    # The next runs were on the site's time zone and the last ones on the
    # container's (UTC in production), an hour or more apart.
    from splent_cli.commands.schedule.schedule import _last

    row = {"last": {"status": "ok", "exit": 0, "started": 1795599900, "seconds": 2}}

    assert _last(row, "America/New_York") == "ok 2026-11-25 04:45, 2 s"
    assert _last(row, "UTC") == "ok 2026-11-25 09:45, 2 s"
    # A zone nobody knows falls back to the container's clock, not a traceback.
    assert _last(row, "Nowhere/Else").startswith("ok 2026-11-25 ")
