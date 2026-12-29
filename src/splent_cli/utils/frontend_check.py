"""What a product's features need from its pages, and what they ship (SD-01).

A feature with ``frontend/`` builds its own bundle (services/frontend.py)
and declares what it takes from the page instead of bundling it: the
singletons the shell provides, as ``peerDependencies`` (Bootstrap is
``window.bootstrap``), and the shell's capabilities it uses without
importing them, in ``splent.shell`` (``bootstrap-css``, ``icons``). Each
bundle is its own scope of modules, so private libraries never clash; what
can clash is what lives on the page, and that is what is checked here, for
the features the product selects, without Node, network or wheel:

* the peers and capabilities resolve against the product's shell, and the
  version it provides is in their range (F-PEER-MISSING, F-PEER-RANGE);
  an API a feature consumes, against the feature that provides it
  (F-CONSUMES-RANGE); two providers of one thing are an error
  (F-PROVIDER-DUP);
* no bundle ships a singleton the shell provides, but the shell's own when
  a feature is the shell, and no two bundle the one a feature provides
  (F-SINGLETON-BUNDLED);
* what a bundle ships is under a licence the feature may ship (F-LICENSE);
* each bundle matches its manifest (F-DIST-MISSING; F-DIST-STALE, a warning,
  for a working copy);
* a template uses no global of the page it does not declare
  (F-GLOBAL-UNDECLARED), and nothing loads from another origin (F-CDN): a
  feature with frontend/ ships what it loads, or asks for the host in
  ``splent.csp``;
* what a feature asks to add to the Content-Security-Policy of its pages
  (``splent.csp``) is what the product approves in ``[tool.splent.csp]``
  (F-CSP-UNAPPROVED, a warning: it is not added), and neither asks for a
  source the policy never takes (F-CSP-FORBIDDEN).

A legacy feature, one that builds its ``webpack.config.js`` against the
product's node_modules, declares nothing, so everything said about it is a
warning (F-LEGACY, and the globals and origins its code uses), and so is
what the product's own templates load.

The shell is the product's (the template's AdminKit build) until a feature
provides it. The product declares it in ``splent.provides`` of its
package.json; a product that does not is read from what its
``static/js/app.js`` carries.

A pinned feature is read from the projection its release wrote in
``[tool.splent.contract.frontend]`` and checked in its snapshot; a working
copy from frontend/package.json and the manifest its last build wrote.
:func:`lock` is the same reading as ``docker/frontend.lock.json``, which
product:build writes and the production image verifies the installed
bundles against.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import tomllib
from pathlib import Path

from splent_cli.utils.feature_package import package_dir
from splent_cli.services import compose, frontend
from splent_cli.utils.feature_utils import feature_distribution
from splent_cli.utils.npm_semver import is_range, satisfies
from splent_cli.utils.workspace_entities import package_of
from splent_cli.utils import project_toml
from splent_cli.utils.refs import short_name

ERROR = "error"
WARNING = "warning"
INFO = "info"

LOCK_FILE = "frontend.lock.json"
LOCK_SCHEMA = 1

FRONTEND = "frontend"
LEGACY = "legacy"
NONE = "none"


@dataclasses.dataclass
class Finding:
    severity: str
    code: str
    message: str


@dataclasses.dataclass
class Shell:
    """What the product's shell provides, ``{capability: {kind, version,
    global, set, from}}``, and where that was read: the product's
    package.json, or its AdminKit build when the product declares nothing."""

    product: str
    provides: dict
    source: str | None = None
    declared: bool = False

    def describe(self) -> str:
        parts = []
        for name, entry in sorted(self.provides.items()):
            if entry.get("kind") == "icons":
                parts.append(f"{entry.get('set') or name} icons")
            else:
                parts.append(f"{name} {entry.get('version') or '(no version)'}")
        return ", ".join(parts) if parts else "nothing"


@dataclasses.dataclass
class FeatureFrontend:
    """One selected feature, as this check reads it.

    ``kind`` is FRONTEND (it has frontend/), LEGACY (a webpack.config.js
    built against the product) or NONE. ``declaration`` holds what a
    feature with frontend/ declares and ships: ``entries``, ``peers``,
    ``shell``, ``provides``, ``consumes``, ``bundled`` as ``{package:
    "<version> <licence>"}``, ``manifest_sha256`` and ``exceptions`` (its
    splent.licenseExceptions).
    """

    entry: str
    name: str
    namespace: str
    version: str | None
    root: str
    kind: str
    license: str | None = None
    declaration: dict = dataclasses.field(default_factory=dict)

    @property
    def short(self) -> str:
        return short_name(self.name)

    @property
    def pinned(self) -> bool:
        return self.version is not None

    @property
    def assets(self) -> Path:
        return frontend.assets_dir(self.root, self.namespace, self.name)


@dataclasses.dataclass
class FrontendCheck:
    shell: Shell
    features: list[FeatureFrontend]
    findings: list[Finding] = dataclasses.field(default_factory=list)
    # {peer or capability of a feature: (provider, version)}, by feature.
    resolved: dict = dataclasses.field(default_factory=dict)

    def add(self, severity: str, code: str, message: str) -> None:
        self.findings.append(Finding(severity, code, message))

    @property
    def errors(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == ERROR]

    @property
    def warnings(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == WARNING]

    @property
    def infos(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == INFO]

    @property
    def ok(self) -> bool:
        return not self.errors

    def of_kind(self, kind: str) -> list[FeatureFrontend]:
        return [f for f in self.features if f.kind == kind]


# ── The shell ─────────────────────────────────────────────────────────


_BOOTSTRAP_VERSION = re.compile(r'VERSION\(\)\s*\{\s*return\s*"(\d+\.\d+\.\d+)"')
_FEATHER = re.compile(r"feather feather-")


def product_shell(product_dir) -> Shell:
    """What the product's shell provides.

    ``splent.provides`` of the product's package.json when it declares it.
    Otherwise what the template's shell carries: AdminKit's
    ``static/js/app.js`` bundles Bootstrap, whose version it states, and
    feather; ``static/css/app.css`` Bootstrap's CSS of the same version.
    """
    from splent_cli.utils.workspace_entities import package_of

    product_dir = Path(product_dir)
    # Its name, which is its package under src/; the folder may differ.
    product = package_of(product_dir)
    try:
        pkg = json.loads((product_dir / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pkg = {}
    declared = (
        (pkg.get("splent") or {}).get("provides") if isinstance(pkg, dict) else None
    )
    if isinstance(declared, dict):
        return Shell(product, declared, "package.json", declared=True)

    static = Path("src") / product / "static"
    provides: dict = {}
    script = static / "js" / "app.js"
    try:
        text = (product_dir / script).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return Shell(product, provides)
    version = _BOOTSTRAP_VERSION.search(text)
    if version:
        provides["bootstrap"] = {
            "kind": "lib",
            "global": "bootstrap",
            "version": version.group(1),
            "from": script.as_posix(),
        }
        stylesheet = static / "css" / "app.css"
        if (product_dir / stylesheet).is_file():
            provides["bootstrap-css"] = {
                "kind": "css",
                "version": version.group(1),
                "from": stylesheet.as_posix(),
            }
    if _FEATHER.search(text):
        provides["icons"] = {
            "kind": "icons",
            "set": "feather",
            "from": script.as_posix(),
        }
    return Shell(product, provides, script.as_posix())


# ── The features ──────────────────────────────────────────────────────


def _split_entry(entry: str) -> tuple[str, str, str | None]:
    clean = compose.normalize_feature_ref(entry)
    namespace, _, rest = clean.partition("/")
    name, _, version = rest.partition("@")
    return namespace, name, (version.lstrip("v") or None)


def _pyproject(root: str) -> dict:
    try:
        with open(os.path.join(root, "pyproject.toml"), "rb") as handle:
            return project_toml.load(handle)
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def _is_legacy(root: str, name: str) -> bool:
    return any(Path(root, "src").glob(f"*/{name}/assets/js/webpack.config.js"))


def _bundled_of(manifest: dict | None) -> dict[str, str]:
    """``{package: "<version> <licence>"}`` of a manifest, as the
    contract's projection writes it."""
    bundled: dict[str, str] = {}
    for item in (manifest or {}).get("bundled", []):
        name = item.get("name")
        if not name:
            continue
        described = f"{item.get('version')} {item.get('license') or 'UNKNOWN'}"
        bundled[name] = (
            f"{bundled[name]}, {described}" if name in bundled else described
        )
    return bundled


