"""product:upgrade keeps only the upgrades the running product passes with.

The plan and the static validation are feature:upgrade's and have their
own tests. Here the steps on the running product are a fake runner that
fails a step when the pins in place say it should, so every path is walked:
the whole plan passing, one upgrade breaking the tests, the baseline
failing, the product stopped, the database copy failing and an interrupt.
"""

from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature import feature_upgrade as fu
from splent_cli.commands.product import product_upgrade as module
from splent_cli.commands.product.product_upgrade import product_upgrade
from splent_cli.services import product_trial, web_container


def _item(short, old, new, requires=()):
    feature = SimpleNamespace(
        name=f"splent_feature_{short}",
        short=short,
        ns_fs="splent_io",
        version=old,
    )
    return SimpleNamespace(
        feature=feature,
        pinned=old,
        target=new,
        status="upgrade",
        refused=False,
        requires=tuple(requires),
    )


class FakeRunner:
    """Answers each step from the upgrades pinned when it runs."""

    def __init__(self, world):
        self.world = world
        self.ran: list[tuple[str, tuple[str, ...]]] = []

    def run(self, label, args):
        pinned = tuple(sorted(i.feature.short for i in self.world.pinned))
        self.ran.append((args[0], pinned))
        ok = not self.world.fails(args[0], set(pinned))
        log = self.world.dir / f"{len(self.ran):03d}.log"
        failing = self.world.failing(args[0], set(pinned))
        if failing:
            ok = False
        if args[0] == "product:ui-audit":
            import json

            found = self.world.audit(set(pinned))
            lost = self.world.unmeasured.pop(0) if self.world.unmeasured else []
            report = self.world.audit_report
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_text(
                json.dumps(
                    [{"path": p, "found": {k: [{"key": e}]}} for p, k, e in found]
                    + [{"url": f"http://web:5000{p}", "error": "Timeout"} for p in lost]
                )
            )
            ok = ok and not found and not lost
        log.write_text("".join(f"FAILED {t} - assert\n" for t in failing))
        return product_trial.Step(label, args, ok, 0 if ok else 1, log, ["boom"])


@pytest.fixture
def world(product_workspace, monkeypatch, tmp_path):
    product = product_workspace / "test_app"
    (product / "splent.manifest.json").write_text("{}\n")
    original = (product / "pyproject.toml").read_text()
    items = [
        _item("auth", "v1.0.0", "v1.1.0"),
        _item("signup", "v0.5.0", "v0.6.0", requires=("auth",)),
        _item("admin", "v1.0.0", "v1.0.1", requires=("auth",)),
    ]
    world = SimpleNamespace(
        dir=tmp_path,
        items=items,
        pinned=[],
        applied=[],
        product=product,
        original=original,
        fails=lambda command, pinned: False,
        failing=lambda command, pinned: [],
        audit=lambda pinned: [],
        #: For each audit in turn, the pages it could not measure.
        unmeasured=[],
        audit_report=product_workspace
        / ".splent_cache"
        / "ui_audit"
        / "test_app"
        / "report.json",
    )
    plan = fu.Plan(
        product="test_app",
        product_path=product,
        pyproject_path=product / "pyproject.toml",
        cache_root=product_workspace / ".splent_cache" / "features",
        items=items,
    )

    def apply(subset, *args):
        world.pinned = list(subset)
        world.applied.append([i.feature.short for i in subset])
        (product / "pyproject.toml").write_text(
            original + "# pinned " + " ".join(i.target for i in subset) + "\n"
        )
        return True

    real_restore = product_trial.Snapshot.restore

    def restore(self):
        world.pinned = []
        real_restore(self)

    runner = FakeRunner(world)
    world.runner = runner
    monkeypatch.setattr(fu, "make_plan", lambda *a, **k: plan)
    monkeypatch.setattr(fu, "_clone_if_missing", lambda *a: None)
    monkeypatch.setattr(fu, "_validated_upgrades", lambda p, path, ups: (ups, {}))
    monkeypatch.setattr(fu, "_apply", apply)
    monkeypatch.setattr(product_trial.Snapshot, "restore", restore)
    monkeypatch.setattr(product_trial, "Runner", lambda *a: runner)
    monkeypatch.setattr(product_trial, "run_dir", lambda ws, p: tmp_path)
    monkeypatch.setattr(web_container, "running", lambda name: True)
    monkeypatch.setattr(module, "keeps_ci_workflows", lambda f: f)
    return world


def _run(*args):
    return CliRunner(mix_stderr=False).invoke(product_upgrade, ["--yes", *args])


