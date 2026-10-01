"""PyPI's limit on creating NEW projects, and the pacing that stays under it.

Uploading a new version of a project that already exists is not limited this
way. CREATING a project is, and a release that runs into it is refused with
HTTP 429 "Too many new projects created". Releasing a batch of features that
were never on PyPI hits it on the 21st, and hammering the endpoint after that
only keeps the window full.

What PyPI actually enforces
---------------------------
Read from the warehouse source, github.com/pypi/warehouse at 8e4dc6d
(checked 2026-09-29):

  * warehouse/config.py:605-622, the defaults
        project.create.user          20 per hour
        project.create.ip            40 per hour
        project.create.organization  10 per day
  * warehouse/packaging/services.py:398-470, a moving window
    (``limits.MovingWindowRateLimiter``). Each creation leaves the window
    exactly one window after it happened, and a REJECTED attempt is not
    counted, so waiting is always enough and retrying early costs nothing but
    another refusal.
  * warehouse/forklift/legacy.py:674-679, the refusal: HTTP 429 with the
    message "Too many new projects created". An upload through the legacy
    endpoint (what twine uses) passes no organization, so it is metered per
    user and per IP; the organization limit applies to projects created
    inside an organization.
  * warehouse/rate_limiting/headers.py, advisory headers on the response::

        RateLimit-Policy: "project.create.user";q=20;w=3600;pk=:user:, ...
        RateLimit: "project.create.user";r=<remaining>;t=<seconds>, ...

Also from that source: the limiter is consulted only once the upload carries
a file, so no probe that publishes nothing can see it. The only advance
knowledge is what this machine remembers creating, which is what the ledger
below is for.

The ledger
----------
Every successful creation is written to a small JSON file, next to the
credential store and for the same reason (see
:mod:`splent_cli.services.credentials`): the container home is recreated on
every rebuild, the workspace is not::

    <WORKING_DIR>/.splent/pypi_creations.json     (~/.splent/ outside one)

``SPLENT_PYPI_LEDGER`` overrides the path. Entries older than a day are
dropped, an unreadable file is reported and treated as empty, and every write
is atomic.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import math
import os
import re
import sys
import time
from pathlib import Path

import click

from splent_cli.utils.io_utils import atomic_write


# ── Limits ────────────────────────────────────────────────────────────

# PyPI's defaults, warehouse 8e4dc6d (2026-09-29), warehouse/config.py:605-622.
PYPI_CREATE_PER_HOUR = 20  # project.create.user
PYPI_CREATE_PER_HOUR_IP = 40  # project.create.ip, never the binding one here
PYPI_CREATE_PER_DAY_ORG = 10  # project.create.organization

HOUR = 3600
DAY = 86400

# Stay this many creations below PyPI's limit. The ledger only knows what this
# machine created; a project made from the web UI or another machine in the
# same hour is invisible to it.
SAFETY_MARGIN = 2

# A wait up to this long happens on its own, with a countdown. Anything longer
# stops and says when to come back, unless the operator passed --wait. Just
# over an hour, because one full window is the longest the per-user limit can
# ever ask for.
AUTO_WAIT_MAX = 65 * 60

LEDGER_ENV = "SPLENT_PYPI_LEDGER"
PER_HOUR_ENV = "SPLENT_PYPI_CREATE_PER_HOUR"
PER_DAY_ORG_ENV = "SPLENT_PYPI_CREATE_PER_DAY_ORG"
ORG_ENV = "SPLENT_PYPI_ORGANIZATION"

LEDGER_FILENAME = "pypi_creations.json"
SCHEMA = 1

_REFUSAL = "too many new projects created"


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    try:
        value = int(raw) if raw else default
    except ValueError:
        return default
    return value if value > 0 else default


def hourly_budget() -> int:
    """Creations allowed per moving hour, after the safety margin."""
    return max(1, _int_env(PER_HOUR_ENV, PYPI_CREATE_PER_HOUR) - SAFETY_MARGIN)


def daily_org_budget() -> int:
    """Creations allowed per moving day inside one organization, after the margin."""
    return max(1, _int_env(PER_DAY_ORG_ENV, PYPI_CREATE_PER_DAY_ORG) - SAFETY_MARGIN)


def organization() -> str | None:
    """The PyPI organization new projects are created in, when there is one."""
    return (os.getenv(ORG_ENV) or "").strip() or None


# ── Ledger ────────────────────────────────────────────────────────────


def ledger_path() -> Path:
    """Where the ledger lives. Same precedence as the credential store."""
    override = os.getenv(LEDGER_ENV)
    if override:
        return Path(override).expanduser()
    workspace = Path(os.getenv("WORKING_DIR") or "/workspace").expanduser()
    if workspace.is_dir():
        return workspace / ".splent" / LEDGER_FILENAME
    return Path.home() / ".splent" / LEDGER_FILENAME


@dataclasses.dataclass
class Ledger:
    """What this machine remembers about recent project creations."""

    creations: list[dict] = dataclasses.field(default_factory=list)
    # Set from a real 429: PyPI said no until then, whatever the ledger thinks.
    blocked_until: float | None = None


def load(now: float | None = None) -> Ledger:
    """Read the ledger, keeping only the last day. Never raises."""
    now = time.time() if now is None else now
    path = ledger_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return Ledger()
    except OSError as e:
        click.secho(f"  warn: cannot read {path} ({e}), assuming empty", fg="yellow")
        return Ledger()
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("not an object")
    except ValueError:
        click.secho(
            f"  warn: {path} is not valid JSON, the new-project ledger starts "
            "over. Creations from the last hour are not counted.",
            fg="yellow",
        )
        return Ledger()

    creations = []
    for entry in data.get("creations") or []:
        if not isinstance(entry, dict):
            continue
        at = entry.get("at")
        if not isinstance(at, (int, float)) or at <= now - DAY or at > now + HOUR:
            continue
        creations.append(
            {
                "at": float(at),
                "project": str(entry.get("project") or ""),
                "org": entry.get("org") or None,
            }
        )
    creations.sort(key=lambda e: e["at"])

    blocked = data.get("blocked_until")
    if not isinstance(blocked, (int, float)) or blocked <= now:
        blocked = None
    return Ledger(creations=creations, blocked_until=blocked)


def _save(ledger: Ledger) -> None:
    payload = {
        "schema": SCHEMA,
        "creations": ledger.creations,
        "blocked_until": ledger.blocked_until,
    }
    atomic_write(ledger_path(), json.dumps(payload, indent=2) + "\n")


@contextlib.contextmanager
def _locked():
    """Serialize read-modify-write between releases running side by side."""
    path = ledger_path()
    try:
        import fcntl

        path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(path.with_name(path.name + ".lock"), "a")
    except (ImportError, OSError):
        yield
        return
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        handle.close()


def record_creation(project: str, *, now: float | None = None) -> None:
    """Remember that *project* was just created on PyPI.

    A ledger that cannot be written is reported, not fatal: the upload already
    succeeded, and failing the release over its bookkeeping would be worse.
    """
    now = time.time() if now is None else now
    try:
        with _locked():
            ledger = load(now)
            ledger.creations.append(
                {"at": now, "project": project, "org": organization()}
            )
            _save(ledger)
    except OSError as e:
        click.secho(
            f"  warn: could not record the creation of {project} in "
            f"{ledger_path()} ({e}). The next release will not count it.",
            fg="yellow",
        )


def record_refusal(wait: float, *, now: float | None = None) -> None:
    """Remember that PyPI refused a creation for the next *wait* seconds."""
    now = time.time() if now is None else now
    try:
        with _locked():
            ledger = load(now)
            until = now + wait
            if ledger.blocked_until is None or until > ledger.blocked_until:
                ledger.blocked_until = until
            _save(ledger)
    except OSError:
        pass


# ── When is the next creation allowed ─────────────────────────────────


@dataclasses.dataclass
class Quota:
    """The answer for one prospective creation."""

    wait: float  # seconds until it is allowed, 0 means now
    used: int  # creations in the last hour, per the ledger
    budget: int  # hourly budget after the margin
    reason: str = ""

    @property
    def allowed(self) -> bool:
        return self.wait <= 0


def _window_wait(times: list[float], budget: int, window: int, now: float) -> float:
    """Seconds until *times* holds fewer than *budget* entries inside *window*.

    Moving window: the creation that has to leave is the one *budget* places
    from the newest, and it leaves exactly *window* seconds after it happened.
    """
    inside = sorted(t for t in times if t > now - window)
    if len(inside) < budget:
        return 0.0
    return max(0.0, inside[len(inside) - budget] + window - now)


def check(now: float | None = None) -> Quota:
    """Whether a NEW project can be created now, and if not, for how long not."""
    now = time.time() if now is None else now
    ledger = load(now)
    budget = hourly_budget()
    times = [e["at"] for e in ledger.creations]
    used = sum(1 for t in times if t > now - HOUR)

    quota = Quota(wait=0.0, used=used, budget=budget)
    hourly = _window_wait(times, budget, HOUR, now)
    if hourly > quota.wait:
        quota.wait = hourly
        quota.reason = (
            f"{used} new projects were created from here in the last hour, and "
            f"SPLENT stops at {budget} (PyPI allows "
            f"{_int_env(PER_HOUR_ENV, PYPI_CREATE_PER_HOUR)} per hour per account)"
        )

    org = organization()
    if org:
        org_times = [e["at"] for e in ledger.creations if e["org"] == org]
        org_budget = daily_org_budget()
        daily = _window_wait(org_times, org_budget, DAY, now)
        if daily > quota.wait:
            quota.wait = daily
            quota.reason = (
                f"{len(org_times)} new projects were created in the PyPI "
                f"organization {org} in the last day, and SPLENT stops at "
                f"{org_budget} (PyPI allows "
                f"{_int_env(PER_DAY_ORG_ENV, PYPI_CREATE_PER_DAY_ORG)} per day)"
            )

    if ledger.blocked_until and ledger.blocked_until - now > quota.wait:
        quota.wait = ledger.blocked_until - now
        quota.reason = "PyPI refused a new project earlier (HTTP 429)"

    quota.wait = float(math.ceil(quota.wait))
    return quota


# ── Reading PyPI's answer ─────────────────────────────────────────────


def is_creation_refusal(output: str | None) -> bool:
    """Whether an upload failed on the project-creation limit specifically."""
    return _REFUSAL in (output or "").lower()


_HEADER_LINE = re.compile(r"(?im)^\s*RateLimit\s*:\s*(.+)$")
_ITEM = re.compile(r'"([^"]+)"\s*((?:;\s*[A-Za-z]+\s*=\s*[^;,\s]+\s*)*)')
_PARAM = re.compile(r"([A-Za-z]+)\s*=\s*([^;,\s]+)")


def parse_ratelimit(value: str | None) -> dict[str, dict[str, int]]:
    """Parse a ``RateLimit`` header value into ``{policy: {"r": .., "t": ..}}``.

    Accepts the warehouse shape, draft-ietf-httpapi-ratelimit-headers-10::

        "project.create.user";r=0;t=1834, "project.create.ip";r=38;t=3599

    Anything unparsable is skipped; an empty dict means no usable header.
    """
    result: dict[str, dict[str, int]] = {}
    for name, params in _ITEM.findall(value or ""):
        fields = {}
        for key, raw in _PARAM.findall(params):
            try:
                fields[key.lower()] = int(raw)
            except ValueError:
                continue
        if fields:
            result[name] = fields
    return result


def header_wait(text: str | None) -> int | None:
    """The wait PyPI announced for project creation, from a header, or ``None``.

    *text* is either the header value or a whole response dump that contains a
    ``RateLimit:`` line. The binding policy is an exhausted one (``r=0``); when
    none reads as exhausted, the longest ``project.create`` reset is used, since
    PyPI refused anyway.
    """
    if not text:
        return None
    match = _HEADER_LINE.search(text)
    value = match.group(1) if match else text
    create = {
        name: fields
        for name, fields in parse_ratelimit(value).items()
        if name.startswith("project.create") and "t" in fields
    }
    if not create:
        return None
    exhausted = [f["t"] for f in create.values() if f.get("r") == 0]
    return max(exhausted or [f["t"] for f in create.values()])


def wait_after_refusal(output: str | None, *, now: float | None = None) -> float:
    """How long to wait after PyPI answered 429 to a creation.

    PyPI's own header when it is there. Otherwise what the ledger says, and
    when the ledger thinks there is room (the creations it cannot see were
    made elsewhere) one full window, the longest the per-user limit can ask.
    """
    announced = header_wait(output)
    if announced is not None:
        return float(max(announced, 1))
    known = check(now).wait
    return known if known > 0 else float(HOUR)


# ── Waiting ───────────────────────────────────────────────────────────


def format_duration(seconds: float) -> str:
    seconds = int(math.ceil(max(0.0, seconds)))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours} h {minutes:02d} min"
    if minutes:
        return f"{minutes} min {secs:02d} s"
    return f"{secs} s"


def format_at(epoch: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(math.ceil(epoch)))


def countdown(seconds: float, *, sleep=None, clock=None) -> None:
    """Wait *seconds* with a visible countdown.

    On a terminal the line is rewritten every second; in a log it is printed
    once a minute, so a CI transcript shows progress without a line per second.
    """
    sleep = sleep or time.sleep
    clock = clock or time.time
    end = clock() + seconds
    tty = sys.stdout.isatty()
    step = 1 if tty else 60
    click.secho(
        f"  pypi     waiting for PyPI's new-project window, until {format_at(end)}",
        fg="yellow",
    )
    while True:
        left = end - clock()
        if left <= 0:
            break
        line = f"  pypi     {format_duration(left)} left"
        if tty:
            click.echo("\r" + line.ljust(40), nl=False)
        else:
            click.echo(line)
        sleep(min(step, left))
    if tty:
        click.echo()
    click.secho("  pypi     window open, continuing", fg="green")


def wait_or_stop(
    package: str,
    wait: float,
    reason: str,
    *,
    force_wait: bool = False,
    advice: str,
    command: str | None = None,
    sleep=None,
    clock=None,
) -> None:
    """Wait *wait* seconds with a countdown, or stop and say when to come back.

    Waits on its own up to :data:`AUTO_WAIT_MAX`, and for any duration with
    ``force_wait``. Stopping exits non zero after *advice* and *command*, which
    the caller words for its own situation.
    """
    if wait <= 0:
        return
    clock = clock or time.time
    at = clock() + wait
    click.echo()
    click.secho(
        f"  pypi     {package} would be a NEW project on PyPI, and {reason}.",
        fg="yellow",
    )
    if force_wait or wait <= AUTO_WAIT_MAX:
        try:
            countdown(wait, sleep=sleep, clock=clock)
        except KeyboardInterrupt:
            click.echo()
            click.secho(
                f"  Interrupted. New projects are allowed again at {format_at(at)}.",
                fg="yellow",
            )
            click.secho(f"  {advice}", fg="yellow")
            if command:
                click.echo(f"    {command}")
            raise SystemExit(1)
        return

    click.secho(
        f"  error: PyPI would refuse creating {package} now (HTTP 429, too many "
        "new projects).",
        fg="red",
        bold=True,
    )
    click.secho(
        f"  New projects are allowed again at {format_at(at)}, in "
        f"{format_duration(wait)}.",
        fg="yellow",
    )
    click.secho(f"  {advice}", fg="yellow")
    if command:
        click.echo(f"    {command}")
    click.secho(
        "  Retrying earlier only earns another refusal. Pass --wait to wait here "
        "instead.",
        fg="bright_black",
    )
    click.echo()
    raise SystemExit(1)


def ensure_can_create(
    package: str,
    *,
    force_wait: bool = False,
    advice: str,
    command: str | None = None,
    sleep=None,
    clock=None,
) -> float:
    """Block until creating *package* fits the budget, or stop. Returns seconds waited."""
    clock = clock or time.time
    quota = check(clock())
    if quota.allowed:
        click.echo(
            f"  pypi     {package} is a new project, {quota.used} of "
            f"{quota.budget} creations used this hour (ledger {ledger_path()})"
        )
        return 0.0
    wait_or_stop(
        package,
        quota.wait,
        quota.reason,
        force_wait=force_wait,
        advice=advice,
        command=command,
        sleep=sleep,
        clock=clock,
    )
    return quota.wait