def read_feature(workspace: str, entry: str) -> FeatureFrontend:
    """The feature ENTRY of a product's pyproject, from the copy the product
    uses (``compose.feature_dir``): its snapshot when it is pinned, its
    working copy when it is not."""
    namespace, name, version = _split_entry(entry)
    root = compose.feature_dir(workspace, compose.normalize_feature_ref(entry))
    data = _pyproject(root)
    license_ = data.get("project", {}).get("license")
    license_ = license_ if isinstance(license_, str) else None
    namespace = frontend.namespace_of(root, name) or namespace
    feature = FeatureFrontend(
        entry, name, namespace, version, root, NONE, license=license_
    )
    if not frontend.declares(root):
        feature.kind = LEGACY if _is_legacy(root, name) else NONE
        return feature
    feature.kind = FRONTEND
    try:
        pkg = frontend.package(root)
    except frontend.FrontendError:
        pkg = {}
    splent = pkg.get("splent") or {}
    manifest = _read_json(feature.assets / "meta" / "manifest.json")
    contract = (data.get("tool", {}).get("splent", {}).get("contract", {}) or {}).get(
        "frontend"
    )
    if version is not None and isinstance(contract, dict) and contract:
        # A release: what its tag says it ships, as product:validate reads
        # it in CI, where no wheel is downloaded.
        declaration = {
            key: contract.get(key) or {}
            for key in ("peers", "shell", "provides", "consumes", "csp", "bundled")
        }
        declaration["entries"] = list(contract.get("entries") or [])
        declaration["manifest_sha256"] = contract.get("manifest_sha256")
    else:
        # A working copy, or a release from before the projection: what
        # frontend/package.json declares and what its last build shipped.
        entries = splent.get("entries")
        if entries is None:
            entries = {feature.short: "./js/scripts.js"}
        declaration = {
            "entries": sorted(entries) if isinstance(entries, dict) else [],
            "peers": pkg.get("peerDependencies") or {},
            "shell": splent.get("shell") or {},
            "provides": splent.get("provides") or {},
            "consumes": splent.get("consumes") or {},
            "csp": splent.get("csp") or {},
            "bundled": _bundled_of(manifest),
            "manifest_sha256": frontend.manifest_sha256(feature.assets),
        }
    declaration["exceptions"] = splent.get("licenseExceptions") or []
    feature.declaration = declaration
    return feature