def test_the_whole_plan_passing_is_the_result(world):
    result = _run()

    assert result.exit_code == 0, result.output
    commands = [c for c, _ in world.runner.ran]
    # The baseline's tests never run: the plan passed, so there is nothing
    # to compare.
    assert commands == [
        "db:dump",
        "product:validate",
        "db:status",
        "db:restore",
        "product:resolve",
        "product:restart",
        "product:validate",
        "db:status",
        "product:test",
    ]
    assert world.applied == [["auth", "signup", "admin"]]
    assert "upgraded" in result.output
    assert "1 set(s) tried" in result.output


def test_an_upgrade_that_breaks_the_tests_is_left_out(world):
    world.failing = lambda command, pinned: (
        ["features/splent_feature_signup/tests/unit/test_x.py::test_y"]
        if command == "product:test" and "signup" in pinned
        else []
    )

    result = _run()

    assert result.exit_code == 1
    # The whole plan, the product as it was to compare with, then halves:
    # signup is the suspect (its own test failed), so it goes last.
    # (the product as it was pins nothing, so it is not in world.applied)
    assert world.applied == [["auth", "signup", "admin"], ["auth", "admin"]]
    assert "suspects last: signup" in result.output
    assert "kept: tests failed with v0.6.0" in result.output
    # {auth, admin, signup} is the whole plan: known to fail, not tried again
    assert "2 set(s) tried" in result.output


def test_a_set_known_to_fail_is_not_tried_again(world):
    """admin alone on top of auth and signup is the whole plan, which failed."""
    world.fails = (
        lambda command, pinned: command == "product:test" and "admin" in pinned
    )

    result = _run()

    assert result.exit_code == 1
    assert world.applied == [["auth", "signup", "admin"], ["auth", "signup"]]
    assert "2 set(s) tried" in result.output


def test_the_product_ends_at_the_last_set_that_passed(world):
    """The last set tried failed, so the kept one is installed again."""
    world.items.append(_item("extra", "v1.0.0", "v1.1.0", requires=("auth",)))
    world.fails = lambda command, pinned: command == "product:test" and bool(
        {"admin", "extra"} & pinned
    )

    result = _run()

    assert result.exit_code == 1
    assert world.applied[-1] == ["auth", "signup"]
    # settling runs no tests: that set passed them already
    last_restart = max(
        i for i, (c, _) in enumerate(world.runner.ran) if c == "product:restart"
    )
    after = [c for c, _ in world.runner.ran[last_restart:]]
    assert "product:test" not in after
    assert "leaving the product at: auth v1.1.0, signup v0.6.0" in result.output


def test_a_product_whose_validation_fails_as_it_is_changes_nothing(world):
    world.fails = lambda command, pinned: command == "product:validate" and not pinned

    result = _run()

    assert result.exit_code == 1
    assert "does not pass as it is (validate)" in result.output
    assert world.applied == []
    assert (world.product / "pyproject.toml").read_text() == world.original


def test_a_failure_that_names_nothing_cannot_be_compared(world):
    world.fails = lambda command, pinned: command == "product:test"

    result = _run()

    assert result.exit_code == 1
    assert "names no test and no audit finding" in result.output
    assert (world.product / "pyproject.toml").read_text() == world.original


def test_without_a_baseline_the_product_as_it_is_is_not_checked(world):
    result = _run("--no-baseline")

    assert result.exit_code == 0, result.output
    assert [c for c, _ in world.runner.ran][:2] == ["db:dump", "db:restore"]


def test_no_tests_proves_with_validation_and_migrations(world):
    result = _run("--no-tests")

    assert result.exit_code == 0, result.output
    assert "product:test" not in [c for c, _ in world.runner.ran]


def test_a_stopped_product_is_refused_before_anything(world, monkeypatch):
    monkeypatch.setattr(web_container, "running", lambda name: False)

    result = _run()

    assert result.exit_code == 1
    assert "is not running" in result.output
    assert world.runner.ran == []


def test_a_database_that_cannot_be_copied_changes_nothing(world):
    world.fails = lambda command, pinned: command == "db:dump"

    result = _run()

    assert result.exit_code == 1
    assert "could not be copied" in result.output
    assert world.applied == []


def test_an_interrupt_brings_the_product_back(world):
    def fails(command, pinned):
        if command == "product:restart" and pinned:
            raise KeyboardInterrupt
        return False

    world.fails = fails

    result = _run()

    assert result.exit_code == 130
    assert "Bringing the product back" in result.output
    assert (world.product / "pyproject.toml").read_text() == world.original
    assert world.runner.ran[-1][0] == "product:restart"
    assert world.runner.ran[-1][1] == ()


