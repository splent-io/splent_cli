"""
product:upgrade — Upgrade the product's features to their newest versions,
proving every one of them on the running product before keeping it.

feature:upgrade plans the newest versions that install together, that the
contracts accept and that keep every migration history, and checks the
planned product with product:validate. product:upgrade takes that plan and
proves it on the product itself: it installs the new versions in the
product's container, migrates a copy of its database, validates it and
runs its tests. An upgrade that breaks any of that is told apart from the
ones that do not and left out, and the product ends at versions it was seen
to pass with, or at the versions it had.
"""

import contextlib
import io
import re
import signal
from dataclasses import dataclass

import click

from splent_cli.commands.feature import feature_upgrade as fu
from splent_cli.services import (
    context,
    line_upgrade,
    product_trial,
    ui_audit,
    upgrade_memory,
    upgrade_trial,
    web_container,
)
from splent_cli.utils.ci_workflow import keeps_ci_workflows
from splent_cli.utils.cache_utils import cache_dir, features_cache
from splent_cli.utils.io_utils import load_toml
from splent_cli.utils.refs import unpinned


def _say(text: str = "", **style) -> None:
    click.secho(text, **style)


class _Stop(Exception):
    """The product as it is cannot be proven: nothing can be told apart."""


@dataclass
class _Attempt:
    """How one set of upgrades did on the running product."""

    step: product_trial.Step | None = None  # the step that failed, if any
    failures: product_trial.Failures | None = None  # what product:test failed on
    new: product_trial.Failures | None = None  # of those, the ones the baseline lacks


