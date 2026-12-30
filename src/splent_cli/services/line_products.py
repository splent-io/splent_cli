"""Whether a line still allows the products there are, with their settings.

The features of a product are not all it chooses: a rule of the model may
compare what its [tool.splent.config] sets. Before a line moves, each product
known is checked with the model it would get and the parameters of the
features it would get, and what breaks is said with the rule and the values.
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Iterable, Mapping

from splent_cli.utils.uvl_diagnosis import why_not


def config_of(data: Mapping) -> dict:
    """The product's [tool.splent.config]."""
    splent = data.get("tool", {}).get("splent", {})
    config = splent.get("config", {}) if isinstance(splent, Mapping) else {}
    return dict(config) if isinstance(config, Mapping) else {}


def published_config(entry: Mapping) -> dict | None:
    """The settings of a product of the index at its last release, None when
    it cannot be read from here."""
    from splent_cli.services import remote

    if not entry.get("ref"):
        return None
    try:
        repository = remote.lookup(entry["ref"])
        text = repository.read_file("pyproject.toml", entry.get("version"))
        return None if text is None else config_of(tomllib.loads(text))
    except (remote.RemoteError, remote.BadReference, tomllib.TOMLDecodeError):
        return None


def broken_rules(
    uvl_path: str, features: Iterable[str], params: Mapping, config: Mapping
) -> list[str]:
    """What the model at UVL_PATH refuses of a product with FEATURES, by
    their names in it, and CONFIG. PARAMS are the declarations, by key."""
    from splent_cli.commands.uvl.uvl_utils import (
        flama_model,
        read_model_tree,
        write_csvconf_full,
    )
    from splent_cli.utils.uvl_params import numbers, selection

    tree = read_model_tree(uvl_path)
    selected = {tree.root, *features}
    held = {k: p for k, p in params.items() if p.short in selected}
    selected |= set(selection(tree, held, dict(config)))
    for name in list(selected):
        for parent in tree.ancestors(name):
            if parent in selected or tree.package(parent):
                break
            selected.add(parent)
    values = numbers(tree, held, dict(config))
    conf = write_csvconf_full(sorted({tree.root, *tree.parents}), selected)
    try:
        if flama_model(uvl_path).satisfiable_configuration(conf, numbers=values):
            return []
    finally:
        os.remove(conf)
    return why_not(uvl_path, selected, values) or ["the model does not allow it"]
