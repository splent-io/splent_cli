"""The model a feature publishes, feature.uvl, checked before it goes out.

A line takes it as it is, next to the ones of other features, so it has to
stand by itself: a tree that starts at the feature, whose nodes are values of
its own settings and carry its name, and that names nobody else.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import click

from splent_cli.services.line_model import FEATURE_MODEL, imported
from splent_cli.utils.refs import short_name


def problems(root: str | Path, name: str) -> list[str]:
    """What is wrong with the model of the feature NAME at ROOT. Nothing when
    it publishes none."""
    from splent_framework.params.schema import read_pyproject

    from splent_cli.commands.uvl.uvl_utils import read_model_tree
    from splent_cli.utils import project_toml
    from splent_cli.utils.feature_params import WARNING, FeatureDeclaration
    from splent_cli.utils.uvl_params import check_model

    path = Path(root) / FEATURE_MODEL
    if not path.is_file():
        return []
    short = short_name(name)
    try:
        if imported(path):
            return ["It imports others, and a feature names no other."]
        tree = read_model_tree(str(path))
        with open(Path(root) / "pyproject.toml", "rb") as f:
            declared = read_pyproject(name, project_toml.load(f))
    except click.ClickException as e:
        return [e.format_message()]
    except (OSError, tomllib.TOMLDecodeError) as e:
        return [str(e)]
    except Exception as e:  # noqa: BLE001 - what flamapy says of a model it cannot read
        return [f"It could not be read: {e}"]

    found = []
    if tree.root != short:
        found.append(f"It starts at {tree.root}, and has to start at {short}.")
    if tree.package(tree.root) != name:
        found.append(f"{tree.root} has to have the package '{name}'.")
    for node in sorted(tree.parents):
        if tree.package(node):
            found.append(f"{node} has a package, and only {short} is a feature here.")
        if not re.match(rf"{re.escape(short)}_", node):
            found.append(
                f"{node} has to start with {short}_, since a line has it next to "
                "the nodes of other features."
            )
    feature = FeatureDeclaration(name, name, str(root), True, declared)
    found += [
        f.message for f in check_model(tree, [feature], {}) if f.severity == WARNING
    ]
    return found
