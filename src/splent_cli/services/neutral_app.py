"""The neutral app a feature's tests run in when no product should decide them.

feature:test runs a feature's tests in the active product's app, which loads
everything that product is: its templates, its config.py, its error
handlers, its .env (MEDIA_PUBLIC_GALLERY=false, a site name, the forms it
protects). That is the right test of the product, and the wrong gate for a
release of a feature in the catalogue: a template of the same name or a
setting of one product failed the tests of a feature other products use,
and a feature the active product does not declare could not be tested at
all.

The neutral app is a product created for the run and thrown away after it,
with nothing in it but:

- the framework, and the files product:create writes for a new product
  (its pyproject, its package, base_template.html, the 400 and 401 pages);
- the feature under test, from the copy whose tests run;
- what it requires (``[tool.splent.contract.requires]`` features and
  features_manual, and the base it refines), at the newest release that
  meets the specifier, and what those require in turn;
- the features its tests import (``from splent_io.splent_feature_notes...``,
  or by name with ``importlib.import_module("splent_io.splent_feature_x")``),
  which a feature does not require but its tests need to sign someone in,
  and the ones its ``[tool.splent.test] features`` names, which its tests
  reach in a way no scan can read (a module name built at run time);
- the platform every product has, because the framework leaves to a
  feature what it cannot do without (:data:`PLATFORM`): where the sessions
  live, who is signed in, and the shells, each one unless a feature above
  already is it, and found by what the framework asks of the feature,
  never by its name, in the cache or else in the marketplace index;
- ``--with`` working copies, in place of a release or in addition to them;
- the default configuration: the framework's, and each feature's
  ``[tool.splent.config]``, as product:env --merge writes it for a new
  product.

The database is the active product's test database and nothing else of the
product's environment reaches the tests. The app is written to a temporary
directory, which becomes WORKING_DIR for the run, so the workspace is never
touched.

The run happens in the active product's container, whose image installs
the dependencies of that product's features. A member that asks for a
package the image lacks (a feature the product does not declare yet, or a
release that added one) gets it in a virtual environment of the run's own,
in the same temporary directory: it sees the image's packages and holds
only what pip adds on top of them (:func:`install_requirements`). The
image's site-packages is never written to.
"""

from __future__ import annotations

import ast
import os
import time
import tomllib
import venv
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

import tomli_w
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

from splent_cli.utils.feature_requirements import (
    requirement_name,
    satisfies,
    specifier_text,
)
from splent_cli.utils.feature_resolution import snapshot_order
from splent_cli.utils.running_version import installed_version
from splent_cli.utils.feature_utils import (
    editable_feature_dir,
    get_normalize_feature_name_in_splent_format,
    normalize_namespace,
    parse_feature_entry,
)
from splent_cli.utils.cache_utils import features_cache
from splent_cli.utils.refs import short_name, unpinned

#: The package, and SPLENT_APP, of the neutral app.
APP_NAME = "splent_neutral_app"

# What the tests get from the environment they are started from. The
# system's, pytest's, and where the database is: the active product's test
# database, the only part of the product the tests share. Everything else
# the product's container carries (its .env, its feature settings) is left
# out, which is the point.
_SYSTEM_KEYS = (
    "PATH",
    "HOME",
    "USER",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "TERM",
    "TMPDIR",
    "HOSTNAME",
    "PYTHONUNBUFFERED",
    "PYTHONIOENCODING",
    "PYTHONDONTWRITEBYTECODE",
    "PYTEST_ADDOPTS",
    "SPLENT_CONTAINER",
)
DATABASE_KEYS = (
    "MARIADB_HOSTNAME",
    "MARIADB_TEST_HOSTNAME",
    "MARIADB_PORT",
    "MARIADB_USER",
    "MARIADB_PASSWORD",
    "MARIADB_DATABASE",
    "MARIADB_TEST_DATABASE",
)


#: Why the neutral app holds a feature only the tests import.
TESTS_REASON = "imported by its tests"


def _package_dir(root: Path, name: str) -> Path | None:
    """The package of the feature NAME checked out at ROOT, src/<ns>/<name>."""
    packages = sorted(p for p in Path(root).glob(f"src/*/{name}") if p.is_dir())
    return packages[0] if packages else None


