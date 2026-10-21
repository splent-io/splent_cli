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

Nothing here ever fails the command it follows.
"""

from __future__ import annotations

import functools
import os
from dataclasses import dataclass, field
from pathlib import Path

import click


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


def _workspace() -> Path | None:
    """The workspace, found without printing anything."""
    from splent_cli.services import context

    return context.workspace_in_reach()


def _product() -> str | None:
    product = os.getenv("SPLENT_APP", "").strip()
    if not product or "/" in product or "\\" in product or product in (".", ".."):
        return None
    return product


def expected_ci_files(product: str) -> Expected:
    """The ``ci`` group as product:sync-template --ci renders it now.

    Raises when the product's pyproject.toml cannot be read: product_ctx
    would then render the workflows of a product without features.
    """
    import tomllib

    from splent_cli.utils.template_drift import (
        PRODUCT_GROUPS,
        product_ctx,
        render_template,
        resolve_product_rel,
    )

    workspace = _workspace() or Path(os.getenv("WORKING_DIR", "/workspace"))
    with open(workspace / product / "pyproject.toml", "rb") as f:
        tomllib.load(f)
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


def snapshot(product: str | None = None) -> Expected | None:
    """What the workflows would be before a command changes the features,
    None when the product has none of them (nothing to keep in step)."""
    workspace = _workspace()
    product = product or _product()
    if workspace is None or product is None:
        return None
    if not _present(workspace / product):
        return None
    return expected_ci_files(product)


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


def keep_in_step(product: str | None = None, before: Expected | None = None) -> None:
    """Write the ``ci`` group again where it is SPLENT's own, untouched file.

    ``before`` is :func:`snapshot` from before the command. Only a file
    whose rendering the command changed is written, or warned about when
    it cannot be: a command that changes nothing there (a dry run, a
    feature without servers) writes nothing, even when the templates of a
    newer CLI would render the file differently. That is
    product:sync-template's job.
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
    # The files whose rendering the command changed, the only ones it may
    # write or warn about.
    moved = {rel for rel in present if before.files.get(rel) != after.files.get(rel)}

    untouched: dict[str, str] = {}
    kept: list[tuple[str, bool | None]] = []
    for rel in sorted(moved):
        try:
            text = present[rel].read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        state = generated_untouched(text)
        if state:
            untouched[rel] = text
        elif text != after.files.get(rel):
            kept.append((rel, state))

    if after.unresolved:
        if VALIDATE_WORKFLOW in untouched:
            click.secho(_waiting_line(after), fg="yellow")
        return

    written = []
    for rel, text in untouched.items():
        expected = after.files.get(rel)
        if expected is not None and text != expected:
            atomic_write(present[rel], expected)
            written.append(rel)
    if written:
        click.secho(
            f"  Updated {' and '.join(written)} for the product's features.",
            fg="cyan",
        )
        # Why the test job is left out, or runs without a server, as
        # product:sync-template --ci says it.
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
    command another one invokes (product:derive runs product:resolve) keeps
    them in step itself, and the outer one then finds nothing to do.
    """

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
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
            _keep_quietly(product, before)
            raise
        _keep_quietly(product, before)
        return result

    return wrapper


def _keep_quietly(product: str | None, before: Expected | None) -> None:
    if product is None or product != _product():
        # The command changed the active product: the snapshot is of
        # another one.
        before = None
    try:
        keep_in_step(_product(), before)
    except Exception as exc:  # never the reason a command fails
        if os.getenv("SPLENT_DEBUG"):
            click.secho(
                f"  ⚠ The forge workflows were not checked ({exc}).", fg="yellow"
            )
