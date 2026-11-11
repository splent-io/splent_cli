"""feature:rename, rename an editable feature that has not been published.

The editable copy lives at the workspace root (``/workspace/splent_feature_x``)
and every product that uses it links to it from ``features/<ns>/``. A rename
touches the folder, every file and folder whose name carries the feature's
name, every spelling of that name inside the files (``splent_feature_x``,
``x_bp``, ``XService``, ``SplentFeatureXBehavior``, ``X_PATH``...) and the
entries and links of every product in the workspace.

Everything is read and computed first; a failure while applying puts the
feature back exactly as it was.
"""

import os
import re
import shutil
import stat
import subprocess

import click

from splent_cli.services import context
from splent_cli.utils.ci_workflow import keeps_ci_workflows
from splent_cli.utils.feature_utils import (
    FEATURE_LIST_KEYS,
    editable_feature_dir,
    editable_feature_dirs,
    entry_matches_feature,
    get_normalize_feature_name_in_splent_format,
    read_feature_list,
    write_features_to_data,
)
from splent_cli.utils.io_utils import load_toml
from splent_cli.utils.toml_edit import write_toml

PREFIX = "splent_feature_"
NAME_RE = re.compile(r"^splent_feature_[a-z][a-z0-9_]*$")

# Never walked: version control, installed dependencies and caches.
SKIPPED_DIRS = {".git", "node_modules", "__pycache__", ".pytest_cache", ".ruff_cache"}


def _ensure_writable(path):
    """Best-effort: make a file user-writable before rewriting it."""
    try:
        mode = os.stat(path).st_mode
        os.chmod(path, mode | stat.S_IWUSR)
    except OSError:
        pass


def _pascal(s: str) -> str:
    return "".join(word.capitalize() for word in s.split("_"))


def name_spellings(long_name: str) -> list[tuple[str, str]]:
    """``(regex, key)`` for every way the scaffold spells a feature's name.

    Longest first, so one pass over a text never rewrites a spelling twice.
    The boundaries keep a name from matching inside a longer word:
    ``splent_feature_notes`` does not touch ``splent_feature_notes_admin``,
    while the short name may carry a suffix (``notes_bp``) and the class name
    a capitalised one (``NotesService``).
    """
    short = long_name[len(PREFIX) :]
    lo, up = "A-Za-z0-9", "A-Z0-9"
    return [
        (rf"(?<![{lo}_])" + re.escape(long_name) + rf"(?![{lo}_])", "long"),
        (
            rf"(?<![{lo}_-])"
            + re.escape(long_name.replace("_", "-"))
            + rf"(?![{lo}_-])",
            "dist",
        ),
        (
            rf"(?<![{lo}])"
            + re.escape("SplentFeature" + _pascal(short))
            + r"(?![a-z0-9])",
            "long_pascal",
        ),
        (rf"(?<![{lo}])" + re.escape(long_name.upper()) + rf"(?![{up}])", "long_upper"),
        (rf"(?<![{lo}_])" + re.escape(short) + rf"(?![{lo}])", "short"),
        (rf"(?<![{lo}])" + re.escape(_pascal(short)) + r"(?![a-z0-9])", "pascal"),
        (rf"(?<![{lo}_])" + re.escape(short.upper()) + rf"(?![{up}])", "upper"),
    ]


def _spelled(long_name: str) -> dict[str, str]:
    short = long_name[len(PREFIX) :]
    return {
        "long": long_name,
        "dist": long_name.replace("_", "-"),
        "long_pascal": "SplentFeature" + _pascal(short),
        "long_upper": long_name.upper(),
        "short": short,
        "pascal": _pascal(short),
        "upper": short.upper(),
    }


def make_renamer(old: str, new: str):
    """A function that rewrites every spelling of *old* in a text as *new*."""
    patterns = name_spellings(old)
    keys = [key for _, key in patterns]
    regex = re.compile("|".join(f"({p})" for p, _ in patterns))
    target = _spelled(new)

    def rename(text: str) -> str:
        return regex.sub(lambda m: target[keys[m.lastindex - 1]], text)

    return rename