def test_the_snapshot_restores_the_files_as_they_were(tmp_path):
    (tmp_path / "pyproject.toml").write_text("a")
    snapshot = product_trial.Snapshot(Path(tmp_path))
    (tmp_path / "pyproject.toml").write_text("b")
    (tmp_path / "splent.manifest.json").write_text("{}")

    snapshot.restore()

    assert (tmp_path / "pyproject.toml").read_text() == "a"
    assert not (tmp_path / "splent.manifest.json").exists()


class FakeProcess:
    """A step's process: writes its output, then ends with *code*."""

    pid = 4242

    def __init__(self, code=0, output="", wait_raises=None):
        self.code = code
        self.output = output
        self.wait_raises = wait_raises

    def __call__(self, cmd, stdout, env, cwd, **kwargs):
        self.cmd, self.env, self.kwargs = cmd, env, kwargs
        stdout.write(self.output)
        return self

    def wait(self, timeout=None):
        if self.wait_raises:
            error, self.wait_raises = self.wait_raises, None
            raise error
        return self.code


def test_the_runner_logs_each_command(tmp_path, monkeypatch):
    import subprocess

    process = FakeProcess(3, "line one\nline two\n")
    monkeypatch.setattr(subprocess, "Popen", process)
    runner = product_trial.Runner(tmp_path, "popeye_app", "POPEYE")

    step = runner.run("migrations at head", ["db:status", "--check"])

    assert step.ok is False and step.returncode == 3
    assert process.env["SPLENT_APP"] == "popeye_app"
    assert process.env["SPLENT_APP_DIR"] == "POPEYE"
    assert process.cmd[-2:] == ["db:status", "--check"]
    # its own process group, so stopping it stops everything it started
    assert process.kwargs["start_new_session"] is True
    text = step.log.read_text()
    assert text.startswith("$ splent db:status --check")
    assert step.tail[-1] == "line two"


@pytest.mark.parametrize("code", [-15, -9, 130, 137, 143])
def test_a_step_a_signal_ended_is_an_interruption_not_a_failure(
    tmp_path, monkeypatch, code
):
    import subprocess

    monkeypatch.setattr(subprocess, "Popen", FakeProcess(code))
    runner = product_trial.Runner(tmp_path, "app", "app")

    with pytest.raises(product_trial.Interrupted) as stop:
        runner.run("tests", ["product:test"])

    assert stop.value.step.returncode == code


def test_an_interrupt_ends_the_whole_group_of_the_step(tmp_path, monkeypatch):
    import os
    import subprocess

    killed = []
    monkeypatch.setattr(
        subprocess, "Popen", FakeProcess(0, wait_raises=KeyboardInterrupt())
    )
    monkeypatch.setattr(os, "killpg", lambda pid, sig: killed.append((pid, sig)))
    runner = product_trial.Runner(tmp_path, "app", "app")

    with pytest.raises(KeyboardInterrupt):
        runner.run("tests", ["product:test"])

    assert killed and killed[0][0] == FakeProcess.pid
    assert "Interrupted." in (tmp_path / "001_tests.log").read_text()


def test_a_step_killed_during_a_try_brings_the_product_back(world):
    def run(label, args, real=world.runner.run):
        if args[0] == "product:test" and world.pinned:
            log = world.dir / "killed.log"
            log.write_text("")
            raise product_trial.Interrupted(
                product_trial.Step(label, args, False, -15, log)
            )
        return real(label, args)

    world.runner.run = run

    result = _run()

    assert result.exit_code == 130
    assert "tests was stopped by a signal" in result.output
    assert "Bringing the product back" in result.output
    assert (world.product / "pyproject.toml").read_text() == world.original
    assert world.runner.ran[-1][0] == "product:restart"
    assert world.runner.ran[-1][1] == ()


def test_stopped_before_anything_changed_nothing_is_reinstalled(world):
    def run(label, args, real=world.runner.run):
        if args[0] == "product:validate":
            raise KeyboardInterrupt
        return real(label, args)

    world.runner.run = run

    result = _run()

    assert result.exit_code == 130
    assert "nothing was changed" in result.output
    assert "product:restart" not in [c for c, _ in world.runner.ran]


# ── Judged against the product as it was ─────────────────────────────

KNOWN = "features/signup/tests/unit/test_menu.py::test_label"


def test_a_failure_the_product_already_had_does_not_hold_an_upgrade_back(world):
    world.failing = lambda command, pinned: [KNOWN] if command == "product:test" else []

    result = _run()

    assert result.exit_code == 0, result.output
    assert "fails on 1 test(s) and 0 audit finding(s)" in result.output
    assert "tests fail on nothing new" in result.output
    # judged against the baseline read after it, so the plan ends installed
    assert world.applied == [["auth", "signup", "admin"], ["auth", "signup", "admin"]]


