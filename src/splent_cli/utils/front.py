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

from dataclasses import dataclass
from pathlib import Path

import click

from splent_cli.utils.front_marks import MARKS, front_marks

#: What a multipart form adds around the file it carries.
_FORM_ROOM = 1024 * 1024
_APP_CAP = "MAX_CONTENT_LENGTH"

#: The layer product:params gives a setting worked out here.
WORKED = "features"


@dataclass
class Worked:
    """A setting of the server in front, and what it was worked out from."""

    key: str
    value: str  # as the environment carries it
    #: (feature, what it asks): ("media", "MEDIA_MAX_UPLOAD_SIZE = 100M").
    sources: list[tuple[str, str]]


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


def _fill_limits(params: dict, env: dict) -> list[Worked]:
    from splent_framework.params.schema import parse_size

    limits = [key for key, param in params.items() if _front(param) == "request_limit"]
    if not limits:
        return []
    asked = _asked_sizes(params, env)
    unlimited = sorted(key for key, size in asked.items() if size is None)
    largest = max((key for key in asked if asked[key]), key=asked.get, default=None)
    filled = []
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
            value = _size_text(asked[largest] + _FORM_ROOM)
            owner = params[largest].short if largest in params else "app"
            why = f"{largest} = {_size_text(asked[largest])}"
            filled.append(Worked(key, value, [(owner, why)]))
    return filled


def limits_of(params: dict, product_config: dict) -> dict[str, str]:
    """The limits a product with PRODUCT_CONFIG leaves to be worked out, by
    key. None of them when the sizes do not fit: the build says which."""
    from splent_framework.params.schema import PLACEHOLDER, env_text

    env = {}
    for key, value in product_config.items():
        if value == PLACEHOLDER or not (key in params or key == _APP_CAP):
            continue
        env[key] = env_text(params[key], value) if key in params else str(value)
    try:
        return {w.key: w.value for w in _fill_limits(params, env)}
    except click.ClickException:
        return {}


def _fill_paths(params: dict, env: dict, marks: dict) -> list[Worked]:
    from splent_framework.params.schema import env_text

    filled = []
    for key, param in params.items():
        if _front(param) not in MARKS:
            continue
        from splent_framework.front import path_pattern

        # What the product wrote stays: a path it serves without a view.
        written = param.convert(env[key]) if env.get(key, "").strip() else []
        asked = marks[_front(param)]
        paths = {path_pattern(rule) for _, rule in asked}
        value = env_text(param, [*written, *sorted(paths - set(written))])
        filled.append(Worked(key, value, asked))
    return filled


def product_marks(features, product_path: str) -> dict[str, list[tuple[str, str]]]:
    """Who asks for each mark, and at which address, as (feature, address):
    the features by their contracts, and the product's own views."""
    found = {mark: set() for mark in MARKS}
    for feature in features:
        for mark in MARKS:
            rules = feature.front.get(mark, [])
            rules = rules if isinstance(rules, list) else []
            found[mark].update((feature.short, rule) for rule in rules)
    source = Path(product_path) / "src"
    if source.is_dir():
        for mark, rules in front_marks(source).items():
            found[mark].update(("the product", rule) for rule in rules)
    return {mark: sorted(asked) for mark, asked in found.items()}


def worked_out(features, env: dict, product_path: str) -> list[Worked]:
    """The settings of the server in front that ENV, the product's merged
    environment, leaves to be worked out. ClickException when one it sets is
    too small for what the app takes."""
    from splent_cli.utils.feature_params import params_by_key

    params = params_by_key(features)
    if not any(_front(p) in ("request_limit", *MARKS) for p in params.values()):
        return []
    marks = product_marks(features, product_path)
    return [*_fill_limits(params, env), *_fill_paths(params, env, marks)]


def front_settings(features, env: dict, product_path: str) -> dict[str, str]:
    """:func:`worked_out`, as the environment holds it."""
    return {w.key: w.value for w in worked_out(features, env, product_path)}


def explain(
    features, resolved, product_config: dict, environment: dict, product_path: str
) -> list[Worked]:
    """:func:`worked_out` for product:params, which RESOLVED each value.

    The entries of RESOLVED that only carry an answer get its layer,
    :data:`WORKED`. The environment may hold an earlier answer, or none yet,
    and neither is taken for a decision: what counts is what the product
    writes in PRODUCT_CONFIG, its [tool.splent.config].
    """
    from splent_cli.utils.feature_params import ENVIRONMENT, PRODUCT
    from splent_framework.params.schema import env_text

    sizes = {k: v for k, v in environment.items() if k == _APP_CAP and v}
    decided = {}
    for r in resolved:
        front = _front(r.param)
        if not front or r.problem:
            continue
        if front == "request_size" and r.value is not None:
            sizes[r.param.key] = env_text(r.param, r.value)
        elif front != "request_size" and r.param.key in product_config:
            decided[r.param.key] = env_text(r.param, product_config[r.param.key])

    answers = {w.key: w for w in worked_out(features, sizes | decided, product_path)}
    for r in resolved:
        key = r.param.key
        if key in answers:
            if r.layer != ENVIRONMENT or r.value == answers[key].value:
                r.value, r.layer, r.drift = answers[key].value, WORKED, False
        elif key in decided and r.layer == ENVIRONMENT:
            # The limit the product sets now, over the one merged before it.
            before = {w.key: w.value for w in worked_out(features, sizes, product_path)}
            if r.value == before.get(key):
                r.value, r.layer, r.drift = product_config[key], PRODUCT, False
    return list(answers.values())
