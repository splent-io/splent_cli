"""The pieces of a consistent, safe upgrade of a product's features.

feature:upgrade used to take each feature's newest forge tag on its own,
rewrite pyproject.toml with tomli_w, which drops every comment, and check
nothing afterwards. A product is a set, though. Its versions have to install
together, with the framework and the CLI the production image installs, and
an upgrade must never leave a database at a migration the new code does not
know. This module holds the pieces, each one testable on its own.

* What the product declares: :func:`declared_features`,
  :func:`framework_requirement`.
* What PyPI serves: :func:`pypi_releases`, :func:`newest_final`.
* What pip is asked and what it answers: :func:`pip_available`,
  :func:`build_requirements`, :func:`resolve_with_pip`,
  :func:`parse_pip_report`. pip's own resolver
  (``pip install --dry-run --ignore-installed --report``) picks the newest
  versions that install together, the same resolver the production image
  meets when it installs the features.
* The migrations of a version, and whether a new version continues the
  history of the old one: :func:`feature_migrations`,
  :func:`migrations_in_dir`, :func:`migrations_in_archive`,
  :func:`check_continuity`.
* What an editable copy holds that a release lacks, so pinning it never
  drops work silently: :func:`editable_work`.
* The pins in pyproject.toml, edited in place line by line, so comments,
  order and formatting stay as they are: :func:`replace_feature_pins`.
"""

from __future__ import annotations

import ast
import copy
import importlib.util
import io
import json
import os
import re
import sys
import tarfile
import subprocess
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from splent_cli.utils.feature_utils import (
    FEATURE_LIST_KEYS,
    editable_feature_dir,
    feature_distribution,
    parse_feature_entry,
    read_feature_list,
)
from splent_cli.utils.proc import CommandTimeout, run

FRAMEWORK = "splent_framework"
CLI = "splent_cli"
USER_AGENT = "splent-cli"

# Seconds pip may spend resolving. Backtracking over a large set can take a
# while; anything longer is reported rather than waited on forever.
PIP_TIMEOUT = 600
DOWNLOAD_TIMEOUT = 60
GIT_TIMEOUT = 30
# One retry for a PyPI answer that is likely transient (429 or 5xx), after
# this many seconds. PyPI rate limits bursts, and one feature failing that
# way is not an outage.
PYPI_RETRY_DELAY = 2.0


class LookupFailed(Exception):
    """A source could not answer, which is not the same as answering no.

    ``reason`` is the short why (``HTTP 429``), for a line that names the
    feature already.
    """

    def __init__(self, message: str, *, reason: str | None = None):
        super().__init__(message)
        self.reason = reason or message


class PipFailed(Exception):
    """pip could not resolve the set. ``output`` is what pip said."""

    def __init__(self, output: str):
        super().__init__(output)
        self.output = output


class PinEditError(Exception):
    """pyproject.toml cannot be edited in place without changing more than pins."""


# ── What the product declares ─────────────────────────────────────────


@dataclass(frozen=True)
class DeclaredFeature:
    """One feature of the product, however many lists declare it.

    ``version`` is the pin as written (``v1.6.2``), None for an editable
    declaration. ``entries`` are every ``(list key, entry)`` that declares it,
    so an upgrade moves all of them.
    """

    name: str
    ns_fs: str
    version: str | None
    dist: str
    entries: tuple[tuple[str, str], ...]
    # ``(list key, pin)`` per list when the lists do not pin it alike, for
    # example v1.0.0 in features and v1.2.0 in features_prod. Empty when
    # every declaration agrees. Such a feature is never moved: which pin
    # the upgrade starts from would be a guess.
    mixed_pins: tuple[tuple[str, str | None], ...] = ()

    @property
    def ns_forge(self) -> str:
        return self.ns_fs.replace("_", "-")

    @property
    def short(self) -> str:
        return self.name.removeprefix("splent_feature_")

    @property
    def pypi_version(self) -> str | None:
        return self.version.lstrip("v") if self.version else None

    @property
    def editable(self) -> bool:
        """Every declaration is editable, none pins a version."""
        return self.version is None and not self.mixed_pins

    def describe_mixed_pins(self) -> str:
        """``is pinned at v1.0.0 in features and v1.2.0 in features_prod``."""
        parts: list[str] = []
        pinned_said = False
        for key, version in self.mixed_pins:
            if version is None:
                parts.append(f"editable in {key}")
            elif not pinned_said:
                parts.append(f"pinned at {version} in {key}")
                pinned_said = True
            else:
                parts.append(f"{version} in {key}")
        if len(parts) > 2:
            return "is " + ", ".join(parts[:-1]) + " and " + parts[-1]
        return "is " + " and ".join(parts)

    def tag_for(self, pypi_version: str) -> str:
        """The pin for *pypi_version*, spelled like the current one (``v`` or not)."""
        if self.version and not self.version.startswith("v"):
            return pypi_version
        return f"v{pypi_version}"


