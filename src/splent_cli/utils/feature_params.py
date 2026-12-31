"""
The parameters a product's features declare, and the product's values for
them, checked without building the app.

A feature declares the type and limits of the keys it reads in
``[tool.splent.config_schema]`` (``splent_framework.params.schema``, which
the boot reads too). A product decides values for them in its own
``[tool.splent.config]``. Before, nothing compared the two: a misspelt key
went to the environment where nobody read it, and a value of the wrong type
reached a feature that quietly kept its default.

:func:`check_product` is phase 6 of product:validate and part of the
pre-flight of product:derive and product:build:

- every key the product sets belongs to a feature it selects, and when that
  feature has a schema, the value is checked against it (type, range,
  choices, pattern, and that a template it names exists);
- a required key bound at derivation is set by the product;
- a secret is never written in the product's pyproject.toml, which is
  committed;
- the sentences it changes in [tool.splent.wording] are ones a feature says.

A feature without a schema is never a reason to fail: its keys are said to
be unchecked, in one line. A key no feature declares fails only when every
feature of the product has a schema, since otherwise one of them may read it
without declaring it.
"""

from __future__ import annotations

import ast
import functools
import glob
import os
import re
import tomllib
from dataclasses import dataclass, field

from splent_framework.params.schema import (
    MISSING,
    PLACEHOLDER,
    FeatureParams,
    Param,
    ParamError,
    breaking_changes,
    read_pyproject,
    short_name,
)

from splent_cli.utils.io_utils import read_env_file
from splent_cli.services import compose
from splent_cli.utils.feature_utils import (
    read_all_feature_entries,
    read_features_from_data,
)
from splent_cli.utils.git import git
from splent_cli.utils import project_toml
from splent_cli.utils.refs import bare_name

ERROR = "error"
WARNING = "warning"
INFO = "info"


@dataclass
class FeatureDeclaration:
    """What one selected feature declares about its settings."""

    entry: str  # splent_io/splent_feature_media@v0.10.0
    name: str  # splent_feature_media
    root: str
    found: bool  # whether its pyproject.toml was read
    declared: FeatureParams
    config: dict = field(default_factory=dict)  # [tool.splent.config]
    # The keys it reads that its contract lists (requires.env_vars and
    # requires.config_keys) and the ones its docker/.env.example sets.
    reads: set = field(default_factory=set)
    # [tool.splent.contract.front]: what its views need of the server in front.
    front: dict = field(default_factory=dict)

    @property
    def short(self) -> str:
        return short_name(self.name)

    @property
    def has_schema(self) -> bool:
        return self.declared.declared

    def declares(self, key: str) -> bool:
        return key in self.declared.params or key in self.config or key in self.reads


def read_feature(workspace: str, entry: str) -> FeatureDeclaration:
    """The declarations of the feature ``entry``, from the copy the product
    uses: the editable checkout for an unversioned entry, the cache for a
    pinned one (``compose.feature_dir``)."""
    clean = compose.normalize_feature_ref(entry)
    name = bare_name(clean)
    root = compose.feature_dir(workspace, clean)
    path = os.path.join(root, "pyproject.toml")
    try:
        with open(path, "rb") as handle:
            data = project_toml.load(handle)
    except (OSError, tomllib.TOMLDecodeError):
        return FeatureDeclaration(clean, name, root, False, FeatureParams(feature=name))
    splent = data.get("tool", {}).get("splent", {})
    splent = splent if isinstance(splent, dict) else {}
    config = splent.get("config", {})
    contract = splent.get("contract", {})
    contract = contract if isinstance(contract, dict) else {}
    requires = contract.get("requires", {})
    front = contract.get("front", {})
    reads = set()
    if isinstance(requires, dict):
        for listed in ("env_vars", "config_keys"):
            values = requires.get(listed, [])
            if isinstance(values, list):
                reads.update(v for v in values if isinstance(v, str))
    reads |= _env_example_keys(os.path.join(root, "docker"))
    return FeatureDeclaration(
        clean,
        name,
        root,
        True,
        read_pyproject(name, data),
        config if isinstance(config, dict) else {},
        reads,
        front if isinstance(front, dict) else {},
    )


