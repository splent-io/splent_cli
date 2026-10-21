"""A feature's requirement on another feature, as its contract writes it.

``[tool.splent.contract.requires]`` names other features by their short name.
An entry may carry a PEP 440 specifier after the name, for a feature that
calls an API another feature added in a given release::

    features = ["auth>=1.20.0", "media"]

The specifier is a floor (or a range) on the release of the other feature a
product may pin. product:validate checks it, feature:contract keeps it when
it rewrites the contract, and everything that reads these lists for the
names goes through :func:`requirement_name`, so a specifier never reaches a
comparison of names.
"""

import re
from dataclasses import dataclass

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

# The name runs up to the first character a specifier can start with.
_SPLIT = re.compile(r"^\s*([^\s<>=!~;,\[@]+)\s*(.*?)\s*$", re.DOTALL)


@dataclass(frozen=True)
class FeatureRequirement:
    name: str
    #: The specifier as written, without spaces ("" when there is none).
    specifier: str = ""

    def __str__(self) -> str:
        return f"{self.name}{self.specifier}"


def _split(entry) -> tuple[str, str]:
    text = entry if isinstance(entry, str) else ""
    m = _SPLIT.match(text)
    if not m:
        # Nothing before the specifier (">=1.0"), or nothing at all.
        return "", "".join(text.split())
    return m.group(1), "".join(m.group(2).split())


def requirement_name(entry) -> str:
    """The feature an entry names: ``auth`` for ``auth>=1.20.0`` and ``auth``."""
    return _split(entry)[0]


def requirement_names(entries) -> list[str]:
    """The names of a requires list, in order, skipping what is not a string."""
    if not isinstance(entries, list):
        return []
    return [requirement_name(e) for e in entries if isinstance(e, str)]


def specifier_text(entry) -> str:
    """The specifier an entry carries, without spaces, or ``""``."""
    return _split(entry)[1]


def parse_requirement(entry) -> FeatureRequirement:
    """``entry`` as a :class:`FeatureRequirement`.

    Raises ValueError when it names no feature or its specifier is not PEP
    440, with a message that says which.
    """
    name, spec = _split(entry)
    if not name:
        raise ValueError(f"'{entry}' names no feature")
    if spec:
        try:
            SpecifierSet(spec)
        except InvalidSpecifier:
            raise ValueError(
                f"'{entry}' carries '{spec}', which is not a PEP 440 version "
                "specifier such as >=1.20.0"
            ) from None
    return FeatureRequirement(name, spec)


def invalid_requirements(entries) -> list[str]:
    """Why each entry of a requires list that does not parse is wrong."""
    problems = []
    for entry in entries if isinstance(entries, list) else []:
        try:
            parse_requirement(entry)
        except ValueError as e:
            problems.append(str(e))
    return problems


def satisfies(specifier: str, version: str) -> bool | None:
    """Whether ``version`` (``v1.20.0`` or ``1.20.0``) meets ``specifier``.

    None when either cannot be read. Pre-releases count, so a floor of
    1.20.0 is met by 1.21.0rc1, which is what a product pinning it runs.
    """
    try:
        return SpecifierSet(specifier).contains(Version(version), prereleases=True)
    except (InvalidSpecifier, InvalidVersion, TypeError):
        return None


def with_specifiers(names, *sources) -> list[str]:
    """Each of ``names`` once, sorted, carrying the first specifier one of
    ``sources`` (requires lists, in order of precedence) gives it."""
    specs: dict[str, str] = {}
    for source in sources:
        for entry in source if isinstance(source, list) else []:
            if not isinstance(entry, str):
                continue
            name, spec = _split(entry)
            if spec and name not in specs:
                specs[name] = spec
    return sorted(f"{name}{specs.get(name, '')}" for name in set(names))