def _keeps_the_sessions(package: Path) -> bool:
    """Whether the feature sets SESSION_TYPE, which SessionManager stops the
    app without, in its config.py or its __init__.py."""
    from splent_cli.commands.feature.feature_release import _config_keys_of

    files = [f for f in (package / "config.py", package / "__init__.py") if f.is_file()]
    return "SESSION_TYPE" in _config_keys_of(files)[1]


def _signs_people_in(package: Path) -> bool:
    """Whether the feature sets up Flask-Login's LoginManager, the one
    login_required and role_required ask who is signed in. Its tests are
    not the feature."""
    for path in sorted(package.rglob("*.py")):
        if "tests" in path.relative_to(package).parts:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if "LoginManager" not in text:
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = (
                func.attr
                if isinstance(func, ast.Attribute)
                else getattr(func, "id", "")
            )
            if name == "LoginManager":
                return True
    return False


def _draws_the_public_shell(package: Path) -> bool:
    """Whether the feature ships the layout the public shell resolves to
    when the product names none (splent_framework.layout.shells)."""
    from splent_framework.layout.shells import SHELL_TEMPLATES

    return (package / "templates" / SHELL_TEMPLATES["public"]).is_file()


@dataclass(frozen=True)
class Capability:
    """What the framework leaves to a feature and cannot do without."""

    name: str
    reason: str  # what describe() says of the feature that is it
    proof: str  # what the feature does that makes it one
    provided_by: Callable[[Path], bool]  # asked of the feature's package
    listed: Callable[[dict], bool]  # asked of its entry in the marketplace index


#: What every product has, because the framework leaves it to a feature and
#: cannot do without it. Where the sessions live: SessionManager stops the
#: app without SESSION_TYPE. Who is signed in: role_required and
#: login_required ask Flask-Login's login manager. What pages are drawn
#: in: public_base.html, the public shell (layout/shells.py), and the 404
#: and 500 pages a product created by product:create leaves to the feature
#: that ships it. Each is found by what the framework asks of the feature,
#: never by the feature's name, and a feature of the app that is one
#: already is it.
PLATFORM = (
    Capability(
        "sessions",
        "platform: where the sessions live",
        "sets SESSION_TYPE",
        _keeps_the_sessions,
        lambda entry: any(
            key.startswith("SESSION_")
            for key in (entry.get("requires") or {}).get("env_vars") or []
        ),
    ),
    Capability(
        "accounts",
        "platform: who is signed in",
        "sets up Flask-Login's LoginManager",
        _signs_people_in,
        lambda entry: "/login" in ((entry.get("provides") or {}).get("routes") or []),
    ),
    Capability(
        "shells",
        "platform: the shells and the error pages",
        "ships templates/public_base.html",
        _draws_the_public_shell,
        lambda entry: "public_base.html"
        in ((entry.get("extensible") or {}).get("templates") or []),
    ),
)


def provides(root: Path, name: str, capability: Capability) -> bool:
    """Whether the feature NAME checked out at ROOT is CAPABILITY."""
    package = _package_dir(root, name)
    return package is not None and capability.provided_by(package)


def platform_provider(
    workspace: Path, capability: Capability
) -> tuple[str, str] | None:
    """The released feature that is CAPABILITY, as ``(namespace, name)``,
    or None when no release in the cache is.

    Each feature is asked at its newest release in the cache, where every
    release a product of the workspace used is kept, and a refinement is
    left out, since it is its base's. When several are it, the one that
    requires the fewest other features wins, then the first by name: the
    neutral app holds as little as it can, and the same every time.
    """
    root = features_cache(workspace)
    try:
        namespaces = sorted(d for d in root.iterdir() if d.is_dir())
    except OSError:
        return None
    found: list[tuple[int, str, str]] = []
    for ns_dir in namespaces:
        newest: dict[str, str] = {}
        for leaf in sorted(d.name for d in ns_dir.iterdir() if d.is_dir()):
            name, _, version = leaf.partition("@")
            if not version or not name.startswith("splent_feature_"):
                continue
            if name not in newest or snapshot_order(version) > snapshot_order(
                newest[name]
            ):
                newest[name] = version
        for name, version in sorted(newest.items()):
            release = ns_dir / f"{name}@{version}"
            splent = _pyproject(release).get("tool", {}).get("splent", {})
            if splent.get("refinement", {}).get("refines"):
                continue
            if not provides(release, name, capability):
                continue
            needs = {requirement_name(entry) for entry in requirements(release)}
            found.append((len(needs), name, ns_dir.name))
    if not found:
        return None
    _, name, namespace = min(found)
    return namespace, name