def _env_example_keys(docker_dir: str) -> set[str]:
    keys = set()
    for path in glob.glob(os.path.join(docker_dir, ".env*.example")):
        try:
            keys |= set(read_env_file(path, errors="replace"))
        except OSError:
            continue
    return keys


def read_features(workspace: str, entries) -> list[FeatureDeclaration]:
    seen = set()
    features = []
    for entry in entries:
        feature = read_feature(workspace, entry)
        if feature.name not in seen:
            seen.add(feature.name)
            features.append(feature)
    return features


def params_by_key(features) -> dict[str, Param]:
    """Every declared parameter, by key. The first feature that declares a
    key owns it, as the first to load resolves it at boot."""
    owned: dict[str, Param] = {}
    for feature in features:
        for key, param in feature.declared.params.items():
            owned.setdefault(key, param)
    return owned


def product_features(
    workspace: str, data: dict, env: str | None = None
) -> list[FeatureDeclaration]:
    """The declarations of a product's features, for the features of
    ``env`` (base and ``features_<env>``), or all of them."""
    entries = (
        read_features_from_data(data, env) if env else read_all_feature_entries(data)
    )
    return read_features(workspace, entries)


def product_params(workspace: str, data: dict, env: str | None = None) -> dict:
    """The parameters the features of a product declare, by key, for the
    features of ``env`` (base and ``features_<env>``), or all of them."""
    return params_by_key(product_features(workspace, data, env))


# -- what else may read a key -----------------------------------------------


@functools.lru_cache(maxsize=1)
def framework_env_vars() -> frozenset[str]:
    """The variables the framework reads from the environment (TIMEZONE,
    MAX_CONTENT_LENGTH, the BABEL_ and SPLENT_ ones), found in its source.

    A product may set any of them in its [tool.splent.config], which goes
    to the environment like a feature's key.
    """
    try:
        import splent_framework
    except ImportError:
        return frozenset()
    names: set[str] = set()
    root = os.path.dirname(splent_framework.__file__)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in ("tests", "__pycache__")]
        for filename in filenames:
            if filename.endswith(".py"):
                names |= _env_reads(os.path.join(dirpath, filename))
    return frozenset(names)


_SETTING = re.compile(r"[A-Z][A-Z0-9_]+")


def _env_reads(path: str) -> set[str]:
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        if "environ" not in text and "getenv" not in text and "env_flag" not in text:
            return set()
        tree = ast.parse(text)
    except (OSError, SyntaxError, UnicodeDecodeError):
        return set()
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            called = getattr(func, "attr", None) or getattr(func, "id", None)
            reads_env = called in ("getenv", "env_flag", "_flag") or (
                called == "get"
                and isinstance(func, ast.Attribute)
                and getattr(func.value, "attr", None) == "environ"
            )
            if reads_env and node.args and isinstance(node.args[0], ast.Constant):
                names.add(node.args[0].value)
        elif isinstance(node, ast.Subscript) and (
            getattr(node.value, "attr", None) == "environ"
        ):
            if isinstance(node.slice, ast.Constant):
                names.add(node.slice.value)
        elif isinstance(node, (ast.Tuple, ast.List)) and all(
            isinstance(e, ast.Constant) and isinstance(e.value, str) for e in node.elts
        ):
            # TASK_SETTINGS and the like: names read in a loop.
            if path.endswith("default_config.py"):
                names.update(e.value for e in node.elts)
    return {n for n in names if isinstance(n, str) and _SETTING.fullmatch(n)}


# What the app writes under src (the instance folder, uploads) and what
# builds leave there: never the product's code, and an instance folder holds
# every file users uploaded.
_NOT_PRODUCT_CODE = frozenset({"instance", "uploads", "node_modules", "__pycache__"})