class _Trial:
    """One product, its baseline, and the sets of upgrades tried on it."""

    def __init__(
        self,
        plan,
        runner,
        snapshot,
        dump,
        *,
        with_tests: bool,
        audit_report=None,
        use_baseline: bool = True,
        strict: bool = False,
        memory: upgrade_memory.Memory | None = None,
        fingerprint: str | None = None,
        recall: bool = True,
    ):
        self.plan = plan
        self.runner = runner
        self.snapshot = snapshot
        self.dump = dump
        self.with_tests = with_tests
        self.audit_report = audit_report
        self.use_baseline = use_baseline
        self.strict = strict
        self.applied: list | None = None  # the set the product runs now
        #: What product:test fails on before any upgrade, read only when an
        #: upgrade fails some test: a plan that passes never needs it.
        self.baseline: product_trial.Failures | None = (
            None if use_baseline else product_trial.Failures()
        )
        self.attempts: dict[frozenset, _Attempt] = {}
        #: What the UI audit finds on the product as it was, read only when
        #: the set kept adds something to the pages.
        self.audit_baseline: product_trial.Failures | None = (
            None if use_baseline else product_trial.Failures()
        )
        #: What earlier runs found, for the product as it was (*fingerprint*).
        #: Without *recall* (--fresh) nothing is read from it, only kept.
        self.memory = memory
        self.fingerprint = fingerprint
        self.recall = recall
        #: What the audit found with each set it looked at, and its log.
        self.audits: dict[frozenset, tuple[product_trial.Failures, object]] = {}

    # ── output ───────────────────────────────────────────────────────

    def _show(self, step: product_trial.Step, indent: str, verdict=None) -> None:
        if verdict is None:
            verdict = ("ok", "green") if step.ok else ("failed", "red")
        click.secho(verdict[0], fg=verdict[1])
        if not step.ok and verdict[1] == "red":
            for line in step.tail[-5:]:
                click.echo(f"{indent}  {click.style(line, dim=True)}")
            click.echo(f"{indent}  log: {step.log}")

    def _step(self, label: str, args: list[str], indent: str) -> product_trial.Step:
        click.echo(f"{indent}{label:<22}", nl=False)
        step = self.runner.run(label, args)
        self._show(step, indent)
        return step

    # ── the product's files and installation ─────────────────────────

    def _pin(self, subset: list) -> None:
        """The product's files as they were, with *subset* pinned on top."""
        self.snapshot.restore()
        if subset:
            quiet = io.StringIO()
            with contextlib.redirect_stdout(quiet):
                ok = self.plan.apply(subset)
            if not ok:
                raise click.ClickException(quiet.getvalue().strip())

    def install(self, subset: list, indent: str) -> product_trial.Step | None:
        """Pin *subset*, bring the database back, install and migrate."""
        # Unknown until every step is done: an interrupt halfway leaves a
        # product that has to be brought back.
        self.applied = None
        self._pin(subset)
        steps = [("database restored", ["db:restore", str(self.dump), "--yes"])]
        steps += product_trial.install_steps()
        for label, args in steps:
            step = self._step(label, args, indent)
            if not step.ok:
                return step
        self.applied = list(subset)
        return None

    def checks(self, indent: str) -> product_trial.Step | None:
        """product:validate and db:status --check, which must pass."""
        for label, args in product_trial.checks(with_tests=False):
            step = self._step(label, args, indent)
            if not step.ok:
                return step
        return None

    # ── the baseline ─────────────────────────────────────────────────

    def read_baseline(self, indent: str) -> None:
        """Install the product as it was and keep what its tests fail on.

        Raises _Stop when that cannot be compared with: a failure that names
        nothing, or any failure under --strict.
        """
        click.echo(f"{indent}the product as it was, to compare with")
        sub = indent + "  "
        failed = self.install([], sub)
        if failed:
            raise product_trial.StepFailed(failed)
        click.echo(f"{sub}{'tests':<22}", nl=False)
        step = self.runner.run("tests", product_trial.TESTS)
        if step.ok:
            self._show(step, sub)
            self.baseline = product_trial.Failures()
            return
        failures = product_trial.failures_of(step, self.audit_report)
        if self.strict or failures.unexplained:
            self._show(step, sub)
            if failures.unexplained:
                raise _Stop(
                    "its tests fail on something that names no test and no audit "
                    "finding, so what an upgrade adds cannot be told apart"
                )
            raise _Stop("its tests fail, and --strict asks for a product that passes")
        self.baseline = failures
        verdict = (
            f"fails on {len(failures.tests)} test(s) and "
            f"{len(failures.audit)} audit finding(s)"
        )
        self._show(step, sub, (verdict, "yellow"))
        for line in failures.lines():
            click.echo(f"{sub}  {click.style(line, dim=True)}")
        click.echo(f"{sub}  An upgrade passes when it adds nothing to these.")

    # ── trying a set ─────────────────────────────────────────────────

    def attempt(self, subset: list, indent: str) -> _Attempt:
        """Install *subset* and prove it. Its tests are judged later."""
        result = _Attempt()
        failed = self.install(subset, indent) or self.checks(indent)
        if failed:
            result.step = failed
            return result
        if not self.with_tests:
            return result
        click.echo(f"{indent}{'tests':<22}", nl=False)
        step = self.runner.run("tests", product_trial.TESTS)
        if step.ok:
            self._show(step, indent)
            return result
        result.step = step
        result.failures = product_trial.failures_of(step, self.audit_report)
        click.secho("failed, comparing with the product as it was", fg="yellow")
        return result

    def judge(self, result: _Attempt, indent: str) -> bool:
        """Whether *result* passes: nothing failed, or its tests failed only on
        what the product as it was fails on."""
        if result.step is None:
            return True
        if result.failures is None:
            return False  # an installation, a validation or a migration
        if self.baseline is None:
            self.read_baseline(indent)
        result.new = result.failures - self.baseline
        if result.new.empty:
            click.secho(f"{indent}tests fail on nothing new", fg="green")
            return True
        click.secho(f"{indent}new since the product as it was:", fg="red")
        for line in result.new.lines():
            click.echo(f"{indent}  {line}")
        click.echo(f"{indent}  log: {result.step.log}")
        return False

    def passes(self, subset: list) -> bool:
        names = _names(subset)
        click.echo(f"    trying {names}")
        result = self.attempt(subset, "      ")
        self.attempts[upgrade_trial.Tries.key(subset)] = result
        return self.judge(result, "      ")

    # ── the look of the pages, once ──────────────────────────────────

    def audit(self, subset: list, indent: str) -> product_trial.Failures:
        """What the UI audit finds with *subset* installed. Empty when nothing."""
        if self.applied != list(subset):
            failed = self.install(subset, indent)
            if failed:
                raise product_trial.StepFailed(failed)
        found, log = self._look(indent)
        if found.unmeasured:
            # A browser that timed out says nothing about the pages: once
            # more, before anything is held against the upgrades.
            click.echo(
                f"{indent}  {len(found.unmeasured)} page(s) could not be measured, "
                "looking again"
            )
            found, log = self._look(indent)
        self.audits[upgrade_trial.Tries.key(subset)] = (found, log)
        return found

    def _look(self, indent: str) -> tuple[product_trial.Failures, object]:
        click.echo(f"{indent}{'look of the pages':<22}", nl=False)
        step = self.runner.run("look of the pages", product_trial.UI_AUDIT)
        if step.ok:
            self._show(step, indent)
            return product_trial.Failures(), step.log
        click.secho("found something, comparing", fg="yellow")
        return product_trial.failures_of(step, self.audit_report), step.log

    def _recalled_audit(self, indent: str) -> product_trial.Failures | None:
        """The audit an earlier run made of the product exactly as it is."""
        if not (self.recall and self.memory and self.fingerprint):
            return None
        recalled = self.memory.audit(self.fingerprint)
        if recalled is None:
            return None
        found, seen = recalled
        click.echo(
            f"{indent}the pages of the product as it was: as the audit of "
            f"{seen.get('when', '?')} found them, {len(found.audit)} thing(s). "
            "The product has not changed since."
        )
        if seen.get("log"):
            click.echo(f"{indent}  {click.style('log: ' + seen['log'], dim=True)}")
        return found

    def read_audit_baseline(self, indent: str) -> None:
        recalled = self._recalled_audit(indent)
        if recalled is not None:
            self.audit_baseline = recalled
            return
        click.echo(f"{indent}the pages of the product as it was, to compare with")
        found = self.audit([], indent + "  ")
        if self.memory and self.fingerprint:
            _, log = self.audits[upgrade_trial.Tries.key([])]
            self.memory.remember_audit(self.fingerprint, found, log)
            self.memory.save()
        if found.unexplained:
            raise _Stop(
                "its UI audit fails on something that names no page, so what an "
                "upgrade adds to the pages cannot be told apart"
            )
        self.audit_baseline = found
        click.echo(f"{indent}  it finds {len(found.audit)} thing(s) already")

    def audit_passes(self, subset: list) -> bool:
        indent = "      "
        click.echo(f"    looking at the pages with {_names(subset)}")
        found = self.audit(subset, indent)
        if found.empty:
            return True
        if found.unexplained:
            click.secho(
                f"{indent}the audit failed on something that names no page", fg="red"
            )
            return False
        if self.audit_baseline is None:
            self.read_audit_baseline(indent)
        new = found - self.audit_baseline
        if new.empty:
            click.secho(f"{indent}nothing new on the pages", fg="green")
            return True
        click.secho(f"{indent}new on the pages:", fg="red")
        for line in new.lines():
            click.echo(f"{indent}  {line}")
        return False

    def settle(self, subset: list) -> product_trial.Step | None:
        """Leave the product running *subset*, already proven, without its tests."""
        if self.applied == list(subset):
            return None
        return self.install(subset, "      ") or self.checks("      ")