def _read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def read_features(workspace: str, entries) -> list[FeatureFrontend]:
    seen, features = set(), []
    for entry in entries:
        feature = read_feature(workspace, entry)
        if feature.name in seen:
            continue
        seen.add(feature.name)
        features.append(feature)
    return features


# ── What the templates and the code use ───────────────────────────────

# Globals a feature's code finds on the page without importing them. The
# shell's two it provides (capability: the one that declares them); the
# others AdminKit's app.js happens to expose, which are no part of what the
# shell provides; and Metronic's, which nothing provides any more (R9).
SHELL_GLOBALS = {
    "bootstrap": (re.compile(r"\bbootstrap\.[A-Z]\w*"), "bootstrap"),
    "feather": (re.compile(r"\bfeather\.(?:replace|icons)\b"), "icons"),
}
ADMINKIT_GLOBALS = {
    "Chart": re.compile(r"\bnew\s+Chart\s*\(|\bChart\.(?:register|defaults)\b"),
    "flatpickr": re.compile(r"\bflatpickr\s*\("),
    "jsVectorMap": re.compile(r"\bnew\s+jsVectorMap\b"),
}
METRONIC_GLOBALS = {
    "KT": re.compile(
        r"\bKT(?:App|Util|Stepper|Menu|Search|Drawer|Scroll|Sticky|"
        r"Swapper|Toggle|ImageInput|PasswordMeter|Dialer|Cookie|"
        r"EventHandler|BlockUI|Components)\b"
    ),
    "toastr": re.compile(r"\btoastr\."),
    "Tagify": re.compile(r"\bnew\s+Tagify\b"),
    "Dropzone": re.compile(
        r"\bnew\s+Dropzone\b|\bDropzone\.(?:autoDiscover|options)\b"
    ),
    "Draggable": re.compile(r"\bDraggable\.\w"),
    "noUiSlider": re.compile(r"\bnoUiSlider\.\w"),
    "DataTable": re.compile(r"\.DataTable\s*\("),
    "select2": re.compile(r"\.select2\s*\("),
    "jQuery": re.compile(r"\bjQuery\b|(?<![\w$])\$\(\s*(?:document|window|['\"])"),
}
_IMPORTED = re.compile(
    r"\bimport\s+(?:\*\s+as\s+)?(\w+)|\bimport\s*\{([^}]*)\}|\b(?:const|let|var)\s+(\w+)\s*=\s*require\("
)