def _product_mentions(product_dir: str):
    """A test for whether the product's own code or templates name a key."""
    texts = []
    for dirpath, dirnames, filenames in os.walk(os.path.join(product_dir, "src")):
        dirnames[:] = [d for d in dirnames if d not in _NOT_PRODUCT_CODE]
        for filename in filenames:
            if not filename.endswith((".py", ".html", ".j2")):
                continue
            try:
                path = os.path.join(dirpath, filename)
                with open(path, encoding="utf-8", errors="replace") as handle:
                    texts.append(handle.read())
            except OSError:
                continue
    blob = "\n".join(texts)
    return lambda key: re.search(rf"\b{re.escape(key)}\b", blob) is not None


def _template_dirs(product_dir: str, features) -> list[str]:
    dirs = glob.glob(os.path.join(product_dir, "src", "*", "templates"))
    for feature in features:
        dirs += glob.glob(os.path.join(feature.root, "src", "*", "*", "templates"))
    return dirs


# -- the check ---------------------------------------------------------------


@dataclass
class Finding:
    severity: str
    message: str


@dataclass
class ParamsCheck:
    findings: list = field(default_factory=list)
    # Product values checked against a schema.
    checked: int = 0
    # Selected features with a schema, and without one.
    with_schema: list = field(default_factory=list)
    without_schema: list = field(default_factory=list)

    def add(self, severity: str, message: str) -> None:
        self.findings.append(Finding(severity, message))

    def of(self, severity: str) -> list[str]:
        return [f.message for f in self.findings if f.severity == severity]

    @property
    def errors(self) -> list[str]:
        return self.of(ERROR)

    @property
    def warnings(self) -> list[str]:
        return self.of(WARNING)

    @property
    def infos(self) -> list[str]:
        return self.of(INFO)

    @property
    def ok(self) -> bool:
        return not self.errors


def check_product(
    workspace: str, product_dir: str, data: dict, env: str | None = None
) -> ParamsCheck:
    """Check the product's [tool.splent.config] against what its features
    declare. ``env`` picks the features of one environment (base and
    ``features_<env>``); None takes every feature the product lists."""
    features = product_features(workspace, data, env)
    result = ParamsCheck(
        with_schema=[f.short for f in features if f.has_schema],
        without_schema=[f.short for f in features if f.found and not f.has_schema],
    )
    _check_declarations(features, result)

    splent = data.get("tool", {}).get("splent", {})
    if isinstance(splent, dict) and "wording" in splent:
        _check_wording(splent["wording"], features, splent.get("config"), result)
    product_config = splent.get("config", {}) if isinstance(splent, dict) else {}
    if not isinstance(product_config, dict):
        result.add(ERROR, "[tool.splent.config] must be a table of keys and values")
        return result

    owned = params_by_key(features)
    template_dirs = _template_dirs(product_dir, features)
    mentioned = _product_mentions(product_dir)
    unchecked: dict[str, list[str]] = {}
    unknown = []
    for key, value in product_config.items():
        param = owned.get(key)
        if param is not None:
            _check_value(param, value, template_dirs, result)
            continue
        owners = [f for f in features if f.declares(key)]
        if owners:
            schemaless = [f for f in owners if not f.has_schema]
            if schemaless:
                unchecked.setdefault(schemaless[0].short, []).append(key)
            continue
        if key in framework_env_vars() or mentioned(key):
            continue
        unknown.append(key)

    _report_unknown(unknown, features, result)
    _check_required(features, product_config, product_dir, result)

    if unchecked:
        count = sum(len(keys) for keys in unchecked.values())
        result.add(
            INFO,
            f"{count} value{'s' if count != 1 else ''} not checked, "
            f"{'its feature has' if len(unchecked) == 1 else 'their features have'} "
            f"no [tool.splent.config_schema]: {_names(unchecked)}",
        )
    missing = [f.short for f in features if not f.found]
    if missing:
        result.add(
            INFO,
            f"{_names(missing)} {'has' if len(missing) == 1 else 'have'} no "
            "local copy, so what the product sets for "
            f"{'it' if len(missing) == 1 else 'them'} is not checked",
        )
    return result