class NeutralAppError(Exception):
    """Why the neutral app cannot be put together."""


def _published_provider(
    workspace: Path, capability: Capability, say=None
) -> tuple[str, str] | None:
    """The feature of the marketplace that is CAPABILITY, fetched into the
    cache. The index says which ones may be, and their code whether they are."""
    from splent_cli.services.workspace_sync import load_index

    index = None
    for wait in (0, 2, 5):
        time.sleep(wait)
        index, _ = load_index(workspace)
        if index is not None:
            break
    else:
        raise NeutralAppError(
            f"no release in .splent_cache provides {capability.name} (a feature "
            f"that {capability.proof}), and the marketplace index could not be "
            "read. Try again, or give a working copy with --with."
        )
    failed = []
    entries = [
        entry
        for entry in index.get("features", [])
        if not entry.get("refinement") and capability.listed(entry)
    ]
    entries.sort(
        key=lambda e: (len((e.get("requires") or {}).get("features") or []), e["repo"])
    )
    for entry in entries:
        namespace, name = normalize_namespace(entry["org"]), entry["repo"]
        try:
            version = published_version(workspace, namespace, name, say=say)
            root = ensure_cached(workspace, namespace, name, version)
        except NeutralAppError as exc:
            failed.append(str(exc))
            continue
        if provides(root, name, capability):
            return namespace, name
    if failed:
        raise NeutralAppError(
            f"nothing provides {capability.name} (a feature that "
            f"{capability.proof}): {' '.join(failed)}"
        )
    return None


@dataclass(frozen=True)
class Member:
    """A feature of the neutral app."""

    namespace: str  # filesystem spelling, splent_io
    name: str  # splent_feature_notes
    version: str | None  # None: the working copy at the workspace root
    root: Path
    reason: str = ""

    @property
    def entry(self) -> str:
        """As the app's pyproject declares it, and as --neutral-member passes it."""
        base = f"{self.namespace.replace('_', '-')}/{self.name}"
        return f"{base}@{self.version}" if self.version else base

    @property
    def short(self) -> str:
        return short_name(self.name)

    @property
    def link(self) -> str:
        """Its link in the app's features/<namespace>/."""
        return f"{self.name}@{self.version}" if self.version else self.name


def cache_dir(workspace: Path, namespace: str, name: str, version: str) -> Path:
    return features_cache(
        workspace, normalize_namespace(namespace), f"{name}@{version}"
    )


def _pyproject(root: Path) -> dict:
    try:
        with open(Path(root) / "pyproject.toml", "rb") as f:
            return tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def requirements(root: Path) -> list[str]:
    """What the feature at ROOT requires, as its contract writes it.

    ``requires.features`` and ``requires.features_manual`` (each entry may
    carry a specifier, ``notes>=1.20.0``), and the feature it refines.
    ``features_optional`` is left out: the neutral app has only what the
    feature cannot do without.
    """
    splent = _pyproject(root).get("tool", {}).get("splent", {})
    requires = splent.get("contract", {}).get("requires", {})
    entries: list[str] = []
    for key in ("features", "features_manual"):
        value = requires.get(key, [])
        if isinstance(value, list):
            entries += [e for e in value if isinstance(e, str) and e.strip()]
    refines = splent.get("refinement", {}).get("refines")
    if isinstance(refines, str) and refines.strip():
        entries.append(refines.strip())
    return entries


#: The calls that import a module by its name, as the tests spell them.
_IMPORT_CALLS = {"import_module", "__import__"}


def _imported_by_name(node) -> list[str]:
    """The module ``importlib.import_module("...")`` or ``__import__("...")``
    names, when the call spells it out. ``pytest.importorskip`` is not one:
    a test that skips without the feature does not need it."""
    if not isinstance(node, ast.Call) or not node.args:
        return []
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    first = node.args[0]
    if name in _IMPORT_CALLS and isinstance(first, ast.Constant):
        return [first.value] if isinstance(first.value, str) else []
    return []


