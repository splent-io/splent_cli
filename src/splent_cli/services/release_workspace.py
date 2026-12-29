"""Releasing what HEAD holds while the checkout is in development mode.

A product under development lists its features without a version in
pyproject.toml, uncommitted, so the app mounts their working copies. HEAD keeps
them pinned. Such a checkout cannot release as it is, and it should not have to
change either: a release is what is committed.

So product:release and release:resume run from a temporary workspace of their
own, a worktree of HEAD next to the cache and the product line's model, and the
checkout moves forward afterwards with its pyproject.toml as it was, bar what
the release changed in it.
"""

from __future__ import annotations

import glob
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib

import click

from splent_cli.utils import workspace_entities
from splent_cli.utils.feature_utils import (
    FEATURE_LIST_KEYS,
    load_product_pyproject,
    read_feature_list,
)
from splent_cli.utils.git import git
from splent_cli.utils import project_toml
from splent_cli.utils.cache_utils import cache_dir

PYPROJECT = "pyproject.toml"


def editable_features(data: dict) -> list[tuple[str, str]]:
    """``(list, entry)`` of every feature of a pyproject with no version pinned.

    Every list counts. A release runs whatever features, features_dev and
    features_prod declare.
    """
    return [
        (key, entry)
        for key in FEATURE_LIST_KEYS
        for entry in read_feature_list(data, key)
        if "@" not in entry
    ]


def in_development_mode(product_path: str) -> bool:
    """Whether the checkout has editable features and HEAD has none."""
    if not editable_features(load_product_pyproject(product_path)):
        return False
    head = git(product_path, "show", f"HEAD:{PYPROJECT}")
    if head.returncode != 0:
        return False
    try:
        return not editable_features(project_toml.loads(head.stdout, product_path))
    except tomllib.TOMLDecodeError:
        return False


def _only_in_checkout(work: dict, head: dict, path: str = "") -> list[str]:
    """What the checkout's pyproject.toml says that HEAD does not, pins aside."""
    found = []
    for key, value in work.items():
        where = f"{path}.{key}" if path else key
        if path == "tool.splent" and key in FEATURE_LIST_KEYS:
            continue
        if key not in head:
            found.append(where)
        elif isinstance(value, dict) and isinstance(head[key], dict):
            found.extend(_only_in_checkout(value, head[key], where))
        elif value != head[key]:
            found.append(where)
    return found


def settings_left_out(product_path: str) -> list[str]:
    """The settings of the checkout's pyproject.toml this release will not carry.

    The feature lists are what development mode changes on purpose. Anything
    else there holds in development and not in production, without a word:
    that is how a product kept serving a page its pyproject.toml turned off.
    """
    head = git(product_path, "show", f"HEAD:{PYPROJECT}")
    try:
        return _only_in_checkout(
            load_product_pyproject(product_path),
            project_toml.loads(head.stdout, product_path),
        )
    except tomllib.TOMLDecodeError:
        return []


def _splent(args: list[str], env: dict) -> int:
    """Run the CLI in the temporary workspace, in this terminal."""
    return subprocess.run(
        [sys.executable, "-m", "splent_cli", *args], env=env
    ).returncode


def _merged_pyproject(path: str, ours: str, base: str, theirs: str) -> str | None:
    """Three-way merge of the checkout's pyproject.toml, None on a conflict."""
    with tempfile.TemporaryDirectory(prefix="splent_pyproject_") as tmp:
        names = []
        for name, content in (("ours", ours), ("base", base), ("theirs", theirs)):
            names.append(os.path.join(tmp, name))
            with open(names[-1], "w", encoding="utf-8") as f:
                f.write(content)
        merged = git(path, "merge-file", "-p", *names)
    return merged.stdout if merged.returncode == 0 else None


