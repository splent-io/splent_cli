"""Keep a product's forge workflows in step with its features.

The test job of ``.forgejo/workflows/splent-validate.yml`` runs the servers
the product's features declare (see :mod:`splent_cli.utils.ci_services`), so
the workflow product:create writes, for a product with no features yet, is
out of date as soon as features come in. Every command that changes the
selection or the pins is wrapped in :func:`keeps_ci_workflows`. Once it
succeeds, the files of the ``ci`` group are written again exactly as
``product:sync-template --ci`` would write them, with one line saying so.

Only a file whose rendering the command changed is written, so a dry run
or a feature without servers writes nothing, and only a file SPLENT wrote
and nobody edited since. Its first line carries the sha256 of the rest of
it (:func:`~splent_cli.utils.template_drift.stamp_generated`). A file
without that line (an older CLI wrote it) or with one that no longer
matches (it was edited) is left as it is, with a warning. A pinned feature
that is not in the workspace yet means the workflow cannot be computed.
Nothing is written then, and one line says what brings it in
(product:resolve, or feature:install --editable for an editable feature),
which writes the workflow once the features are there.

The deploy artifacts the workflow checks are kept in step the same way,
once the workflows are (:mod:`splent_cli.utils.deploy_freshness`).

A command another one runs keeps the workflows in step itself, and every
line is said once. In the same process (product:derive runs
product:resolve) the files written or warned about are remembered for the
run of the outermost command, so the outer one does not say it again. In
another process (feature:install runs feature:add and feature:attach with
their output captured) the inner command writes without a word, and the
outer one, which finds the file written under it, says so.

Nothing here ever fails the command it follows.
"""

from __future__ import annotations

import dataclasses
import functools
import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path

import click
from splent_cli.utils import project_toml

#: The pid of the process whose outermost wrapped command says what
#: happened to the workflows, for the commands it runs in other processes.
REPORTER_ENV = "SPLENT_CI_WORKFLOWS_REPORTER"

#: (file, rendering) pairs already written or warned about during the run
#: of the outermost wrapped command in this process, None outside of one.
_said: set[tuple[str, str]] | None = None


@dataclass(frozen=True)
class Expected:
    """What product:sync-template --ci would write, by path in the product."""

    files: dict[str, str] = field(default_factory=dict)
    #: The features that are not in the workspace, when they are the only
    #: reason the workflow cannot be computed.
    unresolved: tuple[str, ...] = ()
    #: The namespace/name of the editable ones among them.
    unresolved_editable: tuple[str, ...] = ()
    #: What product:sync-template --ci prints about the test job, such as
    #: why it is left out and how to put it back.
    messages: tuple[str, ...] = ()
    #: The files as they were on disk when :func:`snapshot` was taken.
    texts: dict[str, str | None] = field(default_factory=dict)


def _workspace() -> Path | None:
    """The workspace, found without printing anything."""
    from splent_cli.services import context

    return context.workspace_in_reach()


def _product() -> str | None:
    from splent_cli.services import context

    product = (context.active_app() or "").strip()
    if not product or "/" in product or "\\" in product or product in (".", ".."):
        return None
    return product


def expected_ci_files(product: str) -> Expected:
    """The ``ci`` group as product:sync-template --ci renders it now.

    Raises when the product's pyproject.toml cannot be read: product_ctx
    would then render the workflows of a product without features.
    """

    from splent_cli.utils.template_drift import (
        PRODUCT_GROUPS,
        product_ctx,
        render_template,
        resolve_product_rel,
    )

    workspace = _workspace() or Path(os.getenv("WORKING_DIR", "/workspace"))
    with open(workspace / product / "pyproject.toml", "rb") as f:
        project_toml.load(f)
    ctx = product_ctx(product)
    return Expected(
        files={
            resolve_product_rel(rel, product): render_template(tpl, ctx)
            for rel, tpl in PRODUCT_GROUPS["ci"].items()
        },
        unresolved=tuple(ctx.get("ci_unresolved") or ()),
        unresolved_editable=tuple(ctx.get("ci_unresolved_editable") or ()),
        messages=tuple(ctx.get("ci_messages") or ()),
    )


def _present(product_path: Path) -> dict[str, Path]:
    from splent_cli.utils.template_drift import PRODUCT_GROUPS, resolve_product_rel

    found = {}
    for rel_tpl in PRODUCT_GROUPS["ci"]:
        rel = resolve_product_rel(rel_tpl, product_path.name)
        if (product_path / rel).is_file():
            found[rel] = product_path / rel
    return found


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _key(path: Path, rendering: str) -> tuple[str, str]:
    return str(path), hashlib.sha256(rendering.encode("utf-8")).hexdigest()


def snapshot(product: str | None = None) -> Expected | None:
    """What the workflows would be before a command changes the features,
    and what they hold, None when the product has none of them (nothing to
    keep in step)."""
    workspace = _workspace()
    product = product or _product()
    if workspace is None or product is None:
        return None
    present = _present(workspace / product)
    if not present:
        return None
    return dataclasses.replace(
        expected_ci_files(product),
        texts={rel: _read(path) for rel, path in present.items()},
    )


def _waiting_line(after: Expected) -> str:
    """What brings in the features the workflow waits for."""
    from splent_cli.utils.ci_services import (
        joined,
        resolve_hint,
        unresolved_label,
    )
    from splent_cli.utils.template_drift import VALIDATE_WORKFLOW

    cloned = {ref.rsplit("/", 1)[-1]: ref for ref in after.unresolved_editable}
    pinned = [name for name in after.unresolved if name not in cloned]
    clauses = []
    if pinned:
        clauses.append(f"{resolve_hint()} fetches {unresolved_label(pinned)}")
    clauses += [
        f"splent feature:install {ref} --editable clones {name} at the workspace root"
        for name, ref in cloned.items()
    ]
    return f"  {VALIDATE_WORKFLOW} is updated once {joined(clauses)}."