def declared_features(data: dict) -> list[DeclaredFeature]:
    """Every feature the parsed product pyproject declares, in order, once."""
    order: list[tuple[str, str]] = []
    found: dict[tuple[str, str], dict] = {}
    for key in FEATURE_LIST_KEYS:
        for entry in read_feature_list(data, key):
            ns_fs, name, version = parse_feature_entry(entry)
            ident = (ns_fs, name)
            if ident not in found:
                found[ident] = {"version": version, "entries": [], "pins": {}}
                order.append(ident)
            found[ident]["entries"].append((key, entry))
            found[ident]["pins"].setdefault(key, version)

    def _mixed(pins: dict) -> tuple:
        return tuple(pins.items()) if len(set(pins.values())) > 1 else ()

    return [
        DeclaredFeature(
            name=name,
            ns_fs=ns_fs,
            version=found[(ns_fs, name)]["version"],
            dist=feature_distribution(data, name),
            entries=tuple(found[(ns_fs, name)]["entries"]),
            mixed_pins=_mixed(found[(ns_fs, name)]["pins"]),
        )
        for ns_fs, name in order
    ]


def framework_requirement(data: dict) -> str:
    """The framework range the product declares, or the bare name.

    A product lists the framework in ``[project]`` dependencies or an extra
    (``core``). With no range there, the features and the CLI decide it.
    """
    project = data.get("project") or {}
    declared = list(project.get("dependencies") or [])
    for extra in (project.get("optional-dependencies") or {}).values():
        if isinstance(extra, list):
            declared.extend(extra)
    for line in declared:
        if not isinstance(line, str):
            continue
        try:
            req = Requirement(line)
        except InvalidRequirement:
            continue
        if canonicalize_name(req.name) == canonicalize_name(FRAMEWORK):
            return f"{FRAMEWORK}{req.specifier}" if str(req.specifier) else FRAMEWORK
    return FRAMEWORK


# ── What PyPI serves ──────────────────────────────────────────────────


def pypi_releases(dist: str) -> list[str] | None:
    """The versions PyPI serves for *dist*, or None when it has none.

    Raises :class:`LookupFailed` when PyPI could not be read, so an outage is
    never taken for a project that does not exist. A rate limit (429) or a
    server error (5xx) is retried once, after a short pause.
    """
    from splent_cli.services import registry

    for attempt in (1, 2):
        try:
            versions = registry.pypi_versions(dist, strict=True)
        except registry.RegistryError as e:
            status = e.status
            transient = status == 429 or (status is not None and status >= 500)
            if attempt == 1 and transient:
                time.sleep(PYPI_RETRY_DELAY)
                continue
            reason = f"HTTP {status}" if status else str(e)
            raise LookupFailed(
                f"PyPI could not be read for {dist} ({reason})", reason=reason
            ) from e
        return versions or None
    return None  # pragma: no cover, the loop always returns or raises


def _version(text) -> Version | None:
    try:
        return Version(str(text))
    except InvalidVersion:
        return None


def newest_final(versions) -> str | None:
    """The newest version that is not a pre-release, what ``pip install -U`` takes."""
    best: tuple[Version, str] | None = None
    for text in versions or []:
        parsed = _version(text)
        if parsed is None or parsed.is_prerelease or parsed.is_devrelease:
            continue
        if best is None or parsed > best[0]:
            best = (parsed, text)
    return best[1] if best else None


# ── What pip is asked ─────────────────────────────────────────────────


@dataclass
class Requirements:
    """The requirement lines pip resolves, and the features left out of them.

    ``excluded`` maps a feature to the reason pip cannot check it, worded to
    follow the feature's name.
    """

    lines: list[str] = field(default_factory=list)
    excluded: dict[str, str] = field(default_factory=dict)
    #: Every feature pip checks, by its package or by its dependencies.
    checked: list[str] = field(default_factory=list)


