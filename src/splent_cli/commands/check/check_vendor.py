"""
check:vendor — Find Keenthemes (Metronic) code in a product and its features.

Metronic is Keenthemes' commercial theme, and its licence does not allow
redistributing it, so neither a product of the line nor a feature any
product can pin may carry it. A feature written against it also breaks as
soon as the product that ships its files drops them: its icons go blank and
its scripts call globals nobody defines.

It is found by content, not by where it sits: the globals its JavaScript
defines, its icon classes, its data attributes and its name, in the
product's own tree and in the src/ of every feature the product declares,
at the copy the product runs. Only Duotune's icons, SVG with no mark of
their own, are found by the name in their path. tests/ is left out
everywhere, since a test may name the patterns it guards against.
"""

import os
import re

import click

from splent_cli.services import context

# (name, regular expression). The globals and classes are matched as the
# start of a word, the name in any case.
PATTERNS = (
    ("KTUtil", r"\bKTUtil"),
    ("KTComponents", r"\bKTComponents"),
    ("KTApp", r"\bKTApp"),
    ("KTMenu", r"\bKTMenu"),
    ("KTStepper", r"\bKTStepper"),
    ("keenthemes", r"(?i:keenthemes)"),
    ("Metronic", r"(?i:\bmetronic\b)"),
    ("ki-duotone", r"\bki-duotone\b"),
    ("ki-outline", r"\bki-outline\b"),
    ("ki-solid", r"\bki-solid\b"),
    ("data-kt-", r"\bdata-kt-"),
)

_PATTERN = re.compile(
    "|".join(f"(?P<p{i}>{regex})" for i, (_, regex) in enumerate(PATTERNS))
)

# Keenthemes' names in a file or folder name, for Duotune, its icon set.
_PATH_PATTERN = re.compile(r"(?i)duotune|keenicons|keenthemes|metronic")

# Never searched: tests, installed packages, caches, and hidden folders
# (.git, virtual environments).
SKIPPED_DIRS = {"tests", "node_modules", "__pycache__"}

# Also left out of the product's tree: what the app writes while it runs.
# Its features/ folder, the links product:resolve makes, is skipped at the
# top, and each feature is searched on its own.
SKIPPED_PRODUCT_DIRS = SKIPPED_DIRS | {"instance", "uploads"}

# Read as bytes first: a file with a NUL byte is binary and has no text to
# search. These are not even opened.
BINARY_SUFFIXES = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".ico",
    ".bmp",
    ".woff",
    ".woff2",
    ".ttf",
    ".otf",
    ".eot",
    ".pdf",
    ".zip",
    ".gz",
    ".tgz",
    ".mp4",
    ".webm",
    ".mp3",
    ".pyc",
)

# Files listed per place before the rest is counted, unless --all.
SHOWN_PER_PLACE = 10


def scan_file(path: str) -> dict | None:
    """{"line": first line, "patterns": [...], "count": matches} for a file
    with Keenthemes code, or None."""
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError:
        return None
    if b"\0" in raw[:8192]:
        return None
    first = None
    names: set[str] = set()
    count = 0
    for number, line in enumerate(raw.decode("utf-8", "replace").splitlines(), 1):
        for match in _PATTERN.finditer(line):
            names.add(PATTERNS[int(match.lastgroup[1:])][0])
            count += 1
            if first is None:
                first = number
    if not count:
        return None
    order = [name for name, _ in PATTERNS]
    return {"line": first, "patterns": sorted(names, key=order.index), "count": count}


def scan_tree(root: str, *, skip=SKIPPED_DIRS, skip_at_root=()) -> dict[str, dict]:
    """{path relative to root: hit} for every file of the tree with
    Keenthemes code, or a Keenthemes name in its path under root. A hit is
    scan_file()'s, and a file found by its path alone has no line and a
    count of 0. Symbolic links to folders are not followed."""
    found: dict[str, dict] = {}
    for current, dirs, files in os.walk(root):
        dirs[:] = sorted(
            d
            for d in dirs
            if not d.startswith(".")
            and d not in skip
            and not (current == root and d in skip_at_root)
        )
        for name in sorted(files):
            path = os.path.join(current, name)
            relative = os.path.relpath(path, root)
            named = _PATH_PATTERN.search(relative)
            hit = None
            if not name.lower().endswith(BINARY_SUFFIXES):
                hit = scan_file(path)
            if named:
                hit = hit or {"line": None, "patterns": [], "count": 0}
                hit["patterns"].insert(0, f"{named.group().lower()} in its path")
            if hit:
                found[relative] = hit
    return found


