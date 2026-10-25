"""npm's version ranges, evaluated in Python (SD-01).

product:validate checks a feature's ``peerDependencies`` and the shell
capabilities it declares against what the product's provider gives, and the
CI job that runs it installs Python and nothing else. So the ranges are read
here, the way npm reads them (https://github.com/npm/node-semver#ranges):
comparators (``>=5.2.0 <6``), caret, tilde, x-ranges (``5.x``, ``*``),
hyphen ranges (``5.2 - 5.3``) and alternatives with ``||``.

A prerelease version satisfies a range only when one of its comparators
names a prerelease of the same major, minor and patch, as in npm: ``^5.2.0``
does not take ``5.3.0-beta.1``.
"""

from __future__ import annotations

import re

_PART = r"(?:0|[1-9]\d*|[xX*])"
_PARTIAL = re.compile(
    rf"^v?({_PART})(?:\.({_PART})(?:\.({_PART})"
    r"(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?)?)?$"
)
_VERSION = re.compile(
    r"^v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$"
)
_COMPARATOR = re.compile(r"^(<=|>=|<|>|=|\^|~>?|)\s*(.+)$")
_HYPHEN = re.compile(r"^(\S+)\s+-\s+(\S+)$")


class Version:
    """A semver version, ordered as semver orders it."""

    def __init__(self, major: int, minor: int, patch: int, pre: tuple = ()):
        self.release = (major, minor, patch)
        self.pre = pre

    @classmethod
    def parse(cls, text: str) -> "Version":
        found = _VERSION.match(str(text).strip())
        if not found:
            raise ValueError(f"{text!r} is not a version")
        major, minor, patch, pre = found.groups()
        return cls(int(major), int(minor), int(patch), _identifiers(pre))

    def _key(self):
        # A release sorts after its prereleases; numeric identifiers sort
        # before alphanumeric ones, and among themselves by value.
        pre = tuple((0, p, "") if isinstance(p, int) else (1, 0, p) for p in self.pre)
        return (self.release, 0 if self.pre else 1, pre)

    def __lt__(self, other):
        return self._key() < other._key()

    def __le__(self, other):
        return self._key() <= other._key()

    def __eq__(self, other):
        return isinstance(other, Version) and self._key() == other._key()

    def __hash__(self):
        return hash(self._key())

    def __str__(self):
        text = ".".join(str(n) for n in self.release)
        return text + ("-" + ".".join(str(p) for p in self.pre) if self.pre else "")


def _identifiers(pre: str | None) -> tuple:
    if not pre:
        return ()
    return tuple(int(p) if p.isdigit() else p for p in pre.split("."))


def _partial(text: str):
    """``(major, minor, patch, pre)`` of a partial version; a missing or
    wildcard part is None."""
    found = _PARTIAL.match(text.strip())
    if not found:
        raise ValueError(f"{text!r} is not a version")
    parts = [None if p is None or p in "xX*" else int(p) for p in found.groups()[:3]]
    # Anything after a wildcard is a wildcard too: 1.x.3 is 1.x.
    for at in range(3):
        if parts[at] is None:
            parts[at + 1 :] = [None] * (2 - at)
            break
    return parts[0], parts[1], parts[2], _identifiers(found.group(4))


def _floor(major, minor, patch, pre=()) -> Version:
    return Version(major or 0, minor or 0, patch or 0, pre)


def _next_after(major, minor, patch) -> Version:
    """The first version past a partial: 1 → 2.0.0, 1.2 → 1.3.0."""
    if major is None:
        return None
    if minor is None:
        return Version(major + 1, 0, 0)
    if patch is None:
        return Version(major, minor + 1, 0)
    return Version(major, minor, patch + 1)


def _comparators(text: str) -> list[tuple[str, Version]]:
    """One simple range (``^5.2.0``, ``>=1 <2``, ``1.2 - 1.4``) as
    ``(operator, version)`` pairs that must all hold."""
    text = text.strip()
    hyphen = _HYPHEN.match(text)
    if hyphen:
        low, high = _partial(hyphen.group(1)), _partial(hyphen.group(2))
        found = [(">=", _floor(*low))]
        if high[2] is not None:
            found.append(("<=", _floor(*high)))
        elif high[0] is not None:
            found.append(("<", _next_after(*high[:3])))
        return found
    found = []
    for token in re.findall(r"(?:<=|>=|<|>|=|\^|~>?)?\s*[^\s<>=^~]+", text):
        match = _COMPARATOR.match(token.strip())
        operator, version = match.group(1), match.group(2)
        major, minor, patch, pre = _partial(version)
        found += _desugar(operator, major, minor, patch, pre)
    return found


def _desugar(operator, major, minor, patch, pre):
    if major is None:
        # * takes everything, and nothing is above or below it.
        if operator in (">", "<"):
            return [("<", Version(0, 0, 0))]
        return []
    floor = _floor(major, minor, patch, pre)
    if operator in ("", "="):
        if patch is not None:
            return [("=", floor)]
        return [(">=", floor), ("<", _next_after(major, minor, patch))]
    if operator in ("~", "~>"):
        ceiling = (
            Version(major + 1, 0, 0) if minor is None else Version(major, minor + 1, 0)
        )
        return [(">=", floor), ("<", ceiling)]
    if operator == "^":
        if major > 0 or minor is None:
            ceiling = Version(major + 1, 0, 0)
        elif minor > 0 or patch is None:
            ceiling = Version(0, minor + 1, 0)
        else:
            ceiling = Version(0, 0, patch + 1)
        return [(">=", floor), ("<", ceiling)]
    if operator == ">":
        if patch is None:
            return [(">=", _next_after(major, minor, patch))]
        return [(">", floor)]
    if operator == "<=":
        if patch is None:
            return [("<", _next_after(major, minor, patch))]
        return [("<=", floor)]
    return [(operator, floor)]


_HOLDS = {
    "=": lambda v, c: v == c,
    ">": lambda v, c: c < v,
    ">=": lambda v, c: c <= v,
    "<": lambda v, c: v < c,
    "<=": lambda v, c: v <= c,
}


def parse_range(text: str) -> list[list[tuple[str, Version]]]:
    """The alternatives of an npm range, each a list of comparators.
    Raises ValueError when it does not parse."""
    if not isinstance(text, str):
        raise ValueError(f"{text!r} is not a range")
    return [_comparators(part) for part in text.split("||")]


def satisfies(version: str, range_: str) -> bool:
    """Whether VERSION is in the npm range RANGE_. Raises ValueError when
    either does not parse."""
    candidate = Version.parse(version)
    for alternative in parse_range(range_):
        if not all(_HOLDS[op](candidate, bound) for op, bound in alternative):
            continue
        if not candidate.pre or any(
            bound.pre and bound.release == candidate.release for _, bound in alternative
        ):
            return True
    return False


def is_range(text) -> bool:
    """Whether TEXT is an npm range this module reads."""
    try:
        parse_range(text)
    except ValueError:
        return False
    return True
