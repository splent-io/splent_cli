"""Marketplace index: build, save, load and query.

The index is a REGENERABLE CACHE derived from the feature contracts
(``[tool.splent.contract]`` in each feature's pyproject.toml at its latest
released tag) plus the SPL lines published on the marketplace. It is never
a second source of truth: rebuilding it from the sources must always be safe,
and nothing in the index can be edited without the change originating in a
feature repo or a publication.

Layout of the index document (schema 1)::

    {
      "schema": 1,
      "generated_at": "...", "generator": "splent_cli/x.y.z",
      "sources": {"orgs": [...], "repos": [...], "workspace": bool},
      "features": [ {feature entry}, ... ],
      "spls": [ {spl entry}, ... ],
      "products": [ {product entry}, ... ],
      "collisions": [ {"kind": "route", "item": "/x", "features": [...]}, ... ]
    }

Each feature entry says where it lives: ``host`` and ``ref``, the reference
to install it by (``github.com/acme/splent_feature_x``, or ``ns/repo`` on
SPLENT's own forge), and ``repository`` with its link and metadata.

Feature entries carry the full contract (provides / requires / extensible /
docker), the settings the feature declares under ``[tool.splent.config]``
(``config``) and their schema (``schema``), its feature model when it
publishes one (``uvl``), the derived archetype, presentation metadata (description,
category, tags), distribution state (latest tag, PyPI presence) and the
computed reverse dependencies (``used_by``).

SPL entries carry the pointer to the published model (``uvl``) and the
model itself (``model``): its features, groups and constraints, its UVL
text and the default of each parameter node, so a configurator can solve
it (spl_model).

Product entries carry what a product declares at its latest release: the
line it was derived from (``spl``) and its features with the version of
each. Their ``description`` and ``readme`` are the ones the repository shows.
"""

import json
import os
import re
import tomllib
from datetime import datetime, timezone
from pathlib import Path

import click
from splent_framework.utils import product_line

from splent_cli.services import line_history, line_model, line_release
from splent_cli.utils.feature_requirements import (
    requirement_name,
    requirement_names,
    specifier_text,
)
from splent_cli.utils.cache_utils import cache_dir
from splent_cli.utils.refs import FEATURE_PREFIX, bare_name, short_name

INDEX_SCHEMA = 1

# Where a feature declares the variables it reads, and the value a setting
# holds when only the deployment can supply it (a secret).
CONFIG_TABLE = ("tool", "splent", "config")
REQUIRED_VALUE = "<SET>"

# Feeds marketplace:search / feature:info when no explicit path is given.
INDEX_URL_ENV = "SPLENT_INDEX_URL"

# The name of a published SPL line, the same rule product names follow. It
# arrives from the network and ends up in a cache path, so anything else
# (a separator, "..", an absolute path) is refused before it can choose one.
_SPL_NAME_RE = re.compile(r"^[a-z_][a-z0-9_]*$")


class IndexSourceMissing(Exception):
    """A requested org does not exist or is not visible to this token.

    Raised instead of indexing the rest, because an index built without a
    whole org would silently replace a good one with a truncated catalog.
    """

    def __init__(self, orgs: list[str]):
        self.orgs = list(orgs)
        names = ", ".join(f"'{o}'" for o in self.orgs)
        super().__init__(
            f"Org {names} not found or not accessible"
            if len(self.orgs) == 1
            else f"Orgs {names} not found or not accessible"
        )


# ── Paths ─────────────────────────────────────────────────────────────


def index_cache_path(workspace: str) -> Path:
    return cache_dir(workspace, "marketplace", "index.json")


# ── Feature entries ───────────────────────────────────────────────────


# The value types product:env writes into an env file. A table or a date
# under [tool.splent.config] never reaches the environment, so it is no
# setting a product can change.
_CONFIG_TYPES = (bool, int, float, str, list)


