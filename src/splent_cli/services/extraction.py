"""Move modules, templates and static files of a product into a feature.

The product goes on working as it did: every import of a module that moved,
in the product and in the feature, is rewritten to where it is now. What a
move cannot decide, such as a url_for('static') of a file that moved, is
reported with its file and line.

Nothing is imported or run.
"""

from __future__ import annotations

import ast
import dataclasses
import re
import shutil
from pathlib import Path


class ExtractionError(ValueError):
    """What was asked for cannot be moved."""


@dataclasses.dataclass
class Plan:
    #: ``{path under src/<product>/: path under the feature's package}``
    moves: dict[str, str] = dataclasses.field(default_factory=dict)
    #: The modules that move, dotted, as the product names them.
    modules: set[str] = dataclasses.field(default_factory=set)
    #: Imports of the product's own code that the moved modules would keep.
    ties: list[str] = dataclasses.field(default_factory=list)


def plan(package_dir: Path, paths: list[str]) -> Plan:
    """Where each of PATHS, relative to the product's package, goes."""
    found = Plan()
    for given in paths:
        relative = Path(given.strip("/"))
        source = package_dir / relative
        if ".." in relative.parts or not source.exists():
            raise ExtractionError(f"{given} is not in {package_dir.name}.")
        if relative.parts[0] in ("__init__.py", "config.py", "errors.py", "logging.py"):
            raise ExtractionError(f"{given} is the product's own and stays in it.")
        files = (
            [source]
            if source.is_file()
            else [
                p
                for p in sorted(source.rglob("*"))
                if p.is_file() and "__pycache__" not in p.parts
            ]
        )
        for file in files:
            name = file.relative_to(package_dir)
            # Static files of a feature are its assets/.
            target = (
                Path("assets", *name.parts[1:]) if name.parts[0] == "static" else name
            )
            found.moves[name.as_posix()] = target.as_posix()
            if name.suffix == ".py":
                parts = name.with_suffix("").parts
                found.modules.add(
                    ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
                )
    if not found.modules and not any(
        m.startswith(("templates/", "static/")) for m in found.moves
    ):
        raise ExtractionError("Nothing to move.")
    for name in sorted(found.moves):
        if name.endswith(".py"):
            text = (package_dir / name).read_text(encoding="utf-8")
            found.ties += _ties(name, text, package_dir.name, found.modules)
    return found


def _moved(module: str, modules: set[str]) -> bool:
    return any(module == m or module.startswith(m + ".") for m in modules)


def _ties(name: str, text: str, package: str, modules: set[str]) -> list[str]:
    """``file:line module`` of each import of the product that stays behind."""
    left = []
    for node in ast.walk(ast.parse(text)):
        names = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level:
            left.append(f"{name}:{node.lineno} a relative import")
        elif isinstance(node, ast.ImportFrom) and node.module == package:
            names = [f"{package}.{a.name}" for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        for full in names:
            inside = full.partition(package + ".")[2] if "." in full else ""
            if full == package or (
                full.startswith(package + ".") and not _moved(inside, modules)
            ):
                left.append(f"{name}:{node.lineno} {full}")
    return left


def rewrite_imports(text: str, package: str, target: str, modules: set[str]) -> str:
    """TEXT with each import of a moved module of PACKAGE taken from TARGET."""
    if package not in text:
        return text
    lines = text.splitlines(keepends=True)
    for node in sorted(
        (
            n
            for n in ast.walk(ast.parse(text))
            if isinstance(n, (ast.Import, ast.ImportFrom))
        ),
        key=lambda n: -n.lineno,
    ):
        new = _rewritten(node, package, target, modules)
        if new is None:
            continue
        first, last = node.lineno - 1, node.end_lineno
        head = lines[first][: node.col_offset]
        tail = lines[last - 1][node.end_col_offset :]
        indent = re.match(r"\s*", lines[first])[0]
        lines[first:last] = [head + ("\n" + indent).join(new) + tail]
    return "".join(lines)


def _rewritten(node, package, target, modules) -> list[str] | None:
    if isinstance(node, ast.Import):
        # "import app.x" also binds "app", which a renamed import would not.
        moved = [
            a
            for a in node.names
            if a.asname and _moved(a.name.partition(package + ".")[2], modules)
        ]
        if not moved:
            return None
        kept = [a for a in node.names if a not in moved]
        out = [ast.unparse(ast.Import(names=kept))] if kept else []
        return out + [
            f"import {target}.{a.name.partition(package + '.')[2]} as {a.asname}"
            for a in moved
        ]
    if node.level or not node.module:
        return None
    if node.module == package:
        moved = [a for a in node.names if _moved(a.name, modules)]
        if not moved:
            return None
        kept = [a for a in node.names if a not in moved]
        out = [_from(package, kept)] if kept else []
        return out + [_from(target, moved)]
    inside = node.module.partition(package + ".")[2]
    if node.module.startswith(package + ".") and _moved(inside, modules):
        return [_from(f"{target}.{inside}", node.names)]
    return None


def _from(module: str, names) -> str:
    listed = [f"{a.name} as {a.asname}" if a.asname else a.name for a in names]
    line = f"from {module} import {', '.join(listed)}"
    if len(line) <= 88:
        return line
    return f"from {module} import (\n    " + ",\n    ".join(listed) + ",\n)"


def apply(
    package_dir: Path, feature_package: Path, target: str, found: Plan
) -> list[str]:
    """Move the files and rewrite the imports. Returns what is left to the
    person, as ``file:line what``."""
    package = package_dir.name
    for name, new in found.moves.items():
        destination = feature_package / new
        if destination.exists():
            raise ExtractionError(f"The feature already has {new}.")
    for name, new in found.moves.items():
        destination = feature_package / new
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(package_dir / name), str(destination))
    _remove_empty(package_dir, found.moves)

    product_root = package_dir.parent.parent
    for root in (package_dir, product_root / "tests", feature_package):
        for path in sorted(root.rglob("*.py")) if root.is_dir() else ():
            text = path.read_text(encoding="utf-8")
            new = rewrite_imports(text, package, target, found.modules)
            if new != text:
                path.write_text(new, encoding="utf-8")
    return _left(package_dir, feature_package, package, found)


def _remove_empty(package_dir: Path, moves) -> None:
    for name in moves:
        folder = (package_dir / name).parent
        while folder != package_dir and folder.is_dir():
            shutil.rmtree(folder / "__pycache__", ignore_errors=True)
            if any(folder.iterdir()):
                break
            folder.rmdir()
            folder = folder.parent


def _left(package_dir, feature_package, package, found) -> list[str]:
    statics = [
        n.removeprefix("static/") for n in found.moves if n.startswith("static/")
    ]
    dotted = [f"{package}.{module}" for module in found.modules]
    notes = []
    for root in (package_dir, feature_package):
        for path in sorted(root.rglob("*")):
            if path.suffix not in (".py", ".html", ".js", ".css") or not path.is_file():
                continue
            shown = path.relative_to(root.parent).as_posix()
            text = path.read_text(encoding="utf-8", errors="replace")
            for number, line in enumerate(text.splitlines(), start=1):
                for static in statics:
                    if static in line:
                        notes.append(f"{shown}:{number} uses static/{static}")
                if any(re.search(rf"\b{re.escape(d)}\b", line) for d in dotted):
                    notes.append(f"{shown}:{number} names a module that moved")
    return notes