def build_requirements(
    features: list[DeclaredFeature],
    *,
    targets: set[str],
    releases: dict[str, list[str] | None],
    framework: str,
    cli_version: str | None,
    inline: dict[str, list[str]] | None = None,
) -> Requirements:
    """What to ask pip so it answers with the newest set that installs together.

    A feature being upgraded may move to anything at or above its pin (never
    below), an editable one to anything. Every other feature stays at its pin.
    The framework range and the CLI go in too, the CLI at the newest version
    PyPI serves, because that is what the production image installs.
    ``releases`` holds what :func:`pypi_releases` answered per feature; a
    feature missing from it could not be checked.

    ``inline`` maps a feature to the dependencies of the version chosen for
    it, read from its tag on the forge. pip gets those lines instead of the
    package, so a version PyPI does not serve is checked all the same: the
    package adds nothing to the resolution but its dependencies.
    """
    reqs = Requirements()
    inline = inline or {}
    for feature in features:
        if feature.mixed_pins:
            reqs.excluded[feature.name] = feature.describe_mixed_pins()
            continue
        if feature.name in inline:
            reqs.lines.extend(inline[feature.name])
            reqs.checked.append(feature.name)
            continue
        if feature.name not in targets and feature.version is None:
            reqs.excluded[feature.name] = "is editable"
            continue
        if feature.name not in releases:
            reqs.excluded[feature.name] = "could not be checked on PyPI"
            continue
        available = [v for v in (releases[feature.name] or []) if _version(v)]
        if not available:
            reqs.excluded[feature.name] = "is not on PyPI"
            continue
        current = feature.pypi_version
        pinned = _version(current) if current else None
        if current and pinned is None:
            reqs.excluded[feature.name] = (
                f"is pinned at {feature.version}, which is not a version pip reads"
            )
            continue
        if feature.name in targets:
            if pinned is None:
                reqs.lines.append(feature.dist)
                reqs.checked.append(feature.name)
            elif any(_version(v) >= pinned for v in available):
                reqs.lines.append(f"{feature.dist}>={current}")
                reqs.checked.append(feature.name)
            else:
                reqs.excluded[feature.name] = (
                    f"has nothing on PyPI at or above {feature.version}"
                )
            continue
        if any(_version(v) == pinned for v in available):
            reqs.lines.append(f"{feature.dist}=={current}")
            reqs.checked.append(feature.name)
        else:
            reqs.excluded[feature.name] = f"is not on PyPI at {feature.version}"
    reqs.lines.append(framework)
    reqs.lines.append(f"{CLI}=={cli_version}" if cli_version else CLI)
    return reqs


# ── What pip answers ──────────────────────────────────────────────────


@dataclass(frozen=True)
class Resolved:
    name: str
    version: str
    url: str | None


def parse_pip_report(report: dict) -> dict[str, Resolved]:
    """``{canonical name: Resolved}`` for everything the report installs."""
    resolved: dict[str, Resolved] = {}
    for item in report.get("install") or []:
        meta = item.get("metadata") or {}
        name, version = meta.get("name"), meta.get("version")
        if not name or not version:
            continue
        url = (item.get("download_info") or {}).get("url")
        resolved[canonicalize_name(name)] = Resolved(name, version, url)
    return resolved


def _pip_said(result) -> str:
    text = "\n".join(part for part in (result.stderr, result.stdout) if part)
    lines = [
        line.rstrip()
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("[notice]")
    ]
    return "\n".join(lines) or f"pip exited with code {result.returncode}"


def pip_available() -> bool:
    """Whether pip can run in the Python the CLI runs on.

    pip is not a dependency of the CLI. A virtual environment made by uv,
    the way the deployment machines install the CLI, has none.
    """
    try:
        return importlib.util.find_spec("pip") is not None
    except (ImportError, ValueError):
        return False


def resolve_with_pip(
    requirements: list[str], *, python: str | None = None
) -> dict[str, Resolved]:
    """Ask pip's resolver which versions of *requirements* install together.

    Nothing is installed. ``--ignore-installed`` resolves as an empty
    environment would, the way a production image starts. Raises
    :class:`PipFailed` with pip's own explanation when there is no such set.
    """
    with tempfile.TemporaryDirectory(prefix="splent-upgrade-") as tmp:
        report_path = os.path.join(tmp, "report.json")
        cmd = [
            python or sys.executable,
            "-m",
            "pip",
            "install",
            "--dry-run",
            "--ignore-installed",
            # pip's HTTP cache keeps PyPI's index for minutes, so a version
            # released moments ago would be missing from the plan.
            "--no-cache-dir",
            "--quiet",
            "--disable-pip-version-check",
            "--no-input",
            "--report",
            report_path,
            *requirements,
        ]
        try:
            result = run(cmd, check=False, capture=True, timeout=PIP_TIMEOUT)
        except CommandTimeout:
            raise PipFailed(f"pip did not finish within {PIP_TIMEOUT} seconds.")
        if result.returncode != 0:
            raise PipFailed(_pip_said(result))
        try:
            with open(report_path, encoding="utf-8") as f:
                report = json.load(f)
        except (OSError, ValueError) as e:
            raise PipFailed(f"pip finished, and its report could not be read ({e}).")
    return parse_pip_report(report)


