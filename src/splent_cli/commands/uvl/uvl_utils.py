"""
Shared helpers for UVL commands.
Centralises the logic that was previously copied verbatim across every uvl_*.py file.
"""

import functools
import hashlib
import importlib.metadata
import os
import pickle
import re
import sys
import tempfile
import warnings
from dataclasses import dataclass, field
from pathlib import Path

import click

from splent_cli.services import context
from splent_cli.utils.feature_utils import local_ref, read_features_from_data
from splent_cli.utils import project_toml
from splent_cli.utils.refs import unpinned

DEFAULT_UVLHUB_URL = "https://www.uvlhub.io"


def uvlhub_base_url() -> str:
    """Base URL of the UVLHub instance (UVLHUB_URL env, default uvlhub.io)."""
    return os.getenv("UVLHUB_URL", DEFAULT_UVLHUB_URL).rstrip("/")


def _require_flamapy():
    try:
        import flamapy.core  # noqa: F401
    except ImportError:
        raise click.ClickException(
            "flamapy is not installed. Install it with: pip install splent_cli[uvl]"
        )


def _require_z3():
    """Without it flamapy answers nothing, which reads as a product the model
    refuses."""
    try:
        import flamapy.metamodels.z3_metamodel  # noqa: F401
    except ImportError:
        raise click.ClickException(
            "The model compares numbers, and flamapy-z3 is not installed. "
            "Install it with: pip install --upgrade splent_cli[uvl]"
        )


def _discover_metamodels():
    _require_flamapy()
    from flamapy.core.discover import DiscoverMetamodels

    return DiscoverMetamodels()


# What flamapy read from each model, pickled, by _model_key.
_MODELS: dict[str, bytes] = {}
# Models kept in the user's cache; the oldest go past it.
_MODELS_KEPT = 64


@functools.cache
def _parser_stamp() -> str:
    """The parser's versions: a model read by another is read again."""
    found = [f"{sys.version_info[0]}.{sys.version_info[1]}"]
    for dist in ("flamapy-fw", "flamapy-fm", "uvlparser", "antlr4-python3-runtime"):
        try:
            found.append(importlib.metadata.version(dist))
        except importlib.metadata.PackageNotFoundError:
            found.append("-")
    return " ".join(found)


def _model_key(uvl_path: str) -> str:
    digest = hashlib.sha256(f"{_parser_stamp()} {Path(uvl_path).suffix}".encode())
    digest.update(Path(uvl_path).read_bytes())
    return digest.hexdigest()


def _model_file(key: str) -> str:
    from splent_cli.utils.user_cache import user_cache_path

    return user_cache_path("feature-models", f"{key}.pickle")


def _keep_model(key: str, blob: bytes) -> None:
    from splent_cli.utils.user_cache import write_atomically

    _MODELS[key] = blob
    path = _model_file(key)
    if not write_atomically(path, blob):
        return
    folder = os.path.dirname(path)
    try:
        kept = sorted(
            (e.stat().st_mtime, e.path)
            for e in os.scandir(folder)
            if e.name.endswith(".pickle")
        )
        for _, old in kept[:-_MODELS_KEPT]:
            os.remove(old)
    except OSError:
        pass


def read_feature_model(uvl_path: str):
    """The feature model at UVL_PATH as flamapy reads it, a copy of its own.

    flamapy's parser takes most of a second for a model of a hundred
    features, and one command read the same model up to five times. What it
    read is kept pickled, in memory and in the user's cache, by the file's
    bytes and the parser's version, so each model is parsed once. The models
    it imports are in it (splent_cli.services.line_model).
    """
    from splent_cli.services import line_model

    uvl_path = line_model.whole(uvl_path)
    try:
        key = _model_key(uvl_path)
    except OSError:
        key = None
    if key:
        blob = _MODELS.get(key)
        if blob is None:
            try:
                blob = Path(_model_file(key)).read_bytes()
            except OSError:
                blob = None
        if blob is not None:
            try:
                model = pickle.loads(blob)
            except Exception:  # noqa: BLE001 - a damaged cache entry is read again
                model = None
            if model is not None:
                _MODELS[key] = blob
                return model
    model = _discover_metamodels().use_transformation_t2m(uvl_path, "fm")
    if key and type(model).__module__.startswith("flamapy."):
        try:
            blob = pickle.dumps(model, protocol=pickle.HIGHEST_PROTOCOL)
        except (pickle.PicklingError, RecursionError, TypeError, AttributeError):
            return model
        _keep_model(key, blob)
    return model


