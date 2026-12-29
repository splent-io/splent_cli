"""
product:test-profile — Where the product's tests spend their time, and why.

It runs the product's tests with a pytest plugin that measures each test,
each fixture, and the time spent in what makes tests slow without testing
anything (password hashing, sleeping, the network, database statements),
then reports it with what to do about each. It changes no code.
"""

import datetime
import json
import os
import subprocess
import sys

import click

from splent_cli.commands.product.product_test import own_test_files
from splent_cli.services import context, test_profile, web_container
from splent_cli.utils.cache_utils import cache_dir

PLUGIN = "splent_cli.testing.profile_plugin"


def _seconds(value: float) -> str:
    if value >= 60:
        return f"{int(value // 60)}m{int(value % 60):02d}s"
    return f"{value:.1f}s"


def _table(headers: list[str], rows: list[list[str]]) -> None:
    widths = [max([len(h)] + [len(r[i]) for r in rows]) for i, h in enumerate(headers)]
    click.secho(
        "    " + "  ".join(h.ljust(w) for h, w in zip(headers, widths)).rstrip(),
        dim=True,
    )
    for row in rows:
        click.echo("    " + "  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip())


def _section(title: str) -> None:
    click.echo()
    click.secho(f"  {title}", bold=True)


def _report(profile: test_profile.Profile, top: int) -> None:
    total = profile.total or 1.0
    failed = sum(1 for t in profile.tests if t.outcome == "failed")

    _section(f"By feature ({len(profile.tests)} tests, {_seconds(profile.total)})")
    _table(
        ["Feature", "Tests", "Time", "Share", "Per test"],
        [
            [f, str(n), _seconds(s), f"{s / total:.0%}", f"{s / n:.2f}s"]
            for f, n, s in profile.by_feature()
        ],
    )

    causes = profile.causes()
    if causes:
        _section("Where the time goes")
        rows = []
        for cause in causes:
            features = sorted(cause["features"].items(), key=lambda kv: -kv[1])[:3]
            rows.append(
                [
                    cause["cause"],
                    _seconds(cause["seconds"]),
                    f"{cause['seconds'] / total:.0%}",
                    str(cause["tests"]),
                    ", ".join(f"{f} {_seconds(s)}" for f, s in features),
                ]
            )
        _table(["Cause", "Time", "Share", "Tests", "Most in"], rows)

    _section(f"The {top} slowest tests")
    rows = []
    for test in profile.slowest(top):
        main = max(test.causes.items(), key=lambda kv: kv[1], default=None)
        why = f"{main[0]} {_seconds(main[1])}" if main and main[1] > 0.05 else ""
        rows.append(
            [_seconds(test.total), test.feature, test.nodeid.split("/")[-1], why]
        )
    _table(["Time", "Feature", "Test", "Mostly"], rows)

    fixtures = profile.costly_fixtures(top)
    if fixtures:
        _section("The fixtures that cost the most")
        _table(
            ["Fixture", "Scope", "Set up", "Time", "Each"],
            [
                [n, s, f"{c}×", _seconds(t), f"{t / c:.2f}s" if c else "-"]
                for n, s, c, t in fixtures
            ],
        )
        heavy = [
            n
            for n, s, c, t in fixtures
            if s == "function" and c >= 50 and t / total >= 0.05
        ]
        if heavy:
            click.echo(
                f"    {', '.join(heavy)}: set up for every test. If it does not "
                "change state the test can see, a module or session scope does "
                "it once."
            )

    busy = profile.most_queries(top)
    if busy:
        _section(f"Tests with more than {test_profile.MANY_QUERIES} queries")
        _table(
            ["Queries", "Feature", "Test"],
            [[str(t.queries), t.feature, t.nodeid.split("/")[-1]] for t in busy],
        )

    advice = profile.advice()
    _section("What to do")
    if not advice:
        click.echo("    Nothing stands out: no cause takes 5% of the time or more.")
    for cause, share, what in advice:
        click.secho(f"    {cause} ({share:.0%} of the time)", fg="yellow")
        click.echo(f"      {what}")
    if failed:
        click.echo()
        click.secho(
            f"  {failed} test(s) failed. Their times count all the same.", fg="yellow"
        )


@click.command(
    "product:test-profile",
    short_help="Show where the product's tests spend their time, and what to do.",
)
@click.option(
    "--feature",
    "features",
    multiple=True,
    help="Profile only this feature's tests (repeatable). Default: all, and "
    "the product's own.",
)
@click.option("--unit", "level_unit", is_flag=True, help="Unit tests only.")
@click.option(
    "--integration", "level_integration", is_flag=True, help="Integration tests only."
)
@click.option(
    "--functional", "level_functional", is_flag=True, help="Functional tests only."
)
@click.option(
    "-j", "--jobs", type=click.IntRange(min=1), default=None, help="Runs at a time."
)
@click.option(
    "--top",
    default=15,
    show_default=True,
    type=click.IntRange(1, 200),
    help="How many tests and fixtures each list shows.",
)
@click.option("--json", "as_json", is_flag=True, help="Print the profile as JSON.")
def product_test_profile(
    features, level_unit, level_integration, level_functional, jobs, top, as_json
):
    """
    Run the product's tests and show where their time goes.

    \b
    Every test is measured (setup, call, teardown), every fixture, and the
    time spent in what makes tests slow without testing anything:
      password hashing   hashlib.scrypt, pbkdf2_hmac, bcrypt
      sleep              time.sleep
      outbound HTTP      http.client, under requests and urllib
      database           every statement SQLAlchemy sends, and how many

    \b
    It reports the time per feature, the slowest tests and fixtures, the
    causes with what to do about each, and keeps the time of every test
    file in .splent_cache/test_timings/ for planning later runs. It changes
    no code. The product must be running.
    """
    workspace = context.workspace()
    folder = context.require_app()
    container = web_container.name(folder)
    if not web_container.running(container):
        click.secho(
            f"  The tests run in {container}, which is not running. Start the "
            "product with: splent product:derive --dev",
            fg="red",
        )
        raise SystemExit(1)

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    directory = cache_dir(workspace, "test_profile", folder, stamp)
    directory.mkdir(parents=True, exist_ok=True)

    env = dict(os.environ)
    env["SPLENT_TEST_PROFILE_DIR"] = str(directory)
    env["PYTEST_ADDOPTS"] = f"{env.get('PYTEST_ADDOPTS', '')} -p {PLUGIN}".strip()
    levels = [
        flag
        for flag, on in (
            ("--unit", level_unit),
            ("--integration", level_integration),
            ("--functional", level_functional),
        )
        if on
    ]

    click.echo()
    click.secho(f"  product:test-profile  {folder}", bold=True)
    click.secho(f"  measurements in {directory}", dim=True)

    out = subprocess.DEVNULL if as_json else None
    # feature:test takes one feature, or all of them.
    for feature in features or (None,):
        cmd = [sys.executable, "-m", "splent_cli", "feature:test"]
        cmd += ([feature] if feature else []) + levels
        if jobs:
            cmd += ["-j", str(jobs)]
        subprocess.run(cmd, env=env, stdout=out, check=False)

    if not features and not levels and own_test_files(str(workspace / folder)):
        subprocess.run(
            [sys.executable, "-m", "splent_cli", "product:test", "--own-tests"],
            env=env,
            stdout=out,
            check=False,
        )

    profile = test_profile.load(directory, folder)
    if not profile.tests:
        click.secho(
            "  Nothing was measured. The tests may not have run (see above), "
            "or the product's container has an older splent_cli without "
            f"{PLUGIN}.",
            fg="red",
        )
        raise SystemExit(1)

    timings = cache_dir(workspace, "test_timings", f"{folder}.json")
    test_profile.save_timings(profile, timings, root=str(workspace))

    if as_json:
        click.echo(
            json.dumps(
                {
                    "total": profile.total,
                    "by_feature": profile.by_feature(),
                    "causes": profile.causes(),
                    "slowest": [vars(t) for t in profile.slowest(top)],
                    "fixtures": profile.costly_fixtures(top),
                    "advice": profile.advice(),
                },
                indent=2,
                default=str,
            )
        )
        return
    _report(profile, top)
    click.echo()
    click.secho(f"  Times per test file kept in {timings}", dim=True)
    click.echo()


cli_command = product_test_profile
