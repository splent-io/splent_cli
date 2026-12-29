"""
feature:clean, Detect and remove scaffold stubs from a feature.

Analyzes source files to detect which archetype the feature really is,
then removes what feature:create wrote and nobody filled in: empty stubs,
untouched scaffold files the archetype does not use, and empty directories.
A file with real code, a module another module of the package imports, and
anything feature:create never writes are always kept.
"""

import ast
import os
import re
import shutil
from pathlib import Path

import click

from splent_cli.utils.feature_package import package_dir
from splent_cli.services import context
from splent_cli.utils.archetype import (  # noqa: F401  (re-exported for callers)
    ARCHETYPES,
    ARCHETYPE_LABELS,
    ROUTE_PATTERN,
    detect_archetype as _detect_archetype,
    has_model_bound_init,
    has_module_code,
    has_real_functions,
    seeders_are_stub,
)
from splent_cli.utils.feature_utils import local_ref, normalize_namespace
from splent_cli.utils.refs import unpinned


DEFAULT_NAMESPACE = os.getenv("SPLENT_DEFAULT_NAMESPACE", "splent_io")

# Files that are ALWAYS kept regardless of archetype
PROTECTED = {"__init__.py"}

# Directories to always ignore
IGNORED = {"__pycache__", ".git", ".egg-info"}

# Directories whose contents are the developer's (or a translator's) work.
CONTENT_DIRS = ("templates", "assets", "translations")

TEST_DIRS = ("unit", "integration", "functional", "e2e", "load")


# ── Feature resolution ───────────────────────────────────────────────


def _resolve_feature(feature_ref, workspace):
    feature_ref = local_ref(feature_ref, note=True)
    if "/" in feature_ref:
        ns_raw, rest = feature_ref.split("/", 1)
        ns = normalize_namespace(ns_raw)
    else:
        ns = DEFAULT_NAMESPACE
        rest = feature_ref

    name = unpinned(rest)
    path = os.path.join(workspace, name)
    if os.path.isdir(path):
        return path, ns, name

    click.secho(f"  Feature not found: {path}", fg="red")
    raise SystemExit(1)


def _get_src_dir(feature_path, ns, feature_name):
    return str(package_dir(feature_path, feature_name, ns))


# ── What feature:create writes ───────────────────────────────────────


def _scaffold_names():
    """Top-level entries of the package that feature:create can write.

    Taken from feature:create's own file map (every feature type, with
    --js), so a module or directory the scaffold never writes is never a
    candidate.
    """
    from splent_cli.commands.feature.feature_create import (
        FEATURE_TYPES,
        _build_file_map,
    )

    names = set()
    for feature_type in FEATURE_TYPES:
        for rel in _build_file_map(feature_type, "x", js=True)[0]:
            names.add(rel.split("/", 1)[0])
    return names


def _equals_scaffold(path):
    """True when the file is exactly what feature:create wrote at that path."""
    from splent_cli.commands.feature.feature_refine import _scaffold_renderings

    text = _read(path)
    if text is None:
        return False
    return text.strip() in _scaffold_renderings(path)


# ── Stub detection ───────────────────────────────────────────────────


def _read(path):
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read()


_REGEX_CHECKS = {
    "models.py": r"db\.Column",
    "hooks.py": r"register_template_hook\s*\(",
    "signals.py": r"(?:define_signal|connect_signal)\s*\(",
    "forms.py": r"Field\s*\(",
    "commands.py": r"@click\.command\s*\(",
    "config.py": r"os\.(?:getenv|environ)",
}