def test_a_new_failure_is_named_and_its_upgrade_left_out(world):
    def failing(command, pinned):
        if command != "product:test":
            return []
        new = (
            ["features/admin/tests/test_roles.py::test_x"] if "admin" in pinned else []
        )
        return [KNOWN, *new]

    world.failing = failing

    result = _run()

    assert result.exit_code == 1
    assert "new since the product as it was:" in result.output
    assert "test features/admin/tests/test_roles.py::test_x" in result.output
    assert world.applied[-1] == ["auth", "signup"]
    assert "kept: tests failed with v1.0.1" in result.output


def test_strict_asks_for_a_product_whose_tests_pass(world):
    world.failing = lambda command, pinned: [KNOWN] if command == "product:test" else []

    result = _run("--strict")

    assert result.exit_code == 1
    assert "--strict asks for a product that passes" in result.output
    assert (world.product / "pyproject.toml").read_text() == world.original


def test_failures_name_the_tests_pytest_reported(tmp_path):
    log = tmp_path / "tests.log"
    log.write_text(
        "collected 3 items\n"
        "FAILED a/test_x.py::test_one - AssertionError: no\n"
        "  ERROR b/test_y.py::test_two\n"
        "1 failed, 1 error\n"
    )
    step = product_trial.Step("tests", ["product:test"], False, 1, log, started=0)

    failures = product_trial.failures_of(step, None)

    assert failures.tests == {"a/test_x.py::test_one", "b/test_y.py::test_two"}
    assert not failures.unexplained


def test_audit_findings_leave_out_where_they_were_seen(tmp_path):
    import json

    report = tmp_path / "report.json"
    report.write_text(
        json.dumps(
            [
                {
                    "path": "/team",
                    "theme": "light",
                    "width": 320,
                    "found": {"beyond": [{"key": "a.email", "detail": "24px"}]},
                },
                {
                    "path": "/team",
                    "theme": "dark",
                    "width": 390,
                    "found": {"beyond": [{"key": "a.email", "detail": "10px"}]},
                },
                {"path": "/broken", "error": "timeout"},
            ]
        )
    )
    log = tmp_path / "tests.log"
    log.write_text("The audit found problems.\n")
    step = product_trial.Step("tests", ["product:test"], False, 1, log, started=0)

    failures = product_trial.failures_of(step, report)

    # A page the browser could not measure is no finding about it.
    assert failures.audit == {("/team", "beyond", "a.email")}
    assert failures.unmeasured == {"/broken"}
    assert failures.tests == frozenset()


def test_an_audit_report_older_than_the_run_is_not_its(tmp_path):
    import os
    import time

    report = tmp_path / "report.json"
    report.write_text('[{"path": "/", "found": {"contrast": [{"key": "b"}]}}]')
    os.utime(report, (time.time() - 3600, time.time() - 3600))
    log = tmp_path / "tests.log"
    log.write_text("crashed\n")
    step = product_trial.Step(
        "tests", ["product:test"], False, 1, log, started=time.time()
    )

    failures = product_trial.failures_of(step, report)

    assert failures.unexplained and failures.audit == frozenset()


def test_what_an_upgrade_adds_is_the_difference():
    before = product_trial.Failures(frozenset({"t1"}), frozenset({("/", "x", "a")}))
    after = product_trial.Failures(
        frozenset({"t1", "t2"}), frozenset({("/", "x", "a"), ("/b", "y", "c")})
    )

    new = after - before

    assert new.tests == {"t2"} and new.audit == {("/b", "y", "c")}
    assert (before - after).empty


# ── The look of the pages, once ──────────────────────────────────────


@pytest.fixture
def audited(world, monkeypatch):
    from splent_cli.services import ui_audit

    monkeypatch.setattr(ui_audit, "declared", lambda path: True)
    return world


def test_the_pages_are_audited_once_on_what_passed_the_tests(audited):
    result = _run()

    assert result.exit_code == 0, result.output
    commands = [c for c, _ in audited.runner.ran]
    assert commands.count("product:ui-audit") == 1
    assert commands[-1] == "product:ui-audit"
    # the tests of every try leave the audit out
    tests = [c for c in commands if c == "product:test"]
    assert (
        tests and "product:ui-audit" not in commands[: commands.index("product:test")]
    )
    assert "2 set(s) tried" in result.output


