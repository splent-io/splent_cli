"""
splent doctor — Run all diagnostic checks on the workspace.

Organized in sections: environment, product, services, and credentials.
"""

import io
import os
import sys
import threading

import click

from splent_cli.commands.check.check_env import check_env
from splent_cli.commands.check.check_pyproject import check_pyproject
from splent_cli.commands.check.check_features import check_features
from splent_cli.commands.check.check_docker import check_docker
from splent_cli.commands.check.check_github import check_forge
from splent_cli.commands.check.check_pypi import check_pypi
from splent_cli.commands.check.check_infra import check_infra
from splent_cli.commands.check.check_product import check_product
from splent_cli.commands.feature.feature_status import feature_status
from splent_cli.commands.database.db_status import db_status
from splent_cli.commands.product.product_containers import product_docker
from splent_cli.services import context


SECTIONS = [
    (
        "Environment",
        [
            ("check:env", check_env, False, False),
            ("check:pyproject", check_pyproject, False, False),
            ("check:docker", check_docker, False, False),
            ("check:infra", check_infra, False, False),
        ],
    ),
    (
        "Product",
        [
            ("check:product", check_product, False, False),
            ("check:features", check_features, False, False),
            ("feature:status", feature_status, False, False),
        ],
    ),
    (
        "Services",
        [
            ("product:containers", product_docker, False, False),
            ("db:status", db_status, True, False),
        ],
    ),
    (
        "Credentials",
        [
            ("check:forge", check_forge, False, True),
            ("check:pypi", check_pypi, False, True),
        ],
    ),
]


def _check_workspace_precondition():
    """Warn once if WORKING_DIR / SPLENT_APP are missing or point nowhere.

    These env vars are the root that almost every section resolves paths from,
    so when they are wrong the downstream checks fail in confusing ways. We only
    warn (doctor is a diagnostic, not a gate) and give a concrete fix hint.
    """
    problems = []

    wd = os.getenv("WORKING_DIR")
    workspace = wd or os.getcwd()
    if not wd:
        problems.append(
            "WORKING_DIR is not set (falling back to the current directory)"
        )
    elif not os.path.isdir(wd):
        problems.append(f"WORKING_DIR points to a missing directory: {wd}")

    app = context.active_app(workspace)
    if not app:
        problems.append("SPLENT_APP is not set")
    elif not os.path.isdir(os.path.join(workspace, app)):
        problems.append(
            f"SPLENT_APP = {app} but {os.path.join(workspace, app)} does not exist"
        )

    if not problems:
        return

    click.secho("  Workspace not fully configured:", fg="yellow", bold=True)
    for p in problems:
        click.echo(click.style("    • ", fg="yellow") + p)
    click.echo(
        click.style("    → ", fg="yellow")
        + "Set WORKING_DIR to your workspace and SPLENT_APP to your product "
        + "directory (usually via the workspace .env). Most checks below will "
        + "fail until these are correct."
    )
    click.echo()


def _run(cmd, name, requires_db, parent) -> bool:
    """Run one check and say whether it passed. What goes wrong is printed
    under the check's name, as the check would print it."""
    try:
        ctx = click.Context(cmd, info_name=name, parent=parent)
        if requires_db:
            from splent_cli.utils.dynamic_imports import get_app

            app = get_app()
            with app.app_context():
                ctx.invoke(cmd)
        else:
            ctx.invoke(cmd)
        return True
    except SystemExit as e:
        return not (e.code and e.code != 0)
    except click.ClickException as e:
        # A deliberate, user-facing failure (bad TOML, missing tool):
        # the check already says what is wrong.
        click.secho(f"  {e.format_message()}", fg="red")
        return False
    except click.Abort:
        # A prompt with nobody to answer it (no TTY, stdin at EOF).
        click.secho("  aborted (no input)", fg="red")
        return False
    except Exception as e:
        click.secho(f"  Unexpected error: {str(e) or type(e).__name__}", fg="red")
        return False


class _PerThreadStream:
    """Stands in for sys.stdout or sys.stderr while doctor runs. A thread
    running a check ahead of its turn writes to its own buffer, and every
    other thread to the stream this one replaced."""

    def __init__(self, stream):
        self._stream = stream
        self._buffers: dict[int, io.StringIO] = {}

    def claim(self) -> io.StringIO:
        buffer = self._buffers[threading.get_ident()] = io.StringIO()
        return buffer

    def _target(self):
        return self._buffers.get(threading.get_ident(), self._stream)

    def write(self, text):
        return self._target().write(text)

    def flush(self):
        return self._target().flush()

    def isatty(self):
        return self._stream.isatty()

    def __getattr__(self, name):
        return getattr(self._stream, name)