def _config_text(value) -> str:
    """A declared value as the environment receives it from ``product:env``.

    Booleans are ``true``/``false``, numbers and strings their plain text, and
    a list its items joined by commas.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return ",".join(_config_text(item) for item in value)
    return str(value)


def config_declarations(pyproject_text: str, data: dict | None = None) -> list[dict]:
    """The settings a feature declares under ``[tool.splent.config]``.

    One ``{"key", "default", "required", "help"}`` per key, in the order they
    are declared (tomllib keeps it), for every key whose value reaches the
    environment. ``default`` is the value as text (see :func:`_config_text`).
    A value of ``<SET>`` means only the deployment can supply it, so it gives
    ``required`` true and an empty ``default``. ``help`` is the comment above
    the key, or trailing its value (see :func:`toml_edit.key_comments`), and
    ``""`` when there is none.

    The values come from tomllib (*data*, parsed from *pyproject_text* when
    not given) and only the comments from the text, so an unusual layout
    costs the help and never a key or a value.
    """
    from splent_cli.utils.toml_edit import TomlEditError, key_comments

    if data is None:
        data = tomllib.loads(pyproject_text)
    declared = data.get("tool", {}).get("splent", {}).get("config", {})
    if not isinstance(declared, dict) or not declared:
        return []
    try:
        comments = key_comments(pyproject_text, CONFIG_TABLE)
    except TomlEditError:
        comments = {}
    settings = []
    for key, value in declared.items():
        if not isinstance(value, _CONFIG_TYPES):
            continue
        required = isinstance(value, str) and value.strip() == REQUIRED_VALUE
        settings.append(
            {
                "key": key,
                "default": "" if required else _config_text(value),
                "required": required,
                "help": comments.get(key, ""),
            }
        )
    return settings


def index_requires(requires) -> dict:
    """A contract's requires table as the index carries it.

    An entry may carry a version specifier (``auth>=1.20.0``). The index
    lists names alone under ``features``, ``features_manual`` and
    ``features_optional``, which is what every reader of the index (the
    CLI, the marketplace and the configurator) compares, and keeps each
    specifier under ``feature_versions`` by name, so nothing is lost.
    """
    if not isinstance(requires, dict):
        return {}
    out = dict(requires)
    versions: dict[str, str] = {}
    for key in ("features", "features_manual", "features_optional"):
        entries = requires.get(key)
        if not isinstance(entries, list):
            continue
        out[key] = requirement_names(entries)
        for entry in entries:
            spec = specifier_text(entry)
            if spec:
                versions.setdefault(requirement_name(entry), spec)
    if versions:
        out["feature_versions"] = dict(sorted(versions.items()))
    return out


def schema_declarations(repo: str, data: dict) -> dict:
    """The feature's [tool.splent.config_schema], each key as the framework
    writes it to JSON (Param.as_dict, secrets without their default). An
    entry the framework refuses is left out, as product:validate reports it."""
    from splent_framework.params.schema import read_pyproject

    return {
        key: param.as_dict() for key, param in read_pyproject(repo, data).params.items()
    }


def feature_entry_from_pyproject(
    pyproject_text: str,
    *,
    org: str,
    repo: str,
    source: str,
    version: str | None,
    repository: dict | None = None,
    host: str | None = None,
    ref: str | None = None,
    uvl: str | None = None,
) -> dict:
    """Build one index entry from a feature's pyproject.toml contents.

    ``source`` is ``"forge"`` (contract read at a released tag on the host
    the feature lives on) or ``"workspace"`` (editable feature scanned
    locally). ``host`` and ``ref`` say where it lives and how to install it.
    ``uvl`` is the model it publishes, when it has one.
    """
    data = tomllib.loads(pyproject_text)
    project = data.get("project", {})
    splent = data.get("tool", {}).get("splent", {})
    contract = splent.get("contract", {})

    short = short_name(repo)
    description = contract.get("description") or project.get("description") or ""

    entry = {
        "id": f"{org}/{repo}",
        "org": org,
        "repo": repo,
        "host": host,
        "ref": ref or f"{org}/{repo}",
        "short": short,
        "version": version,
        "project_version": project.get("version"),
        "description": description,
        "archetype": contract.get("archetype"),
        "category": contract.get("category"),
        "tags": contract.get("tags", []),
        "env": contract.get("env"),
        "provides": contract.get("provides", {}),
        "requires": index_requires(contract.get("requires", {})),
        "extensible": contract.get("extensible", {}),
        "config": config_declarations(pyproject_text, data),
        "schema": schema_declarations(repo, data),
        "docker": contract.get("docker") or None,
        "refinement": splent.get("refinement") or None,
        "cli_version": splent.get("cli_version"),
        "requires_python": project.get("requires-python"),
        "dependencies": project.get("dependencies", []),
        "source": source,
        "used_by": [],
        "pypi": None,
        "repository": repository,
    }
    if uvl:
        entry["uvl"] = uvl
    return entry


def has_parameters_in_the_model(pyproject_text: str) -> bool:
    """Whether a feature marks a setting with ``uvl = true``, and so may
    publish a model of its own."""
    schema = tomllib.loads(pyproject_text).get("tool", {}).get("splent", {})
    schema = schema.get("config_schema", {})
    return any(isinstance(p, dict) and p.get("uvl") for p in schema.values())


def build_remote_features(
    orgs: list[str],
    extra_repos: list[str],
    *,
    listed_repos: list[str] = (),
    check_pypi: bool = True,
    progress=None,
) -> tuple[list[dict], list[str]]:
    """Index every ``splent_feature_*`` repo reachable from the sources.

    ``orgs`` are organizations (``acme`` on the default forge, or
    ``github.com/acme``) and ``extra_repos`` feature references
    (``acme/splent_feature_x``, ``gitlab.com/acme/splent_feature_x``) for
    third-party features outside them. Returns ``(entries, problems)`` where
    problems are human-readable strings for repos that could not be indexed,
    the index build NEVER fails silently. A requested org that does not
    answer raises :class:`IndexSourceMissing` before anything is indexed.

    ``listed_repos`` are the references developers listed in the marketplace
    themselves. Anyone with an account can list one, on any host, so a failure
    reading one of them, a rate limit included, is a problem for that
    repository and never aborts the build: a host that answers 429 on purpose
    must not be able to keep the index from being rebuilt.
    """
    from splent_cli.services import remote

    def _note(msg: str):
        if progress:
            progress(msg)

    targets: list[tuple[str, remote.Repository, dict | None, bool]] = []
    problems: list[str] = []

    org_repos: list[tuple[remote.Namespace, list[dict]]] = []
    missing: list[str] = []
    for org in orgs:
        ns = remote.namespace(org)
        repos = ns.repositories()
        if repos is None:
            missing.append(org)
            continue
        org_repos.append((ns, repos))
    if missing:
        raise IndexSourceMissing(missing)

    for ns, repos in org_repos:
        for r in repos:
            name = r.get("name", "")
            if name.startswith(FEATURE_PREFIX) and not r.get("archived"):
                repo = ns.repository(name)
                targets.append((repo.ref, repo, r, False))

    for refs, listed in ((extra_repos, False), (listed_repos, True)):
        for ref in refs:
            try:
                repo = remote.lookup(ref)
            except remote.BadReference as e:
                problems.append(f"{ref}: {e}")
                continue
            except Exception as e:  # noqa: BLE001 - see listed_repos above
                if not listed:
                    raise
                problems.append(f"{ref}: could not be read ({e})")
                continue
            targets.append((repo.ref, repo, None, listed))

    entries: list[dict] = []
    seen: set[str] = set()
    for ref, repo, repo_meta, listed in targets:
        if ref in seen:
            continue
        seen.add(ref)
        _note(f"indexing {ref}")
        if not listed:
            entry = _index_remote(repo, ref, repo_meta, problems, check_pypi)
        else:
            try:
                entry = _index_remote(repo, ref, repo_meta, problems, check_pypi)
            except Exception as e:  # noqa: BLE001 - see listed_repos above
                problems.append(f"{ref}: could not be read ({e})")
                continue
        if entry is not None:
            entries.append(entry)

    return entries, problems


# A product that has not been described still carries the scaffold's sentence.
_SCAFFOLD_DESCRIPTION = "is an app built with SPLENT"


def _product_feature(ref: str) -> dict | None:
    """``splent_io/splent_feature_auth@v1.2.3`` as the index says it."""
    path, _, version = ref.partition("@")
    org, _, package = path.rpartition("/")
    if not package.startswith(FEATURE_PREFIX):
        return None
    return {
        "short": short_name(package),
        "org": org.replace("_", "-"),
        "package": package,
        "version": version or None,
    }


def _product_description(pyproject_text: str, repo_meta: dict) -> str:
    """The product's own sentence, or the repository's when it has none yet."""
    project = tomllib.loads(pyproject_text).get("project", {})
    description = project.get("description") or ""
    if _SCAFFOLD_DESCRIPTION in description:
        description = ""
    return description or repo_meta.get("description") or ""


def product_entry_from_pyproject(
    pyproject_text: str,
    *,
    org: str,
    repo: str,
    host: str,
    ref: str,
    version: str,
    repository: dict,
    description: str = "",
    readme: str | None = None,
    line_text: str | None = None,
) -> dict | None:
    """The index entry of a product, or None when the project is not one.

    A product is a project that lists features under ``[tool.splent]``, or
    follows a release of its line, which *line_text* then is. A feature carries a contract there instead, and the CLI, the framework and
    every other repository carry neither.
    """
    data = tomllib.loads(pyproject_text)
    follows = product_line.follows_a_line(data)
    if follows and line_text:
        data = product_line.with_release(data, tomllib.loads(line_text))
    splent = data.get("tool", {}).get("splent", {})
    listed = isinstance(splent.get("features"), list)
    if not (listed or follows) or "contract" in splent:
        return None

    features: dict[str, dict] = {}
    for key, env in (
        ("features", None),
        ("features_dev", "dev"),
        ("features_prod", "prod"),
    ):
        for item in splent.get(key) or []:
            feature = _product_feature(item) if isinstance(item, str) else None
            if feature:
                features.setdefault(feature["short"], {**feature, "env": env})

    line = splent.get("spl") or (splent["line"].partition("@")[0] if follows else None)
    pin = splent.get("spl_model")
    pin = pin if isinstance(pin, dict) else {}
    return {
        "id": f"{org}/{repo}",
        "name": repo,
        "org": org,
        "host": host,
        "ref": ref,
        "version": version,
        "description": description,
        "spl": (
            {
                "name": line,
                "doi": pin.get("doi") or None,
                "version": str(pin.get("version") or "") or None,
                **({"release": splent["line"].partition("@")[2]} if follows else {}),
            }
            if isinstance(line, str) and line
            else None
        ),
        "features": [features[short] for short in sorted(features)],
        "cli_version": splent.get("cli_version"),
        # The repository's own page, so what the marketplace shows of a product
        # is never a second text to keep up to date.
        "readme": readme,
        "repository": repository,
    }


def _line_file(repo, pyproject_text: str, rev: str) -> str | None:
    """The release of its line a product carries, when it follows one."""
    data = tomllib.loads(pyproject_text)
    if not product_line.follows_a_line(data):
        return None
    text = repo.read_file(product_line.LINE_FILE, rev)
    if text is None:
        raise product_line.LineError(f"it has no {product_line.LINE_FILE}")
    return text


def _read_product(repo, repo_meta: dict, *, named: bool) -> tuple[dict | None, str]:
    """``(entry, problem)`` for one repository. Both are empty when it is not a
    product and nobody said it was."""
    from splent_cli.services import registry

    identity = {
        "org": repo.namespace,
        "repo": repo.name,
        "host": repo.host,
        "ref": repo.ref,
        "repository": {
            "url": repo_meta.get("html_url") or repo.web_url,
            "description": repo_meta.get("description"),
        },
    }
    try:
        # Most repositories of an organisation are not products, which is no
        # problem, so the default branch says first which one is.
        current = repo.read_file("pyproject.toml")
        if current is None or not product_entry_from_pyproject(
            current, version="", **identity
        ):
            return None, f"{repo.ref}: not a product" if named else ""
        ordered = registry.semver_sorted(repo.tags(max_pages=1))
        if not ordered:
            return None, f"{repo.ref}: no released tags, skipped (release it first)"
        version = ordered[0]
        released = repo.read_file("pyproject.toml", version)
        entry = released and product_entry_from_pyproject(
            released,
            version=version,
            # What the product says of itself comes from the default branch,
            # the text its repository shows today. What it is made of comes
            # from the release.
            description=_product_description(current, repo_meta),
            readme=repo.read_file("README.md"),
            line_text=_line_file(repo, released, version),
            **identity,
        )
    except tomllib.TOMLDecodeError as e:
        return None, f"{repo.ref}: invalid pyproject.toml ({e})"
    except product_line.LineError as e:
        return None, f"{repo.ref}@{version}: {e}"
    if not entry:
        return None, f"{repo.ref}@{version}: not a product at that tag"
    return entry, ""


def build_remote_products(
    orgs: list[str],
    extra_products: list[str] = (),
    *,
    previous: list[dict] = (),
    progress=None,
) -> tuple[list[dict], list[str]]:
    """Index every released product of *orgs*, found by what it declares.

    Nobody lists a product of an organisation by hand: every repository that
    is not a feature is asked for its ``pyproject.toml``. An organisation that
    does not answer raises, as it does for the features, so a partial catalog
    never replaces a whole one.

    ``extra_products`` are the ones that live elsewhere, as
    ``github.com/acme/my_app``. They are read with git, so another host's API
    limit never stops the build, and one that does not answer keeps the entry
    it had in *previous*. Returns ``(entries, problems)``.
    """
    from splent_cli.services import git_reader, remote

    entries: list[dict] = []
    problems: list[str] = []
    seen: set[str] = set()

    def _add(repo, meta, *, named):
        entry, problem = _read_product(repo, meta, named=named)
        if problem:
            problems.append(problem)
        if entry:
            if progress:
                progress(f"indexing {repo.ref}")
            entries.append(entry)

    for org in orgs:
        ns = remote.namespace(org)
        repos = ns.repositories()
        if repos is None:
            raise IndexSourceMissing([org])
        for meta in repos:
            name = meta.get("name", "")
            if name.startswith(FEATURE_PREFIX) or meta.get("archived"):
                continue
            repo = ns.repository(name)
            if repo.ref not in seen:
                seen.add(repo.ref)
                _add(repo, meta, named=False)

    before = {p.get("ref"): p for p in previous}
    for ref in extra_products:
        try:
            repo = remote.lookup(ref)
        except remote.BadReference as e:
            problems.append(f"{ref}: {e}")
            continue
        if repo.ref in seen:
            continue
        seen.add(repo.ref)
        try:
            with git_reader.GitReader(repo) as reader:
                _add(reader, {}, named=True)
        except git_reader.Unreachable as e:
            kept = before.get(repo.ref)
            if kept:
                entries.append(kept)
            problems.append(
                f"{repo.ref}: could not be read ({e})"
                + (", its last entry stays" if kept else "")
            )
    return entries, problems


def _index_remote(repo, ref: str, repo_meta, problems: list[str], check_pypi: bool):
    """The index entry of one repository, or None with the reason in problems."""
    from splent_cli.services import registry

    if repo_meta is None:
        repo_meta = repo.info()
        if repo_meta is None:
            problems.append(f"{ref}: repo not found")
            return None
        if repo_meta.get("archived"):
            problems.append(f"{ref}: archived, skipped")
            return None

    # Resolve the version loudly: a rate limit here must abort the build
    # (propagating the error) instead of masquerading as "no released
    # tags" and silently producing a truncated index.
    tags = repo.tags(max_pages=1)
    ordered = registry.semver_sorted(tags)
    version = ordered[0] if ordered else (tags[0] if tags else None)
    if not version:
        problems.append(f"{ref}: no released tags, skipped (release it first)")
        return None

    pyproject_text = repo.read_file("pyproject.toml", version)
    if pyproject_text is None:
        problems.append(f"{ref}@{version}: pyproject.toml not found at tag")
        return None

    try:
        entry = feature_entry_from_pyproject(
            pyproject_text,
            org=repo.namespace,
            repo=repo.name,
            source="forge",
            version=version,
            host=repo.host,
            ref=ref,
            repository={
                "url": repo_meta.get("html_url") or repo.web_url,
                "description": repo_meta.get("description"),
                "pushed_at": repo_meta.get("pushed_at"),
                "stars": repo_meta.get("stargazers_count", 0),
                "private": repo_meta.get("private", False),
            },
            uvl=(
                repo.read_file(line_model.FEATURE_MODEL, version)
                if has_parameters_in_the_model(pyproject_text)
                else None
            ),
        )
    except tomllib.TOMLDecodeError as e:
        problems.append(f"{ref}@{version}: invalid pyproject.toml ({e})")
        return None

    if check_pypi:
        pypi = registry.pypi_versions(repo.name)
        entry["pypi"] = {
            "published": bool(pypi),
            "latest": pypi[0] if pypi else None,
            "has_current": version.lstrip("v") in pypi if pypi else False,
        }

    return entry


def build_workspace_features(workspace: str) -> list[dict]:
    """Index the editable features present at the workspace root (no network)."""
    entries = []
    for pyproject in sorted(Path(workspace).glob(f"{FEATURE_PREFIX}*/pyproject.toml")):
        repo = pyproject.parent.name
        try:
            text = pyproject.read_text()
            entry = feature_entry_from_pyproject(
                text,
                org=os.getenv("SPLENT_DEFAULT_NAMESPACE", "splent_io").replace(
                    "_", "-"
                ),
                repo=repo,
                source="workspace",
                version=None,
                uvl=line_model.published_by(pyproject.parent),
            )
        except (OSError, tomllib.TOMLDecodeError):
            continue
        entries.append(entry)
    return entries


# ── Computed relations ────────────────────────────────────────────────


def compute_used_by(entries: list[dict]) -> None:
    """Fill ``used_by`` on every entry from the others' ``requires.features``."""
    by_short: dict[str, dict] = {e["short"]: e for e in entries}
    for e in entries:
        e["used_by"] = []
    for e in entries:
        for dep in requirement_names(e.get("requires", {}).get("features", [])):
            target = by_short.get(dep)
            if target and e["short"] not in target["used_by"]:
                target["used_by"].append(e["short"])
    for e in entries:
        e["used_by"].sort()