def test_the_tests_of_a_try_leave_the_audit_out(audited, monkeypatch):
    seen = []
    real = audited.runner.run

    def run(label, args):
        seen.append(args)
        return real(label, args)

    monkeypatch.setattr(audited.runner, "run", run)
    _run()

    assert ["product:test", "--no-ui-audit"] in seen


def test_what_the_pages_had_already_does_not_hold_an_upgrade_back(audited):
    audited.audit = lambda pinned: [("/team", "beyond", "a.email")]

    result = _run()

    assert result.exit_code == 0, result.output
    assert "it finds 1 thing(s) already" in result.output
    assert "nothing new on the pages" in result.output


def test_an_upgrade_that_breaks_the_pages_is_told_apart_and_left_out(audited):
    audited.audit = lambda pinned: (
        [("/admin", "contrast", "button.save")] if "admin" in pinned else []
    )

    result = _run()

    assert result.exit_code == 1
    assert "new on the pages:" in result.output
    assert "audit /admin: contrast button.save" in result.output
    assert "kept: look of the pages failed with v1.0.1" in result.output
    assert audited.applied[-1] == ["auth", "signup"]


def test_no_tests_means_no_audit_either(audited):
    result = _run("--no-tests")

    assert result.exit_code == 0, result.output
    assert "product:ui-audit" not in [c for c, _ in audited.runner.ran]


# ── What an earlier run found ────────────────────────────────────────


def _signup_breaks_the_tests(world):
    world.failing = lambda command, pinned: (
        ["features/splent_feature_signup/tests/unit/test_x.py::test_y"]
        if command == "product:test" and "signup" in pinned
        else []
    )


def test_an_upgrade_that_failed_is_not_tried_again_on_the_same_product(world):
    _signup_breaks_the_tests(world)
    assert _run().exit_code == 1
    before = len(world.applied)

    result = _run()

    assert result.exit_code == 1
    assert "not tried again" in result.output
    assert "signup v0.6.0: tests failed on" in result.output
    assert all("signup" not in pinned for pinned in world.applied[before:])
    assert "kept: tests failed with v0.6.0 on" in result.output


def test_fresh_tries_it_again(world):
    _signup_breaks_the_tests(world)
    _run()
    before = len(world.applied)

    result = _run("--fresh")

    assert "not tried again" not in result.output
    assert any("signup" in pinned for pinned in world.applied[before:])


def test_a_product_that_changed_since_forgets_it(world):
    _signup_breaks_the_tests(world)
    _run()
    before = len(world.applied)
    (world.product / "src").mkdir(exist_ok=True)
    (world.product / "src" / "new.py").write_text("x = 1\n")

    result = _run()

    assert "not tried again" not in result.output
    assert any("signup" in pinned for pinned in world.applied[before:])


def test_the_pages_an_earlier_run_saw_are_not_audited_again(audited):
    audited.audit = lambda pinned: [("/team", "beyond", "a.email")]
    first = _run()
    assert first.exit_code == 0, first.output
    audits = [c for c, _ in audited.runner.ran].count("product:ui-audit")
    assert audits == 2  # what was kept, and the product as it was

    second = _run()

    assert second.exit_code == 0, second.output
    commands = [c for c, _ in audited.runner.ran]
    assert commands.count("product:ui-audit") == audits + 1
    assert "as the audit of" in second.output
    assert "The product has not changed since." in second.output
    assert "nothing new on the pages" in second.output


def test_fresh_audits_the_pages_again(audited):
    audited.audit = lambda pinned: [("/team", "beyond", "a.email")]
    _run()
    audits = [c for c, _ in audited.runner.ran].count("product:ui-audit")

    result = _run("--fresh")

    assert [c for c, _ in audited.runner.ran].count("product:ui-audit") == audits + 2
    assert "as the audit of" not in result.output


# ── A page the audit could not measure ───────────────────────────────


def test_a_page_that_could_not_be_measured_is_looked_at_again(audited):
    audited.unmeasured = [["/generator/random/step1"]]

    result = _run()

    assert result.exit_code == 0, result.output
    assert "1 page(s) could not be measured, looking again" in result.output
    assert [c for c, _ in audited.runner.ran].count("product:ui-audit") == 2
    assert "upgraded" in result.output


def test_one_still_unmeasured_holds_the_upgrade_back_and_is_not_kept(audited):
    audited.items[:] = audited.items[:1]  # auth alone
    # the upgrade's two looks, then the product as it was, measured
    audited.unmeasured = [["/generator"], ["/generator"], []]

    result = _run()

    assert result.exit_code == 1
    assert "audit /generator: could not be measured" in result.output
    assert "kept: look of the pages failed" in result.output
    # nothing kept for later: the next run tries it again
    again = _run()
    assert "not tried again" not in again.output