# ── A feature at one version ──────────────────────────────────────────


def feature_pyproject(
    feature: DeclaredFeature,
    tag: str | None,
    *,
    workspace: str | os.PathLike,
    cache_root: str | os.PathLike,
) -> str:
    """The pyproject.toml of *feature* at *tag*; None means its editable copy.

    Read from the cache when the version is there, otherwise from the tag on
    the forge. Raises :class:`LookupFailed` when no source answers.
    """
    if tag is None:
        path = editable_feature_dir(workspace, feature.name, feature.ns_fs)
        if not path:
            raise LookupFailed(
                f"the editable copy of {feature.name} is not in the workspace"
            )
        return Path(path, "pyproject.toml").read_text(encoding="utf-8")
    snapshot = Path(cache_root) / feature.ns_fs / f"{feature.name}@{tag}"
    if (snapshot / "pyproject.toml").is_file():
        return (snapshot / "pyproject.toml").read_text(encoding="utf-8")
    from splent_cli.services import remote

    try:
        text = remote.lookup(feature.ns_forge, feature.name).read_file(
            "pyproject.toml", rev=tag
        )
    except remote.RemoteError as e:
        raise LookupFailed(f"{feature.name} {tag} could not be read ({e})") from e
    if text is None:
        raise LookupFailed(f"{feature.name} has no pyproject.toml at {tag}")
    return text


def _parsed(text: str, what: str) -> dict:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise LookupFailed(f"the pyproject.toml of {what} does not parse ({e})")


def runtime_dependencies(text: str, what: str = "the feature") -> list[str]:
    """The ``[project] dependencies`` of a feature's pyproject, as pip lines."""
    deps = (_parsed(text, what).get("project") or {}).get("dependencies") or []
    lines = []
    for line in deps:
        if not isinstance(line, str):
            continue
        try:
            Requirement(line)
        except InvalidRequirement:
            raise LookupFailed(f"{what} declares a dependency pip cannot read: {line}")
        lines.append(line)
    return lines


def contract_requirements(text: str, what: str = "the feature") -> list:
    """The other features the contract requires, with their specifiers.

    From ``requires.features`` and ``requires.features_optional``: an
    optional requirement binds only when the product has that feature, which
    is the only case a caller checks.
    """
    from splent_cli.utils.feature_requirements import parse_requirement

    contract = ((_parsed(text, what).get("tool") or {}).get("splent") or {}).get(
        "contract"
    ) or {}
    requires = contract.get("requires") or {}
    found = []
    for key in ("features", "features_optional"):
        for entry in requires.get(key) or []:
            try:
                requirement = parse_requirement(entry)
            except ValueError:
                continue
            found.append(requirement)
    return found


# ── Migrations ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Migration:
    revision: str
    down_revisions: tuple[str, ...]
    description: str
    filename: str


# Used when a script does not parse as Python; the same headers db:upgrade
# and db:status read.
_REVISION_RE = re.compile(r"^revision(?:\s*:[^=\n]*)?\s*=\s*['\"]([^'\"]+)['\"]", re.M)
_DOWN_REVISION_RE = re.compile(r"^down_revision(?:\s*:[^=\n]*)?\s*=\s*(.*)$", re.M)
_QUOTED_ID_RE = re.compile(r"['\"]([^'\"]+)['\"]")


def _literal_ids(node) -> tuple[str, ...]:
    try:
        value = ast.literal_eval(node)
    except (ValueError, SyntaxError, TypeError):
        return ()
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, (tuple, list)):
        return tuple(v for v in value if isinstance(v, str))
    return ()


def parse_migration(source: str, filename: str) -> Migration | None:
    """The revision a migration script declares, or None when it declares none."""
    revision: str | None = None
    down: tuple[str, ...] = ()
    doc: str | None = None
    try:
        tree = ast.parse(source)
    except SyntaxError:
        tree = None
    if tree is not None:
        doc = ast.get_docstring(tree)
        for node in tree.body:
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
            ):
                name, value = node.targets[0].id, node.value
            elif (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.value is not None
            ):
                name, value = node.target.id, node.value
            else:
                continue
            if name == "revision":
                ids = _literal_ids(value)
                revision = ids[0] if ids else None
            elif name == "down_revision":
                down = _literal_ids(value)
    else:
        match = _REVISION_RE.search(source)
        revision = match.group(1) if match else None
        match = _DOWN_REVISION_RE.search(source)
        down = tuple(_QUOTED_ID_RE.findall(match.group(1))) if match else ()
    if not revision:
        return None
    first_line = (
        (doc or "").strip().splitlines()[0].strip() if (doc or "").strip() else ""
    )
    return Migration(revision, down, first_line or filename, filename)