def compute_collisions(entries: list[dict]) -> list[dict]:
    """Features providing the same route/service/model, they cannot coexist
    in one product unless an SPL alternative group makes them exclusive."""
    collisions = []
    for kind in ("routes", "services", "models"):
        providers: dict[str, list[str]] = {}
        for e in entries:
            for item in e.get("provides", {}).get(kind, []):
                providers.setdefault(item, []).append(e["short"])
        for item, feats in sorted(providers.items()):
            if len(set(feats)) > 1:
                collisions.append(
                    {"kind": kind[:-1], "item": item, "features": sorted(set(feats))}
                )
    return collisions


# ── SPL models ────────────────────────────────────────────────────────


def parse_uvl_structure(uvl_text: str) -> dict:
    """Best-effort structural parse of a UVL model.

    Returns ``{"features": {short: {...}}, "alternative_groups": [...],
    "constraints": [[a, b], ...]}``. Leaf features carry their ``org`` /
    ``package`` attributes plus whether they sit under ``mandatory`` or
    ``optional`` and, when applicable, the alternative group that owns them.
    """
    features: dict[str, dict] = {}
    alt_groups: list[dict] = []
    constraints: list[list[str]] = []

    in_features = False
    in_constraints = False
    # Stack of (indent, kind, name) where kind is "feature" or a group keyword.
    stack: list[tuple[int, str, str | None]] = []

    for raw_line in uvl_text.splitlines():
        if not raw_line.strip():
            continue
        stripped = raw_line.strip()
        indent = len(raw_line) - len(raw_line.lstrip("\t "))

        if stripped == "features":
            in_features, in_constraints = True, False
            stack = []
            continue
        if stripped == "constraints":
            in_features, in_constraints = False, True
            continue

        if in_constraints:
            if "=>" in stripped:
                left, _, right = stripped.partition("=>")
                a = left.split("#")[0].strip()
                b = right.split("#")[0].strip()
                if a and b:
                    constraints.append([a, b])
            continue

        if not in_features:
            continue

        while stack and stack[-1][0] >= indent:
            stack.pop()

        if stripped in ("mandatory", "optional", "alternative", "or"):
            stack.append((indent, stripped, None))
            continue

        m = re.match(r"(\w+)\s*(?:\{([^}]*)\})?", stripped)
        if not m:
            continue
        name, attrs = m.group(1), m.group(2) or ""

        group_kinds = [kind for _, kind, _ in stack if kind != "feature"]
        parent_features = [n for _, kind, n in stack if kind == "feature" and n]
        nearest_group = group_kinds[-1] if group_kinds else None

        pkg_m = re.search(r"package\s+'([^']+)'", attrs)
        org_m = re.search(r"org\s+'([^']+)'", attrs)

        if pkg_m:
            features[name] = {
                "org": org_m.group(1) if org_m else None,
                "package": pkg_m.group(1),
                "presence": "mandatory" if "mandatory" in group_kinds else "optional",
                "group": parent_features[-1]
                if nearest_group in ("alternative", "or")
                else None,
                "group_kind": nearest_group
                if nearest_group in ("alternative", "or")
                else None,
            }
            if nearest_group in ("alternative", "or") and parent_features:
                owner = parent_features[-1]
                group = next((g for g in alt_groups if g["owner"] == owner), None)
                if group is None:
                    group = {
                        "owner": owner,
                        "kind": nearest_group,
                        "members": [],
                    }
                    alt_groups.append(group)
                group["members"].append(name)

        stack.append((indent, "feature", name))

    return {
        "features": features,
        "alternative_groups": alt_groups,
        "constraints": constraints,
    }


