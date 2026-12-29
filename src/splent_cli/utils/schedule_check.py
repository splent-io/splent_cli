"""The periodic jobs of a product, checked without building its app.

A feature declares its jobs in [tool.splent.schedule] and the product
decides about them under the same table (splent_framework.schedule.jobs).
The same parsing the boot uses runs here, with each feature's commands as
its contract lists them, so a job that names a command the feature does not
have, a cron that cannot be read or a product decision about a job nobody
declares is said before a release, not in a log after a deploy.
"""

from __future__ import annotations

import os
import tomllib

from splent_cli.services import compose
from splent_cli.utils.feature_utils import (
    read_all_feature_entries,
    read_features_from_data,
)
from splent_cli.utils import project_toml
from splent_cli.utils.refs import bare_name


def _commands(splent: dict) -> list[str]:
    contract = splent.get("contract", {})
    provides = contract.get("provides", {}) if isinstance(contract, dict) else {}
    commands = provides.get("commands", []) if isinstance(provides, dict) else []
    return [c for c in commands if isinstance(c, str)]


def feature_problems(feature: str, splent: dict, commands=None) -> list[str]:
    """What is wrong with the jobs of one feature, from its [tool.splent]
    table. ``commands`` defaults to the ones its contract lists."""
    from splent_framework.schedule import parse_feature_schedule

    if commands is None:
        commands = _commands(splent)
    _, errors = parse_feature_schedule(feature, splent.get("schedule"), commands)
    return errors


def product_problems(workspace: str, data: dict, env: str | None = None) -> list[str]:
    """What is wrong with the jobs of a product's features, for the features
    of ``env`` (or all of them), and with what the product decides."""
    from splent_framework.schedule import build_schedule

    entries = (
        read_features_from_data(data, env) if env else read_all_feature_entries(data)
    )
    declared: dict = {}
    commands: dict = {}
    for entry in entries:
        clean = compose.normalize_feature_ref(entry)
        name = bare_name(clean)
        path = os.path.join(compose.feature_dir(workspace, clean), "pyproject.toml")
        try:
            with open(path, "rb") as handle:
                feature = project_toml.load(handle)
        except (OSError, tomllib.TOMLDecodeError):
            continue  # its declarations are said missing by the other checks
        splent = feature.get("tool", {}).get("splent", {})
        splent = splent if isinstance(splent, dict) else {}
        declared[name] = splent.get("schedule")
        from splent_framework.schedule import feature_short

        commands[feature_short(name)] = _commands(splent)
    splent = data.get("tool", {}).get("splent", {})
    product = splent.get("schedule") if isinstance(splent, dict) else None
    problems = list(build_schedule(declared, product, commands).errors)
    problems += _timezone_problems(splent if isinstance(splent, dict) else {})
    return problems


def _timezone_problems(splent: dict) -> list[str]:
    """SCHEDULE_TIMEZONE in [tool.splent.config], when the product sets one
    the system does not know: the app would log it and run the jobs on UTC."""
    config = splent.get("config")
    name = config.get("SCHEDULE_TIMEZONE") if isinstance(config, dict) else None
    if not name:
        return []
    try:
        from splent_framework.schedule import TimezoneError, zone_named
    except ImportError:  # a framework before 1.37 has no such setting
        return []
    try:
        zone_named(str(name))
    except TimezoneError as exc:
        return [f"SCHEDULE_TIMEZONE in [tool.splent.config]: {exc}"]
    return []
