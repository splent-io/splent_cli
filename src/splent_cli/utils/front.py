"""What a product's features need of the server in front, given to it.

A feature says what it needs without knowing who gives it: a size its
requests have to fit (``front = "request_size"`` in its
[tool.splent.config_schema]) and the views that take long or are a form to
guard (:mod:`splent_cli.utils.front_marks`). The feature that runs the server
declares, in the same words, the settings it takes that from
(``request_limit``, ``long_request``, ``guarded_form``). Here the product's
answers are added up and written to those settings, whatever feature they
are of: this module names none.

product:env --merge and product:build both call it, once the product's own
settings are in, since a size is the one the product chose.
"""

from __future__ import annotations

from pathlib import Path

import click

from splent_cli.utils.front_marks import MARKS, front_marks

#: What a multipart form adds around the file it carries.
_FORM_ROOM = 1024 * 1024
_APP_CAP = "MAX_CONTENT_LENGTH"


def _front(param) -> str:
    # A framework from before 1.48 declares no such thing.
    return getattr(param, "front", "")


def _size_text(size: int) -> str:
    """``size`` in whole megabytes, rounded up: ``101M``."""
    return f"{-(-size // _FORM_ROOM)}M"


def _asked_sizes(params: dict, env: dict) -> dict[str, int | None]:
    """The size each setting asks for, in bytes, None for one without limit."""
    from splent_framework.configuration.default_config import (
        DEFAULT_MAX_CONTENT_LENGTH,
    )
    from splent_framework.params.schema import MISSING, parse_size

    asked = {_APP_CAP: DEFAULT_MAX_CONTENT_LENGTH}
    keys = [key for key, param in params.items() if _front(param) == "request_size"]
    for key in [_APP_CAP, *keys]:
        raw = env.get(key, "")
        if not raw.strip():
            default = params[key].default if key in params else MISSING
            if default is not MISSING:
                asked[key] = default
            continue
        try:
            asked[key] = parse_size(raw)
        except ValueError as e:
            raise click.ClickException(f"{key}: {e}") from None
    return asked


def _fill_limits(params: dict, env: dict) -> dict[str, str]:
    from splent_framework.params.schema import parse_size

    limits = [key for key, param in params.items() if _front(param) == "request_limit"]
    if not limits:
        return {}
    asked = _asked_sizes(params, env)
    unlimited = sorted(key for key, size in asked.items() if size is None)
    largest = max((key for key in asked if asked[key]), key=asked.get, default=None)
    filled = {}
    for key in limits:
        if env.get(key, "").strip():
            try:
                limit = parse_size(env[key])
            except ValueError as e:
                raise click.ClickException(f"{key}: {e}") from None
            if limit is not None and largest and limit < asked[largest]:
                raise click.ClickException(
                    f"{key} is {env[key]}, and {largest} accepts up to "
                    f"{_size_text(asked[largest])}: the server in front would "
                    f"refuse what the app takes. Raise {key}, or leave it out "
                    "and it is worked out."
                )
        elif unlimited:
            raise click.ClickException(
                f"{', '.join(unlimited)} has no limit, and the server in front "
                f"needs one. Set {key} in the product's [tool.splent.config] "
                "to the largest request it takes, such as 2G."
            )
        elif largest:
            filled[key] = _size_text(asked[largest] + _FORM_ROOM)
    return filled


def _fill_paths(params: dict, env: dict, marks: dict) -> dict[str, str]:
    from splent_framework.params.schema import env_text

    filled = {}
    for key, param in params.items():
        if _front(param) not in MARKS:
            continue
        from splent_framework.front import path_pattern

        # What the product wrote stays: a path it serves without a view.
        written = param.convert(env[key]) if env.get(key, "").strip() else []
        paths = {path_pattern(rule) for rule in marks.get(_front(param), ())}
        filled[key] = env_text(param, [*written, *sorted(paths - set(written))])
    return filled


def product_marks(features, product_path: str) -> dict[str, list[str]]:
    """The addresses each mark asks for in the whole product: the ones in the
    contracts of its features, and the ones of its own views."""
    found = {mark: set() for mark in MARKS}
    for feature in features:
        for mark in MARKS:
            rules = feature.front.get(mark, [])
            found[mark].update(rules if isinstance(rules, list) else [])
    source = Path(product_path) / "src"
    if source.is_dir():
        for mark, rules in front_marks(source).items():
            found[mark].update(rules)
    return {mark: sorted(rules) for mark, rules in found.items()}


def front_settings(features, env: dict, product_path: str) -> dict[str, str]:
    """The settings of the server in front that ENV, the product's merged
    environment, leaves to be worked out. ClickException when one it sets is
    too small for what the app takes."""
    from splent_cli.utils.feature_params import params_by_key

    params = params_by_key(features)
    if not any(_front(p) in ("request_limit", *MARKS) for p in params.values()):
        return {}
    marks = product_marks(features, product_path)
    return {**_fill_limits(params, env), **_fill_paths(params, env, marks)}