# Hosts that serve libraries and fonts to other sites' pages.
_CDN_HOSTS = (
    r"cdn\.jsdelivr\.net|unpkg\.com|cdnjs\.cloudflare\.com|fonts\.googleapis\.com|"
    r"fonts\.gstatic\.com|esm\.run|esm\.sh|cdn\.skypack\.dev|ga\.jspm\.io|"
    r"code\.jquery\.com|ajax\.googleapis\.com|stackpath\.bootstrapcdn\.com|"
    r"maxcdn\.bootstrapcdn\.com|use\.fontawesome\.com|kit\.fontawesome\.com"
)
_URL = r"((?:https?:)?//[^\s\"'`)<>]+)"
_RESOURCE_TAG = re.compile(
    r"<(?:script|img|iframe|source|video|audio|embed)\b[^>]*?\bsrc\s*=\s*[\"']" + _URL,
    re.IGNORECASE,
)
_LINK_TAG = re.compile(r"<link\b[^>]*>", re.IGNORECASE)
_LINK_LOADS = re.compile(
    r"\brel\s*=\s*[\"'][^\"']*\b(?:stylesheet|preload|modulepreload|prefetch|icon|manifest)\b",
    re.IGNORECASE,
)
_LINK_HREF = re.compile(r"\bhref\s*=\s*[\"']" + _URL, re.IGNORECASE)
_CSS_LOAD = re.compile(r"(?:@import\s+(?:url\()?|url\()\s*[\"']?" + _URL, re.IGNORECASE)
_JS_LOAD = re.compile(
    r"\b(?:fetch|import|importScripts|new\s+(?:Shared)?Worker)\s*\(\s*[\"'`]" + _URL
)
_CDN_STRING = re.compile(r"[\"'`]((?:https?:)?//(?:" + _CDN_HOSTS + r")[^\s\"'`]*)")

_JINJA_COMMENT = re.compile(r"\{#.*?#\}", re.DOTALL)
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_LINE_COMMENT = re.compile(r"^\s*//.*$", re.MULTILINE)


def _without_comments(text: str, *, template: bool) -> str:
    if template:
        text = _HTML_COMMENT.sub("", _JINJA_COMMENT.sub("", text))
    return _LINE_COMMENT.sub("", _BLOCK_COMMENT.sub("", text))


def _sources(feature: FeatureFrontend, *, code: bool):
    """``(path relative to the package, text, is a template)`` of the
    feature's templates and, with CODE, of its own JS and CSS: never what
    it vendors, what a build wrote, or a webpack config."""
    package = package_dir(feature.root, feature.name, feature.namespace)
    paths = sorted((package / "templates").rglob("*.html"))
    if code:
        for folder, patterns in (("js", ("*.js", "*.mjs")), ("css", ("*.css",))):
            for pattern in patterns:
                paths += sorted((package / "assets" / folder).rglob(pattern))
    for path in paths:
        if path.name.startswith("webpack.") or "node_modules" in path.parts:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        template = path.suffix == ".html"
        yield (
            path.relative_to(package).as_posix(),
            _without_comments(text, template=template),
            template,
        )


def globals_used(feature: FeatureFrontend, *, code: bool) -> dict[str, list[str]]:
    """``{global: [files]}`` of the page globals the feature's templates
    (and, with CODE, its own JS) use without importing them."""
    used: dict[str, list[str]] = {}
    tables = (SHELL_GLOBALS, ADMINKIT_GLOBALS, METRONIC_GLOBALS)
    for relative, text, _ in _sources(feature, code=code):
        imported = set()
        for match in _IMPORTED.finditer(text):
            for group in match.groups():
                for name in (group or "").split(","):
                    imported.add(name.split(" as ")[-1].strip())
        for table in tables:
            for name, pattern in table.items():
                pattern = pattern[0] if isinstance(pattern, tuple) else pattern
                for match in pattern.finditer(text):
                    found = match.group(0).lstrip(".")
                    found = name if name != "KT" else found
                    if found in imported:
                        continue
                    files = used.setdefault(found, [])
                    if relative not in files:
                        files.append(relative)
    return used


def origins_loaded(sources) -> dict[str, list[str]]:
    """``{url: [files]}`` of what SOURCES load from another origin: a
    ``src`` or a ``<link>`` to a resource, an ``@import`` or ``url()``, a
    ``fetch``, ``import()`` or worker, and any string naming a CDN. A
    navigation link is no load."""
    found: dict[str, list[str]] = {}

    def add(url: str, relative: str) -> None:
        files = found.setdefault(url.rstrip("\\"), [])
        if relative not in files:
            files.append(relative)

    for relative, text, template in sources:
        if template:
            for match in _RESOURCE_TAG.finditer(text):
                add(match.group(1), relative)
            for tag in _LINK_TAG.finditer(text):
                href = _LINK_HREF.search(tag.group(0))
                if href and _LINK_LOADS.search(tag.group(0)):
                    add(href.group(1), relative)
        for pattern in (_CSS_LOAD, _JS_LOAD, _CDN_STRING):
            for match in pattern.finditer(text):
                add(match.group(1), relative)
    return found


def _product_sources(product_dir: str):
    product = package_of(product_dir)
    templates = Path(product_dir, "src", product, "templates")
    for path in sorted(templates.rglob("*.html")):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        yield (
            Path("src", product, "templates", path.relative_to(templates)).as_posix(),
            _without_comments(text, template=True),
            True,
        )