def index_params(features: list[dict]) -> dict:
    """The parameters the indexed features declare, by key, read back from
    each entry's ``schema``."""
    from splent_framework.params.schema import parse_schema

    params = {}
    for entry in features or []:
        schema = entry.get("schema")
        if not isinstance(schema, dict) or not schema:
            continue
        for key, param in parse_schema(entry.get("repo") or "", schema).params.items():
            params.setdefault(key, param)
    return params


def spl_model(uvl_text: str, uvl_path: str, features: list[dict] | None = None) -> dict:
    """The model an SPL entry carries.

    The structure parse_uvl_structure reads, plus what a configurator needs
    to reason over the model itself: the UVL text (``uvl``) and what each
    parameter node is by default (``parameters``, uvl_params.defaults, with
    the schemas of ``features``). With the model solved, a feature is
    ``mandatory`` when every configuration has it (a core feature) and a
    group is ``required`` when its owner is. A model the solver cannot read
    keeps the structural reading, with a warning.
    """
    model = parse_uvl_structure(uvl_text)
    model["uvl"] = uvl_text
    model["parameters"] = []
    for group in model["alternative_groups"]:
        group["required"] = False
    try:
        from splent_cli.commands.uvl.uvl_utils import flama_model, read_model_tree
        from splent_cli.utils.uvl_params import defaults

        core = set(flama_model(uvl_path).core_features() or [])
        tree = read_model_tree(uvl_path)
        model["parameters"] = defaults(tree, index_params(features))
    except Exception as e:  # noqa: BLE001 - best-effort indexing
        click.secho(f"  could not solve the model {uvl_path}: {e}", fg="yellow")
        return model
    for name, feature in model["features"].items():
        feature["presence"] = "mandatory" if name in core else "optional"
    for group in model["alternative_groups"]:
        group["required"] = group["owner"] in core
    return model