def _role_names(config) -> set[str]:
    """What the pages call the roles of the product, which its config names
    in lists (splent_framework.roles.role_label)."""
    lists = config.values() if isinstance(config, dict) else ()
    return {
        name.replace("_", " ").capitalize()
        for value in lists
        if isinstance(value, list)
        for name in value
        if isinstance(name, str)
    }


def _check_wording(wording, features, config, result: ParamsCheck) -> None:
    """The product's [tool.splent.wording]: that it can be used, and that
    some feature says each sentence. One a feature changed in a release would
    go back to the feature's words without anybody noticing."""
    from splent_framework.i18n.wording import wording_errors

    errors = wording_errors(wording)
    for error in errors:
        result.add(ERROR, f"[tool.splent.wording] {error}")
    if errors:
        return
    said, unread = _framework_sentences() | _role_names(config), []
    for feature in features:
        found = _sentences(feature.root) if feature.found else None
        if found is None:
            unread.append(feature.short)
        else:
            said |= found
    unknown = [repr(sentence) for sentence in wording if sentence not in said]
    if not unknown:
        return
    if unread:
        result.add(
            INFO,
            f"[tool.splent.wording] {_names(unknown)} not found in the features "
            f"with translations; {_names(unread)} ship none to look in",
        )
        return
    result.add(
        WARNING,
        f"[tool.splent.wording] no feature of this product says {_names(unknown)}: "
        "the key is the whole sentence as the feature writes it, in English",
    )


def _sentences(root: str) -> set[str] | None:
    """What a feature says, from its messages.pot. None without one."""
    paths = glob.glob(
        os.path.join(root, "src", "*", "*", "translations", "messages.pot")
    )
    return set().union(*map(_catalog_sentences, paths)) if paths else None


def _framework_sentences() -> set[str]:
    import splent_framework

    root = os.path.join(os.path.dirname(splent_framework.__file__), "translations")
    paths = glob.glob(os.path.join(root, "*", "LC_MESSAGES", "messages.po"))
    return set().union(*map(_catalog_sentences, paths))


def _catalog_sentences(path: str) -> set[str]:
    from babel.messages.pofile import read_po

    try:
        with open(path, "rb") as handle:
            return {m.id for m in read_po(handle) if isinstance(m.id, str) and m.id}
    except (OSError, ValueError):
        return set()


def _check_declarations(features, result: ParamsCheck) -> None:
    """The features' own declarations: a schema that cannot be used, a key
    of [tool.splent.config] the schema leaves out, a key two schemas claim."""
    owner: dict[str, FeatureDeclaration] = {}
    for feature in features:
        for error in feature.declared.errors:
            result.add(ERROR, f"{feature.short}: [tool.splent.config_schema] {error}")
        if not feature.has_schema:
            continue
        bad = {e.split(":", 1)[0] for e in feature.declared.errors}
        left_out = [
            key
            for key in feature.config
            if key not in feature.declared.params and key not in bad
        ]
        if left_out:
            result.add(
                WARNING,
                f"{feature.short} declares {_names(left_out)} in [tool.splent.config] "
                "but not in [tool.splent.config_schema], so no value of "
                f"{'it' if len(left_out) == 1 else 'them'} is checked",
            )
        for key, param in feature.declared.params.items():
            first = owner.setdefault(key, feature)
            if first is not feature:
                other = first.declared.params[key]
                if other.type != param.type:
                    result.add(
                        WARNING,
                        f"{key} is declared by {first.short} as {other.type} and "
                        f"by {feature.short} as {param.type}; {first.short} "
                        "loads first and its declaration is the one checked",
                    )