# ── The check ─────────────────────────────────────────────────────────


def _range_holds(version, wanted) -> bool | None:
    """Whether VERSION is in WANTED; None when either does not parse."""
    try:
        return satisfies(str(version), str(wanted))
    except ValueError:
        return None


def check_product(
    workspace: str, product_dir: str, entries, *, csp_approvals=None
) -> FrontendCheck:
    """The frontend of the features ENTRIES names, in the product at
    PRODUCT_DIR (see the module's docstring). CSP_APPROVALS is the
    product's ``[tool.splent.csp]``, None when it has none."""
    shell = product_shell(product_dir)
    features = read_features(workspace, entries)
    check = FrontendCheck(shell, features)
    registry = frontend.singletons()
    built = check.of_kind(FRONTEND)

    providers = _providers(check, built)
    for feature in built:
        _check_needs(check, feature, registry, providers)
        _check_consumes(check, feature, built)
        _check_licences(check, feature)
        _check_dist(check, feature)
        _check_globals(check, feature, code=False)
    _check_singletons(check, built, registry)
    _check_csp(check, built, csp_approvals, present={f.short for f in features})

    for feature in check.of_kind(LEGACY):
        _check_globals(check, feature, code=True)
    for feature in features:
        _check_origins(
            check,
            feature.short,
            _sources(feature, code=True),
            declared=feature.kind == FRONTEND,
            allowed=_csp_hosts(feature),
        )
    _check_origins(check, shell.product, _product_sources(product_dir))

    legacy = [f.short for f in check.of_kind(LEGACY)]
    if legacy:
        check.add(
            WARNING,
            "F-LEGACY",
            f"{_count(len(legacy), 'feature')} build in legacy mode, against the "
            f"product's node_modules, and declare nothing of what they take from "
            f"the page: {', '.join(legacy)}. splent feature:frontend-init moves "
            "one to frontend/.",
        )
    return check