class _Output:
    """Where checks run ahead write, for as long as doctor runs."""

    def __init__(self):
        self._replaced = None

    def install(self) -> None:
        if self._replaced is None:
            self._replaced = (sys.stdout, sys.stderr)
            sys.stdout = _PerThreadStream(sys.stdout)
            sys.stderr = _PerThreadStream(sys.stderr)

    def claim(self) -> tuple[io.StringIO, io.StringIO]:
        return sys.stdout.claim(), sys.stderr.claim()

    def release(self) -> None:
        if self._replaced is not None:
            sys.stdout, sys.stderr = self._replaced
            self._replaced = None


_OUTPUT = _Output()


def _start_network_checks() -> dict:
    """Start the checks that only wait on the network, so they wait while
    the others run. Each prints nothing until its turn comes."""
    from splent_cli.utils import background

    checks = [
        (name, cmd)
        for _, section in SECTIONS
        for name, cmd, requires_db, network_only in section
        if network_only and not requires_db
    ]
    if not checks:
        return {}
    _OUTPUT.install()
    parent = click.get_current_context()

    def ahead(cmd, name):
        out, err = _OUTPUT.claim()
        return _run(cmd, name, False, parent), out, err

    return {name: background.start(ahead, cmd, name) for name, cmd in checks}


def _take(future) -> bool:
    """Print what a check run ahead printed, and say whether it passed."""
    ok, out, err = future.result()
    sys.stdout.write(out.getvalue())
    sys.stderr.write(err.getvalue())
    return ok


@click.command("doctor", short_help="Run all diagnostic checks and report a summary.")
@click.option("--fast", is_flag=True, help="Skip slow checks (network, database).")
def doctor(fast):
    """
    Run all diagnostic checks on the workspace and report a summary.

    \b
    Sections:
      Environment   — Python, env vars, pyproject, Docker, infrastructure
      Product       — product health, feature cache/symlinks, feature status
      Services      — containers, database migrations
      Credentials   — git forge and PyPI tokens (skipped with --fast)

    \b
    Use --fast to skip network checks (git forge, PyPI) and database checks.

    \b
    For full product validation (UVL + contracts + imports), run:
      splent product:validate
    """
    click.echo(click.style("\n  SPLENT Doctor\n", fg="cyan", bold=True))

    # Precondition: a misconfigured WORKING_DIR / SPLENT_APP makes nearly every
    # section fail opaquely (each one resolves paths off these env vars). Surface
    # the root cause ONCE here with an actionable hint, then keep going so the
    # individual checks (e.g. check:env) can still report their own detail.
    _check_workspace_precondition()

    passed = 0
    failed = 0
    skipped = 0

    try:
        ahead = {} if fast else _start_network_checks()
        for section_name, checks in SECTIONS:
            click.echo(click.style(f"  ── {section_name} ──", fg="cyan", bold=True))
            click.echo()

            for name, cmd, requires_db, network_only in checks:
                if fast and (network_only or requires_db):
                    click.echo(
                        click.style(f"  {name}", fg="bright_black")
                        + click.style("  (skipped)", fg="bright_black")
                    )
                    skipped += 1
                    click.echo()
                    continue

                click.echo(click.style(f"  {name}", bold=True))
                if name in ahead:
                    ok = _take(ahead[name])
                else:
                    ok = _run(cmd, name, requires_db, click.get_current_context())
                if ok:
                    passed += 1
                else:
                    failed += 1
                click.echo()
    finally:
        _OUTPUT.release()

    # Summary
    click.echo(click.style("  ── Summary ──", fg="cyan", bold=True))
    click.echo(f"  Passed: {passed}")
    if skipped:
        click.echo(f"  Skipped: {skipped}")
    if failed:
        click.echo(f"  Failed: {failed}")
        click.echo()
        click.secho("  Some checks failed. Review the output above.", fg="red")
        raise SystemExit(1)
    else:
        click.echo()
        click.secho("  All checks passed.", fg="green")

    click.echo()


cli_command = doctor