def _check_value(param: Param, value, template_dirs, result: ParamsCheck) -> None:
    where = f"{param.key} ({param.short})"
    if param.secret and value not in ("", PLACEHOLDER):
        result.add(
            ERROR,
            f"{where} is a secret, and the product's pyproject.toml is committed. "
            "Set it in the deployment's .env instead, and remove it here",
        )
        return
    if value == PLACEHOLDER:
        return
    try:
        typed = param.convert(value)
    except ParamError as e:
        result.add(ERROR, f"{where}: {e}")
        return
    result.checked += 1
    if param.type == "template" and typed:
        if not any(os.path.isfile(os.path.join(d, typed)) for d in template_dirs):
            result.add(
                ERROR,
                f"{where} names the template {typed}, which neither the product "
                "nor any of its features ships",
            )


def _report_unknown(unknown, features, result: ParamsCheck) -> None:
    if not unknown:
        return
    open_ended = [f.short for f in features if not f.has_schema]
    if not open_ended:
        for key in unknown:
            result.add(
                ERROR,
                f"{key} is declared by no feature of this product, and every one "
                "of them has a schema: a misspelt key, or one of a feature the "
                "product does not select",
            )
        return
    result.add(
        WARNING,
        f"{_names(unknown)} {'is' if len(unknown) == 1 else 'are'} declared by no "
        "feature of this product: a misspelt key, or one a feature without a "
        "schema reads without declaring it",
    )


def _check_required(features, product_config, product_dir, result) -> None:
    env_keys = _env_example_keys(os.path.join(product_dir, "docker"))
    for feature in features:
        for key, param in feature.declared.params.items():
            if not param.required:
                continue
            value = product_config.get(key)
            if value not in (None, "", PLACEHOLDER) or key in env_keys:
                continue
            where = f"{key} ({feature.short})"
            if param.bind == "derivation":
                result.add(
                    ERROR,
                    f"{where} is required and decided when the product is "
                    "derived: set it in the product's [tool.splent.config]",
                )
            elif param.bind == "deploy":
                result.add(
                    WARNING,
                    f"{where} is required and comes from the deployment: set it "
                    "in its .env, or the app does not start",
                )


def _names(names) -> str:
    names = list(names)
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


# -- releases ----------------------------------------------------------------


@dataclass
class ReleaseCompatibility:
    """How the parameters of a feature changed since its latest release."""

    previous: str | None  # the tag of that release, None without one
    changes: list = field(default_factory=list)  # breaking_changes(), worded

    def allows(self, version: str) -> bool:
        """Whether releasing ``version`` is allowed with these changes.

        A breaking change needs a new major version. Below 1.0.0 the minor
        is the breaking one (0.4.2 -> 0.5.0), as semver leaves 0.x to
        change and cargo and npm read a caret range.
        """
        if not self.changes or self.previous is None:
            return True
        old, new = _semver(self.previous), _semver(version)
        if old is None or new is None:
            return False
        if old[0] >= 1:
            return new[0] > old[0]
        return new[0] > 0 or new[1] > old[1]

    def required_bump(self) -> str:
        old = _semver(self.previous or "")
        return "minor" if old is not None and old[0] == 0 else "major"


_SEMVER = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")


def _semver(version: str):
    found = _SEMVER.match(str(version).strip())
    return tuple(int(part) for part in found.groups()) if found else None


def _git(path: str, *args: str):
    # --no-optional-locks: reading the tags must not write the index.
    return git(path, "--no-optional-locks", *args)


def latest_release_tag(feature_path: str) -> str | None:
    """The highest ``vX.Y.Z`` tag of the feature's repository, read locally."""
    listed = _git(feature_path, "tag", "--list", "v*")
    if listed.returncode != 0:
        return None
    tags = [t.strip() for t in listed.stdout.splitlines() if _semver(t.strip())]
    return max(tags, key=_semver) if tags else None


