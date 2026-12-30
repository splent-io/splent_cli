"""
spl:remove-feature, Take a feature out of an SPL, with its constraints.

The counterpart of spl:add-feature. A model outlives the reasons it was
written: a feature is planned and declared before it is built, or it is
replaced, and what stays behind is a model offering a product nobody can
derive. Editing the .uvl by hand to fix that is how a model and its
constraints drift apart, because the feature is easy to see and the
constraints mentioning it are three screens further down.

Refuses while another constraint still needs it, since removing the
feature but keeping "a => removed" (or "a => b & removed") leaves a model
that no longer describes the configurations it did. Refuses a feature with
children too, because dropping only its line would hang them from whatever
sibling comes before it. The result is parsed with the real UVL parser when
flamapy is installed, and restored when it does not parse.
"""

import re

import click

from splent_cli.services import context, line_model
from splent_cli.commands.spl.spl_utils import _editable_uvl, _resolve_source
from splent_cli.commands.spl.spl_add_feature import (
    _parse_uvl_packages,
    _parsed_features,
)
from splent_cli.utils.io_utils import atomic_write, backup_file


CONSTRAINT = re.compile(r"^\s*(\w+)\s*=>\s*(\w+)\s*$")

GROUP_HEADERS = {"optional", "mandatory", "alternative", "or"}


def _code(line: str) -> str:
    """A model line without its trailing // comment."""
    return line.split("//", 1)[0].strip()


def _indent(text: str) -> int:
    return len(text) - len(text.lstrip())


def _constraint_lines(lines: list[str]) -> list[tuple[int, str, str]]:
    """Return [(index, left, right)] for every "a => b" line in the model."""
    found = []
    for i, line in enumerate(lines):
        m = CONSTRAINT.match(line)
        if m:
            found.append((i, m.group(1), m.group(2)))
    return found


