"""Whether installing the features changed the framework or the CLI.

A product pins both in [tool.splent.runtime] and installs them first. A
feature that needs a newer one takes it along, and pip and uv replace what
was there and exit 0. Every other feature then runs on a framework it was
not released for, and what breaks looks like the fault of the feature that
was installed last.

The standard library and packaging only, both imported here: the test lab
(testing/lab_job.py) goes on using this after the product's own CLI has
taken the place of the one it was loaded from.
"""

from __future__ import annotations

import importlib
import importlib.metadata as md
from dataclasses import asdict, dataclass, field

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

CORE = ("splent_framework", "splent_cli")


@dataclass
class Move:
    package: str
    before: str
    after: str
    #: What refuses the version there was, as "<package> <version> needs <spec>".
    because: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


def installed() -> dict[str, str]:
    """{package: version} of the framework and the CLI installed now."""
    importlib.invalidate_caches()
    found = {}
    for package in CORE:
        try:
            found[package] = md.version(package)
        except md.PackageNotFoundError:
            continue
    return found


def _refusing(package: str, version: str) -> list[str]:
    """The installed packages whose requirements leave VERSION out."""
    wanted = canonicalize_name(package)
    found = {}
    for dist in md.distributions():
        name = dist.metadata["Name"]
        for text in dist.requires or []:
            try:
                requirement = Requirement(text)
            except InvalidRequirement:
                continue
            if canonicalize_name(requirement.name) != wanted:
                continue
            marker = requirement.marker
            if marker and not marker.evaluate({"extra": ""}):
                continue
            if not requirement.specifier.contains(version, prereleases=True):
                shown = canonicalize_name(name).replace("-", "_")
                found.setdefault(
                    shown, f"{shown} {dist.version} needs {requirement.specifier}"
                )
    return [found[name] for name in sorted(found)]


def moves(before: dict[str, str]) -> list[Move]:
    """What changed since BEFORE, an earlier answer of installed()."""
    now = installed()
    return [
        Move(package, was, now[package], _refusing(package, was))
        for package, was in before.items()
        if package in now and now[package] != was
    ]


def sentence(move: dict) -> str:
    """One line for a report: what moved, and what asked for it."""
    text = f"{move['package']} moved from {move['before']} to {move['after']}"
    return f"{text}, {'; '.join(move['because'])}" if move["because"] else text
