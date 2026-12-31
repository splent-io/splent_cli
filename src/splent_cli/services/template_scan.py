"""Read the product's own templates against the versions it pins.

A product's templates render on the framework its image installs, which is
the release ``[tool.splent.runtime]`` pins and not the working copy a
development container mounts. A template that calls a global of a later
framework therefore works in development and answers 500 in production.

A product may also replace a feature's template with a copy at the same
path. ``product:override`` writes on the first line of the copy which
release it came from and the digest of the original, so a later release that
changes the original is noticed here.

Nothing is rendered or imported.
"""

from __future__ import annotations

import dataclasses
import hashlib
import re
from pathlib import Path

#: The framework's Jinja globals (managers/jinja_manager.py) and the first
#: release with each. One missing here is not checked.
GLOBALS_SINCE: dict[str, str] = {
    "get_assets": "1.7.0",
    "localized": "1.13.0",
    "feature_setting": "1.14.0",
    "feature_settings": "1.14.0",
    "has_endpoint": "1.15.0",
    "render_template_hooks": "1.15.0",
    "csp_nonce": "1.20.0",
    "menu": "1.20.0",
    "menu_sections": "1.20.0",
    "shell": "1.20.0",
    "user_menu": "1.20.0",
    "user_menu_sections": "1.20.0",
    "param": "1.22.0",
    "has_role": "1.23.0",
    "feature_script": "1.28.0",
    "feature_style": "1.28.0",
    "render_assets": "1.28.0",
    "empty_state": "1.30.0",
    "external_url_for": "1.30.0",
    "icon": "1.30.0",
    "menu_slot": "1.30.0",
    "pager": "1.30.0",
    "delete_button": "1.44.0",
    "flashes": "1.44.0",
    "field_inputs": "1.50.0",
    "field_values": "1.50.0",
    "deadline_text": "1.50.0",
    "is_open": "1.50.0",
    "period_picker": "1.50.0",
    "person_name": "1.50.0",
    "person_url": "1.50.0",
    "role_label": "1.50.0",
}

_HEADER = re.compile(
    r"\{#-? splent: copied from (?P<ref>\S+) (?P<digest>[0-9a-f]{12}) -?#\}\n?"
)


@dataclasses.dataclass(frozen=True)
class NewerGlobal:
    """A call to a global the pinned framework does not have."""

    path: str
    line: int
    name: str
    since: str


@dataclasses.dataclass(frozen=True)
class Copy:
    """A template of the product at the path of a feature's."""

    path: str
    feature: str
    recorded: str | None  # the reference in the header, None without one
    changed: bool  # the original is no longer the one that was copied


@dataclasses.dataclass
class TemplateScan:
    framework: str | None = None
    templates: int = 0
    newer: list[NewerGlobal] = dataclasses.field(default_factory=list)
    copies: list[Copy] = dataclasses.field(default_factory=list)
    unparsed: list[str] = dataclasses.field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.newer


def digest(text: str) -> str:
    """Twelve hex digits of TEXT, whatever its line endings."""
    return hashlib.sha256(text.replace("\r\n", "\n").encode()).hexdigest()[:12]


def header(reference: str, original: str) -> str:
    """The first line of a copy. It strips its own newline when rendered."""
    return f"{{#- splent: copied from {reference} {digest(original)} -#}}\n"


def read_header(text: str) -> tuple[str, str] | None:
    """``(reference, digest)`` of a copy, or None."""
    match = _HEADER.match(text)
    return (match["ref"], match["digest"]) if match else None


def without_header(text: str) -> str:
    return _HEADER.sub("", text, count=1) if _HEADER.match(text) else text


def product_templates(product_dir: str | Path) -> Path:
    from splent_cli.utils.workspace_entities import package_of

    return Path(product_dir) / "src" / package_of(product_dir) / "templates"


def feature_templates(feature_dir: str | Path) -> list[Path]:
    """The templates/ of the feature's package, ``src/<org>/<name>/``."""
    return sorted(Path(feature_dir).glob("src/*/*/templates"))


def _lower_bound(spec) -> str | None:
    """The oldest framework the pin may install, None when it names none."""
    from packaging.specifiers import InvalidSpecifier, SpecifierSet
    from packaging.version import InvalidVersion, Version

    text = str(spec or "").strip()
    try:
        return str(Version(text))
    except InvalidVersion:
        pass
    try:
        bounds = [
            Version(s.version.removesuffix(".*"))
            for s in SpecifierSet(text)
            if s.operator in ("==", ">=", "~=", ">")
        ]
    except (InvalidSpecifier, InvalidVersion):
        return None
    return str(max(bounds)) if bounds else None


def called_globals(source: str) -> list[tuple[str, int]]:
    """``(name, line)`` of every framework global SOURCE calls.

    A name the template sets, imports or defines as a macro is its own, and
    one it tests with ``is defined`` is written for a framework without it.
    """
    from jinja2 import nodes

    from splent_cli.commands.feature.feature_release import _template_env

    tree = _template_env().parse(source)
    own = {n.name for n in tree.find_all(nodes.Name) if n.ctx != "load"}
    own |= {macro.name for macro in tree.find_all(nodes.Macro)}
    for statement in tree.find_all(nodes.FromImport):
        own |= {n if isinstance(n, str) else n[1] for n in statement.names}
    own |= {
        test.node.name
        for test in tree.find_all(nodes.Test)
        if test.name in ("defined", "undefined") and isinstance(test.node, nodes.Name)
    }
    return sorted(
        {
            (call.node.name, call.lineno)
            for call in tree.find_all(nodes.Call)
            if isinstance(call.node, nodes.Name)
            and call.node.name in GLOBALS_SINCE
            and call.node.name not in own
        },
        key=lambda found: (found[1], found[0]),
    )


def scan(product_dir: str | Path, data: dict, features: dict[str, str]) -> TemplateScan:
    """The templates of the product, for the pyproject DATA.

    FEATURES maps each feature's package to the directory the product loads
    it from. Only the product's templates are read: a feature declares the
    framework it needs in its own dependencies.
    """
    from jinja2 import TemplateSyntaxError
    from packaging.version import Version

    runtime = data.get("tool", {}).get("splent", {}).get("runtime") or {}
    result = TemplateScan(framework=_lower_bound(runtime.get("splent_framework")))
    root = product_templates(product_dir)
    if not root.is_dir():
        return result

    originals = {
        name: feature_templates(directory) for name, directory in features.items()
    }
    for path in sorted(p for p in root.rglob("*.html") if p.is_file()):
        relative = path.relative_to(root).as_posix()
        try:
            source = path.read_text(encoding="utf-8")
            calls = called_globals(source)
        except (OSError, UnicodeDecodeError, TemplateSyntaxError):
            result.unparsed.append(relative)
            continue
        result.templates += 1
        if result.framework:
            result.newer += [
                NewerGlobal(relative, line, name, GLOBALS_SINCE[name])
                for name, line in calls
                if Version(GLOBALS_SINCE[name]) > Version(result.framework)
            ]
        recorded = read_header(source)
        for name, roots in originals.items():
            original = next(
                (r / relative for r in roots if (r / relative).is_file()), None
            )
            if original is None:
                continue
            changed = bool(recorded) and recorded[1] != digest(
                original.read_text(encoding="utf-8")
            )
            result.copies.append(
                Copy(relative, name, recorded[0] if recorded else None, changed)
            )
    return result