def flama_model(uvl_path: str):
    """The analyses the CLI runs on the model at UVL_PATH, its model read by
    read_feature_model."""
    _require_flamapy()
    return FeatureModelAnalysis(uvl_path)


class FeatureModelAnalysis:
    """flamapy's SAT and BDD operations on one feature model.

    flamapy's own facade lives in the ``flamapy`` package, which installs
    every solver plugin. These are the operations the CLI uses, run through
    flamapy-fw. Each backend model is built once, on first use. As with
    flamapy's facade, an operation flamapy refuses returns None.

    SAT and BDD read a model without the rules that compare numbers, so only
    satisfiable_configuration, which asks Z3 for those, takes them into
    account. ``without_numbers`` are the rules the others leave out.
    """

    def __init__(self, uvl_path: str):
        self.discover = _discover_metamodels()
        self.fm_model = read_feature_model(uvl_path)
        self._backends: dict = {}

    @property
    def without_numbers(self) -> list:
        return [
            rule
            for rule in self.fm_model.get_constraints()
            if rule.is_arithmetic_constraint() or rule.is_aggregation_constraint()
        ]

    def _backend(self, extension: str):
        if extension not in self._backends:
            with warnings.catch_warnings():
                # What they leave out is in without_numbers.
                warnings.filterwarnings("ignore", message=".* leaves out the ")
                self._backends[extension] = self.discover.use_transformation_m2m(
                    self.fm_model, extension
                )
        return self._backends[extension]

    def _run(self, extension: str, operation: str, configuration=None):
        from flamapy.core.exceptions import FlamaException

        try:
            model = self._backend(extension)
            op = self.discover.get_operation(model, operation)
            if configuration is not None:
                op.set_configuration(configuration)
            op.execute(model)
            return op.get_result()
        except FlamaException:
            return None

    def core_features(self):
        return self._run("pysat", "PySATCoreFeatures")

    def dead_features(self):
        return self._run("pysat", "PySATDeadFeatures")

    def configurations_number(self, with_sat: bool = False):
        if with_sat:
            return self._run("pysat", "PySATConfigurationsNumber")
        return self._run("bdd", "BDDConfigurationsNumber")

    def configurations(self, with_sat: bool = False):
        if with_sat:
            return self._run("pysat", "PySATConfigurations")
        return self._run("bdd", "BDDConfigurations")

    def satisfiable_configuration(
        self,
        configuration_path: str,
        full_configuration: bool = False,
        numbers: dict[str, int | None] | None = None,
    ):
        """Whether the model allows the configuration. ``numbers`` are the
        values of its Integer nodes, by name; one that is None, or not there,
        can be any."""
        from flamapy.core.exceptions import FlamaException

        try:
            configuration = self.discover.use_transformation_t2m(
                configuration_path, "configuration"
            )
        except FlamaException:
            return None
        configuration.is_full = bool(full_configuration)
        ok = self._run("pysat", "PySATSatisfiableConfiguration", configuration)
        if not ok or not self.without_numbers:
            return ok

        _require_z3()
        elements = {}
        integers = {f.name for f in self.fm_model.get_features() if f.is_numerical()}
        for name, chosen in configuration.elements.items():
            if name not in integers or not chosen:
                elements[name] = bool(chosen)
            elif (numbers or {}).get(name) is not None:
                elements[name] = numbers[name]
        configuration.elements = elements
        configuration.is_full = False
        return self._run("z3", "Z3SatisfiableConfiguration", configuration)


