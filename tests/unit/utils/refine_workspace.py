"""Scratch SPLENT workspaces with refiners, for the refinement tests.

A feature is written the way feature:create lays it out (pyproject.toml and
src/<namespace>/<name>/), editable at the workspace root or pinned in
.splent_cache. A product lists them and links them under features/, with
relative links like product:sync makes, so the checks find them the way they
find the features of a real product.
"""

from __future__ import annotations

import os
import textwrap
from pathlib import Path

NS = "splent_io"
ORG = "splent-io"


def feature(
    ws: Path,
    name: str,
    *,
    version: str | None = None,
    refines: str | None = None,
    overrides: dict[str, list[str]] | None = None,
    models: dict[str, str] | None = None,
    routes: list[tuple[str, str]] | None = None,
    extensible: dict | None = None,
    provides_hooks: list[str] | None = None,
    blueprints: list[str] | None = None,
    models_py: str | None = None,
    templates: list[str] = (),
    modules: dict[str, str] | None = None,
    raw_refinement: str | None = None,
) -> Path:
    """Write one feature and return its root directory.

    ``overrides`` maps a category (templates, services, hooks) to targets,
    ``models`` maps a model to its mixin class, ``extensible`` is the
    feature's [tool.splent.contract.extensible] (models, services,
    templates, hooks, routes). ``models_py`` is the source of models.py and
    ``modules`` other files of the package by relative path.
    """
    if version:
        root = ws / ".splent_cache" / "features" / NS / f"{name}@{version}"
    else:
        root = ws / name
    pkg = root / "src" / NS / name
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("")

    lines = [
        "[project]",
        f'name = "{name}"',
        f'version = "{(version or "v0.1.0").lstrip("v")}"',
        "",
        "[tool.splent]",
        f'namespace = "{NS}"',
        "",
    ]
    contract_provides = {}
    if provides_hooks:
        contract_provides["hooks"] = provides_hooks
    if blueprints:
        contract_provides["blueprints"] = blueprints
    if contract_provides:
        lines.append("[tool.splent.contract.provides]")
        for key, values in contract_provides.items():
            lines.append(f"{key} = {_toml_list(values)}")
        lines.append("")
    if extensible is not None:
        lines.append("[tool.splent.contract.extensible]")
        for key in ("services", "templates", "models", "hooks"):
            lines.append(f"{key} = {_toml_list(extensible.get(key, []))}")
        lines.append(f"routes = {'true' if extensible.get('routes') else 'false'}")
        lines.append("")
    if raw_refinement is not None:
        lines.append(textwrap.dedent(raw_refinement).strip())
        lines.append("")
    elif refines:
        lines += ["[tool.splent.refinement]", f'refines = "{refines}"', ""]
        if models or routes:
            lines.append("[tool.splent.refinement.extends]")
            if models:
                items = ", ".join(
                    f'{{ target = "{t}", mixin = "{m}" }}' for t, m in models.items()
                )
                lines.append(f"models = [{items}]")
            if routes:
                items = ", ".join(
                    f'{{ blueprint = "{b}", module = "{m}" }}' for b, m in routes
                )
                lines.append(f"routes = [{items}]")
            lines.append("")
        if overrides:
            lines.append("[tool.splent.refinement.overrides]")
            for category, targets in overrides.items():
                items = ", ".join(f'{{ target = "{t}" }}' for t in targets)
                lines.append(f"{category} = [{items}]")
            lines.append("")
    (root / "pyproject.toml").write_text("\n".join(lines))

    if models_py is not None:
        (pkg / "models.py").write_text(textwrap.dedent(models_py).lstrip())
    for rel in templates:
        path = pkg / "templates" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{{# {name} {rel} #}}\n")
    for rel, source in (modules or {}).items():
        path = pkg / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(source).lstrip())
    return root


def product(
    ws: Path,
    name: str,
    entries: list[str],
    *,
    uvl: str | None = None,
    extra: str = "",
) -> Path:
    """Write a product listing ``entries`` and link each feature under
    features/. ``uvl`` is a product-local model ([tool.splent.uvl].file)."""
    root = ws / name
    root.mkdir(parents=True, exist_ok=True)
    listed = ", ".join(f'"{e}"' for e in entries)
    text = (
        f'[project]\nname = "{name}"\nversion = "1.0.0"\n\n'
        f"[tool.splent]\nfeatures = [{listed}]\n{extra}"
    )
    if uvl is not None:
        (root / "uvl").mkdir(exist_ok=True)
        (root / "uvl" / f"{name}.uvl").write_text(textwrap.dedent(uvl).lstrip())
        text += f'\n[tool.splent.uvl]\nfile = "{name}.uvl"\n'
    (root / "pyproject.toml").write_text(text)

    links = root / "features" / NS
    links.mkdir(parents=True, exist_ok=True)
    for entry in entries:
        bare = entry.split("/")[-1]
        feature_name, _, version = bare.partition("@")
        if version:
            target = ws / ".splent_cache" / "features" / NS / bare
        else:
            target = ws / feature_name
        if target.is_dir():
            os.symlink(os.path.relpath(target, links), links / bare)
    return root


def entry(name: str, version: str | None = None) -> str:
    return f"{ORG}/{name}@{version}" if version else f"{ORG}/{name}"


def uvl_model(root: str, features: list[str], constraints: list[str] = ()) -> str:
    """A UVL model whose features are all optional children of ``root``."""
    lines = ["features", f"    {root}", "        optional"]
    for short in features:
        lines.append(
            f"            {short} {{org '{ORG}', package 'splent_feature_{short}'}}"
        )
    if constraints:
        lines.append("constraints")
        lines += [f"    {c}" for c in constraints]
    return "\n".join(lines) + "\n"


def _toml_list(values) -> str:
    return "[" + ", ".join(f'"{v}"' for v in values) + "]"