def keep_in_step(
    product: str | None = None, before: Expected | None = None, *, report: bool = True
) -> None:
    """Write the ``ci`` group again where it is SPLENT's own, untouched file.

    ``before`` is :func:`snapshot` from before the command. Only a file
    whose rendering the command changed is written, or warned about when
    it cannot be: a command that changes nothing there (a dry run, a
    feature without servers) writes nothing, even when the templates of a
    newer CLI would render the file differently. That is
    product:sync-template's job.

    A file that already holds the new rendering, and did not when
    ``before`` was taken, was written by a command this one ran in another
    process, and is reported as written. With ``report`` False the files
    are written without a word, for the command that ran this one.
    """
    from splent_cli.utils.io_utils import atomic_write
    from splent_cli.utils.template_drift import VALIDATE_WORKFLOW, generated_untouched

    workspace = _workspace()
    product = product or _product()
    if workspace is None or product is None or before is None:
        return
    product_path = workspace / product
    present = _present(product_path)
    if not present:
        return

    after = expected_ci_files(product)
    said = _said if _said is not None else set()
    # The files whose rendering the command changed, the only ones it may
    # write or warn about, less what was already said about them.
    moved = [
        rel
        for rel in sorted(present)
        if before.files.get(rel) != after.files.get(rel)
        and after.files.get(rel) is not None
        and _key(present[rel], after.files[rel]) not in said
    ]

    to_write: dict[str, str] = {}
    written_under: list[str] = []
    kept: list[tuple[str, bool | None]] = []
    for rel in moved:
        text = _read(present[rel])
        if text is None:
            continue
        expected = after.files[rel]
        if text == expected:
            if before.texts.get(rel, text) != text:
                written_under.append(rel)
            continue
        state = generated_untouched(text)
        if state:
            to_write[rel] = expected
        else:
            kept.append((rel, state))

    if after.unresolved:
        if VALIDATE_WORKFLOW in to_write or VALIDATE_WORKFLOW in written_under:
            said.add(_key(present[VALIDATE_WORKFLOW], after.files[VALIDATE_WORKFLOW]))
            if report:
                click.secho(_waiting_line(after), fg="yellow")
        return

    for rel, expected in to_write.items():
        atomic_write(present[rel], expected)
    written = [rel for rel in moved if rel in to_write or rel in written_under]
    for rel in written + [rel for rel, _ in kept]:
        said.add(_key(present[rel], after.files[rel]))
    if not report:
        return

    if written:
        click.secho(
            f"  Updated {' and '.join(written)} for the product's features.",
            fg="cyan",
        )
        # Why the test job is left out, runs without a server, or with a
        # CLI that skips the product's own tests, as product:sync-template
        # --ci says it.
        if VALIDATE_WORKFLOW in written:
            for line in after.messages:
                click.secho(f"  {line}", fg="yellow")

    for rel, state in kept:
        if state is False:
            click.secho(
                f"  {rel} was edited by hand, so it is left as it is. "
                f"splent product:drift {product} -v shows what SPLENT would write.",
                fg="yellow",
            )
        else:
            click.secho(
                f"  {rel} was written by an older CLI or by hand, so it is left "
                f"as it is. splent product:sync-template {product} --ci "
                "rewrites it.",
                fg="yellow",
            )


def keeps_ci_workflows(fn):
    """Decorator for a command that changes the product's features or pins:
    once it succeeds, :func:`keep_in_step` brings the workflows along.

    It goes directly above the function, under the click decorators. A
    command another one invokes in the same process (product:derive runs
    product:resolve) keeps them in step itself, and the outer one then
    finds nothing left to say. One run in another process
    (feature:install runs feature:add) writes without a word, and the
    outer one says what it finds written: :data:`REPORTER_ENV` tells the
    inner one, through the environment it inherits.
    """

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        global _said
        me = str(os.getpid())
        reporter = os.environ.get(REPORTER_ENV)
        report = not reporter or reporter == me
        outermost = _said is None
        if outermost:
            _said = set()
        if not reporter:
            os.environ[REPORTER_ENV] = me
        try:
            return _run(fn, args, kwargs, report)
        finally:
            if not reporter:
                os.environ.pop(REPORTER_ENV, None)
            if outermost:
                _said = None

    return wrapper


def _run(fn, args, kwargs, report: bool):
    product = _product()
    try:
        before = snapshot(product)
    except Exception:
        before = None
    try:
        result = fn(*args, **kwargs)
    except SystemExit as exc:
        if exc.code not in (None, 0):
            raise
        _keep_quietly(product, before, report)
        raise
    _keep_quietly(product, before, report)
    return result


def _keep_quietly(product: str | None, before: Expected | None, report: bool) -> None:
    if product is None or product != _product():
        # The command changed the active product: the snapshot is of
        # another one.
        before = None
    try:
        keep_in_step(_product(), before, report=report)
    except Exception as exc:  # never the reason a command fails
        if os.getenv("SPLENT_DEBUG"):
            click.secho(
                f"  ⚠ The forge workflows were not checked ({exc}).", fg="yellow"
            )
    # The deploy artifacts the workflow checks are generated from the same
    # pins (splent_cli.utils.deploy_freshness).
    workspace, current = _workspace(), _product()
    if workspace is None or current is None:
        return
    try:
        from splent_cli.utils import deploy_freshness

        deploy_freshness.keep_in_step(str(workspace), current, report=report)
    except Exception as exc:  # never the reason a command fails
        if os.getenv("SPLENT_DEBUG"):
            click.secho(
                f"  ⚠ The deploy artifacts were not checked ({exc}).", fg="yellow"
            )