def _spl_entry(pin, uvl_path: str | None, features: list[dict] | None = None) -> dict:
    """One index entry: the pointer to the model plus its parsed structure."""
    entry = {
        "name": pin.name,
        "description": pin.description,
        "uvl": {
            "mirror": pin.mirror,
            "doi": pin.doi or "",
            "concept_doi": pin.concept_doi or "",
            "version": pin.version or "",
            "file": pin.remote_file,
        },
        "model": None,
    }
    if uvl_path:
        try:
            text = Path(uvl_path).read_text()
        except OSError:
            return entry
        entry["model"] = spl_model(text, uvl_path, features)
    return entry


def release_entry(history: list[dict]) -> dict:
    """What the index says of the newest release of *history*: what it has,
    since when, and what it changed."""
    release, before = history[0], history[1] if len(history) > 1 else None
    brought = line_history.blame(history)
    entry = {
        "version": release["line"]["version"],
        "date": release["line"].get("date"),
        "framework": release.get("runtime", {}).get("splent_framework"),
        "cli": release.get("runtime", {}).get("splent_cli"),
        "features": [
            {
                "short": short_name(feature["package"]),
                "package": bare_name(feature["package"]),
                "version": feature["version"],
                "always": bool(feature.get("always")),
                "needs": list(feature.get("needs", ())),
                "env": feature.get("env"),
                "since": line_history.number(brought[name]),
            }
            for name, feature in sorted(release["features"].items())
        ],
        "changes": None,
    }
    if before:
        changed = line_release.changes(before, release)
        entry["changes"] = {
            "bump": changed.bump,
            "added": sorted(changed.added),
            "removed": sorted(changed.removed),
            "upgrades": [
                {"short": u.name, "from": u.old, "to": u.new}
                for u in sorted(changed.upgrades, key=lambda u: u.name)
            ],
        }
    return entry