def read_splent_app(workspace: str) -> str:
    """The active product (context.active_app, WORKSPACE's .env selecting
    when the environment does not), checked to be a folder of WORKSPACE."""
    app_name = context.active_app(workspace)

    if not app_name:
        raise click.ClickException(
            "SPLENT_APP not set. Run: splent product:select <app>"
        )

    product_path = os.path.join(workspace, app_name)
    if not os.path.isdir(product_path):
        raise click.ClickException(f"Active product not found: {product_path}")

    return app_name


def load_pyproject(pyproject_path: str) -> dict:
    """Load and parse a pyproject.toml file."""
    p = Path(pyproject_path)
    if not p.exists():
        raise click.ClickException(f"Missing {pyproject_path}")
    with open(p, "rb") as f:
        return project_toml.load(f)


def get_uvl_cfg(data: dict) -> dict:
    """Extract [tool.splent.uvl] section from pyproject data (legacy)."""
    try:
        return data["tool"]["splent"]["uvl"]
    except KeyError:
        raise click.ClickException("Missing [tool.splent.uvl] in pyproject.toml")


def resolve_uvl_path(workspace: str, app_name: str, data: dict) -> str:
    """Resolve the absolute path to the UVL file, downloading from UVLHub if missing.

    Resolution order:
      1. [tool.splent].spl → the working copy at splent_spl_<name>/, then the
         cache at .splent_cache/spls/, then a download by the DOI the product
         records under [tool.splent.spl_model].
      2. Legacy: [tool.splent.uvl].file → product_dir/uvl/{file}

    Raises ClickException if UVL not found and cannot be downloaded.
    """
    from splent_cli.services import spl_store

    splent = data.get("tool", {}).get("splent", {})
    product_path = os.path.join(workspace, app_name)

    # 1. Named SPL model (with auto-fetch by DOI)
    spl_name = splent.get("spl")
    if spl_name:
        return spl_store.resolve_uvl(
            workspace, spl_name, pin=spl_store.pin_from_pyproject(data)
        )

    # 2. Legacy: product/uvl/{file}
    uvl_cfg = splent.get("uvl", {})
    uvl_file = uvl_cfg.get("file")
    if uvl_file:
        legacy_path = os.path.join(product_path, "uvl", uvl_file)
        if os.path.isfile(legacy_path):
            return legacy_path

    raise click.ClickException(
        "UVL file not found. Set [tool.splent].spl in pyproject.toml "
        "or ensure [tool.splent.uvl].file points to an existing file."
    )


def get_feature_deps(data: dict) -> list[str]:
    """Return the features list from [project.optional-dependencies]."""
    return read_features_from_data(data)


def normalize_feature_name(dep: str) -> str:
    """
    Normalize a feature dependency string to its short name.
    e.g. "splent_io/splent_feature_auth@v1.0.0" -> "auth"
    """
    s = local_ref(dep.strip())
    if "/" in s:
        s = s.split("/", 1)[1]
    s = unpinned(s)
    if s.startswith("splent_feature_"):
        s = s[len("splent_feature_") :]
    if not s or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", s):
        raise click.ClickException(f"Cannot normalize feature dependency: {dep}")
    return s


def resolve_uvlhub_raw_url(mirror: str, doi: str, file: str) -> str:
    """Resolve a uvlhub.io DOI + filename to a raw download URL.

    The base honors UVLHUB_URL so fetch/info/publish all target the same
    instance (custom deployments included), defaulting to production.
    """
    if mirror != "uvlhub.io":
        raise click.ClickException(
            f"Unsupported mirror '{mirror}' (only 'uvlhub.io' implemented)"
        )
    return f"{uvlhub_base_url()}/doi/{doi}/files/raw/{file}/"


def iter_children(node):
    """Iterate over children of a Flamapy feature model node."""
    if hasattr(node, "children") and node.children is not None:
        return list(node.children)
    if hasattr(node, "get_children"):
        return list(node.get_children())
    return []