def migrations_in_dir(root: str | os.PathLike, name: str) -> dict[str, Migration]:
    """The migrations of the feature checked out at *root* (``src/<ns>/<name>``).

    Raises :class:`LookupFailed` when *root* holds no such package, so a
    broken checkout is never read as one without migrations.
    """
    root = Path(root)
    packages = sorted(p for p in root.glob(f"src/*/{name}") if p.is_dir())
    if not packages:
        raise LookupFailed(f"{root} holds no package {name}")
    found: dict[str, Migration] = {}
    for package in packages:
        for script in sorted((package / "migrations" / "versions").glob("*.py")):
            try:
                text = script.read_text(encoding="utf-8")
            except OSError:
                continue
            migration = parse_migration(text, script.name)
            if migration:
                found[migration.revision] = migration
    return found


def migrations_in_archive(data: bytes, name: str) -> dict[str, Migration]:
    """The migrations inside a wheel or an sdist of the feature *name*."""
    script_re = re.compile(
        rf"(?:^|/){re.escape(name)}/migrations/versions/([^/]+\.py)$"
    )
    package_re = re.compile(rf"(?:^|/){re.escape(name)}/")
    found: dict[str, Migration] = {}
    has_package = False

    def _take(member: str, read) -> None:
        nonlocal has_package
        if package_re.search(member):
            has_package = True
        match = script_re.search(member)
        if not match:
            return
        migration = parse_migration(read().decode("utf-8", "replace"), match.group(1))
        if migration:
            found[migration.revision] = migration

    buffer = io.BytesIO(data)
    if zipfile.is_zipfile(buffer):
        with zipfile.ZipFile(buffer) as archive:
            for member in archive.namelist():
                _take(member, lambda m=member: archive.read(m))
    else:
        try:
            archive = tarfile.open(fileobj=io.BytesIO(data), mode="r:*")
        except tarfile.TarError as e:
            raise LookupFailed(f"not a wheel or an sdist ({e})")
        with archive:
            for member in archive.getmembers():
                if not member.isfile():
                    continue
                _take(member.name, lambda m=member: archive.extractfile(m).read())
    if not has_package:
        raise LookupFailed(f"the archive holds no package {name}")
    return found


def download(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT) as response:
            return response.read()
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise LookupFailed(f"{url} could not be downloaded ({getattr(e, 'reason', e)})")