def line_releases(name: str, previous: list[dict] = ()) -> tuple[list[dict], str]:
    """``(releases, problem)`` of a line, the newest first.

    A release is a tag of the line's repository, and splent.line.toml at it.
    When the repository does not answer, *previous* stays.
    """
    from splent_cli.services import remote

    repo = line_history.repository(name)
    try:
        found = line_history.read(name)
        return [release_entry(found[n:]) for n in range(len(found))], ""
    except remote.RemoteError as e:
        if getattr(e, "status", None) == 404:
            return [], ""
        return list(previous), f"{repo.ref}: its releases could not be read ({e})"
    except (tomllib.TOMLDecodeError, KeyError, ValueError) as e:
        return list(previous), f"{repo.ref}: a release does not read ({e!r})"


def line_held(name: str) -> dict:
    """What the CI of a line tried last and left out, with the tests it
    breaks. Nothing when it cannot be read, since it is only an explanation."""
    from splent_cli.services import line_publish, remote

    try:
        text = line_history.repository(name).read_file(
            line_publish.TRIED_FILE, line_publish.TRIED_BRANCH
        )
        return line_publish.held(tomllib.loads(text or ""))
    except (remote.RemoteError, tomllib.TOMLDecodeError):
        return {}


def add_releases(spls: list[dict], previous: list[dict] = ()) -> list[str]:
    """Give each line its releases. Returns what could not be read."""
    before = {spl.get("name"): spl.get("releases") or [] for spl in previous}
    problems = []
    for spl in spls:
        spl["releases"], problem = line_releases(
            spl["name"], before.get(spl["name"], [])
        )
        if problem:
            problems.append(problem)
        spl["held"] = line_held(spl["name"]) if spl["releases"] else {}
    return problems