def _is_stub_file(filepath, filename):
    """Check if a Python source file is a scaffold stub with no real content.

    Methods and seeders are read with the parser (shared with archetype
    detection), so annotated or multi-line signatures are seen. Any other
    module is real when it matches its scaffold idiom or has code beyond
    docstrings, imports and empty placeholders (has_module_code). Apart from
    models.py and routes.py, which decide the archetype, a file that is
    exactly what feature:create wrote counts as a stub too.
    """
    text = _read(filepath)
    if text is None:
        return True

    if filename == "routes.py":
        # A context processor or before_request hook is code too, even
        # though it declares no route.
        return not (ROUTE_PATTERN.search(text) or has_module_code(text))
    if filename == "services.py":
        real = has_real_functions(text)
    elif filename == "repositories.py":
        real = has_real_functions(text) or has_model_bound_init(text)
    elif filename == "seeders.py":
        real = not seeders_are_stub(text)
    elif filename in _REGEX_CHECKS:
        # The regexes only know the scaffold's own idioms. The framework
        # imports hooks.py and signals.py by itself, so no import keeps them
        # either: replace_template_hook(...), a blinker .connect(...), a
        # config without os.getenv or a @click.group must still count.
        real = bool(
            re.search(_REGEX_CHECKS[filename], text, re.MULTILINE)
        ) or has_module_code(text)
    else:
        return False

    if not real:
        return True
    if filename == "models.py":
        return False
    return _equals_scaffold(filepath)


def _is_stub_dir(dirpath, dirname):
    """Check if a directory is empty or contains only scaffold files."""
    if not os.path.isdir(dirpath):
        return True

    if dirname == "versions":
        # migrations/versions/ — only .gitkeep = stub
        files = [f for f in os.listdir(dirpath) if f.endswith(".py")]
        return len(files) == 0

    if dirname in CONTENT_DIRS:
        # Count real files (not .gitkeep)
        real = 0
        for root, _, files in os.walk(dirpath):
            for f in files:
                if f != ".gitkeep":
                    real += 1
        return real == 0

    return False


def _only_scaffold_files(dirpath):
    """True when every file under *dirpath* is what feature:create wrote.

    ``.gitkeep``, empty ``__init__.py`` files and bytecode caches do not
    count; anything else must equal its scaffold rendering.
    """
    for root, dirs, files in os.walk(dirpath):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for f in files:
            full = os.path.join(root, f)
            if f == ".gitkeep":
                continue
            if f == "__init__.py" and not (_read(full) or "").strip():
                continue
            if not _equals_scaffold(full):
                return False
    return True


# ── Expected files per archetype ─────────────────────────────────────


def _expected_files(archetype):
    """Return set of filenames expected for the archetype (src-level only)."""
    always = {"__init__.py", "tests"}

    if archetype == "full":
        return always | {
            "models.py",
            "routes.py",
            "services.py",
            "repositories.py",
            "forms.py",
            "seeders.py",
            "hooks.py",
            "signals.py",
            "commands.py",
            "config.py",
            "templates",
            "assets",
            "migrations",
            "translations",
            "tests",
        }
    if archetype == "light":
        return always | {"routes.py", "hooks.py", "templates", "tests"}
    if archetype == "config":
        return always | {"config.py", "tests"}
    if archetype == "service":
        return always | {
            "services.py",
            "config.py",
            "signals.py",
            "commands.py",
            "tests",
        }
    return always


# ── Imports inside the package ───────────────────────────────────────


