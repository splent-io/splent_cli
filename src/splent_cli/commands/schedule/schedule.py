"""splent schedule:list and schedule:run, the periodic jobs of the product.

Each feature declares its jobs in [tool.splent.schedule], the product may
move one, change its timeout or turn it off in its own, and the web
server's processes run them (splent_framework.schedule). These commands
read what the app the product builds holds: run them where the product
runs (in production, in its web container).
"""

import json
import time
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import click
from flask import current_app

from splent_cli.services import context


def _schedule():
    """splent_framework.schedule, or a clear refusal with an older framework."""
    try:
        from splent_framework import schedule
    except ImportError:
        raise click.ClickException(
            "This product's splent_framework has no scheduled jobs: they came "
            "with splent_framework 1.36.0. Pin that version or a later one."
        ) from None
    return schedule


def _state():
    schedule = _schedule()
    app = current_app._get_current_object()
    return app, schedule.state_of(app)


def _when(timestamp, timezone=None) -> str:
    """``timestamp`` on the clock the next runs are shown on: the site's
    time zone, or the container's with a framework before 1.37."""
    if not timestamp:
        return "never"
    zone = None
    if timezone:
        try:
            zone = ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError):
            zone = None
    return datetime.fromtimestamp(timestamp, zone).strftime("%Y-%m-%d %H:%M")


def _last(row, timezone=None) -> str:
    last = row.get("last")
    if not last:
        return "never ran"
    code = "" if last.get("exit") in (None, 0) else f" ({last['exit']})"
    started = _when(last.get("started"), timezone)
    return f"{last.get('status')}{code} {started}, {last.get('seconds', 0):.0f} s"


def _problems(shown, now: float) -> list[str]:
    """What schedule:list --check fails on."""
    from splent_framework import schedule

    problems = list(shown["errors"])
    if shown["enabled"] and shown["jobs"]:
        leader = shown.get("leader") or {}
        seen = leader.get("at")
        if not seen or now - seen > 3 * schedule.TTL:
            problems.append(
                "No scheduler has led for "
                + ("ever" if not seen else f"{now - seen:.0f} s")
                + ": no process of the web server has started it, or none can "
                "reach the store."
            )
    for row in shown["jobs"]:
        last = row.get("last") or {}
        if last.get("status") not in (None, "ok"):
            problems.append(
                f"{row['id']} did not end well last time: "
                f"{_last(row, shown.get('timezone'))}."
            )
    return problems


@click.command(
    "schedule:list",
    short_help="List the periodic jobs of the product's features, with their next and last runs.",
)
@click.option("--json", "as_json", is_flag=True, help="Print it as JSON.")
@click.option(
    "--check",
    is_flag=True,
    help="Exit with 1 when a job cannot be used, its last run did not end well, "
    "or no scheduler has led for three times the lock's ttl while it is on.",
)
@context.requires_product
def schedule_list(as_json, check):
    """List the jobs the product's features declare, as the product decides
    them: when each runs next, how its last run ended, and which process of
    the web server leads."""
    schedule = _schedule()
    app, state = _state()
    shown = schedule.describe(app)
    problems = _problems(shown, time.time()) if check else []
    if as_json:
        click.echo(json.dumps({**shown, "problems": problems}, indent=2))
        raise SystemExit(1 if problems else 0)

    if not shown["jobs"] and not shown["off"] and not shown["errors"]:
        click.echo("  No feature of this product declares a periodic job.")
        return
    mode = (
        "on"
        if shown["enabled"]
        else "off (SPLENT_SCHEDULER, or not the production profile)"
    )
    click.secho(f"  Scheduler {mode}", bold=True)
    if shown.get("timezone"):
        # A framework before 1.37 reads the times on the container's clock.
        click.echo(click.style(f"  times on {shown['timezone']}", dim=True))
    if shown.get("store"):
        leader = shown.get("leader") or {}
        seen = (
            f", leader {leader['id']} seen {time.time() - leader['at']:.0f} s ago"
            if leader.get("at")
            else ", no leader yet"
        )
        click.echo(click.style(f"  store {shown['store']}{seen}", dim=True))
    if shown.get("store_error"):
        click.secho(
            f"  The store could not be read: {shown['store_error']}", fg="yellow"
        )
    width = max((len(row["id"]) for row in shown["jobs"] + shown["off"]), default=0)
    for row in shown["jobs"]:
        moved = (
            click.style(f"  (declared {row['declared_cron']})", dim=True)
            if row["declared_cron"]
            else ""
        )
        state_text = "running" if row["running"] else _last(row, shown.get("timezone"))
        click.echo(
            f"  {row['id']:<{width}}  {row['cron']:<14}  next {row['next'].replace('T', ' ')}"
            f"  {state_text}{moved}"
        )
        click.echo(click.style(f"  {'':<{width}}  {row['command']}", dim=True))
    for row in shown["off"]:
        click.echo(
            f"  {row['id']:<{width}}  "
            + click.style("off (the product's [tool.splent.schedule])", fg="yellow")
        )
    for error in shown["errors"]:
        click.secho(f"  ❌ {error}", fg="red")
    for problem in problems:
        if problem not in shown["errors"]:
            click.secho(f"  ❌ {problem}", fg="red")
    if problems:
        raise SystemExit(1)


schedule_list.requires_app = True


@click.command(
    "schedule:run",
    short_help="Run one periodic job now, as the scheduler would.",
)
@click.argument("job_id")
@context.requires_product
def schedule_run(job_id):
    """Run JOB_ID (``<feature>.<job>``, as schedule:list names it) now,
    under the same lock as the scheduler: it does not start while another
    run of it is going on. Its output is printed and recorded as its last
    run. A job the product turned off runs too, since you asked for it."""
    schedule = _schedule()
    app, state = _state()
    job = state.schedule.find(job_id) if state else None
    if job is None:
        known = ", ".join(
            j.id for j in (state.schedule.jobs + state.schedule.off if state else [])
        )
        raise click.ClickException(
            f"No job is called {job_id!r}. The jobs are: {known or 'none'}."
        )
    click.secho(f"  {job.id}: splent {' '.join(job.argv())}", bold=True)
    outcome = schedule.run_job(
        job, state.store, echo=lambda line: click.echo(f"  {line}"), manual=True
    )
    if outcome is None:
        click.secho(
            f"  {job.id} is running already, so it was not started again.", fg="yellow"
        )
        raise SystemExit(1)
    color = "green" if outcome["status"] == "ok" else "red"
    click.secho(f"  {outcome['status']} in {outcome['seconds']:.0f} s", fg=color)
    raise SystemExit(0 if outcome["status"] == "ok" else 1)


schedule_run.requires_app = True

cli_commands = [schedule_list, schedule_run]