@click.command(
    "spl:remove-feature",
    short_help="Remove a feature from an SPL, with the constraints naming it.",
)
@click.argument("spl_name")
@click.argument("feature")
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Remove even when other features depend on it, dropping their constraints.",
)
@context.requires_detached
def spl_remove_feature(spl_name, feature, force):
    """Remove a feature from an SPL variability model.

    FEATURE is the short name ("oidc") or the package
    ("splent_feature_oidc").

    \b
    Example:
      splent spl:remove-feature openwiki_spl oidc
    """
    _, uvl_path = _resolve_source(spl_name)

    package_map = _parse_uvl_packages(uvl_path)

    short = feature
    if short.startswith("splent_feature_"):
        short = short[len("splent_feature_") :]
    if short not in package_map:
        by_package = {v: k for k, v in package_map.items()}
        if feature in by_package:
            short = by_package[feature]
        else:
            click.secho(f"  {feature} is not declared in {spl_name}.", fg="yellow")
            click.echo(f"  Known: {', '.join(sorted(package_map))}")
            raise SystemExit(1)

    model = line_model.imported(uvl_path).get(short)
    if model is not None:
        name = line_model.name_in(uvl_path, short)
        click.secho(
            f"  {short} comes from its own model, {model.name}. Take out by hand "
            f"its import, the node {name} and the rules that name {short}.",
            fg="red",
        )
        raise SystemExit(1)

    with open(uvl_path, "r", encoding="utf-8") as f:
        lines = f.read().splitlines()

    header_idx = next(
        (i for i, line in enumerate(lines) if line.strip() == "constraints"), None
    )
    features_end = header_idx if header_idx is not None else len(lines)
    declaration = re.compile(rf"^\s*{re.escape(short)}\s*\{{")
    decl_idx = next(
        (i for i in range(features_end) if declaration.match(lines[i])), None
    )

    # Children hang from the feature by indentation alone. Dropping only its
    # line would make them children of the sibling above.
    if decl_idx is not None:
        children = []
        for line in lines[decl_idx + 1 : features_end]:
            if not line.strip():
                continue
            if _indent(line) <= _indent(lines[decl_idx]):
                break
            m = re.match(r"\s*(\w+)", line)
            if m and m.group(1) not in GROUP_HEADERS:
                children.append(m.group(1))
        if children:
            click.secho(
                f"  {short} cannot be removed: it has child features "
                f"({', '.join(children)}).",
                fg="red",
            )
            click.echo(click.style("  Remove those first.", fg="bright_black"))
            raise SystemExit(1)

    # Every constraint that names the feature goes with it, because a
    # constraint mentioning a feature the model no longer has is not one any
    # solver can read. The feature's own requirements ("it => ...") go
    # quietly. Anything else that names it is something that needs it.
    mentions = re.compile(rf"(?<!\w){re.escape(short)}(?!\w)")
    own = re.compile(rf"^{re.escape(short)}\s*=>(.*)$")
    dropped_idx: set[int] = set()
    dependents: set[str] = set()
    compound: list[str] = []
    if header_idx is not None:
        for i in range(header_idx + 1, len(lines)):
            code = _code(lines[i])
            if not code or not mentions.search(code):
                continue
            dropped_idx.add(i)
            mine = own.match(code)
            if mine and not mentions.search(mine.group(1)):
                continue
            simple = CONSTRAINT.match(code)
            if simple and simple.group(2) == short:
                dependents.add(simple.group(1))
            else:
                compound.append(code)

    if (dependents or compound) and not force:
        if dependents:
            names = sorted(dependents)
            click.secho(
                f"  {short} cannot be removed: {', '.join(names)} "
                f"{'depends' if len(names) == 1 else 'depend'} on it.",
                fg="red",
            )
        if compound:
            lead = (
                f"  {short} is also named in"
                if dependents
                else f"  {short} cannot be removed: it is named in"
            )
            which = "this constraint" if len(compound) == 1 else "these constraints"
            click.secho(f"{lead} {which}.", fg="red")
            for constraint in compound:
                click.echo(f"     {constraint}")
        click.echo(
            click.style(
                "  Remove those first, or pass --force to drop their "
                "constraints along with it.",
                fg="bright_black",
            )
        )
        raise SystemExit(1)

    dropped_constraints = [lines[i].strip() for i in sorted(dropped_idx)]
    kept = [
        line for i, line in enumerate(lines) if i not in dropped_idx and i != decl_idx
    ]

    # UVL rejects an empty "constraints" section, so the header goes only
    # when nothing but blank lines and comments is left under it.
    if header_idx is not None:
        new_header = next(
            i for i, line in enumerate(kept) if line.strip() == "constraints"
        )
        if not any(_code(line) for line in kept[new_header + 1 :]):
            del kept[new_header]

    # Section headers left with nothing under them ("optional" holding only
    # this feature) would also fail to parse.
    kept = _drop_empty_groups(kept)

    uvl_path = _editable_uvl(spl_name, uvl_path)
    bak = backup_file(uvl_path, ".bak")
    atomic_write(uvl_path, "\n".join(kept) + "\n")

    # Re-read and confirm, restoring the original rather than leaving a model
    # that no longer parses. Same contract as spl:add-feature.
    try:
        remaining = _parse_uvl_packages(uvl_path)
        parsed = _parsed_features(uvl_path)
    except Exception as exc:  # noqa: BLE001
        remaining, parsed, parse_error = {}, None, exc
    else:
        parse_error = None

    still_declared = short in remaining or (parsed is not None and short in parsed)
    if parse_error is not None or still_declared:
        if bak is not None:
            atomic_write(uvl_path, bak.read_text(encoding="utf-8"))
        click.secho(
            f"  UVL did not validate after editing"
            f"{f' ({parse_error})' if parse_error else ''}. The original was "
            f"restored" + (f" from {bak}." if bak is not None else "."),
            fg="red",
        )
        raise SystemExit(1)

    click.echo()
    click.secho(f"  Removed '{short}' from {spl_name}.", fg="green")
    for constraint in dropped_constraints:
        click.echo(click.style(f"     dropped constraint: {constraint}", dim=True))
    click.echo()


def _drop_empty_groups(lines: list[str]) -> list[str]:
    """Remove group headers that no longer have anything under them.

    A header keeps its meaning only through indentation, so a group is empty
    when the next non-blank line is indented no deeper than the header itself.
    """
    result = list(lines)
    changed = True
    while changed:
        changed = False
        for i, line in enumerate(result):
            if line.strip() not in GROUP_HEADERS:
                continue
            following = next(
                (nxt for nxt in result[i + 1 :] if nxt.strip()),
                None,
            )
            if following is None or _indent(following) <= _indent(line):
                del result[i]
                changed = True
                break
    return result


cli_command = spl_remove_feature
