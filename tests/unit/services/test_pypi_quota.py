"""Tests for services/pypi_quota.py, PyPI's limit on creating NEW projects.

What has to hold, because getting it wrong gets the account blocked:

  * the ledger forgets what is older than a day, survives a corrupt file, and
    is written atomically
  * the wait is computed for a MOVING window: the creation that has to leave
    is the one ``budget`` places from the newest, one window after it happened
  * PyPI's own ``RateLimit`` header wins over the ledger when it is there
  * a 429 on creation is waited out once and never retried in a loop, and a
    long wait stops cleanly with the exact time and the resume command
  * the budget is checked before anything irreversible, and a new version of
    an existing project never waits

No test here touches the network or publishes anything.
"""

import json
import subprocess
import time
from unittest.mock import MagicMock, patch

import click
import pytest
from click.testing import CliRunner

from splent_cli.services import pypi_quota, release, release_gate

NOW = 1_790_000_000.0


@pytest.fixture(autouse=True)
def ledger(tmp_path, monkeypatch):
    path = tmp_path / "pypi_creations.json"
    monkeypatch.setenv("SPLENT_PYPI_LEDGER", str(path))
    for name in (
        pypi_quota.PER_HOUR_ENV,
        pypi_quota.PER_DAY_ORG_ENV,
        pypi_quota.ORG_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    return path


def _write(path, ages, *, org=None, blocked_until=None):
    """A ledger holding one creation per age (seconds before NOW)."""
    path.write_text(
        json.dumps(
            {
                "schema": 1,
                "creations": [
                    {"at": NOW - age, "project": f"p{i}", "org": org}
                    for i, age in enumerate(ages)
                ],
                "blocked_until": blocked_until,
            }
        )
    )


class FakeClock:
    def __init__(self, now=NOW):
        self.now = now
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


# ── Ledger ────────────────────────────────────────────────────────────


class TestLedger:
    def test_missing_ledger_is_empty(self):
        assert pypi_quota.load(NOW).creations == []

    def test_entries_older_than_a_day_are_pruned(self, ledger):
        _write(ledger, [10, 3000, pypi_quota.DAY + 1, pypi_quota.DAY * 3])
        kept = pypi_quota.load(NOW).creations
        assert [e["project"] for e in kept] == ["p1", "p0"]  # oldest first

    def test_corrupt_ledger_is_tolerated_and_reported(self, ledger, capsys):
        ledger.write_text("{not json")
        assert pypi_quota.load(NOW).creations == []
        assert "not valid JSON" in capsys.readouterr().out

    def test_malformed_entries_are_skipped(self, ledger):
        ledger.write_text(
            json.dumps(
                {"creations": [{"at": "x"}, 5, {"at": NOW - 5, "project": "ok"}]}
            )
        )
        assert [e["project"] for e in pypi_quota.load(NOW).creations] == ["ok"]

    def test_record_creation_appends_and_prunes(self, ledger):
        _write(ledger, [pypi_quota.DAY + 60])
        pypi_quota.record_creation("splent_feature_new", now=NOW)
        data = json.loads(ledger.read_text())
        assert [e["project"] for e in data["creations"]] == ["splent_feature_new"]
        assert data["creations"][0]["at"] == NOW

    def test_record_creation_rewrites_a_corrupt_file(self, ledger):
        ledger.write_text("garbage")
        pypi_quota.record_creation("a", now=NOW)
        assert json.loads(ledger.read_text())["creations"][0]["project"] == "a"

    def test_record_creation_notes_the_organization(self, ledger, monkeypatch):
        monkeypatch.setenv(pypi_quota.ORG_ENV, "splent-io")
        pypi_quota.record_creation("a", now=NOW)
        assert json.loads(ledger.read_text())["creations"][0]["org"] == "splent-io"

    def test_default_path_is_the_workspace_not_the_container_home(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.delenv(pypi_quota.LEDGER_ENV)
        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        assert pypi_quota.ledger_path() == tmp_path / ".splent" / "pypi_creations.json"


# ── Wait computation ──────────────────────────────────────────────────


class TestCheck:
    def test_budget_keeps_a_safety_margin(self):
        assert pypi_quota.hourly_budget() == 18
        assert pypi_quota.daily_org_budget() == 8

    def test_limits_can_be_overridden(self, monkeypatch):
        monkeypatch.setenv(pypi_quota.PER_HOUR_ENV, "10")
        monkeypatch.setenv(pypi_quota.PER_DAY_ORG_ENV, "5")
        assert pypi_quota.hourly_budget() == 8
        assert pypi_quota.daily_org_budget() == 3

    def test_a_nonsense_override_falls_back_to_pypi(self, monkeypatch):
        monkeypatch.setenv(pypi_quota.PER_HOUR_ENV, "lots")
        assert pypi_quota.hourly_budget() == 18

    def test_under_budget_is_allowed_now(self, ledger):
        _write(ledger, [60] * 17)
        quota = pypi_quota.check(NOW)
        assert quota.allowed
        assert (quota.used, quota.budget) == (17, 18)

    def test_full_budget_waits_for_the_oldest_to_leave(self, ledger):
        # 18 creations, the oldest 3000 s ago: it leaves the hour in 600 s.
        _write(ledger, [3000] + [100] * 17)
        quota = pypi_quota.check(NOW)
        assert quota.wait == 600
        assert "18 new projects" in quota.reason

    def test_moving_window_counts_from_the_right_entry(self, ledger):
        # 20 inside the hour: two must leave, so the wait is the 3rd oldest.
        ages = [3500, 3400, 3000] + [10] * 17
        _write(ledger, ages)
        assert pypi_quota.check(NOW).wait == 600

    def test_creations_outside_the_hour_do_not_count(self, ledger):
        _write(ledger, [4000] * 30)
        assert pypi_quota.check(NOW).allowed

    def test_organization_daily_budget(self, ledger, monkeypatch):
        monkeypatch.setenv(pypi_quota.ORG_ENV, "splent-io")
        _write(ledger, [pypi_quota.DAY - 100] + [5000] * 7, org="splent-io")
        quota = pypi_quota.check(NOW)
        assert quota.wait == 100
        assert "organization splent-io" in quota.reason

    def test_other_organizations_do_not_count(self, ledger, monkeypatch):
        monkeypatch.setenv(pypi_quota.ORG_ENV, "splent-io")
        _write(ledger, [5000] * 8, org="someone-else")
        assert pypi_quota.check(NOW).allowed

    def test_a_recorded_refusal_is_honoured(self, ledger):
        _write(ledger, [], blocked_until=NOW + 1234)
        quota = pypi_quota.check(NOW)
        assert quota.wait == 1234
        assert "429" in quota.reason

    def test_an_expired_refusal_is_forgotten(self, ledger):
        _write(ledger, [], blocked_until=NOW - 1)
        assert pypi_quota.check(NOW).allowed


# ── PyPI's answer ─────────────────────────────────────────────────────


class TestHeaders:
    HEADER = '"project.create.ip";r=38;t=3599, "project.create.user";r=0;t=1834'

    def test_parse_ratelimit(self):
        parsed = pypi_quota.parse_ratelimit(self.HEADER)
        assert parsed["project.create.user"] == {"r": 0, "t": 1834}
        assert parsed["project.create.ip"] == {"r": 38, "t": 3599}

    def test_the_exhausted_policy_is_the_binding_one(self):
        assert pypi_quota.header_wait(self.HEADER) == 1834

    def test_found_in_a_response_dump_and_not_confused_with_the_policy(self):
        dump = (
            "HTTP/1.1 429 Too Many Requests\n"
            'RateLimit-Policy: "project.create.user";q=20;w=3600;pk=:user:\n'
            'RateLimit: "project.create.user";r=0;t=42\n'
        )
        assert pypi_quota.header_wait(dump) == 42

    def test_multi_window_policy_names(self):
        assert pypi_quota.header_wait('"project.create.user-0";r=0;t=77') == 77

    def test_unrelated_or_missing_header_is_none(self):
        assert pypi_quota.header_wait(None) is None
        assert pypi_quota.header_wait("HTTPError: 429") is None
        assert pypi_quota.header_wait('"upload.ip";r=0;t=10') is None

    def test_creation_refusal_is_recognised(self):
        assert pypi_quota.is_creation_refusal(
            "HTTPError: 429 Too Many Requests\nToo many new projects created"
        )
        assert not pypi_quota.is_creation_refusal("HTTPError: 429 Too Many Requests")

    def test_wait_after_refusal_prefers_the_header(self, ledger):
        _write(ledger, [3000] + [100] * 17)
        text = 'Too many new projects created\nRateLimit: "project.create.user";r=0;t=5'
        assert pypi_quota.wait_after_refusal(text, now=NOW) == 5

    def test_wait_after_refusal_falls_back_to_the_ledger(self, ledger):
        _write(ledger, [3000] + [100] * 17)
        assert pypi_quota.wait_after_refusal("Too many", now=NOW) == 600

    def test_wait_after_refusal_unknown_is_one_full_window(self):
        assert pypi_quota.wait_after_refusal("Too many", now=NOW) == 3600


# ── Waiting ───────────────────────────────────────────────────────────


def _invoke(fn):
    @click.command()
    def cmd():
        fn()

    return CliRunner(mix_stderr=False).invoke(cmd)


class TestEnsureCanCreate:
    def test_allowed_does_not_wait(self):
        clock = FakeClock()
        result = _invoke(
            lambda: pypi_quota.ensure_can_create(
                "pkg", advice="a", sleep=clock.sleep, clock=clock
            )
        )
        assert result.exit_code == 0
        assert clock.slept == []
        assert "0 of 18 creations used" in result.output

    def test_short_wait_counts_down_and_continues(self, ledger):
        _write(ledger, [3000] + [100] * 17)
        clock = FakeClock()
        result = _invoke(
            lambda: pypi_quota.ensure_can_create(
                "pkg", advice="a", sleep=clock.sleep, clock=clock
            )
        )
        assert result.exit_code == 0, result.output
        assert sum(clock.slept) == 600
        assert "window open, continuing" in result.output
        assert "left" in result.output

    def test_long_wait_stops_with_the_exact_time(self, ledger):
        _write(ledger, [], blocked_until=NOW + 5 * 3600)
        clock = FakeClock()
        result = _invoke(
            lambda: pypi_quota.ensure_can_create(
                "pkg",
                advice="Finish it later with",
                command="splent release:resume pkg",
                sleep=clock.sleep,
                clock=clock,
            )
        )
        assert result.exit_code == 1
        assert clock.slept == []
        assert pypi_quota.format_at(NOW + 5 * 3600) in result.output
        assert "in 5 h 00 min" in result.output
        assert "splent release:resume pkg" in result.output
        assert "--wait" in result.output

    def test_force_wait_waits_however_long(self, ledger):
        _write(ledger, [], blocked_until=NOW + 5 * 3600)
        clock = FakeClock()
        result = _invoke(
            lambda: pypi_quota.ensure_can_create(
                "pkg", force_wait=True, advice="a", sleep=clock.sleep, clock=clock
            )
        )
        assert result.exit_code == 0
        assert sum(clock.slept) == 5 * 3600

    def test_interrupting_the_wait_says_when_and_how(self, ledger):
        _write(ledger, [3000] + [100] * 17)

        def _sleep(_):
            raise KeyboardInterrupt

        result = _invoke(
            lambda: pypi_quota.ensure_can_create(
                "pkg",
                advice="Run it again",
                command="splent release:resume pkg",
                sleep=_sleep,
                clock=lambda: NOW,
            )
        )
        assert result.exit_code == 1
        assert "Interrupted" in result.output
        assert "splent release:resume pkg" in result.output


# ── The upload: 429 on creation ───────────────────────────────────────


REFUSED = (
    "HTTPError: 429 Too Many Requests from https://upload.pypi.org/legacy/\n"
    "Too many new projects created"
)


class TestUploadCreationRefusal:
    def _invoke(self, twine_results, **kwargs):
        """Run build_and_upload_pypi with twine answering *twine_results* in turn."""
        ok = MagicMock()
        effects = [ok, ok]  # rm -rf dist, python -m build
        for r in twine_results:
            if r is None:
                effects.append(ok)
            else:
                e = subprocess.CalledProcessError(1, "twine upload")
                e.stderr = r
                effects.append(e)
        clock = FakeClock()

        @click.command()
        def cmd():
            release.build_and_upload_pypi(
                "/tmp/pkg",
                resume_target="splent_feature_new",
                package="splent_feature_new",
                **kwargs,
            )

        with (
            patch.object(release.subprocess, "run", side_effect=effects) as run,
            patch("glob.glob", return_value=["/tmp/pkg/dist/x.whl"]),
            patch.object(pypi_quota.time, "sleep", side_effect=clock.sleep),
            patch.object(pypi_quota.time, "time", side_effect=clock),
        ):
            result = CliRunner(mix_stderr=False).invoke(cmd)
        twine_calls = [c for c in run.call_args_list if "twine" in c.args[0]]
        return result, len(twine_calls), clock.slept

    def test_success_records_the_creation(self, ledger):
        result, calls, _ = self._invoke([None], new_project=True, diverged=False)
        assert result.exit_code == 0
        assert calls == 1
        assert pypi_quota.load(NOW).creations[0]["project"] == "splent_feature_new"

    def test_existing_project_is_not_recorded(self, ledger):
        result, _, _ = self._invoke([None], new_project=False)
        assert result.exit_code == 0
        assert pypi_quota.load(NOW).creations == []

    def test_short_refusal_waits_the_header_time_and_retries_once(self, ledger):
        refused = REFUSED + '\nRateLimit: "project.create.user";r=0;t=90'
        result, calls, sleeps = self._invoke(
            [refused, None], new_project=True, diverged=False
        )
        assert result.exit_code == 0, result.output
        assert calls == 2
        assert 89 <= sum(sleeps) <= 91
        assert pypi_quota.load(NOW).creations[0]["project"] == "splent_feature_new"

    def test_a_second_refusal_stops_instead_of_looping(self, ledger):
        refused = REFUSED + '\nRateLimit: "project.create.user";r=0;t=30'
        result, calls, _ = self._invoke(
            [refused, refused], new_project=True, diverged=False
        )
        assert result.exit_code == 1
        assert calls == 2
        assert "Not retrying before then" in result.output
        assert "did NOT diverge" in result.output
        assert "splent release:resume splent_feature_new" in result.output
        assert pypi_quota.load(NOW).creations == []

    def test_long_refusal_stops_and_remembers_it(self, ledger):
        # No header, empty ledger: one full window, which is too long to sit in.
        with patch.object(pypi_quota, "AUTO_WAIT_MAX", 60):
            result, calls, sleeps = self._invoke(
                [REFUSED], new_project=True, diverged=False
            )
        assert result.exit_code == 1
        assert calls == 1
        assert sleeps == []
        assert "allowed again at" in result.output
        assert "splent release:resume splent_feature_new" in result.output
        assert pypi_quota.load(NOW).blocked_until is not None

    def test_a_generic_429_is_not_retried(self, ledger):
        result, calls, sleeps = self._invoke(
            ["HTTPError: 429 Too Many Requests"], new_project=True
        )
        assert result.exit_code == 1
        assert calls == 1
        assert sleeps == []


# ── The pipeline: the budget is asked before anything irreversible ───


def _report(*, new_project):
    return release_gate.GateReport(
        statuses=[
            release_gate.ChannelStatus(release_gate.FORGE, ok=True, summary="github"),
            release_gate.ChannelStatus(
                release_gate.PYPI,
                ok=True,
                summary="pypi",
                new_project=new_project,
                unproven=new_project,
            ),
        ]
    )


class _QuotaTime:
    """pypi_quota's view of the time module, with a sleep of its own.

    Patching ``time.sleep`` itself counts subprocess too, which sleeps while it
    waits for a command with a timeout, such as every git the pipeline runs.
    """

    def __init__(self, sleep):
        self.sleep = sleep

    def __getattr__(self, name):
        return getattr(time, name)


class TestPipelineBudget:
    def _run(self, tmp_path, report, **kwargs):
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "splent_feature_new"\nversion = "0.1.0"\n'
        )
        order = []
        sleep = MagicMock()

        def _record(name):
            return lambda *a, **k: order.append(name)

        with (
            patch.object(release, "validate_release_env"),
            patch.object(release, "get_repo_from_path", return_value="org/repo"),
            patch.object(release_gate, "run_gate", return_value=report) as gate,
            patch.object(release, "run_pre_release_checks"),
            patch.object(release, "update_version", side_effect=_record("bump")),
            patch.object(release, "commit_locally", side_effect=_record("commit")),
            patch.object(release, "push_main", side_effect=_record("push")),
            patch.object(release, "create_and_push_tag", side_effect=_record("tag")),
            patch.object(release, "create_forge_release", return_value=None),
            patch.object(
                release, "build_and_upload_pypi", side_effect=_record("pypi")
            ) as pypi,
            patch("splent_cli.commands.clear.clear_build.clean_build_artifacts"),
            patch("splent_cli.services.index_refresh.request_rebuild"),
            patch.object(pypi_quota, "time", _QuotaTime(sleep)),
        ):

            @click.command()
            def cmd():
                release.run_release_pipeline(
                    "demo", str(tmp_path), "0.1.0", kind="feature", **kwargs
                )

            result = CliRunner(mix_stderr=False).invoke(cmd)
        return result, order, gate, pypi, sleep

    def test_spent_budget_stops_before_any_mutation(self, tmp_path, ledger):
        _write(ledger, [], blocked_until=NOW + 10 * 3600)
        with patch.object(pypi_quota.time, "time", return_value=NOW):
            result, order, gate, _, sleep = self._run(
                tmp_path, _report(new_project=True)
            )
        assert result.exit_code == 1
        assert order == []  # no bump, no commit, no upload, no push, no tag
        assert gate.call_count == 1  # stopped right after the first pass
        sleep.assert_not_called()
        assert "Nothing was changed" in result.output
        assert "--wait" in result.output

    def test_short_wait_happens_then_the_gate_is_asked_again(self, tmp_path, ledger):
        _write(ledger, [], blocked_until=NOW + 120)
        clock = FakeClock()
        with (
            patch.object(pypi_quota.time, "time", side_effect=clock),
            patch.object(pypi_quota, "countdown") as countdown,
        ):
            result, order, gate, pypi, _ = self._run(
                tmp_path, _report(new_project=True)
            )
        assert result.exit_code == 0, result.output
        countdown.assert_called()
        assert order[:3] == ["bump", "commit", "pypi"]
        assert order.index("pypi") < order.index("tag")
        assert pypi.call_args.kwargs["new_project"] is True
        assert pypi.call_args.kwargs["package"] == "splent_feature_new"

    def test_existing_project_is_never_delayed(self, tmp_path, ledger):
        _write(ledger, [], blocked_until=NOW + 10 * 3600)
        with patch.object(pypi_quota.time, "time", return_value=NOW):
            result, order, gate, pypi, sleep = self._run(
                tmp_path, _report(new_project=False)
            )
        assert result.exit_code == 0, result.output
        sleep.assert_not_called()
        assert gate.call_count == 2
        assert "pypi" in order and "tag" in order
        assert pypi.call_args.kwargs["new_project"] is False

    def test_wait_flag_reaches_the_upload(self, tmp_path):
        result, _, _, pypi, _ = self._run(
            tmp_path, _report(new_project=True), wait=True
        )
        assert result.exit_code == 0, result.output
        assert pypi.call_args.kwargs["wait"] is True


class TestResumeBudget:
    def test_resume_stops_before_upload_and_tag(self, tmp_path, ledger, monkeypatch):
        from splent_cli.commands.release.release_resume import release_resume

        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        feature = tmp_path / "splent_feature_new"
        (feature / "src" / "splent_io" / "splent_feature_new").mkdir(parents=True)
        (feature / "pyproject.toml").write_text(
            '[project]\nname = "splent_feature_new"\nversion = "0.1.0"\n'
            "[tool.splent.contract]\n"
        )
        _write(ledger, [], blocked_until=NOW + 10 * 3600)
        report = release_gate.GateReport(
            statuses=[
                release_gate.ChannelStatus(
                    release_gate.FORGE, ok=True, summary="github", tag_exists=False
                ),
                release_gate.ChannelStatus(
                    release_gate.PYPI, ok=True, summary="pypi", new_project=True
                ),
            ]
        )
        with (
            patch.object(release, "get_repo_from_path", return_value="org/x"),
            patch.object(release, "local_tag_exists", return_value=True),
            patch.object(release, "git_is_clean", return_value=True),
            patch.object(release, "head_is_at_tag", return_value=True),
            patch.object(release_gate, "run_gate", return_value=report),
            patch.object(release, "build_and_upload_pypi") as pypi,
            patch.object(release, "create_and_push_tag") as tag,
            patch.object(release, "create_forge_release") as gh,
            patch.object(pypi_quota.time, "time", return_value=NOW),
            patch("subprocess.run") as sub,
        ):
            result = CliRunner(mix_stderr=False).invoke(
                release_resume, ["splent_feature_new", "--yes"]
            )
        assert result.exit_code == 1
        pypi.assert_not_called()
        tag.assert_not_called()
        gh.assert_not_called()
        # The command alone: the whole call holds the env it was given, and
        # in CI that has GITHUB_EVENT_NAME=push.
        commands = [
            c.args[0] if c.args else c.kwargs.get("args") for c in sub.call_args_list
        ]
        assert not any(
            "push" in (cmd if isinstance(cmd, str) else " ".join(map(str, cmd)))
            for cmd in commands
            if cmd
        )
        assert "splent release:resume splent_feature_new" in result.output