def release_compatibility(feature_path: str, feature_name: str) -> ReleaseCompatibility:
    """The breaking changes to the parameters the feature declares, from
    its latest release tag to the working copy. A feature without tags, or
    whose released pyproject.toml cannot be read, has none to report."""
    previous = latest_release_tag(feature_path)
    if previous is None:
        return ReleaseCompatibility(None)
    shown = _git(feature_path, "show", f"{previous}:pyproject.toml")
    if shown.returncode != 0:
        return ReleaseCompatibility(previous)
    try:
        old = read_pyproject(feature_name, tomllib.loads(shown.stdout))
        with open(os.path.join(feature_path, "pyproject.toml"), "rb") as handle:
            new = read_pyproject(feature_name, project_toml.load(handle))
    except (OSError, tomllib.TOMLDecodeError):
        return ReleaseCompatibility(previous)
    return ReleaseCompatibility(previous, breaking_changes(old.params, new.params))


# -- the values, resolved ----------------------------------------------------

#: The layers product:params names, weakest first.
DEFAULT = "default"
PRODUCT = "product"
ENVIRONMENT = "environment"


@dataclass
class Resolved:
    """A declared parameter, the value it resolves to and the layer that
    decides it."""

    param: Param
    value: object  # as that layer writes it: TOML, or an environment string
    layer: str
    drift: bool = False  # the environment overrides a derivation value
    problem: str = ""  # what the boot says of it, when it says anything


def _layer_value(param: Param, raw):
    """``raw`` typed, or MISSING when the layer holds nothing, and what is
    wrong with it."""
    if raw is MISSING or raw == PLACEHOLDER:
        return MISSING, ""
    try:
        return param.convert(raw), ""
    except ParamError as e:
        return MISSING, str(e)


def resolve_values(features, product_config: dict, environment: dict) -> list:
    """Each parameter ``features`` declare, resolved as the framework
    resolves it at boot (splent_framework.params.runtime): default <
    product ([tool.splent.config]) < environment. The first feature that
    declares a key owns it.

    The environment of a development product carries every default and
    every value the product decides, because product:env --merge writes
    them there, so a value equal to the product's, or to the default when
    the product decides nothing, is not the environment's decision. The
    settings panel, a runtime parameter's last layer, is in the database,
    and the product's config.py runs only in the app: neither is read here.
    """
    owned = params_by_key(features)
    resolved = []
    for feature in features:
        for key, param in feature.declared.params.items():
            if owned[key] is not param:
                continue
            default = None if param.default is MISSING else param.default
            shown_default = feature.config.get(key, default)
            if shown_default == PLACEHOLDER:
                shown_default = default
            raw_product = product_config.get(key, MISSING)
            product, product_problem = _layer_value(param, raw_product)
            raw_env = environment.get(key)
            if raw_env is None or not str(raw_env).strip():
                raw_env = MISSING
            env, env_problem = _layer_value(param, raw_env)

            # What product:env merged there is not the environment's.
            if product is not MISSING:
                carried = env == product or env == default
            else:
                carried = env == default
            if env is not MISSING and not carried:
                entry = Resolved(param, raw_env, ENVIRONMENT)
                entry.drift = param.bind == "derivation"
            elif product is not MISSING:
                entry = Resolved(param, raw_product, PRODUCT)
            else:
                entry = Resolved(param, shown_default, DEFAULT)

            if product_problem:
                entry.problem = f"the product's value stops the boot: {product_problem}"
            elif env_problem and param.bind == "runtime":
                entry.problem = f"the environment's value is ignored: {env_problem}"
            elif env_problem:
                entry.problem = f"the environment's value stops the boot: {env_problem}"
            elif param.required and entry.value in (None, ""):
                entry.problem = (
                    "required, and neither the product nor the environment sets it"
                )
            resolved.append(entry)
    return resolved