def _fetch_best_effort(workspace: str, pin) -> str | None:
    """Download *pin*'s model, warning instead of failing the build."""
    from splent_cli.services import spl_store

    try:
        return spl_store.fetch_uvl(workspace, pin)
    except Exception as e:  # noqa: BLE001 - best-effort indexing
        click.secho(f"  could not fetch UVL for {pin.name}: {e}", fg="yellow")
        return None


def build_spls(workspace: str, features: list[dict] | None = None) -> list[dict]:
    """Index every SPL model the workspace knows: pointer + parsed structure.

    This is the --local view. The models come from the working copies, the
    cache and whatever the products pin. A model that is not on disk is
    downloaded by DOI, best-effort: an SPL with no published model is indexed
    without one and never fails the build, but the failure is warned about
    rather than swallowed.
    """
    from splent_cli.services import spl_store

    spls = []
    for name in spl_store.known_spls(workspace):
        pin = spl_store.read_pin(workspace, name)
        uvl_path = spl_store.find_uvl(workspace, name, version=pin.version, doi=pin.doi)
        if not uvl_path and pin.fetchable:
            uvl_path = _fetch_best_effort(workspace, pin)
        spls.append(_spl_entry(pin, uvl_path, features))
    return spls


def published_pin(line: dict):
    """The pin a marketplace SPL line describes, or None when it has no model.

    *line* is one item of the marketplace's ``GET /api/v1/spls``. Its ``uvl``
    block names the DOI of the model the line currently publishes, and the
    line itself carries the version it publishes. A line whose name is not an
    identifier is skipped with a warning: the name comes from the network and
    becomes part of a cache path, so it must never be able to choose one.
    """
    from splent_cli.services import spl_store

    name = str(line.get("name") or "").strip()
    uvl = line.get("uvl") if isinstance(line.get("uvl"), dict) else {}
    doi = str(uvl.get("doi") or "").strip()
    if not name or not doi or line.get("published") is False:
        return None
    if not _SPL_NAME_RE.fullmatch(name):
        click.secho(
            f"  skipped an SPL line with an invalid name {name!r} "
            "(expected lowercase letters, digits and underscores)",
            fg="yellow",
        )
        return None
    version = str(line.get("version") or uvl.get("version") or "").strip()
    return spl_store.SplPin(
        name=name,
        doi=doi,
        concept_doi=str(uvl.get("concept_doi") or "").strip() or None,
        version=version or None,
        mirror=str(uvl.get("mirror") or "").strip() or spl_store.DEFAULT_MIRROR,
        file=str(uvl.get("file") or "").strip() or None,
        description=str(line.get("description") or ""),
    )


def build_published_spls(
    workspace: str, lines: list[dict], features: list[dict] | None = None
) -> list[dict]:
    """Index the SPL lines the marketplace publishes.

    An SPL is published through the marketplace (``spl:publish``), so its
    registry is the list of lines, the way release tags on the forge are the
    list of features. Each line is indexed at the DOI it publishes now, and
    the model is read by that DOI, from the cache or from UVLHub, never from a
    working copy that may hold unpublished edits.
    """
    from dataclasses import replace

    pins = [pin for pin in map(published_pin, lines) if pin is not None]
    # The version reaches the index entry but not the fetch: the cache path
    # is keyed on it, and a network-supplied value never chooses a path.
    return [
        _spl_entry(
            pin, _fetch_best_effort(workspace, replace(pin, version=None)), features
        )
        for pin in sorted(pins, key=lambda p: p.name)
    ]


