"""Every module-level import of splent_cli is something a clean install has.

`splent` imports every command module at startup, so a single third-party
import that pyproject.toml does not declare breaks the whole CLI, `--help`
included, for anyone who installs it with pip into a fresh environment.
splent_cli 1.23.0 shipped exactly that: `from dotenv import load_dotenv` in
cli.py and splent_framework imported by a dozen command modules, neither of
them declared. The development image hid it, because it installs the
framework (and with it python-dotenv) before the CLI.

This test reads the source rather than the installed environment, so it
catches the mistake on a developer machine where everything happens to be
installed already.
"""

import ast
import re
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / "splent_cli"

# Distribution (as declared in pyproject.toml) -> the import names it provides.
# splent_framework also brings the Flask stack the database commands use
# directly; the CLI relies on it through the framework on purpose, since those
# commands only make sense against the framework's app.
PROVIDES = {
    "click": {"click"},
    "jinja2": {"jinja2"},
    "packaging": {"packaging"},
    "python-dotenv": {"dotenv"},
    "pyyaml": {"yaml"},
    "requests": {"requests"},
    "splent-framework": {"splent_framework", "flask", "flask_migrate", "sqlalchemy"},
    "tomli-w": {"tomli_w"},
}


def _normalize(dist: str) -> str:
    return re.sub(r"[-_.]+", "-", dist).lower()


def _declared() -> set[str]:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    return {
        _normalize(re.split(r"[\s<>=!~;\[]", dep, maxsplit=1)[0])
        for dep in project["dependencies"]
    }


def _guarded(node: ast.stmt) -> bool:
    """A top-level ``try`` that handles ImportError marks an optional import."""
    if not isinstance(node, ast.Try):
        return False
    for handler in node.handlers:
        names = []
        if isinstance(handler.type, ast.Name):
            names = [handler.type.id]
        elif isinstance(handler.type, ast.Tuple):
            names = [e.id for e in handler.type.elts if isinstance(e, ast.Name)]
        if {"ImportError", "ModuleNotFoundError", "Exception"} & set(names):
            return True
    return False


def _module_level_imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    roots: set[str] = set()
    for node in tree.body:
        if _guarded(node):
            continue
        for sub in ast.walk(node) if isinstance(node, (ast.If, ast.Try)) else [node]:
            if isinstance(sub, ast.Import):
                roots.update(alias.name.split(".")[0] for alias in sub.names)
            elif isinstance(sub, ast.ImportFrom) and sub.level == 0 and sub.module:
                roots.add(sub.module.split(".")[0])
    return roots


def test_every_declared_dependency_is_mapped():
    unmapped = _declared() - set(PROVIDES)
    assert not unmapped, (
        f"Add {sorted(unmapped)} to PROVIDES with the import names they provide"
    )


# mutmut runs the suite on a copy in mutants/ whose modules import mutmut.
@pytest.mark.skipif(ROOT.name == "mutants", reason="mutated source")
def test_module_level_imports_are_declared():
    declared = _declared()
    available = {"splent_cli"} | set(sys.stdlib_module_names)
    for dist in declared:
        available |= PROVIDES.get(dist, set())

    offenders = {}
    for path in sorted(SRC.rglob("*.py")):
        missing = _module_level_imports(path) - available
        if missing:
            offenders[str(path.relative_to(ROOT))] = sorted(missing)

    assert not offenders, (
        "Imported at module level but not declared in pyproject.toml "
        f"[project].dependencies: {offenders}"
    )


def test_the_check_sees_an_undeclared_import(tmp_path):
    """The check itself would have caught 1.23.0's `from dotenv import ...`."""
    module = tmp_path / "cli.py"
    module.write_text("import os\nfrom dotenv import load_dotenv\n")
    assert _module_level_imports(module) == {"os", "dotenv"}
    assert "dotenv" not in PROVIDES["click"]