def _interrupted(signum, frame):
    raise KeyboardInterrupt


_FEATURE_IN_PATH = re.compile(r"splent_feature_([A-Za-z0-9_]+?)/tests/")


def _failing_features(failures: product_trial.Failures | None) -> set[str]:
    """Short names of the features whose own tests failed."""
    found = set()
    for test in failures.tests if failures else ():
        match = _FEATURE_IN_PATH.search(test)
        if match:
            found.add(match.group(1))
    return found


def _remember(memory, plan, trial, kept, left, failed_in, on_pages, pages_in):
    """Keep what this run found, for the product as it leaves it.

    An upgrade that failed alone on top of exactly what the run kept fails
    on the product as it is left, so the next run on it need not try it. The
    audit of what was kept is what that product's pages look like.
    """
    end = upgrade_memory.fingerprint(plan.product_path, context.workspace())
    kept_key = upgrade_trial.Tries.key(kept)
    for item in left:
        name = item.feature.name
        candidate = pages_in.get(name) if name in on_pages else failed_in.get(name)
        if candidate is None:
            continue
        others = [c for c in candidate if c.feature.name != name]
        if upgrade_trial.Tries.key(others) != kept_key:
            continue  # it failed beside upgrades the product does not keep
        if name in on_pages:
            found, log = trial.audits.get(
                upgrade_trial.Tries.key(candidate), (None, None)
            )
            if found is None or found.unmeasured:
                continue  # pages it could not measure say nothing for later
            what = "look of the pages"
        else:
            result = trial.attempts.get(upgrade_trial.Tries.key(candidate))
            step = result.step if result else None
            what, log = (step.label, step.log) if step else ("it", None)
        memory.remember_failure(end, item, what, log)
    final = trial.audits.get(kept_key)
    if kept and final:
        memory.remember_audit(end, *final)
    memory.save()


