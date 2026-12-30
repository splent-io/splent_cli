"""Commands do not know which forge a feature lives on.

Everything about hosts, their APIs and their tokens sits behind
``services.remote``, the way Go keeps every code host behind
``modfetch.Lookup``. This test is the contract that keeps it there, in the
spirit of import-linter: outside the modules below, no code imports the
forge internals, calls the forge half of ``registry``, or names a vendor.

When a command needs something from a host that the facade does not offer,
add it to ``services/remote.py``. Do not reach past it.
"""

import ast
import re
from pathlib import Path

import splent_cli

SRC = Path(splent_cli.__file__).parent

#: The facade and what it hides. ``feature_utils`` reads and writes feature
#: references, so it may split the host off one; ``host_ci`` writes the CI
#: files each host reads; ``whereabouts`` finds the host a
#: reference leaves out; ``proc`` hands every
#: subprocess the credentials of all hosts.
BEHIND_THE_FACADE = {
    "services/remote.py",
    "services/host_ci.py",
    "services/registry.py",
    "services/whereabouts.py",
    "utils/forge.py",
    "utils/git_url.py",
    "utils/feature_utils.py",
    "utils/proc.py",
}

HIDDEN_MODULES = ("splent_cli.utils.forge", "splent_cli.utils.git_url")

#: The half of ``registry`` that talks to forges. PyPI and container
#: registries stay public: they are not where features live.
FORGE_CALLS = {
    "github_token",
    "rate_limit_hint",
    "github_json",
    "list_org_repos",
    "fetch_repo",
    "fetch_file",
    "list_tags",
    "list_semver_tags",
    "latest_semver_tag",
    "github_user",
    "github_rate_limit",
    "create_fork",
    "github_tag_exists",
    "github_release_by_tag",
    "list_release_tags",
    "github_create_release",
}

VENDOR = re.compile(r"github|gitlab|gitea|forgejo", re.IGNORECASE)

#: Strings that name a vendor on purpose, each with its reason.
ALLOWED_STRINGS = {
    # Old spellings kept as hidden aliases so existing scripts keep working.
    "--no-github",
    "github",
    "note: --no-github is now --no-forge. The old name still works.",
}

#: Generated CI lives where the forge that runs it reads it.
ALLOWED_PATTERNS = (re.compile(r"\.forgejo/workflows"),)


def _docstrings(tree: ast.AST) -> set[int]:
    found = set()
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
            ):
                found.add(id(body[0].value))
    return found


def _allowed(text: str) -> bool:
    if text.strip() in ALLOWED_STRINGS:
        return True
    return any(p.search(text) for p in ALLOWED_PATTERNS)


def _violations(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docs = _docstrings(tree)
    found = []
    for node in ast.walk(tree):
        line = getattr(node, "lineno", 0)
        if isinstance(node, ast.ImportFrom) and node.module:
            names = {a.name for a in node.names}
            if node.module in HIDDEN_MODULES or (
                node.module == "splent_cli.utils" and names & {"forge", "git_url"}
            ):
                found.append(f"{line}: imports {node.module} {sorted(names)}")
            if node.module == "splent_cli.services.registry" and names & FORGE_CALLS:
                found.append(
                    f"{line}: imports {sorted(names & FORGE_CALLS)} from registry"
                )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in HIDDEN_MODULES:
                    found.append(f"{line}: imports {alias.name}")
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id == "registry" and node.attr in FORGE_CALLS:
                found.append(f"{line}: registry.{node.attr}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if (
                id(node) not in docs
                and VENDOR.search(node.value)
                and not _allowed(node.value)
            ):
                found.append(f"{line}: names a vendor in {node.value[:50]!r}")
        elif isinstance(node, ast.Name) and VENDOR.search(node.id):
            found.append(f"{line}: names a vendor in {node.id}")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if VENDOR.search(node.name):
                found.append(f"{line}: names a vendor in {node.name}")
        elif isinstance(node, ast.arg) and VENDOR.search(node.arg):
            found.append(f"{line}: names a vendor in {node.arg}")
    return found


def test_only_the_facade_knows_about_forges():
    report = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        if rel in BEHIND_THE_FACADE:
            continue
        for v in _violations(path):
            report.append(f"{rel}:{v}")
    assert not report, (
        "Go through splent_cli.services.remote instead:\n  " + "\n  ".join(report)
    )