def get_root_feature(fm):
    """Get the root feature from a Flamapy FM model."""
    for attr in ("root", "root_feature"):
        if hasattr(fm, attr):
            r = getattr(fm, attr)
            return r() if callable(r) else r
    if hasattr(fm, "get_root"):
        return fm.get_root()
    raise click.ClickException(
        "Cannot access root feature from Flamapy FM model object"
    )


@dataclass
class ModelTree:
    """The tree of a feature model: who is whose parent, and each node's
    attributes ({org 'splent-io', package 'splent_feature_auth'}). ``numbers``
    are its Integer nodes."""

    root: str
    parents: dict[str, str] = field(default_factory=dict)
    attributes: dict[str, dict[str, str]] = field(default_factory=dict)
    numbers: set[str] = field(default_factory=set)
    #: The ones their parent never goes without.
    mandatory: set[str] = field(default_factory=set)

    def package(self, name: str) -> str:
        """The node's package, or "" for an abstract node."""
        return self.attributes.get(name, {}).get("package", "")

    def ancestors(self, name: str):
        """The node's parent, its parent's, and so on up to the root."""
        while name in self.parents:
            name = self.parents[name]
            yield name


def read_model_tree(uvl_path: str) -> ModelTree:
    """The tree of the model at ``uvl_path``, read with flamapy."""
    fm = read_feature_model(uvl_path)
    root = get_root_feature(fm)
    tree = ModelTree(root=getattr(root, "name", ""))
    stack = [root]
    while stack:
        node = stack.pop()
        name = getattr(node, "name", None)
        if not name:
            continue
        if getattr(node, "is_numerical", bool)():
            tree.numbers.add(name)
        get_attributes = getattr(node, "get_attributes", None)
        tree.attributes[name] = {
            attr.name: str(attr.default_value).strip("'\"")
            for attr in (get_attributes() if get_attributes else [])
        }
        for relation in getattr(node, "get_relations", list)():
            if relation.is_mandatory():
                tree.mandatory |= {child.name for child in relation.children}
        for child in iter_children(node):
            child_name = getattr(child, "name", None)
            if child_name:
                tree.parents[child_name] = name
            stack.append(child)
    return tree


def implications_of(uvl_path: str) -> list[tuple[str, str]]:
    """The ``(a, b)`` of a model where a product with a needs b: its ``a => b``
    constraints, and what the tree says of the features with a package (each
    needs the one it hangs from and the mandatory ones under it)."""
    with open(uvl_path, encoding="utf-8", errors="replace") as file:
        pairs = extract_implications_from_uvl_text(file.read())
    tree = read_model_tree(uvl_path)
    under: dict[str, list[str]] = {}
    for child in sorted(tree.mandatory):
        under.setdefault(tree.parents[child], []).append(child)
    for name in sorted(tree.attributes):
        if name != tree.root and not tree.package(name):
            continue
        # Through the nodes with no package, up to the first that has one.
        seen, stack = {name}, [name]
        while stack:
            node = stack.pop()
            for near in [*under.get(node, ()), tree.parents.get(node)]:
                if near is None or near in seen or near == tree.root:
                    continue
                seen.add(near)
                if not tree.package(near):
                    stack.append(near)
                elif (name, near) not in pairs:
                    pairs.append((name, near))
    return pairs


def parameter_nodes_of(workspace, data, local_uvl, selected, env):
    """The model's parameter nodes (P7), by name, and the ones the product's
    values select, each with what selected it.

    A parameter node has no package: it stands for a value of a parameter
    of a feature, set in [tool.splent.config], and is never a feature to
    declare. ``selected`` are the short names of the product's features.
    """
    from splent_cli.utils.uvl_params import parameter_nodes, parameter_selection

    tree = read_model_tree(local_uvl)
    nodes = {node.name: node for node in parameter_nodes(tree)}
    if not nodes:
        return {}, {}
    return nodes, parameter_selection(workspace, data, tree, selected, env)


