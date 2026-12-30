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

:class:`Sources` puts those files together: which models the line takes, and
the rules between them.

flamapy joins them (``FlatFM``). The result is kept in the user's cache by
the bytes of every file, and is never written beside the line's own.
"""

from __future__ import annotations

import hashlib
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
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


# -- the models of the features, taken into the line --------------------------

#: What a feature calls the model it publishes, at the root of its repository.
FEATURE_MODEL = "feature.uvl"
FOLDER = "models"
_BEGIN = "\t// What the features ask of each other. Written by splent spl:release."
_END = "\t// End of what spl:release writes."
_NUMBER = re.compile(r"^\s*Integer\s+(\w+)\s*\{[^}]*\bparam\s+'(\w+)'", re.MULTILINE)


def published_by(root: str | Path) -> str | None:
    """The model the feature at ROOT publishes, None without one."""
    path = Path(root) / FEATURE_MODEL
    return path.read_text(encoding="utf-8") if path.is_file() else None


@dataclass(frozen=True)
class Sources:
    """The files a line writes its model in: its own text and the models it
    imports, by the name of the feature."""

    name: str
    text: str
    models: dict[str, str] = field(default_factory=dict)

    @classmethod
    def read(cls, path: str | Path) -> Sources:
        path = Path(path)
        return cls(
            path.name,
            path.read_text(encoding="utf-8"),
            {
                alias: file.read_text(encoding="utf-8")
                for alias, file in imported(path).items()
                if file.is_file()
            },
        )

    def write(self, folder: str | Path) -> Path:
        """Write them in FOLDER, and return the file of the line."""
        from splent_cli.utils.io_utils import atomic_write

        folder = Path(folder)
        for name, text in self.models.items():
            (folder / FOLDER).mkdir(parents=True, exist_ok=True)
            atomic_write(str(folder / FOLDER / f"{name}.uvl"), text)
        atomic_write(str(folder / self.name), self.text)
        return folder / self.name

    def replace_in(self, folder: str | Path, before: Sources) -> None:
        """Write them in FOLDER where BEFORE was, whose other files go."""
        for name in before.models.keys() - self.models.keys():
            (Path(folder) / FOLDER / f"{name}.uvl").unlink(missing_ok=True)
        self.write(folder)

    def whole(self) -> str:
        """The path of the one file with all of them."""
        with tempfile.TemporaryDirectory() as folder:
            path = str(self.write(folder))
            joined = whole(path)
            if joined != path:
                return joined
            from splent_cli.utils.user_cache import user_cache_path, write_atomically

            data = Path(path).read_bytes()
            key = hashlib.sha256(data).hexdigest()[:32]
            target = user_cache_path("whole-models", key, self.name)
            if not write_atomically(target, data):
                raise click.ClickException(f"The model could not be written: {target}")
            return target

    def taking(self, models: Mapping[str, str], params: Mapping) -> Sources:
        """The line with MODELS, the texts its features publish by name, in
        place of the copies or the plain nodes it had.

        PARAMS are the declarations of the features' parameters, by key. The
        rules between features come from what they declare there: the line
        joins them, and no feature names another. ClickException for a node
        that has others written by hand below it."""
        text, taken = self.text, dict(self.models)
        for name, model in sorted(models.items()):
            if name not in taken:
                text = _import(text, name)
            taken[name] = model
        return replace(
            self, text=_with_rules(text, _rules(taken, params)), models=taken
        )


class AtVersions:
    """The model of a line for each set of versions of its features.

    A line takes the model of the very version it has of each feature, so an
    upgrade that stays out leaves its model out too."""

    def __init__(self, had: Sources, published: Mapping, params: Mapping):
        """HAD is the line as it is, and PUBLISHED the version and the model
        of each feature that publishes one, ``{name: (version, text)}``."""
        self.had, self._published, self._params = had, dict(published), params

    def at(self, versions: Mapping[str, str]) -> Sources:
        models = {
            name: text
            for name, (version, text) in self._published.items()
            if versions.get(name) == version
        }
        if not models:
            return self.had
        return self.had.taking(models, self._params)

    def moved(self, versions: Mapping[str, str]) -> list[str]:
        """The features the line gets another model from."""
        after = self.at(versions).models
        return sorted(n for n, text in after.items() if self.had.models.get(n) != text)


def _rules(models: Mapping[str, str], params: Mapping) -> list[str]:
    """What a request of one feature needs of the one that lets it in."""
    limits, sizes = [], []
    for name, text in sorted(models.items()):
        for node, key in _NUMBER.findall(text):
            front = getattr(params.get(key), "front", "")
            if front == "request_limit":
                limits.append((name, node))
            elif front == "request_size":
                sizes.append((name, node))
    return [
        f"{giver}.{giver} & {asker}.{asker} => {giver}.{limit} >= {asker}.{size}"
        for giver, limit in limits
        for asker, size in sizes
    ]


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _import(text: str, name: str) -> str:
    """TEXT with the node NAME taken from models/NAME.uvl."""
    lines = text.splitlines()
    starts = [i for i, line in enumerate(lines) if _SECTION.match(line)]
    section = {_SECTION.match(lines[i]).group(1): i for i in starts}
    rules = section.get("constraints", len(lines))
    declared = re.compile(rf"^\s+{re.escape(name)}\s*(\{{.*\}})?\s*$")
    at = next(
        (i for i in range(section["features"] + 1, rules) if declared.match(lines[i])),
        None,
    )
    if at is None:
        raise click.ClickException(f"The model of the line has no node {name}.")
    below = next((line for line in lines[at + 1 : rules] if line.strip()), "")
    if _indent(below) > _indent(lines[at]):
        raise click.ClickException(
            f"{name} publishes its own model, and the one of the line has nodes "
            f"written below {name}. Take those out, and the line gets them from "
            f"{name}."
        )
    qualified = f"{name}.{name}"
    lines[at] = lines[at][: _indent(lines[at])] + qualified
    alone = re.compile(rf"(?<![\w.']){re.escape(name)}(?![\w.'])")
    for i in range(rules + 1, len(lines)):
        code, slashes, comment = lines[i].partition("//")
        lines[i] = alone.sub(qualified, code) + slashes + comment
    entry = f"\t{FOLDER}.{name} as {name}"
    if "imports" in section:
        lines.insert(section["features"], entry)
    else:
        lines[section["features"] : section["features"]] = ["imports", entry]
    return "\n".join(lines) + "\n"


def _with_rules(text: str, rules: Sequence[str]) -> str:
    """TEXT with RULES where the ones written before were."""
    lines = text.splitlines()
    if _BEGIN in lines and _END in lines:
        del lines[lines.index(_BEGIN) : lines.index(_END) + 1]
    if rules:
        if "constraints" not in (line.rstrip() for line in lines):
            lines.append("constraints")
        while not lines[-1].strip():
            lines.pop()
        lines += [_BEGIN, *(f"\t{rule}" for rule in rules), _END]
    elif lines and lines[-1].rstrip() == "constraints":
        lines.pop()  # UVL refuses the section with nothing in it.
    return "\n".join(lines) + "\n"