def imported_by_tests(tests_dir: Path, own: str) -> list[tuple[str, str]]:
    """The features the test files under TESTS_DIR import, as ``(namespace, name)``.

    Read from the import statements, and from the imports by name whose
    module is spelled out, so nothing runs. A feature that does not require
    the one that signs people in may still sign someone in in its tests,
    and the app then needs that one. OWN, the feature the tests belong to,
    is left out.
    """
    found: dict[str, str] = {}
    for path in sorted(Path(tests_dir).rglob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, UnicodeDecodeError, ValueError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level:
                modules = [node.module or ""]
            elif isinstance(node, ast.Call):
                modules = _imported_by_name(node)
            else:
                continue
            for module in modules:
                parts = module.split(".")
                if len(parts) >= 2 and parts[1].startswith("splent_feature_"):
                    if parts[1] != own:
                        found.setdefault(parts[1], parts[0])
    return [(namespace, name) for name, namespace in found.items()]


def test_features(root: Path) -> list[str]:
    """What ``[tool.splent.test] features`` of the feature at ROOT names.

    The features its tests need that it neither requires nor imports in a
    way :func:`imported_by_tests` reads, such as a module name its tests
    build at run time. Each entry is a short name with an optional
    specifier, as in the contract (``"notes>=0.5.0"``).
    """
    test = _pyproject(root).get("tool", {}).get("splent", {}).get("test", {})
    value = test.get("features", []) if isinstance(test, dict) else []
    if not isinstance(value, list):
        return []
    return [
        entry.strip() for entry in value if isinstance(entry, str) and entry.strip()
    ]


def cached_versions(workspace: Path, namespace: str, name: str) -> list[str]:
    """The releases of NAME in the cache, newest first."""
    ns_dir = features_cache(workspace, normalize_namespace(namespace))
    try:
        leaves = [d.name for d in ns_dir.iterdir() if d.is_dir()]
    except OSError:
        return []
    versions = [
        leaf.partition("@")[2]
        for leaf in leaves
        if unpinned(leaf) == name and leaf.partition("@")[2]
    ]
    return sorted(versions, key=snapshot_order, reverse=True)


def published_version(
    workspace: Path, namespace: str, name: str, specifier: str = "", *, say=None
) -> str:
    """The newest release of NAME that meets SPECIFIER.

    Asked of the forge. When the forge does not answer, the newest release
    in the cache that meets it, which SAY reports.
    """
    from splent_cli.services import remote

    org = namespace.replace("_", "-")
    tags = remote.lookup(org, name).versions()
    offline = not tags
    candidates = tags or cached_versions(workspace, namespace, name)
    for version in candidates:
        if not specifier or satisfies(specifier, version):
            if offline and say:
                say(
                    f"  The forge did not list the releases of {name}; "
                    f"using {version}, the newest in the cache."
                )
            return version
    wanted = f" that meets {specifier}" if specifier else ""
    where = "in the cache, and the forge did not answer" if offline else "on the forge"
    raise NeutralAppError(f"{name} has no release{wanted} {where}.")


def ensure_cached(workspace: Path, namespace: str, name: str, version: str) -> Path:
    """The snapshot of NAME at VERSION, cloned into the cache when missing."""
    path = cache_dir(workspace, namespace, name, version)
    if path.is_dir():
        return path
    from splent_cli.commands.feature.feature_clone import feature_clone
    from splent_cli.services.remote import CLONE_REF_NOT_FOUND

    outcome = feature_clone.callback(
        full_name=f"{namespace.replace('_', '-')}/{name}@{version}",
        allow_default_branch=False,
    )
    if outcome == CLONE_REF_NOT_FOUND or not path.is_dir():
        raise NeutralAppError(f"{name}@{version} could not be fetched into the cache.")
    return path


def _requirement_namespace(workspace: Path, name: str) -> str:
    """The namespace of a feature a contract names by its short name alone."""
    from splent_cli.commands.feature.feature_install import _dependency_namespace

    return normalize_namespace(_dependency_namespace(str(workspace), name))


def plan(
    workspace: Path,
    feature: Member,
    tests_dir: Path | None,
    with_copies: list[tuple[str, Path]] = (),
    *,
    say=None,
) -> list[Member]:
    """The features of the neutral app for FEATURE's tests, in load order.

    The platform first, then each feature after what it requires, FEATURE
    last. WITH_COPIES, as ``(name, working copy)``, replace the release a
    feature would load, and are added when nothing requires them. Every
    release is fetched into the cache when it is not there yet.
    """
    workspace = Path(workspace)
    copies = dict(with_copies)
    members: dict[str, Member] = {feature.name: feature}
    specs: dict[str, set[tuple[str, str]]] = {}

    def needs(member: Member) -> list[tuple[str | None, str, str, str]]:
        """``(namespace or None, name, specifier, reason)`` of each need.

        For FEATURE, what its tests import comes first: those are the
        features others build on (the one that signs someone in), and a
        product loads them early.
        """
        found = []
        if member is feature and tests_dir is not None:
            found += [
                (namespace, name, "", TESTS_REASON)
                for namespace, name in imported_by_tests(tests_dir, feature.name)
            ]
        if member is feature:
            found += [
                (
                    None,
                    get_normalize_feature_name_in_splent_format(
                        requirement_name(entry)
                    ),
                    specifier_text(entry),
                    TESTS_REASON,
                )
                for entry in test_features(member.root)
                if requirement_name(entry)
            ]
        found += [
            (
                None,
                get_normalize_feature_name_in_splent_format(requirement_name(entry)),
                specifier_text(entry),
                f"required by {member.short}",
            )
            for entry in requirements(member.root)
            if requirement_name(entry)
        ]
        if member is feature:
            found += [(None, name, "", "--with") for name in copies]
        return found

    def locate(namespace: str | None, name: str, specifier: str, reason: str):
        namespace = namespace or _requirement_namespace(workspace, name)
        if name in copies:
            return Member(namespace, name, None, Path(copies[name]), "--with")
        version = published_version(workspace, namespace, name, specifier, say=say)
        root = ensure_cached(workspace, namespace, name, version)
        return Member(namespace, name, version, root, reason)

    def walk(roots: list[Member]) -> list[str]:
        """The names of ROOTS and of all they need, each after its needs."""
        order: list[str] = []
        done: set[str] = set()

        def visit(member: Member, path: tuple[str, ...]) -> None:
            done.add(member.name)
            for namespace, name, specifier, reason in needs(member):
                if name == member.name or name in path:
                    continue
                if specifier:
                    specs.setdefault(name, set()).add((specifier, member.short))
                if name not in members:
                    members[name] = locate(namespace, name, specifier, reason)
                elif members[name].reason == TESTS_REASON and reason != TESTS_REASON:
                    # Required as well: that is the reason worth showing.
                    members[name] = replace(members[name], reason=reason)
                if name not in done:
                    visit(members[name], (*path, name))
            order.append(member.name)

        for root in roots:
            if root.name not in done:
                visit(root, (root.name,))
        return order

    # What the feature brings decides which platform pieces are missing,
    # and the platform then loads first, with what it requires before it.
    walk([feature])
    platform: list[Member] = []
    for capability in PLATFORM:
        holder = next(
            (m for m in members.values() if provides(m.root, m.name, capability)),
            None,
        )
        if holder is None:
            found = platform_provider(workspace, capability)
            if found is None:
                # A cache that holds none, as in the CI of a feature.
                found = _published_provider(workspace, capability, say)
            if found is None:
                raise NeutralAppError(
                    f"no release in .splent_cache or in the marketplace provides "
                    f"{capability.name} (a feature that {capability.proof}), and "
                    "the app does not start without one. Name one in "
                    "[tool.splent.test] features, or give a working copy with "
                    "--with."
                )
            namespace, name = found
            holder = members[name] = locate(namespace, name, "", capability.reason)
        elif holder.reason == TESTS_REASON:
            holder = members[holder.name] = replace(holder, reason=capability.reason)
        if holder.name != feature.name and holder.name not in {
            m.name for m in platform
        }:
            platform.append(holder)
    order = walk([*platform, feature])

    for name, wanted in sorted(specs.items()):
        member = members[name]
        if member.version is None:
            continue
        for specifier, by in sorted(wanted):
            if satisfies(specifier, member.version) is False:
                raise NeutralAppError(
                    f"{by} requires {member.short}{specifier}, and the release "
                    f"the neutral app loads is {member.version}."
                )
    return [members[name] for name in order]


def parse_members(workspace: Path, entries) -> list[Member]:
    """The members --neutral-member names, as :attr:`Member.entry` wrote them."""
    members = []
    for entry in entries:
        namespace, name, version = parse_feature_entry(entry)
        if version:
            root = cache_dir(workspace, namespace, name, version)
        else:
            found = editable_feature_dir(workspace, name)
            root = Path(found) if found else Path(workspace) / name
        if not root.is_dir():
            raise NeutralAppError(f"{entry} is not in the workspace ({root}).")
        members.append(Member(namespace, name, version, root))
    return members


def describe(members: list[Member]) -> list[str]:
    """One line per member, for the plan the CLI prints."""
    width = max((len(m.name) for m in members), default=0)
    versions = [m.version or "working copy" for m in members]
    vwidth = max((len(v) for v in versions), default=0)
    lines = []
    for m, version in zip(members, versions):
        line = f"    {m.name:<{width}}  {version:<{vwidth}}  {m.reason}"
        lines.append(line.rstrip())
    return lines


@dataclass(frozen=True)
class Unmet:
    """A ``[project].dependencies`` entry of a member this Python does not meet."""

    requirement: Requirement
    by: str  # the member's short name
    installed: str | None  # the version this Python has, None when none

    def __str__(self) -> str:
        have = f"{self.installed} is installed" if self.installed else "not installed"
        return f"{self.requirement} ({self.by} needs it, {have})"

    @property
    def installable(self) -> bool:
        """Whether the run may install it from the package index.

        Not the framework, the CLI or a feature: the container has the
        workspace's copies of those, and one from the index would replace
        the copy under test without a word.
        """
        return not canonicalize_name(self.requirement.name).startswith("splent-")


def unmet_requirements(members: list[Member]) -> list[Unmet]:
    """What the members' ``[project].dependencies`` ask for and this Python lacks.

    The neutral app runs in the active product's container, whose image
    installs the dependencies of the product's features, not of every
    feature in the catalogue.
    """
    unmet = []
    for member in members:
        deps = _pyproject(member.root).get("project", {}).get("dependencies", [])
        for raw in deps if isinstance(deps, list) else []:
            try:
                req = Requirement(raw)
            except (InvalidRequirement, TypeError):
                continue
            if req.marker is not None and not req.marker.evaluate():
                continue
            # The checkout's version for an editable install, which is the
            # framework and the CLI in every container: pip's metadata keeps
            # the version of the day they were installed.
            installed = installed_version(req.name)
            if installed is None:
                unmet.append(Unmet(req, member.short, None))
                continue
            if req.specifier and not req.specifier.contains(
                installed, prereleases=True
            ):
                unmet.append(Unmet(req, member.short, installed))
    return unmet


def missing_distributions(members: list[Member]) -> list[str]:
    """:func:`unmet_requirements`, one line each, as the CLI prints them."""
    return [str(unmet) for unmet in unmet_requirements(members)]


#: The virtual environment of a run, in the app's temporary directory.
VENV_DIR = "venv"

# Long enough for a cold download of a large wheel, short enough that an
# index nobody answers for does not hold the test lock for ever.
PIP_TIMEOUT = 900


def install_requirements(directory: Path, unmet: list[Unmet]) -> Path:
    """A virtual environment in DIRECTORY with UNMET installed. Returns it.

    The environment sees the packages of the image (system site packages),
    so pip resolves against them and installs only what is missing, or
    what has to be at another version, into the environment's own
    site-packages, which the tests then import first. It goes with
    DIRECTORY when the run ends. The image is never written to: a package
    the run installed there would stay in the product's container, and the
    product's own tests would run against it without the product asking
    for it.
    """
    from splent_cli.utils.proc import run

    target = Path(directory) / VENV_DIR
    venv.EnvBuilder(system_site_packages=True, with_pip=False, symlinks=True).create(
        target
    )
    # pip comes from the image too, and installs into the environment that
    # runs it.
    result = run(
        [
            str(target / "bin" / "python"),
            "-m",
            "pip",
            "install",
            "--quiet",
            "--disable-pip-version-check",
            "--no-input",
            *(str(u.requirement) for u in unmet),
        ],
        check=False,
        capture=True,
        timeout=PIP_TIMEOUT,
    )
    if result.returncode != 0:
        output = (result.stderr or result.stdout or "").strip().splitlines()
        raise NeutralAppError(
            "pip could not install what the neutral app needs:\n"
            + "\n".join(f"     {line}" for line in output[-15:])
        )
    return target


def write_app(directory: Path, members: list[Member]) -> Path:
    """Write the neutral app into DIRECTORY, which becomes WORKING_DIR.

    The files product:create writes for a new product's package, a
    pyproject that declares MEMBERS in their order, without an SPL (the
    order is already the one the requirements give), and a link to each
    member under features/, where the framework looks for them.
    """
    from splent_cli.commands.product.product_create import (
        _CLI_VERSION,
        app_package_files,
        copy_raw_file,
        pascalcase,
        render_and_write_file,
        setup_jinja_env,
    )

    product_dir = Path(directory) / APP_NAME
    env = setup_jinja_env()
    context = {
        "product_name": APP_NAME,
        "product_docker": APP_NAME,
        "pascal_name": pascalcase(APP_NAME),
        "cli_version": _CLI_VERSION,
        "spl_name": "",
        "runtime_framework": "",
        "runtime_cli": "",
    }
    data = tomllib.loads(
        env.get_template("product/product_pyproject.toml.j2").render(context)
    )
    splent = data.setdefault("tool", {}).setdefault("splent", {})
    splent["features"] = [m.entry for m in members]
    splent["features_dev"] = []
    splent["features_prod"] = []
    splent.pop("spl", None)
    splent.pop("spl_model", None)
    product_dir.mkdir(parents=True)
    with open(product_dir / "pyproject.toml", "wb") as f:
        tomli_w.dump(data, f)

    rendered, copied = app_package_files(APP_NAME)
    for rel, template in rendered.items():
        render_and_write_file(env, template, str(product_dir / rel), context)
    for rel, template in copied.items():
        copy_raw_file(template, str(product_dir / rel))

    for m in members:
        link = product_dir / "features" / normalize_namespace(m.namespace) / m.link
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(Path(m.root).resolve(), target_is_directory=True)
    return product_dir


def declared_config(root: Path) -> dict[str, str]:
    """The feature's ``[tool.splent.config]``, as product:env writes it."""
    from splent_cli.commands.product.product_env import _declared_config

    return _declared_config(str(Path(root) / "pyproject.toml"))


def environment(
    directory: Path,
    members: list[Member],
    source: dict | None = None,
    venv_dir: Path | None = None,
) -> dict[str, str]:
    """The environment the tests run with: nothing of the product's but its
    test database.

    Each member's ``[tool.splent.config]`` in load order, the later one
    winning, as product:env --merge writes them into a new product's .env.
    Then what :data:`_SYSTEM_KEYS` and :data:`DATABASE_KEYS` name, from
    SOURCE (this process's environment by default). Then the app itself:
    WORKING_DIR is DIRECTORY, SPLENT_APP the neutral app, and PYTHONPATH the
    app's src/ and each member's, the last member (the feature under test)
    first, since pytest imports them before any app exists. VENV_DIR, the
    run's virtual environment when :func:`install_requirements` made one,
    goes first on PATH, as an activated one would.
    """
    source = os.environ if source is None else source
    env: dict[str, str] = {}
    for member in members:
        env.update(declared_config(member.root))
    for key in (*_SYSTEM_KEYS, *DATABASE_KEYS):
        if key in source:
            env[key] = source[key]
    env["SPLENT_ENV"] = source.get("SPLENT_ENV") or "dev"
    # The session files go with the app, not to the container's /tmp.
    env["SESSION_FILE_DIR"] = str(Path(directory) / "sessions")
    env["WORKING_DIR"] = str(directory)
    env["SPLENT_APP"] = APP_NAME
    paths = [str(Path(directory) / APP_NAME / "src")]
    paths += [str(Path(m.root) / "src") for m in reversed(members)]
    env["PYTHONPATH"] = os.pathsep.join(paths)
    if venv_dir is not None:
        env["VIRTUAL_ENV"] = str(venv_dir)
        env["PATH"] = os.pathsep.join(
            p for p in (str(Path(venv_dir) / "bin"), env.get("PATH", "")) if p
        )
    return env


def database_problem(env: dict[str, str]) -> str | None:
    """Why ENV's test database is not one the tests may reset, or None."""
    database = env.get("MARIADB_TEST_DATABASE", "")
    if not database:
        return "MARIADB_TEST_DATABASE is not set, so there is no test database."
    if "test" not in database.lower() or database == env.get("MARIADB_DATABASE"):
        return (
            f"The test database is {database}. Tests require a database with "
            "'test' in its name, other than the development database "
            "(MARIADB_DATABASE)."
        )
    return None