def _git(path: str, *args: str) -> str | None:
    try:
        out = subprocess.run(
            ["git", "-C", path, *args], capture_output=True, text=True, check=True
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return out.stdout.strip()


def published_reason(path: str) -> str | None:
    """Why the feature at *path* can no longer be renamed here, or None.

    A local repository is fine. One with a remote or a tag has been shared
    or released, and its name already lives on a forge, on PyPI or in
    someone's pyproject.toml.
    """
    if not os.path.exists(os.path.join(path, ".git")):
        return None
    if _git(path, "remote"):
        return "it has a git remote, so it is already published"
    if _git(path, "tag", "--list"):
        return "it has release tags"
    return None


def _plan(feature_dir: str, rename):
    """Every rewrite and every path rename, computed without touching anything.

    Returns ``(rewrites, moves)``: ``rewrites`` as ``(path, old, new)``
    contents, ``moves`` as ``(old path, new path)`` deepest first, so each
    move happens while its parent still has its old name.
    """
    rewrites, moves = [], []
    for root, dirs, files in os.walk(feature_dir):
        dirs[:] = sorted(
            d for d in dirs if d not in SKIPPED_DIRS and not d.endswith(".egg-info")
        )
        for name in sorted(files):
            path = os.path.join(root, name)
            if os.path.islink(path):
                continue
            with open(path, "rb") as fh:
                raw = fh.read()
            if b"\0" in raw:
                continue  # binary: images, compiled catalogues
            try:
                content = raw.decode("utf-8")
            except UnicodeDecodeError as e:
                raise click.ClickException(
                    f"Cannot rename: {path} could not be read as UTF-8 text ({e}). "
                    "Nothing was changed."
                )
            new_content = rename(content)
            if new_content != content:
                rewrites.append((path, content, new_content))
        for name in dirs + files:
            new_name = rename(name)
            if new_name != name:
                moves.append((os.path.join(root, name), os.path.join(root, new_name)))
    moves.sort(key=lambda m: m[0].count(os.sep), reverse=True)
    return rewrites, moves


def _apply(feature_dir: str, new_dir: str, rewrites, moves) -> None:
    """Write, move, then rename the folder; undo everything on failure."""
    written, moved = [], []
    try:
        for path, content, new_content in rewrites:
            _ensure_writable(path)
            written.append((path, content))
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(new_content)
        for src, dst in moves + [(feature_dir, new_dir)]:
            if os.path.lexists(dst):
                raise OSError(f"{dst} already exists")
            os.rename(src, dst)
            moved.append((src, dst))
    except Exception as e:
        problems = []
        for src, dst in reversed(moved):
            try:
                os.rename(dst, src)
            except OSError as rb:
                problems.append(f"{dst}: {rb}")
        for path, content in reversed(written):
            try:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(content)
            except OSError as rb:
                problems.append(f"{path}: {rb}")
        if problems:
            raise click.ClickException(
                f"Rename failed ({e}) and could not be fully undone. Fix by hand:\n"
                + "".join(f"  {p}\n" for p in problems)
            )
        raise click.ClickException(f"Rename failed ({e}). Nothing was changed.")


def _drop_stale_egg_info(feature_dir: str, old: str) -> None:
    """The old name's egg-info would keep advertising a package that is gone."""
    for root in (feature_dir, os.path.join(feature_dir, "src")):
        stale = os.path.join(root, f"{old}.egg-info")
        if os.path.isdir(stale):
            shutil.rmtree(stale, ignore_errors=True)


def _renamed_entry(entry: str, old: str, new: str) -> str:
    head, sep, tail = entry.rpartition("/")
    return head + sep + new + tail[len(old) :]


def _update_products(workspace: str, ns: str, old: str, new: str, new_dir: str):
    """Rewrite every product's entries and links. Returns ``[(product, what)]``."""
    changed = []
    for product in sorted(os.listdir(workspace)):
        product_dir = os.path.join(workspace, product)
        pyproject = os.path.join(product_dir, "pyproject.toml")
        if product.startswith((".", PREFIX)) or not os.path.isfile(pyproject):
            continue
        try:
            data = load_toml(pyproject, what="pyproject.toml")
        except click.ClickException:
            continue
        touched = False
        for key in FEATURE_LIST_KEYS:
            entries = read_feature_list(data, key)
            updated = [
                _renamed_entry(e, old, new) if entry_matches_feature(e, old, ns) else e
                for e in entries
            ]
            if updated != entries:
                write_features_to_data(data, updated, key=key)
                touched = True
        if touched:
            try:
                write_toml(pyproject, data)
                changed.append((product, "pyproject.toml"))
            except Exception as e:
                msg = e.format_message() if isinstance(e, click.ClickException) else e
                click.secho(
                    f"  Could not update {product}/pyproject.toml ({msg}). "
                    f"Rename the entry {old} to {new} by hand.",
                    fg="yellow",
                )
        links = os.path.join(product_dir, "features", ns)
        old_link = os.path.join(links, old)
        if os.path.islink(old_link):
            os.unlink(old_link)
            new_link = os.path.join(links, new)
            if not os.path.lexists(new_link):
                os.symlink(os.path.relpath(new_dir, links), new_link)
            changed.append((product, f"features/{ns}/{new}"))
    return changed


def _still_mentioned(workspace: str, old: str, skip: str) -> list[str]:
    """Files outside the feature that still name it: other features' contracts, UVL models."""
    pattern = re.compile(name_spellings(old)[0][0])
    hits = []
    for _, _, path in editable_feature_dirs(workspace):
        if path == skip:
            continue
        candidate = os.path.join(path, "pyproject.toml")
        try:
            with open(candidate, encoding="utf-8") as fh:
                if pattern.search(fh.read()):
                    hits.append(candidate)
        except (OSError, UnicodeDecodeError):
            pass
    for product in sorted(os.listdir(workspace)):
        product_dir = os.path.join(workspace, product)
        if product.startswith(".") or not os.path.isdir(product_dir):
            continue
        for root, dirs, files in os.walk(product_dir):
            dirs[:] = [d for d in dirs if d not in SKIPPED_DIRS and d != "features"]
            for name in files:
                if name.endswith(".uvl"):
                    candidate = os.path.join(root, name)
                    try:
                        with open(candidate, encoding="utf-8") as fh:
                            if pattern.search(fh.read()):
                                hits.append(candidate)
                    except (OSError, UnicodeDecodeError):
                        pass
    return hits


def _split(ref: str) -> tuple[str | None, str]:
    ns, _, name = ref.rpartition("/")
    return (ns or None), get_normalize_feature_name_in_splent_format(name)


@click.command(
    "feature:rename",
    short_help="Rename an editable feature that has not been published.",
)
@click.argument("old_name")
@click.argument("new_name")
@click.option(
    "--namespace", "-n", help="The feature's namespace, when two share the name."
)
@keeps_ci_workflows
def feature_rename(old_name, new_name, namespace):
    """Rename an editable feature and update every product that uses it.

    \b
    splent feature:rename splent_feature_notepad splent_feature_notes
    splent feature:rename notepad notes
    """
    if "@" in old_name or "@" in new_name:
        raise click.ClickException(
            "A versioned feature cannot be renamed. Drop the @version."
        )
    ns_arg, old = _split(old_name)
    _, new = _split(new_name)
    namespace = namespace or ns_arg

    if not NAME_RE.match(new):
        raise click.ClickException(
            f"'{new}' is not a valid feature name. Use lowercase letters, digits "
            "and underscores, starting with a letter."
        )
    if old == new:
        raise click.ClickException("The new name is the same as the old one.")

    workspace = str(context.workspace())
    feature_dir = editable_feature_dir(workspace, old, namespace)
    if feature_dir is None:
        where = f" in namespace '{namespace}'" if namespace else ""
        raise click.ClickException(
            f"No editable feature '{old}'{where} at the workspace root. "
            "Only a feature you are developing can be renamed."
        )
    ns = next(n for n, _, p in editable_feature_dirs(workspace) if p == feature_dir)

    new_dir = os.path.join(workspace, new)
    if os.path.lexists(new_dir):
        raise click.ClickException(f"{new_dir} already exists. Pick another name.")

    reason = published_reason(feature_dir)
    if reason:
        raise click.ClickException(
            f"'{old}' cannot be renamed, {reason}. Create the feature again "
            "under the new name instead."
        )

    rename = make_renamer(old, new)
    rewrites, moves = _plan(feature_dir, rename)
    _apply(feature_dir, new_dir, rewrites, moves)
    _drop_stale_egg_info(new_dir, old)

    products = _update_products(workspace, ns, old, new, new_dir)
    leftovers = _still_mentioned(workspace, old, new_dir)

    click.secho(f"  Renamed {old} to {new}", fg="green")
    click.echo(
        f"  {len(rewrites)} files rewritten, {len(moves)} files or folders renamed"
    )
    for product, what in products:
        click.echo(f"  {product}: {what}")
    if leftovers:
        click.secho("  Still naming the old feature, edit them by hand", fg="yellow")
        for path in leftovers:
            click.echo(f"    {os.path.relpath(path, workspace)}")
    if products:
        click.echo(
            "  Run splent product:derive so the running product picks up the new name."
        )


cli_command = feature_rename