def _count(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def _providers(check: FrontendCheck, built) -> dict:
    """``{name: (provider, entry)}``: what the shell provides and what each
    feature provides, two providers of one name being an error."""
    providers = {
        name: (check.shell.product, entry)
        for name, entry in check.shell.provides.items()
    }
    for feature in built:
        for name, entry in (feature.declaration.get("provides") or {}).items():
            if name in providers:
                check.add(
                    ERROR,
                    "F-PROVIDER-DUP",
                    f"{feature.short} provides {name}, which "
                    f"{providers[name][0]} provides already: a page holds one.",
                )
                continue
            providers[name] = (feature.short, entry if isinstance(entry, dict) else {})
    return providers


def _check_needs(check, feature, registry, providers) -> None:
    """F-PEER-MISSING and F-PEER-RANGE, for the peers and the shell
    capabilities FEATURE declares."""
    needs = []
    for peer, wanted in (feature.declaration.get("peers") or {}).items():
        singleton = registry.get(peer) or {}
        capability = (
            singleton.get("capability")
            if singleton.get("provider") == "shell"
            else None
        )
        needs.append((peer, capability or peer, wanted, "peerDependency"))
    for capability, wanted in (feature.declaration.get("shell") or {}).items():
        needs.append((capability, capability, wanted, "splent.shell"))

    for name, capability, wanted, declared in needs:
        what = f"{feature.short} needs {name} {wanted} ({declared})"
        provider = providers.get(capability)
        if provider is None:
            check.add(
                ERROR,
                "F-PEER-MISSING",
                f"{what}, and nothing provides it: not the shell of "
                f"{check.shell.product}, not a selected feature.",
            )
            continue
        by, entry = provider
        if entry.get("kind") == "icons" and not is_range(wanted):
            offered = entry.get("set") or capability
            if offered != wanted:
                check.add(
                    ERROR,
                    "F-PEER-RANGE",
                    f"{feature.short} draws {wanted} icons ({declared}); {by} "
                    f"provides {offered} icons.",
                )
                continue
            check.resolved.setdefault(feature.name, {})[name] = (by, offered)
            continue
        version = entry.get("version")
        holds = _range_holds(version, wanted) if version else None
        if version is None:
            check.add(
                ERROR,
                "F-PEER-RANGE",
                f"{what}; {by} provides it without saying which version.",
            )
        elif holds is None:
            check.add(
                ERROR,
                "F-PEER-RANGE",
                f"{what}, and {wanted!r} is no npm range, or {version!r} no version.",
            )
        elif not holds:
            check.add(ERROR, "F-PEER-RANGE", f"{what}; {by} provides {version}.")
        else:
            check.resolved.setdefault(feature.name, {})[name] = (by, version)


def _check_consumes(check, feature, built) -> None:
    by_short = {f.short: f for f in built}
    selected = {f.short: f for f in check.features}
    for api, wanted in (feature.declaration.get("consumes") or {}).items():
        wanted = wanted if isinstance(wanted, dict) else {}
        provider_name = short_name(str(wanted.get("feature") or ""))
        range_ = wanted.get("range") or "*"
        provider = by_short.get(provider_name)
        offered = (
            (provider.declaration.get("provides") or {}).get(api) if provider else None
        )
        what = f"{feature.short} consumes {api} {range_} from {provider_name or '?'}"
        if not isinstance(offered, dict):
            other = selected.get(provider_name)
            if provider is not None:
                why = "it does not provide."
            elif other is not None and other.kind == LEGACY:
                why = "it does not provide: it builds in legacy mode and declares nothing."
            elif other is not None:
                why = "it does not provide: it has no frontend/."
            else:
                why = "this product does not select."
            check.add(ERROR, "F-CONSUMES-RANGE", f"{what}, which {why}")
            continue
        holds = _range_holds(offered.get("version"), range_)
        if not holds:
            check.add(
                ERROR,
                "F-CONSUMES-RANGE",
                f"{what}; it provides {offered.get('version') or 'no version'}.",
            )


def _bundled_entries(feature) -> list[tuple[str, str, str | None]]:
    """``(package, version, licence)`` of what FEATURE's bundle ships."""
    found = []
    for name, described in (feature.declaration.get("bundled") or {}).items():
        for one in str(described).split(", "):
            version, _, license_ = one.partition(" ")
            found.append(
                (name, version, None if license_ in ("", "UNKNOWN") else license_)
            )
    return found


def provides_singleton(provides: dict, singleton: dict) -> bool:
    """Whether PROVIDES, a feature's ``splent.provides``, names SINGLETON's
    capability under the global the registry gives it: the feature is then
    the shell, the one that sets it on the page, and bundles it."""
    entry = (provides or {}).get(singleton.get("capability"))
    return isinstance(entry, dict) and entry.get("global") == singleton.get("global")


def _check_singletons(check, built, registry) -> None:
    """F-SINGLETON-BUNDLED: a bundle ships a singleton the shell provides,
    unless its feature is the one that provides it, or two bundle the one a
    feature provides."""
    bundlers: dict[str, list[str]] = {}
    for feature in built:
        provides = feature.declaration.get("provides") or {}
        for name, version, _ in _bundled_entries(feature):
            singleton = registry.get(name)
            if not singleton:
                continue
            if singleton.get("provider") == "shell":
                if provides_singleton(provides, singleton):
                    continue
                check.add(
                    ERROR,
                    "F-SINGLETON-BUNDLED",
                    f"{feature.short} bundles {name} {version}, which the shell "
                    f"provides as window.{singleton.get('global')}: it is a "
                    "peerDependency, never a dependency.",
                )
            else:
                bundlers.setdefault(name, []).append(feature.short)
    for name, shorts in sorted(bundlers.items()):
        if len(shorts) > 1:
            reason = registry[name].get("reason")
            check.add(
                ERROR,
                "F-SINGLETON-BUNDLED",
                f"{', '.join(shorts[:-1])} and {shorts[-1]} each bundle {name}, and "
                f"a page holds one ({reason}): one of them provides it, the "
                "others use what it provides.",
            )


def _check_licences(check, feature) -> None:
    from splent_cli.utils.frontend_licenses import check as gate

    packages = [
        {"name": name, "version": version, "license": license_}
        for name, version, license_ in _bundled_entries(feature)
    ]
    if not packages:
        return
    report = gate(
        {"packages": packages}, feature.license, feature.declaration.get("exceptions")
    )
    for problem in report.problems:
        check.add(ERROR, "F-LICENSE", f"{feature.short}: {problem}.")
    for warning in report.warnings:
        check.add(WARNING, "F-LICENSE-REVIEW", f"{feature.short}: {warning}.")


def _check_dist(check, feature) -> None:
    """F-DIST-MISSING and F-DIST-STALE: the bundle is there and matches its
    manifest, and a release's manifest is the one its contract names."""
    lock = Path(feature.root, frontend.FRONTEND_DIR, frontend.LOCK)
    problems = frontend.verify_assets(
        feature.assets, lock=lock, production=feature.pinned
    )
    recorded = feature.declaration.get("manifest_sha256")
    on_disk = frontend.manifest_sha256(feature.assets)
    if feature.pinned and recorded and on_disk and recorded != on_disk:
        problems.append("assets/meta/manifest.json is not the one its contract names")
    if not problems:
        return
    if feature.pinned:
        code = "F-DIST-MISSING" if on_disk is None else "F-DIST-STALE"
        check.add(
            ERROR,
            code,
            f"{feature.short} {feature.version} does not carry the bundle its "
            f"release built: {'; '.join(problems)}.",
        )
    else:
        check.add(
            WARNING,
            "F-DIST-STALE",
            f"{feature.short}'s bundle does not match its sources: "
            f"{'; '.join(problems)}. Run splent feature:compile {feature.short}.",
        )


def _check_globals(check, feature, *, code: bool) -> None:
    """F-GLOBAL-UNDECLARED. A feature with frontend/ declares what its
    templates take from the page, so an undeclared global there is an
    error; a legacy feature declares nothing, so what its code and
    templates use is said, as a warning."""
    used = globals_used(feature, code=code)
    if not used:
        return
    declared = set(feature.declaration.get("peers") or {}) | set(
        feature.declaration.get("shell") or {}
    )
    if "feather-icons" in declared:
        declared.add("icons")
    said = []
    for name, files in sorted(used.items()):
        where = ", ".join(files[:3]) + (", ..." if len(files) > 3 else "")
        if name in SHELL_GLOBALS:
            capability = SHELL_GLOBALS[name][1]
            if name in declared or capability in declared:
                continue
            said.append(
                f"{name} (the shell's: declare "
                + (
                    "a peerDependency"
                    if name == "bootstrap"
                    else f'"{capability}" in splent.shell'
                )
                + f"; {where})"
            )
        elif name in ADMINKIT_GLOBALS:
            said.append(
                f"{name} (AdminKit's, which the shell does not provide: bundle "
                f"it; {where})"
            )
        else:
            said.append(f"{name} (Metronic's, which no feature provides, R9; {where})")
    if not said:
        return
    if feature.kind == LEGACY:
        check.add(
            WARNING,
            "F-GLOBAL-UNDECLARED",
            f"{feature.short} uses globals of the page it cannot declare in "
            f"legacy mode: {'; '.join(said)}.",
        )
    else:
        check.add(
            ERROR,
            "F-GLOBAL-UNDECLARED",
            f"{feature.short}'s templates use globals of the page it does not "
            f"declare: {'; '.join(said)}.",
        )


def _csp_hosts(feature) -> list[str]:
    """The hosts FEATURE asks for in splent.csp, whatever the directive."""
    hosts = []
    for sources in (feature.declaration.get("csp") or {}).values():
        if isinstance(sources, str):
            sources = sources.split()
        for source in sources if isinstance(sources, list) else []:
            if "://" in str(source):
                hosts.append(str(source).rstrip("/"))
    return hosts


def _from_host(url: str, hosts) -> bool:
    """Whether URL is on one of HOSTS, CSP host sources such as
    ``https://models.example.org`` or ``https://*.example.org``."""
    scheme, _, rest = url.partition("://")
    host = rest.split("/", 1)[0].lower()
    for source in hosts:
        wanted_scheme, _, wanted = source.lower().partition("://")
        wanted = wanted.split("/", 1)[0]
        if wanted_scheme != scheme.lower():
            continue
        if host == wanted or (wanted.startswith("*.") and host.endswith(wanted[1:])):
            return True
    return False


def _check_origins(check, who: str, sources, *, declared=False, allowed=()) -> None:
    """F-CDN: what WHO loads from another origin. A feature with frontend/
    (DECLARED) ships what it loads, or asks for the host in splent.csp
    (ALLOWED), so anything else it loads is an error; for a legacy feature
    and the product's templates it is said, as a warning."""
    loaded = {
        url: files
        for url, files in origins_loaded(sources).items()
        if not (declared and _from_host(url, allowed))
    }
    if not loaded:
        return
    said = [
        f"{url} ({', '.join(files[:2])}{', ...' if len(files) > 2 else ''})"
        for url, files in sorted(loaded.items())
    ]
    if declared:
        check.add(
            ERROR,
            "F-CDN",
            f"{who} loads from other origins, which the page then depends on: "
            f"{'; '.join(said)}. A feature with frontend/ ships what it loads "
            "(an npm dependency, or splent.vendored), or asks for the host in "
            "splent.csp when it is a service it talks to.",
        )
        return
    check.add(
        WARNING,
        "F-CDN",
        f"{who} loads from other origins, which the page then depends on: "
        f"{'; '.join(said)}.",
    )


def _check_csp(check, built, approvals, present=None) -> None:
    """F-CSP-UNAPPROVED and F-CSP-FORBIDDEN: what each feature asks to add
    to the Content-Security-Policy of the pages it draws on, against what
    the product approves in [tool.splent.csp], under the framework's rules
    (splent_framework.managers.csp).

    PRESENT names every feature of the product. A feature may also ask from
    its code (csp.ask), which no file says: an approval for one of them that
    splent.csp does not hold is said, not warned about, and the app's log
    names what a page asks for and the product does not approve."""
    try:
        from splent_framework.managers import csp as rules
    except ImportError:
        if any(f.declaration.get("csp") for f in built) or approvals:
            check.add(
                INFO,
                "F-CSP",
                "The installed splent_framework composes no Content-Security-"
                "Policy yet, so what the features ask for in splent.csp is not "
                "checked.",
            )
        return
    approved = {}
    if approvals is not None:
        try:
            approved = rules.parse_approvals(approvals)
        except ValueError as e:
            check.add(ERROR, "F-CSP-FORBIDDEN", f"[tool.splent.csp]: {e}.")
    asked_by = {}
    for feature in built:
        asked = rules.requested({"csp": feature.declaration.get("csp")})
        asked_by[feature.short] = asked
        granted = approved.get(feature.short) or {}
        missing = []
        for directive, sources in sorted(asked.items()):
            unapproved = []
            for source in sources:
                why = rules.forbidden(directive, source)
                if why:
                    check.add(
                        ERROR,
                        "F-CSP-FORBIDDEN",
                        f"{feature.short} asks for {source} in {directive} "
                        f"(splent.csp): {why}.",
                    )
                elif source not in (granted.get(directive) or []):
                    unapproved.append(source)
            if unapproved:
                missing.append(f"{directive} {' '.join(unapproved)}")
        if missing:
            lines = ", ".join(f'"{line}"' for line in missing)
            check.add(
                WARNING,
                "F-CSP-UNAPPROVED",
                f"{feature.short} asks the pages it draws on for {lines}, which "
                "the product does not approve, so they are not added. Approve "
                f"them in [tool.splent.csp]: {feature.short} = [{lines}].",
            )
    for short, directives in sorted(approved.items()):
        asked = asked_by.get(short)
        unasked = [
            f"{directive} {source}"
            for directive, sources in sorted(directives.items())
            for source in sources
            if asked is None or source not in (asked.get(directive) or [])
        ]
        if not unasked:
            continue
        if present is not None and short in present:
            check.add(
                INFO,
                "F-CSP-ASKED-IN-CODE",
                f"[tool.splent.csp] approves {', '.join(unasked)} for {short}, "
                "which splent.csp does not ask for: the page gets them only "
                "when the feature asks from its code (csp.ask).",
            )
            continue
        why = (
            "which is not a feature with frontend/ of this product"
            if asked is None
            else "which does not ask for them"
        )
        check.add(
            WARNING,
            "F-CSP-UNAPPROVED",
            f"[tool.splent.csp] approves {', '.join(unasked)} for {short}, {why}: "
            "nothing is added for it.",
        )


# ── docker/frontend.lock.json ─────────────────────────────────────────


def lock(check: FrontendCheck, data: dict) -> dict:
    """``docker/frontend.lock.json``: for each feature with frontend/, the
    version, the manifest and what it ships, with the provider that
    satisfies each of its peers; the shell; and the features still built in
    legacy mode. DATA is the product's parsed pyproject, for the names PyPI
    knows the features by. The production image checks the bundles pip
    installed against it (``splent feature:compile --verify``)."""
    features = {}
    for feature in sorted(check.of_kind(FRONTEND), key=lambda f: f.name):
        declaration = feature.declaration
        resolved = check.resolved.get(feature.name, {})
        peers = {}
        for name, wanted in sorted((declaration.get("peers") or {}).items()):
            by, version = resolved.get(name, (None, None))
            peers[name] = {"range": wanted, "provider": by, "version": version}
        features[feature.name] = {
            "namespace": feature.namespace,
            "distribution": feature_distribution(data, feature.name),
            "version": feature.version,
            "entries": sorted(declaration.get("entries") or []),
            "manifest_sha256": declaration.get("manifest_sha256"),
            "bundled": dict(sorted((declaration.get("bundled") or {}).items())),
            "peers": peers,
            "shell": dict(sorted((declaration.get("shell") or {}).items())),
            "consumes": dict(sorted((declaration.get("consumes") or {}).items())),
        }
    return {
        "schema": LOCK_SCHEMA,
        "product": check.shell.product,
        "shell": {
            "source": check.shell.source,
            "provides": dict(sorted(check.shell.provides.items())),
        },
        "features": features,
        "legacy": sorted(f.name for f in check.of_kind(LEGACY)),
    }


def lock_text(document: dict) -> str:
    return json.dumps(document, indent=2) + "\n"


def read_lock(product_dir) -> dict | None:
    """The product's docker/frontend.lock.json, or None without one."""
    return _read_json(Path(product_dir, "docker", LOCK_FILE))