def parameters_to_set(names, nodes, workspace, data, env) -> list[str]:
    """What the product sets for each parameter node in ``names``, as
    uvl_params.wanted says it, one per node."""
    from splent_cli.utils.feature_params import product_params
    from splent_cli.utils.uvl_params import wanted

    params = product_params(workspace, data, env)
    return [wanted(nodes[name], params.get(nodes[name].key)) for name in sorted(names)]


def list_all_features_from_uvl(uvl_path: str) -> tuple[list[str], str]:
    """
    Parse a UVL file and return (sorted_feature_names, root_name).
    """
    try:
        fm = read_feature_model(uvl_path)
    except click.ClickException:
        raise
    except Exception as exc:
        raise click.ClickException(f"Failed to parse UVL file '{uvl_path}': {exc}")

    root = get_root_feature(fm)
    root_name = getattr(root, "name", None)
    if not isinstance(root_name, str) or not root_name:
        raise click.ClickException("Cannot determine root feature name from UVL")

    seen = set()
    names = []
    stack = [root]

    while stack:
        n = stack.pop()
        name = getattr(n, "name", None)
        if isinstance(name, str) and name and name not in seen:
            seen.add(name)
            names.append(name)
        stack.extend(iter_children(n))

    return sorted(names), root_name


def extract_implications_from_uvl_text(uvl_text: str) -> list[tuple[str, str]]:
    """
    Parse implication constraints (A => B) from UVL text.
    Ignores comments and whitespace.
    """
    pairs = []
    for line in uvl_text.splitlines():
        line = line.strip()
        if not line or line.startswith("//"):
            continue
        line = line.replace("=&gt;", "=>")
        m = re.match(
            r"^([A-Za-z_][A-Za-z0-9_]*)\s*=>\s*([A-Za-z_][A-Za-z0-9_]*)\s*$", line
        )
        if m:
            pairs.append((m.group(1), m.group(2)))
    return pairs


def print_uvl_header(
    command: str, app_name: str, local_uvl: str, n_features: int
) -> None:
    """Print the standard UVL command header."""
    click.echo()
    click.echo(f"UVL {command}")
    click.echo(f"Product  : {app_name}")
    click.echo(f"UVL      : {local_uvl}")
    click.echo(f"Features : {n_features}")
    click.echo()


def run_uvl_check(workspace: str) -> tuple[bool, str]:
    """
    Programmatic UVL validation. Returns (ok, message).
    Does not print anything and does not call sys.exit.
    """
    _require_flamapy()

    try:
        app_name = read_splent_app(workspace=workspace)
        product_path = os.path.join(workspace, app_name)
        pyproject_path = os.path.join(product_path, "pyproject.toml")
        data = load_pyproject(pyproject_path)
        try:
            resolve_uvl_path(workspace, app_name, data)
        except Exception:
            return (
                False,
                "UVL file not found. Check [tool.splent].spl or [tool.splent.uvl].",
            )
        # The selection product:validate solves: the packages, the nodes
        # the parameters select, and their abstract parents.
        from splent_cli.commands.product.product_validate import _run_sat_check

        ok, _, _, _ = _run_sat_check(workspace, app_name, data, None, False)
        if not ok:
            return False, "Configuration is NOT satisfiable under the UVL constraints."
        return True, "OK"
    except Exception as exc:
        return False, str(exc)


def write_csvconf_full(universe: list[str], selected: set[str]) -> str:
    """
    Write a temporary csvconf file for Flamapy configuration validation.
    Returns the path to the temp file, caller is responsible for deletion.
    """
    tmp = tempfile.NamedTemporaryFile(
        "w", suffix=".csvconf", delete=False, encoding="utf-8", newline=""
    )
    try:
        for feat in universe:
            tmp.write(f"{feat},{1 if feat in selected else 0}\n")
        tmp.flush()
        return tmp.name
    finally:
        tmp.close()