def _names(items) -> str:
    return ", ".join(f"{i.feature.short} {i.target}" for i in items) or "none"


def _report(plan, kept, failed, invalid, known=None) -> None:
    _say()
    _say("  Result", bold=True)
    known = known or {}
    rows = []
    for item in plan.items:
        name = item.feature.short
        if item.feature.name in known:
            record = known[item.feature.name]
            rows.append(
                (
                    name,
                    item.pinned,
                    item.pinned,
                    f"kept: {record.get('what', 'it')} failed with {item.target} "
                    f"on {record.get('when', '?')}, not tried again",
                    "red",
                )
            )
        elif item in kept:
            rows.append((name, item.pinned, item.target, "upgraded", "green"))
        elif item.feature.name in failed:
            label = failed[item.feature.name]
            rows.append(
                (
                    name,
                    item.pinned,
                    item.pinned,
                    f"kept: {label} failed with {item.target}",
                    "red",
                )
            )
        elif item.feature.name in invalid:
            rows.append(
                (
                    name,
                    item.pinned,
                    item.pinned,
                    f"kept: {item.target} does not validate",
                    "red",
                )
            )
        elif item.status == "kept":
            rows.append((name, item.pinned, item.pinned, "kept by the plan", "yellow"))
    if not rows:
        _say("    nothing to upgrade")
        return
    width = max(len(r[0]) for r in rows)
    for name, old, new, what, color in rows:
        click.echo(
            f"    {name:<{width}}  {old:<9} {new:<9} " + click.style(what, fg=color)
        )


def _line_wanted(product_path, refs) -> str | None:
    """The line to move to, "" for the newest release of the one the product
    follows, or None when what moves is its features."""
    path = product_path / "pyproject.toml"
    if not path.is_file():
        return None
    splent = load_toml(path).get("tool", {}).get("splent", {})
    if not refs:
        return "" if splent.get("line") else None
    if len(refs) == 1 and unpinned(refs[0]) == splent.get("spl"):
        return refs[0]
    return None