# ── Assemble / persist / load ─────────────────────────────────────────


def assemble_index(
    features: list[dict],
    spls: list[dict],
    sources: dict,
    products: list[dict] = (),
) -> dict:
    compute_used_by(features)
    features = sorted(features, key=lambda e: e["short"])
    from splent_cli.utils.running_version import cli_version

    return {
        "schema": INDEX_SCHEMA,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "generator": f"splent_cli/{cli_version()}",
        "sources": sources,
        "features": features,
        "spls": spls,
        "products": sorted(products, key=lambda e: e["name"]),
        "collisions": compute_collisions(features),
    }


def save_index(index: dict, path: Path) -> None:
    """Write *index* to *path*, replacing any previous one atomically.

    An interrupted write leaves the previous index readable instead of a
    truncated file that search and info would read as no index at all.
    """
    from splent_cli.utils.io_utils import atomic_write

    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(str(path), json.dumps(index, indent=2, ensure_ascii=False) + "\n")


def load_index_file(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema") != INDEX_SCHEMA:
        return None
    return data


def fetch_remote_index(url: str) -> dict | None:
    """Download an index.json published elsewhere (GitHub Pages, raw file…)."""
    import urllib.error
    import urllib.request

    req = urllib.request.Request(url, headers={"User-Agent": "splent-cli"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode())
    except (urllib.error.URLError, TimeoutError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema") != INDEX_SCHEMA:
        return None
    return data


def resolve_index(workspace: str, *, refresh: bool = False) -> tuple[dict | None, str]:
    """Best index available without building: remote URL or local cache.

    Returns ``(index, origin)`` where origin describes where it came from
    (``"url"``, ``"cache"`` or ``""`` when none is available). With
    ``refresh=True`` the remote URL (if configured) is always re-fetched.
    """
    cache = index_cache_path(workspace)
    url = os.getenv(INDEX_URL_ENV)

    if url and (refresh or not cache.is_file()):
        index = fetch_remote_index(url)
        if index is not None:
            save_index(index, cache)
            return index, "url"

    index = load_index_file(cache)
    if index is not None:
        return index, "cache"

    if url:
        index = fetch_remote_index(url)
        if index is not None:
            save_index(index, cache)
            return index, "url"

    return None, ""


# ── Query ─────────────────────────────────────────────────────────────


def find_feature(index: dict, ref: str) -> dict | None:
    """Locate a feature entry by ``short``, ``repo`` name or ``org/repo``.

    The org matches in either spelling, so ``splent_io/...`` as written in a
    product's pyproject finds the ``splent-io`` entry of the index.
    """
    from splent_cli.utils.feature_utils import local_ref, normalize_namespace

    ref = local_ref(ref.strip())
    ref_short = short_name(ref)
    has_org = "/" in ref
    org = normalize_namespace(ref.split("/", 1)[0]) if has_org else None
    for e in index.get("features", []):
        if e["short"] == ref_short and (
            not has_org or normalize_namespace(e.get("org") or "") == org
        ):
            return e
    return None


def search_features(
    index: dict,
    query: str | None = None,
    *,
    category: str | None = None,
    archetype: str | None = None,
    tag: str | None = None,
    provides: str | None = None,
    requires: str | None = None,
) -> list[dict]:
    """Filter index entries. All criteria are ANDed; query is a substring
    match over name, description, tags and provided services/models."""
    results = []
    q = query.lower() if query else None
    for e in index.get("features", []):
        if category and (e.get("category") or "").lower() != category.lower():
            continue
        if archetype and (e.get("archetype") or "").lower() != archetype.lower():
            continue
        if tag and tag.lower() not in [t.lower() for t in e.get("tags", [])]:
            continue
        if requires and requires.lower() not in [
            r.lower()
            for r in requirement_names(e.get("requires", {}).get("features", []))
        ]:
            continue
        if provides:
            haystack = []
            for kind in ("routes", "services", "models", "hooks", "signals"):
                haystack.extend(e.get("provides", {}).get(kind, []))
            if provides.lower() not in [h.lower() for h in haystack]:
                continue
        if q:
            haystack_parts = [
                e["short"],
                e["repo"],
                e.get("description") or "",
                " ".join(e.get("tags", [])),
                " ".join(e.get("provides", {}).get("services", [])),
                " ".join(e.get("provides", {}).get("models", [])),
            ]
            if q not in " ".join(haystack_parts).lower():
                continue
        results.append(e)
    return results


def dependency_closure(index: dict, short: str) -> list[str]:
    """Transitive requires.features closure for a feature (excluding itself)."""
    by_short = {e["short"]: e for e in index.get("features", [])}
    seen: set[str] = set()
    queue = [short]
    while queue:
        current = queue.pop()
        entry = by_short.get(current)
        if not entry:
            continue
        for dep in requirement_names(entry.get("requires", {}).get("features", [])):
            if dep not in seen:
                seen.add(dep)
                queue.append(dep)
    seen.discard(short)
    return sorted(seen)
