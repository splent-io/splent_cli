"""The model of a line, whole, whatever files it is written in.

A line imports the model a feature publishes instead of copying it by hand::

    imports
        models.nginx as nginx
    features
        shop_spl
            optional
                nginx.nginx

``models/nginx.uvl`` beside it is the exact model of the release the line
takes, under the feature's name. Only this module knows there are several files. Every reader gets one
file with all of them, the names without their namespace, which is also what
spl:publish sends to UVLHub and what a product keeps, so nothing else
changes when a line imports.

flamapy joins them (``FlatFM``). The result is kept in the user's cache by
the bytes of every file, and is never written beside the line's own.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import click

_SECTION = re.compile(r"^(imports|features|constraints)\b")
_COMMENT = re.compile(r"//.*$")


def imported(path: str | Path) -> dict[str, Path]:
    """The files the model at ``path`` imports, by alias, as UVL writes
    them: ``models.nginx as nginx`` is ``models/nginx.uvl`` beside it."""
    found, inside = {}, False
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = _COMMENT.sub("", raw).strip()
        section = _SECTION.match(raw)
        if section:
            inside = section.group(1) == "imports"
            continue
        if inside and line:
            module, _, alias = line.partition(" as ")
            parts = [part.strip("\"' ") for part in module.strip().split(".")]
            target = Path(path).parent.joinpath(*parts)
            found[alias.strip() or module.strip()] = target.with_name(
                f"{target.name}.uvl"
            )
    return found


def name_in(path: str | Path, feature: str) -> str:
    """How the model at ``path`` names the node ``feature``: with its
    namespace when it comes from a model it imports."""
    return f"{feature}.{feature}" if feature in imported(path) else feature


def _files(path: Path, seen: list[Path]) -> list[Path]:
    """``path`` and every model it imports, itself or through another."""
    if path in seen:
        return seen
    seen.append(path)
    for alias, target in imported(path).items():
        if not target.is_file():
            raise click.ClickException(
                f"{path.name} imports {alias}, and there is no {target}."
            )
        _files(target, seen)
    return seen


def whole(path: str) -> str:
    """The path of a model that says the same as the one at ``path`` in one
    file: itself when it imports nothing."""
    source = Path(path).resolve()
    try:
        if not imported(source):
            return path
    except (OSError, UnicodeDecodeError):
        return path  # its reader says what is wrong with it

    from splent_cli.commands.uvl.uvl_utils import _parser_stamp, _require_flamapy
    from splent_cli.utils.user_cache import user_cache_path, write_atomically

    digest = hashlib.sha256(_parser_stamp().encode())
    for file in _files(source, []):
        data = file.read_bytes()
        digest.update(f"{file.name} {len(data)} ".encode() + data)
    target = Path(user_cache_path("whole-models", digest.hexdigest()[:32], source.name))
    if target.is_file():
        return str(target)

    _require_flamapy()
    from flamapy.metamodels.fm_metamodel.transformations import (
        FlatFM,
        UVLReader,
        UVLWriter,
    )

    join = FlatFM(UVLReader(str(source)).transform())
    join.set_maintain_namespaces(False)
    model = join.transform()
    names = [feature.name for feature in model.get_features()]
    repeated = sorted({name for name in names if names.count(name) > 1})
    if repeated:
        raise click.ClickException(
            f"{source.name} has more than one node called {', '.join(repeated)}, "
            "counting the models it imports. Rename the one of the line."
        )
    text = UVLWriter(None, model).transform()
    if not write_atomically(str(target), text.rstrip().encode() + b"\n"):
        raise click.ClickException(f"The model could not be written to {target}.")
    return str(target)