def _bring_checkout_forward(product_path: str, start: str, end: str) -> None:
    """Move the checkout to *end*, its development pyproject.toml kept.

    Says so when it cannot, and leaves the checkout exactly as it found it.
    """
    hint = f"Your checkout stays where it was. When it can, run git merge --ff-only {end[:12]}."
    if git(product_path, "rev-parse", "HEAD").stdout.strip() != start:
        click.secho(f"  checkout HEAD moved during the release. {hint}", fg="yellow")
        return
    pyproject = os.path.join(product_path, PYPROJECT)
    with open(pyproject, encoding="utf-8") as f:
        ours = f.read()
    merged = _merged_pyproject(
        product_path,
        ours,
        git(product_path, "show", f"{start}:{PYPROJECT}").stdout,
        git(product_path, "show", f"{end}:{PYPROJECT}").stdout,
    )
    if merged is None:
        click.secho(
            f"  checkout your {PYPROJECT} and the release's do not merge. {hint}",
            fg="yellow",
        )
        return

    result = merged
    moved = False
    try:
        git(product_path, "checkout", "--", PYPROJECT)
        forward = git(product_path, "merge", "--ff-only", "--quiet", end)
        moved = forward.returncode == 0
        if not moved:
            result = ours
            click.secho(
                f"  checkout {forward.stderr.strip()}\n  checkout {hint}", fg="yellow"
            )
    except OSError as e:
        result = ours
        click.secho(f"  checkout {e}. {hint}", fg="yellow")
    finally:
        with open(pyproject, "w", encoding="utf-8") as f:
            f.write(result)
    if moved:
        click.echo(f"  checkout now at {end[:12]}, your {PYPROJECT} is kept")


def run_from_head(
    product: str, product_path: str, workspace: str, argv: list[str]
) -> int:
    """Run this command in a temporary workspace holding HEAD. Its exit code.

    The checkout ends where a release run in it would have, commit included
    when the command stopped halfway, so release:resume can go on from it.
    """
    start = git(product_path, "rev-parse", "HEAD").stdout.strip()
    click.secho(
        f"  checkout {product} has editable features, so this works from what HEAD "
        f"holds ({start[:12]}).",
        fg="cyan",
    )
    # product:test runs in the product's running containers, which hold the
    # checkout and its editable features, not HEAD's pins.
    click.secho(
        "  checks   the tests run in your development containers, on the editable "
        "features; CI runs them on HEAD's pins.",
        fg="cyan",
    )
    status = git(product_path, "status", "--porcelain").stdout.splitlines()
    left_out = [line[3:] for line in status if line[3:] != PYPROJECT]
    if left_out:
        click.secho(
            "  checkout uncommitted, so left out: "
            + ", ".join(left_out[:5])
            + (" ..." if len(left_out) > 5 else ""),
            fg="yellow",
        )

    settings = settings_left_out(product_path)
    if settings:
        click.secho(
            f"  WARNING  your {PYPROJECT} has settings HEAD does not, so this version "
            "goes without them. Commit them if production needs them:",
            fg="yellow",
            bold=True,
        )
        for setting in settings:
            click.secho(f"           {setting}", fg="yellow")

    temporary = tempfile.mkdtemp(prefix="splent_release_")
    worktree = os.path.join(temporary, product)
    try:
        cache = str(cache_dir(workspace))
        lines = {
            *glob.glob(os.path.join(workspace, "splent_spl_*")),
            *(str(line.path) for line in workspace_entities.scan(workspace).spls),
        }
        for path in [cache, *sorted(lines)]:
            if os.path.exists(path):
                os.symlink(path, os.path.join(temporary, os.path.basename(path)))
        added = git(product_path, "worktree", "add", "--detach", worktree, start)
        if added.returncode != 0:
            click.secho(f"  error: {added.stderr.strip()}", fg="red")
            return 1

        env = {**os.environ, "WORKING_DIR": temporary, "SPLENT_APP": product}
        code = _splent(["product:resolve", "--prod", "--strict"], env)
        if code != 0:
            return code
        code = _splent(argv, env)

        end = git(worktree, "rev-parse", "HEAD").stdout.strip()
        if end and end != start:
            _bring_checkout_forward(product_path, start, end)
        return code
    finally:
        git(product_path, "worktree", "remove", "--force", worktree)
        git(product_path, "worktree", "prune")
        shutil.rmtree(temporary, ignore_errors=True)