def pypi_file_url(dist: str, version: str) -> str | None:
    """URL of the wheel (or else the sdist) PyPI serves for one version, or None."""
    request = urllib.request.Request(
        f"https://pypi.org/pypi/{dist}/{version}/json",
        headers={"User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT) as response:
            data = json.loads(response.read().decode())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise LookupFailed(f"PyPI answered HTTP {e.code} for {dist} {version}")
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        raise LookupFailed(f"PyPI could not be read ({getattr(e, 'reason', e)})")
    files = [f for f in data.get("urls") or [] if not f.get("yanked")]
    for kind in ("bdist_wheel", "sdist"):
        for f in files:
            if f.get("packagetype") == kind and f.get("url"):
                return f["url"]
    return None


def _migrations_from_tag(feature: DeclaredFeature, tag: str) -> dict[str, Migration]:
    from splent_cli.services import remote

    with tempfile.TemporaryDirectory(prefix="splent-upgrade-") as tmp:
        dest = os.path.join(tmp, "checkout")
        hosted = remote.lookup(feature.ns_forge, feature.name)
        outcome, _, err = hosted.clone(dest, rev=tag)
        if outcome != remote.CLONE_SUCCESS:
            detail = (err or "").strip().splitlines()
            raise LookupFailed(
                f"{tag} is not cached, not on PyPI, and its tag could not be cloned"
                + (f" ({detail[-1]})" if detail else "")
            )
        return migrations_in_dir(dest, feature.name)


def feature_migrations(
    feature: DeclaredFeature,
    tag: str | None,
    *,
    workspace: str | os.PathLike,
    cache_root: str | os.PathLike,
    url: str | None = None,
) -> dict[str, Migration]:
    """The migrations *feature* ships at *tag*; None means its editable copy.

    Read from the cache when the version is there, otherwise from the file
    PyPI serves (*url* when pip already named it), otherwise from the tag on
    the forge, cloned into a temporary directory. Nothing in the workspace
    changes. Raises :class:`LookupFailed` when no source answers.
    """
    if tag is None:
        path = editable_feature_dir(workspace, feature.name, feature.ns_fs)
        if not path:
            raise LookupFailed(
                f"the editable copy of {feature.name} is not in the workspace"
            )
        return migrations_in_dir(path, feature.name)
    snapshot = Path(cache_root) / feature.ns_fs / f"{feature.name}@{tag}"
    if snapshot.is_dir():
        return migrations_in_dir(snapshot, feature.name)
    if url is None:
        url = pypi_file_url(feature.dist, tag.lstrip("v"))
    if url:
        return migrations_in_archive(download(url), feature.name)
    return _migrations_from_tag(feature, tag)


@dataclass
class Continuity:
    """How the migrations of a new version relate to those of the pinned one.

    ``missing`` are revisions of the pinned version the new one no longer
    ships, ``reparented`` revisions it still ships with a different parent.
    Either one is rewritten history. ``added`` are the new revisions, in the
    order db:upgrade applies them.
    """

    missing: list[str]
    reparented: list[str]
    added: list[Migration]

    @property
    def ok(self) -> bool:
        return not self.missing and not self.reparented


def _in_apply_order(scripts: dict[str, Migration]) -> list[Migration]:
    pending = dict(scripts)
    ordered: list[Migration] = []
    while pending:
        ready = [
            m
            for m in pending.values()
            if not any(parent in pending for parent in m.down_revisions)
        ] or list(pending.values())
        for migration in sorted(ready, key=lambda m: (m.filename, m.revision)):
            ordered.append(migration)
            pending.pop(migration.revision, None)
    return ordered


def check_continuity(
    old: dict[str, Migration], new: dict[str, Migration]
) -> Continuity:
    """Whether *new* keeps every revision of *old*, each with the same parents."""
    missing = sorted(set(old) - set(new))
    reparented = sorted(
        revision
        for revision in set(old) & set(new)
        if set(old[revision].down_revisions) != set(new[revision].down_revisions)
    )
    added = _in_apply_order({r: m for r, m in new.items() if r not in old})
    return Continuity(missing, reparented, added)


# ── What an editable copy holds ───────────────────────────────────────


@dataclass(frozen=True)
class EditableWork:
    """What the editable copy has that the release *tag* does not.

    ``ahead`` counts the commits of HEAD the tag does not contain, ``dirty``
    says whether the working tree has changes git would commit (untracked
    files included, ignored ones not).
    """

    tag: str
    ahead: int
    dirty: bool

    @property
    def unreleased(self) -> bool:
        return bool(self.ahead) or self.dirty


def _git(path, *args) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(path), *args],
        capture_output=True,
        text=True,
        timeout=GIT_TIMEOUT,
    )


def editable_work(path: str | os.PathLike, tag: str) -> EditableWork:
    """What pinning the editable copy at *path* to *tag* would leave behind.

    Only reads git, nothing is fetched. Raises :class:`LookupFailed` when
    that cannot be told: the copy is no git checkout, or its history does
    not hold *tag* (spelled with or without the ``v``).
    """
    try:
        inside = _git(path, "rev-parse", "--show-toplevel")
    except (OSError, subprocess.SubprocessError) as e:
        raise LookupFailed(f"git could not read the editable copy ({e})")
    if inside.returncode != 0 or os.path.realpath(
        inside.stdout.strip()
    ) != os.path.realpath(path):
        raise LookupFailed("the editable copy is not a git checkout")
    ref = None
    for spelling in dict.fromkeys((tag, tag.lstrip("v"), f"v{tag.lstrip('v')}")):
        found = _git(
            path, "rev-parse", "--verify", "--quiet", f"refs/tags/{spelling}^{{commit}}"
        )
        if found.returncode == 0 and found.stdout.strip():
            ref = found.stdout.strip()
            break
    if ref is None:
        raise LookupFailed(
            f"{tag} is not in the git history of the editable copy "
            "(git fetch --tags in it brings the tags of the forge)"
        )
    counted = _git(path, "rev-list", "--count", f"{ref}..HEAD")
    status = _git(path, "status", "--porcelain")
    if counted.returncode != 0 or status.returncode != 0:
        detail = (counted.stderr or status.stderr or "").strip().splitlines()
        raise LookupFailed(
            "git could not compare the editable copy with "
            f"{tag}" + (f" ({detail[-1]})" if detail else "")
        )
    try:
        ahead = int(counted.stdout.strip() or 0)
    except ValueError:
        raise LookupFailed(f"git could not count the commits after {tag}")
    return EditableWork(tag, ahead, bool(status.stdout.strip()))


# ── The pins in pyproject.toml, edited in place ───────────────────────