def _feature_places(workspace: str, product_dir: str, data: dict):
    """(label, src folder or None) for every feature the product declares,
    in every environment, at the copy the product runs."""
    from splent_cli.utils.feature_utils import read_all_feature_entries
    from splent_cli.utils.refinement_facts import product_source

    for entry in read_all_feature_entries(data):
        source = product_source(workspace, product_dir, entry)
        label = f"{source.name}@{source.version}" if source.version else source.name
        src = source.root / "src" if source.root is not None else None
        yield label, (str(src) if src is not None and src.is_dir() else None)


def _report_place(label: str, where: str, found: dict, show_all: bool, tone):
    click.echo(
        click.style(f"  {label}", bold=True) + click.style(f"  ({where})", dim=True)
    )
    paths = sorted(found)
    shown = paths if show_all else paths[:SHOWN_PER_PLACE]
    for path in shown:
        hit = found[path]
        location = f"{path}:{hit['line']}" if hit["line"] else path
        what = ", ".join(hit["patterns"])
        if hit["count"]:
            what += " (1 match)" if hit["count"] == 1 else f" ({hit['count']} matches)"
        click.secho(f"    {tone[0]} {location}  {what}", fg=tone[1])
    if len(paths) > len(shown):
        click.secho(
            f"    … and {len(paths) - len(shown)} more files (--all lists them)",
            fg=tone[1],
        )


@click.command(
    "check:vendor",
    short_help="Find Keenthemes (Metronic) code in the product and its features.",
)
@click.option(
    "--warn",
    is_flag=True,
    help="Report what is found without failing, while a product moves off it.",
)
@click.option("--all", "show_all", is_flag=True, help="List every file found.")
def check_vendor(warn, show_all):
    """
    Search the active product and the features it declares for Keenthemes
    code: Metronic's globals (KTUtil, KTApp, KTMenu, KTStepper,
    KTComponents), its icon classes (ki-duotone, ki-outline, ki-solid), its
    data-kt- attributes and the names Keenthemes and Metronic, and files
    with Duotune or Keenthemes in their path.

    \b
    It reads the product's tree and the src/ of each feature, at the
    release the product pins (or the working copy of an editable one),
    and leaves out tests/, node_modules/ and hidden folders. A feature with
    no local copy is said and not searched.

    \b
    Exits 1 when anything is found. --warn reports it and exits 0.

    \b
    Examples:
      splent check:vendor
      splent check:vendor --warn
      splent check:vendor --all
    """
    from splent_cli.commands.uvl.uvl_utils import load_pyproject

    workspace = str(context.workspace())
    product = context.require_app()
    product_dir = os.path.join(workspace, product)
    data = load_pyproject(os.path.join(product_dir, "pyproject.toml"))
    tone = ("⚠️ ", "yellow") if warn else ("✗", "red")

    click.echo()
    click.echo(click.style(f"  check:vendor  {product}", bold=True))
    click.echo(click.style(f"  {'-' * 60}", fg="bright_black"))

    places: list[tuple[str, int]] = []
    found = scan_tree(
        product_dir, skip=SKIPPED_PRODUCT_DIRS, skip_at_root=("features",)
    )
    if found:
        _report_place(product, "the product's tree", found, show_all, tone)
        places.append((product, len(found)))

    clean = 0
    unchecked: list[str] = []
    for label, src in _feature_places(workspace, product_dir, data):
        if src is None:
            unchecked.append(label)
            continue
        found = scan_tree(src)
        if found:
            _report_place(label, "src/", found, show_all, tone)
            places.append((label, len(found)))
        else:
            clean += 1

    click.echo()
    if unchecked:
        click.secho(
            f"  ℹ️  Not searched, no local copy: {', '.join(unchecked)}",
            fg="bright_black",
        )
    if not places:
        click.secho(
            f"  ✅ No Keenthemes code in {product} or its "
            f"{clean} feature{'s' if clean != 1 else ''}",
            fg="green",
        )
        click.echo()
        return

    files = sum(n for _, n in places)
    features = [label for label, _ in places if label != product]
    summary = f"{files} file{'s' if files != 1 else ''} with Keenthemes code"
    if features:
        summary += f", in {len(features)} feature{'s' if len(features) != 1 else ''}"
        if places[0][0] == product:
            summary += " and the product"
    click.secho(f"  {tone[0]} {summary}", fg=tone[1], bold=True)
    click.echo(
        "    Replace it with Bootstrap, feather icons or code of your own. In a "
        "feature, that takes a release the product then pins."
    )
    click.echo()
    if not warn:
        raise SystemExit(1)


cli_command = check_vendor