def _imported_top_names(py_file, src_dir):
    """Top-level package entries (``forms``, ``utils``...) *py_file* imports.

    Relative imports are resolved against the file's own package, and an
    absolute import counts when it goes through the feature package
    (``<namespace>.<feature>.forms``).
    """
    text = _read(py_file)
    if not text:
        return set()
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return set()

    feature_name = os.path.basename(os.path.normpath(src_dir))
    rel_dir = os.path.relpath(os.path.dirname(py_file), src_dir)
    pkg_parts = [] if rel_dir == "." else rel_dir.split(os.sep)

    def _inside(parts):
        if feature_name in parts:
            return parts[parts.index(feature_name) + 1 :]
        return None

    found = set()
    for node in ast.walk(tree):
        paths = []
        if isinstance(node, ast.Import):
            paths = [_inside(a.name.split(".")) for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            module = node.module.split(".") if node.module else []
            if node.level:
                up = node.level - 1
                if up > len(pkg_parts):
                    continue
                base = pkg_parts[: len(pkg_parts) - up] + module
            else:
                base = _inside(module)
                if base is None:
                    continue
            paths = [base + [a.name] for a in node.names]
        for parts in paths:
            if parts:
                found.add(parts[0])
    return found


def _py_files(src_dir):
    for root, dirs, files in os.walk(src_dir):
        dirs[:] = [d for d in dirs if d not in IGNORED and not d.endswith(".egg-info")]
        for f in files:
            if f.endswith(".py"):
                yield os.path.join(root, f)


def _drop_imported(src_dir, removable):
    """Keep every candidate that a module staying in the package imports.

    Importers that are themselves being removed do not count, so a stub
    imported only by another stub still goes. Repeated until stable.
    """
    while True:
        targets = [os.path.abspath(p) for p, _ in removable]

        def _going(path):
            path = os.path.abspath(path)
            return any(path == t or path.startswith(t + os.sep) for t in targets)

        imported = set()
        for py in _py_files(src_dir):
            if not _going(py):
                imported |= _imported_top_names(py, src_dir)

        kept = [
            (p, reason)
            for p, reason in removable
            if os.path.dirname(os.path.abspath(p)) != os.path.abspath(src_dir)
            or os.path.basename(p).removesuffix(".py") not in imported
        ]
        if len(kept) == len(removable):
            return kept
        removable = kept


# ── Find removable items ─────────────────────────────────────────────


def _find_removable(src_dir, archetype):
    """Find files and directories that should be removed.

    Only entries feature:create writes are candidates, and only when they
    hold nothing of the developer's. Returns list of (path, reason) tuples.
    """
    expected = _expected_files(archetype)
    scaffold = _scaffold_names()
    removable = []

    if not os.path.isdir(src_dir):
        return removable

    for entry in sorted(os.listdir(src_dir)):
        full = os.path.join(src_dir, entry)

        # Never remove protected files or ignored dirs
        if entry in PROTECTED:
            continue
        if entry in IGNORED or entry.endswith(".egg-info"):
            continue

        # Skip tests directory (always kept, but we check inside it)
        if entry == "tests":
            continue

        # Anything feature:create never writes belongs to the developer.
        if entry not in scaffold:
            continue

        needed = entry in expected
        if os.path.isfile(full):
            if _is_stub_file(full, entry):
                removable.append((full, "empty stub" if needed else "not needed"))
        elif os.path.isdir(full):
            if entry == "migrations":
                # A full feature has models, so it needs migrations/ even
                # before its first db:migrate: nothing recreates env.py,
                # alembic.ini or script.py.mako, and the framework skips a
                # feature without them, so its tables would never be made.
                versions = os.path.join(full, "versions")
                if archetype != "full" and _is_stub_dir(versions, "versions"):
                    removable.append((full, "no migrations"))
            elif entry in CONTENT_DIRS:
                if _is_stub_dir(full, entry):
                    removable.append((full, "empty"))
                elif not needed and _only_scaffold_files(full):
                    removable.append((full, "not needed"))

    # Check test subdirectories that are stubs. A symlinked tests/ is
    # somebody else's directory, so it is never searched.
    tests_dir = os.path.join(src_dir, "tests")
    if os.path.isdir(tests_dir) and not os.path.islink(tests_dir):
        # For non-full archetypes, remove test dirs they don't need
        test_dirs_full = set(TEST_DIRS)
        test_dirs_light = {"unit", "functional"}
        test_dirs_minimal = {"unit"}

        if archetype == "full":
            needed_tests = test_dirs_full
        elif archetype == "light":
            needed_tests = test_dirs_light
        else:
            needed_tests = test_dirs_minimal

        for td in sorted(os.listdir(tests_dir)):
            td_path = os.path.join(tests_dir, td)
            if (
                os.path.isdir(td_path)
                and td in test_dirs_full
                and td not in needed_tests
                and _only_scaffold_files(td_path)
            ):
                removable.append((td_path, "not needed"))

    return _drop_imported(src_dir, removable)


# ── Validation and removal ───────────────────────────────────────────


def _invalid_targets(src_dir, removable):
    """Targets that are not an entry of the feature package, with the reason.

    The entry itself (not what a symlink points to) must sit inside the
    package: its parent directory has to resolve inside *src_dir*.
    """
    root = Path(src_dir).resolve()
    bad = []
    for path, _ in removable:
        p = Path(path)
        parent = p.parent.resolve()
        if p.name in ("", ".", "..") or not (
            parent == root or parent.is_relative_to(root)
        ):
            bad.append(path)
        elif not os.path.lexists(path):
            bad.append(path)
    return bad


def _remove(path):
    """Remove one validated entry. A symlink is unlinked, never followed."""
    if os.path.islink(path):
        os.unlink(path)
    elif os.path.isdir(path):
        shutil.rmtree(path)
    else:
        os.remove(path)


# ── Display ──────────────────────────────────────────────────────────


def _print_plan(feature_name, archetype, removable, src_dir):
    click.echo()
    click.echo(click.style(f"  feature:clean · {feature_name}", bold=True))
    click.echo(click.style(f"  {'─' * 56}", fg="bright_black"))
    click.echo()
    click.echo(
        click.style("  Detected archetype: ", dim=True)
        + click.style(archetype, fg="cyan", bold=True)
    )
    click.echo(click.style(f"  {ARCHETYPE_LABELS[archetype]}", dim=True))
    click.echo()

    if not removable:
        click.secho("  ✅ Feature is already clean.", fg="green")
        click.echo()
        return

    click.echo(click.style(f"  Will remove ({len(removable)} items):", bold=True))
    click.echo()

    for path, reason in removable:
        rel = os.path.relpath(path, src_dir)
        is_dir = os.path.isdir(path)
        icon = "📁" if is_dir else "  "
        click.echo(
            f"    {icon} {rel}" + click.style(f"  ({reason})", fg="bright_black")
        )
    click.echo()


# ── Command ──────────────────────────────────────────────────────────


@click.command(
    "feature:clean",
    short_help="Remove scaffold stubs and unnecessary files from a feature.",
)
@click.argument("feature_ref")
@click.option("--apply", is_flag=True, help="Actually remove files (default: dry-run).")
@context.requires_product
def feature_clean(feature_ref, apply):
    """Detect the real archetype and remove scaffold stubs.

    \b
    By default this is a dry-run: shows what would be removed.
    Use --apply to actually delete the files.

    \b
    Examples:
      splent feature:clean splent_feature_redis
      splent feature:clean splent_feature_redis --apply
    """
    workspace = str(context.workspace())
    feature_path, ns, feature_name = _resolve_feature(feature_ref, workspace)
    src_dir = _get_src_dir(feature_path, ns, feature_name)

    # feature_ref and its namespace are not validated, so the package must
    # resolve inside the workspace before anything in it is looked at.
    if not Path(src_dir).resolve().is_relative_to(Path(workspace).resolve()):
        click.secho(
            f"  Refusing to clean a package outside the workspace: {src_dir}",
            fg="red",
        )
        raise SystemExit(1)

    if not os.path.isdir(src_dir):
        click.secho(f"  Source directory not found: {src_dir}", fg="red")
        raise SystemExit(1)

    archetype = _detect_archetype(src_dir)
    removable = _find_removable(src_dir, archetype)

    _print_plan(feature_name, archetype, removable, src_dir)

    if not removable:
        return

    if not apply:
        click.echo(
            click.style("  Dry-run, ", fg="yellow")
            + "run with "
            + click.style("--apply", bold=True)
            + " to remove these files."
        )
        click.echo()
        return

    if not click.confirm("  Proceed?", default=False):
        return

    # Every target is checked before the first one is removed, so a bad
    # entry never leaves the feature half cleaned.
    invalid = _invalid_targets(src_dir, removable)
    if invalid:
        for path in invalid:
            click.secho(
                f"  Refusing to remove a path outside the feature package: {path}",
                fg="red",
            )
        click.secho("  Nothing was removed.", fg="red")
        raise SystemExit(1)

    removed = 0
    for path, _ in removable:
        try:
            _remove(path)
        except OSError as e:
            click.secho(f"  Could not remove {path}: {e}", fg="red")
            click.secho(
                f"  Removed {removed} item(s) before stopping. "
                "Run feature:clean again after fixing the cause.",
                fg="red",
            )
            raise SystemExit(1)
        removed += 1

    click.echo()
    click.secho(f"  ✅ Removed {removed} item(s).", fg="green")

    # Auto-update the contract
    try:
        from splent_cli.commands.feature.feature_contract import update_contract

        update_contract(feature_path, ns, feature_name)
        click.secho("  ✅ Contract updated.", fg="green")
    except Exception:
        click.echo(
            click.style("  ⚠  Could not update contract, run ", fg="yellow")
            + "splent feature:contract --write"
            + click.style(" manually.", fg="yellow")
        )
    click.echo()


cli_command = feature_clean