@click.command(
    "product:upgrade",
    short_help="Upgrade the product's features, proving each upgrade on the running product.",
)
@click.argument("feature_refs", nargs=-1, metavar="FEATURE")
@click.option("--dry-run", is_flag=True, help="Print the plan and change nothing.")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.option(
    "--pypi-only",
    is_flag=True,
    help="Only versions PyPI serves, never a tag the forge alone has.",
)
@click.option(
    "--no-tests",
    is_flag=True,
    help="Prove with validation and migrations only, without product:test.",
)
@click.option(
    "--no-baseline",
    is_flag=True,
    help="Do not check the product as it is first, so every failure counts.",
)
@click.option(
    "--strict",
    is_flag=True,
    help="Ask for a product whose tests pass before any upgrade, instead of "
    "judging the upgrades on the failures they add.",
)
@click.option(
    "--fresh",
    is_flag=True,
    help="Forget what earlier runs found on this product: try again the "
    "upgrades that failed, and audit the pages of the product as it is.",
)
@keeps_ci_workflows
def product_upgrade(
    feature_refs, dry_run, yes, pypi_only, no_tests, no_baseline, strict, fresh
):
    """
    Upgrade the active product's features to their newest versions, and keep
    only what the running product is seen to pass with.

    \b
    A product that follows a release of its line goes to the next one, whole:
    the release was tested as a set, and here it is tried on this product.
    Name the line to follow it for the first time, or a release of it to go
    to that one:
        splent product:upgrade wiki_spl
        splent product:upgrade wiki_spl@1.2.0

    \b
    1. The plan, as feature:upgrade makes it: the newest versions that
       install together, that the contracts accept and that keep every
       migration history, checked with product:validate.
    2. The product as it is: product:validate and db:status --check must
       pass. product:test may fail: what it fails on (tests by name, audit
       findings by page and element) is kept, and an upgrade is then judged
       on what it adds. --strict asks for a product whose tests pass.
    3. The whole plan is installed in the product's container, the database
       migrated from a copy of it, and the same checks run. When they pass,
       that is the result.
    4. Otherwise the plan is split in halves, and each half that fails is
       split again until every upgrade that fails is alone. Each try starts
       from the product and the database as they were, plus what was kept,
       and a feature is tried after the features it requires.

    \b
    The product ends running the upgrades that passed, or as it was when
    none did. Each step's output is in .splent_cache/upgrade/<product>/.
    The product must be running (splent product:derive --dev).

    \b
    What a run finds is kept for the product exactly as it is (its files,
    the working copies it loads, the framework and the CLI): an upgrade that
    failed is not tried again, and the pages the audit saw are compared
    with, not audited again, until any of that changes. --fresh forgets it.
    """
    workspace = context.workspace()
    folder = context.require_app()
    name = context.product_name(folder) or folder

    if not dry_run:
        container = web_container.name(folder)
        if not web_container.running(container):
            _say(
                f"  product:upgrade proves every upgrade on the running product, "
                f"and {container} is not running. Start it with: "
                "splent product:derive --dev",
                fg="red",
            )
            raise SystemExit(1)

    line = _line_wanted(workspace / folder, feature_refs)
    if line is not None:
        plan = line_upgrade.plan(
            workspace / folder, features_cache(workspace), line or None
        )
    else:
        plan = fu.make_plan(
            feature_refs, pypi_only=pypi_only, command="product:upgrade"
        )
    if plan is None:
        return
    upgrades = plan.upgrades
    if dry_run:
        _say()
        _say("  Dry run, nothing was changed.", bold=True)
        _say()
        return
    if not upgrades:
        _say()
        raise SystemExit(1 if plan.refused else 0)

    # What earlier runs found on the product exactly as it is now.
    memory = upgrade_memory.Memory.for_product(workspace, folder)
    start = upgrade_memory.fingerprint(plan.product_path, workspace)
    known: dict[str, dict] = {}
    if not fresh:
        for item in upgrades:
            record = memory.failure(start, item)
            if record:
                known[item.feature.name] = record
    if known:
        _say()
        _say(
            "  Failed on this product as it is in an earlier run, not tried "
            "again (--fresh tries them)",
            bold=True,
        )
        for item in upgrades:
            record = known.get(item.feature.name)
            if record:
                _say(
                    f"    {item.feature.short} {item.target}: "
                    f"{record.get('what', 'it')} failed on {record.get('when', '?')}",
                    fg="yellow",
                )
                if record.get("log"):
                    _say(f"      log: {record['log']}", dim=True)
        upgrades = [i for i in upgrades if i.feature.name not in known]
        if not upgrades:
            _report(plan, [], {}, {}, known)
            _say()
            raise SystemExit(1)

    n = len(upgrades)
    if not yes:
        _say()
        if not click.confirm(
            f"  Upgrade {n} feature{'s' if n != 1 else ''}, proving "
            f"{'each' if n != 1 else 'it'} on the running product?"
        ):
            _say("  Cancelled, nothing was changed.")
            raise SystemExit(0)

    failures = []
    for item in upgrades:
        f = item.feature
        try:
            plan.fetch(item)
        except click.ClickException as e:
            failures.append(f"{f.short}  {e.format_message()}")
    if failures:
        for line in failures:
            _say(f"    {line}", fg="red")
        _say("  Nothing in the product was changed.", fg="red")
        raise SystemExit(1)

    valid, invalid = plan.validated(upgrades)
    if not valid:
        _report(plan, [], {}, invalid)
        _say()
        raise SystemExit(1)

    directory = product_trial.run_dir(workspace, folder)
    runner = product_trial.Runner(directory, name, folder)
    snapshot = product_trial.Snapshot(plan.product_path)
    dump = directory / "baseline.sql"

    _say()
    _say("  Proving on the running product", bold=True)
    _say(f"    logs in {directory}", dim=True)
    audit_report = cache_dir(workspace, "ui_audit", folder, "report.json")
    trial = _Trial(
        plan,
        runner,
        snapshot,
        dump,
        with_tests=not no_tests,
        audit_report=audit_report,
        use_baseline=not no_baseline,
        strict=strict,
        memory=memory,
        fingerprint=start,
        recall=not fresh,
    )

    step = trial._step("database copied", ["db:dump", str(dump)], "    ")
    if not step.ok:
        _say("  The database could not be copied, so nothing was changed.", fg="red")
        raise SystemExit(1)
    trial.applied = []

    tries = upgrade_trial.Tries(trial.passes)
    kept: list = []
    left: list = []
    #: The set each left-out upgrade failed in, alone on top of what was kept.
    failed_in: dict[str, list] = {}
    #: The upgrades left out for what they add to the pages, and the set
    #: each was left out in.
    on_pages: set[str] = set()
    pages_in: dict[str, list] = {}
    sets_tried = 0

    def heard(group, ok, candidate):
        if not ok and len(group) == 1:
            failed_in[group[0].feature.name] = candidate

    # Ctrl-C and SIGTERM always stop it, even when the process that started
    # it ignores them (a docker exec may): the step running ends with all it
    # started, and the product is brought back.
    previous = {
        sig: signal.signal(sig, _interrupted) for sig in (signal.SIGINT, signal.SIGTERM)
    }
    try:
        if not no_baseline:
            # Cheap and deterministic, so first. Its tests run only when an
            # upgrade fails some, to tell what it adds.
            _say("    the product as it is")
            failed_step = trial.checks("      ")
            if failed_step:
                _say(
                    f"  The product does not pass as it is ({failed_step.label}), "
                    "so no upgrade can be told apart. Nothing was changed.",
                    fg="red",
                )
                raise SystemExit(1)

        if tries(list(valid)):
            kept = list(valid)
        elif len(valid) == 1:
            left = list(valid)
            failed_in[valid[0].feature.name] = list(valid)
        else:
            whole = trial.attempts.get(upgrade_trial.Tries.key(valid))
            failing = _failing_features(whole.new if whole else None)
            late = upgrade_trial.suspects(valid, failing)
            order = upgrade_trial.dependency_order(valid, last=late)
            _say(
                "    in halves, each after the features it requires"
                + (f"; suspects last: {', '.join(sorted(late))}" if late else "")
            )
            kept, left = upgrade_trial.largest_passing(order, tries, on_step=heard)

        # The look of the pages, once, on what passed the tests. Only when it
        # adds something are the upgrades told apart by it.
        if kept and trial.with_tests and ui_audit.declared(plan.product_path):
            _say("    the pages, once, with what passed the tests")
            audit_tries = upgrade_trial.Tries(trial.audit_passes)
            if not audit_tries(list(kept)):
                if len(kept) == 1:
                    on_pages.add(kept[0].feature.name)
                    pages_in[kept[0].feature.name] = list(kept)
                    left, kept = left + kept, []
                else:
                    _say("    in halves, by the look of the pages")

                    def seen(group, ok, candidate):
                        if not ok and len(group) == 1:
                            on_pages.add(group[0].feature.name)
                            pages_in[group[0].feature.name] = candidate

                    kept, more = upgrade_trial.largest_passing(
                        upgrade_trial.dependency_order(kept),
                        audit_tries,
                        on_step=seen,
                    )
                    left += more
            sets_tried += audit_tries.asked
        if trial.applied != kept:
            _say(f"    leaving the product at: {_names(kept)}")
            settle_step = trial.settle(kept)
            if settle_step:
                raise product_trial.StepFailed(settle_step)
    except _Stop as why:
        _say()
        _say(
            f"  The product as it was cannot be compared with ({why}). It runs as "
            "it was, and nothing was changed.",
            fg="red",
        )
        trial.snapshot.restore()
        raise SystemExit(1)
    except (
        KeyboardInterrupt,
        product_trial.Interrupted,
        product_trial.StepFailed,
        click.ClickException,
    ) as stop:
        interrupted = isinstance(stop, (KeyboardInterrupt, product_trial.Interrupted))
        _say()
        if isinstance(stop, product_trial.Interrupted):
            _say(f"  {stop.step.label} was stopped by a signal.", fg="yellow")
        trial.snapshot.restore()
        if trial.applied == []:
            _say("  Stopped. The product runs as it was; nothing was changed.")
            raise SystemExit(130 if interrupted else 1)
        _say("  Stopped. Bringing the product back to how it was.", fg="yellow")
        # Bringing it back is not interrupted by a second signal halfway.
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, signal.SIG_IGN)
        try:
            back = trial.install([], "      ")
        except product_trial.Interrupted as again:
            back = again.step
        if back:
            _say(
                f"  The product could not be brought back ({back.label}). Its "
                f"pyproject.toml and manifest are as they were; the database copy "
                f"is {dump}. Restore it with: splent db:restore {dump}",
                fg="red",
            )
        raise SystemExit(130 if interrupted else 1)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)

    _remember(memory, plan, trial, kept, left, failed_in, on_pages, pages_in)

    failed: dict[str, str] = {}
    for item in left:
        if item.feature.name in on_pages:
            failed[item.feature.name] = "look of the pages"
            continue
        candidate = failed_in.get(item.feature.name, [item])
        result = trial.attempts.get(upgrade_trial.Tries.key(candidate))
        failed[item.feature.name] = (
            result.step.label if result and result.step else "it"
        )
    _report(plan, kept, failed, invalid, known)
    if kept:
        _say()
        _say(
            "  The product runs the new versions, installed in its container, and "
            "its database is migrated.",
            fg="green",
        )
    _say()
    _say(
        f"  {tries.asked + sets_tried} set(s) tried on the running product. "
        f"Logs: {directory}",
        dim=True,
    )
    _say()
    if left or invalid or plan.refused or known:
        raise SystemExit(1)


cli_command = product_upgrade