# Where a product declares features: the three lists of [tool.splent], and
# the legacy list feature_utils still reads.
FEATURE_LIST_PATHS = frozenset(
    {("tool", "splent", key) for key in FEATURE_LIST_KEYS}
    | {("project", "optional-dependencies", "features")}
)

_SAFE_ENTRY = re.compile(r"[A-Za-z0-9_.\-/@+]+")
_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")
_SCALAR = re.compile(r"[^\s,\]\}#]+")
_LINE_SCALAR = re.compile(r"[^\n#]*")
_ESCAPES = {"b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", '"': '"', "\\": "\\"}


@dataclass(frozen=True)
class _String:
    value: str
    start: int
    end: int
    quote: str
    multiline: bool


class _Scanner:
    """Just enough of TOML to find the strings of the feature lists.

    Tables, keys (bare, quoted, dotted), arrays, inline tables, the four kinds
    of string and comments. Anything else is skipped as a scalar. What it
    cannot read raises :class:`PinEditError`, and nothing is written.
    """

    def __init__(self, text: str):
        self.text = text
        self.n = len(text)
        self.found: list[_String] = []

    def _fail(self, at: int, what: str):
        line = self.text.count("\n", 0, at) + 1
        raise PinEditError(f"line {line} of pyproject.toml, {what}")

    def _inline_ws(self, i: int) -> int:
        while i < self.n and self.text[i] in " \t":
            i += 1
        return i

    def _blank(self, i: int) -> int:
        """Skip whitespace, newlines and comments."""
        while i < self.n:
            c = self.text[i]
            if c in " \t\r\n":
                i += 1
            elif c == "#":
                end = self.text.find("\n", i)
                i = self.n if end < 0 else end
            else:
                break
        return i

    def _end_of_line(self, i: int) -> int:
        i = self._inline_ws(i)
        if i < self.n and self.text[i] == "#":
            end = self.text.find("\n", i)
            return self.n if end < 0 else end
        if i < self.n and self.text[i] not in "\r\n":
            self._fail(i, "unexpected text after a value")
        return i

    def _string(self, i: int) -> tuple[_String, int]:
        text = self.text
        quote = text[i]
        if text.startswith(quote * 3, i):
            close = text.find(quote * 3, i + 3)
            while quote == '"' and close > 0 and _escaped(text, close):
                close = text.find(quote * 3, close + 1)
            if close < 0:
                self._fail(i, "a multi-line string never closes")
            end = close + 3
            while end < self.n and text[end] == quote and end - close < 5:
                end += 1
            return _String(text[i + 3 : end - 3], i, end, quote, True), end
        j = i + 1
        while j < self.n:
            c = text[j]
            if c == "\n":
                self._fail(i, "a string runs to the end of the line")
            if quote == '"' and c == "\\":
                j += 2
                continue
            if c == quote:
                raw = text[i + 1 : j]
                value = _decode_basic(raw) if quote == '"' else raw
                return _String(value, i, j + 1, quote, False), j + 1
            j += 1
        self._fail(i, "a string never closes")

    def _key(self, i: int) -> tuple[list[str], int]:
        parts: list[str] = []
        while True:
            i = self._inline_ws(i)
            if i < self.n and self.text[i] in "\"'":
                token, i = self._string(i)
                parts.append(token.value)
            else:
                match = _BARE_KEY.match(self.text, i)
                if not match:
                    self._fail(i, "a key was expected")
                parts.append(match.group(0))
                i = match.end()
            i = self._inline_ws(i)
            if i < self.n and self.text[i] == ".":
                i += 1
                continue
            return parts, i

    def _value(self, i: int, collect: bool, top: bool) -> int:
        c = self.text[i] if i < self.n else ""
        if c in ("'", '"'):
            _, i = self._string(i)
            return i
        if c == "[":
            return self._array(i + 1, collect)
        if c == "{":
            return self._inline_table(i + 1)
        match = (_LINE_SCALAR if top else _SCALAR).match(self.text, i)
        if not match or match.end() == i:
            self._fail(i, "a value was expected")
        return match.end()

    def _array(self, i: int, collect: bool) -> int:
        while True:
            i = self._blank(i)
            if i >= self.n:
                self._fail(i, "an array never closes")
            if self.text[i] == "]":
                return i + 1
            if collect and self.text[i] in "\"'":
                token, i = self._string(i)
                if not token.multiline:
                    self.found.append(token)
            else:
                i = self._value(i, False, False)
            i = self._blank(i)
            if i < self.n and self.text[i] == ",":
                i += 1
            elif i < self.n and self.text[i] == "]":
                return i + 1
            else:
                self._fail(i, "a comma or a closing bracket was expected")

    def _inline_table(self, i: int) -> int:
        while True:
            i = self._blank(i)
            if i < self.n and self.text[i] == "}":
                return i + 1
            _, i = self._key(i)
            if i >= self.n or self.text[i] != "=":
                self._fail(i, "an equals sign was expected")
            i = self._value(self._inline_ws(i + 1), False, False)
            i = self._blank(i)
            if i < self.n and self.text[i] == ",":
                i += 1
            elif i < self.n and self.text[i] == "}":
                return i + 1
            else:
                self._fail(i, "a comma or a closing brace was expected")

    def scan(self) -> list[_String]:
        table: tuple[str, ...] = ()
        i = 1 if self.text.startswith("﻿") else 0
        while True:
            i = self._blank(i)
            if i >= self.n:
                return self.found
            if self.text[i] == "[":
                double = self.text.startswith("[[", i)
                parts, i = self._key(i + (2 if double else 1))
                close = "]]" if double else "]"
                if not self.text.startswith(close, i):
                    self._fail(i, "a table header never closes")
                table = tuple(parts)
                i = self._end_of_line(i + len(close))
                continue
            parts, i = self._key(i)
            if i >= self.n or self.text[i] != "=":
                self._fail(i, "an equals sign was expected")
            path = table + tuple(parts)
            i = self._value(self._inline_ws(i + 1), path in FEATURE_LIST_PATHS, True)
            i = self._end_of_line(i)


def _escaped(text: str, at: int) -> bool:
    backslashes = 0
    while at - backslashes - 1 >= 0 and text[at - backslashes - 1] == "\\":
        backslashes += 1
    return backslashes % 2 == 1


def _decode_basic(raw: str) -> str:
    if "\\" not in raw:
        return raw
    out, i = [], 0
    while i < len(raw):
        c = raw[i]
        if c != "\\" or i + 1 >= len(raw):
            out.append(c)
            i += 1
            continue
        nxt = raw[i + 1]
        if nxt in _ESCAPES:
            out.append(_ESCAPES[nxt])
            i += 2
        elif nxt in "uU":
            width = 4 if nxt == "u" else 8
            try:
                out.append(chr(int(raw[i + 2 : i + 2 + width], 16)))
            except ValueError:
                out.append(raw[i : i + 2 + width])
            i += 2 + width
        else:
            out.append(raw[i : i + 2])
            i += 2
    return "".join(out)


def _expected_after(data: dict, replacements: dict[str, str]) -> dict:
    expected = copy.deepcopy(data)
    for path in FEATURE_LIST_PATHS:
        node = expected
        for part in path[:-1]:
            node = node.get(part) if isinstance(node, dict) else None
            if node is None:
                break
        if not isinstance(node, dict) or not isinstance(node.get(path[-1]), list):
            continue
        node[path[-1]] = [
            entry.replace(entry.strip(), replacements[entry.strip()])
            if isinstance(entry, str) and entry.strip() in replacements
            else entry
            for entry in node[path[-1]]
        ]
    return expected


def replace_feature_pins(text: str, replacements: dict[str, str]) -> str:
    """Return *text* with feature entries replaced inside the feature lists only.

    *replacements* maps an entry as declared (``splent_io/x@v1.0.0``) to the
    entry that replaces it. Only the characters between the quotes change:
    comments, order, layout and the quote style stay, and the same string
    anywhere else (a comment, a config value) is left alone. The result is
    parsed and compared with what was asked; any other difference raises
    :class:`PinEditError` and nothing should be written.
    """
    if not replacements:
        return text
    for new in replacements.values():
        if not _SAFE_ENTRY.fullmatch(new):
            raise PinEditError(f"{new!r} is not a feature entry")
    try:
        before = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise PinEditError(f"pyproject.toml does not parse ({e})")

    edits = []
    seen: set[str] = set()
    for token in _Scanner(text).scan():
        key = token.value.strip()
        if key in replacements:
            seen.add(key)
            value = token.value.replace(key, replacements[key])
            edits.append((token.start, token.end, f"{token.quote}{value}{token.quote}"))
    unreached = sorted(set(replacements) - seen)
    if unreached:
        raise PinEditError(
            f"{', '.join(unreached)} is not in a feature list that can be "
            "edited line by line, so the pins were not changed"
        )
    result = text
    for start, end, replacement in sorted(edits, reverse=True):
        result = result[:start] + replacement + result[end:]

    try:
        after = tomllib.loads(result)
    except tomllib.TOMLDecodeError as e:
        raise PinEditError(f"the edited pyproject.toml would not parse ({e})")
    if after != _expected_after(before, replacements):
        raise PinEditError(
            "the feature lists could not all be reached line by line, "
            "so the pins were not changed"
        )
    return result
