"""
feature:release, Release a feature: bump version, tag, publish to the git forge and PyPI, and snapshot.
"""

import ast
import functools
import hashlib
import json
import multiprocessing
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import tomllib
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool

import click
from pathlib import Path

from splent_cli.utils.feature_package import answers_to, owner_of, package_dir
from splent_cli.utils.front_marks import front_marks
from splent_cli.commands.feature.feature_attach import feature_attach
from splent_cli.commands.release.release_core import no_forge_option
from splent_cli.services import context, release, release_gate
from splent_cli.utils.archetype import detect_archetype
from splent_cli.utils.feature_requirements import (
    invalid_requirements,
    requirement_names,
    with_specifiers,
)
from splent_cli.utils.feature_utils import local_ref, normalize_namespace
from splent_cli.utils.proc import run
from splent_cli.utils.git import git
from splent_cli.utils.cache_utils import cache_dir, features_cache
from splent_cli.utils.refs import short_name, unpinned


DEFAULT_NAMESPACE = os.getenv("SPLENT_DEFAULT_NAMESPACE", "splent_io")


# ── Ref parsing ───────────────────────────────────────────────────────


# A namespace or a feature name is one path component: letters, digits, '_',
# '-' and '.', and never '.' or '..' on its own. Anything else would let a
# reference walk out of the workspace or the cache once it is joined to them.
_REF_PART = re.compile(r"^[A-Za-z0-9_.-]+$")


def _valid_ref_part(part: str) -> bool:
    return bool(_REF_PART.match(part)) and part not in (".", "..")


def parse_feature_ref(ref: str, default_ns: str = DEFAULT_NAMESPACE):
    ref = local_ref(ref, note=True)
    m = re.match(r"^(?:(?P<ns>[^/@]+)/)?(?P<name>[^/@]+)(?:@(?P<ver>.+))?$", ref)
    if not m:
        raise ValueError(f"Invalid feature format: {ref}")
    ns = m.group("ns") or default_ns
    name = m.group("name")
    ver = m.group("ver")
    if not (_valid_ref_part(ns) and _valid_ref_part(name)):
        raise ValueError(f"Invalid feature format: {ref}")
    return ns, name, ver


def _inside(path: str, root: str) -> bool:
    """Whether ``path`` resolves (symlinks followed) to ``root`` or below it."""
    real_root = os.path.realpath(root)
    return os.path.commonpath([os.path.realpath(path), real_root]) == real_root


def _within_workspace(path: str, workspace: str) -> str:
    if not _inside(path, workspace):
        raise SystemExit(
            f"  error: {path} resolves to {os.path.realpath(path)},\n"
            "  which is outside the workspace. Only features inside it can be released."
        )
    return path


def _the_linked_copy(copies, workspace: str, name: str) -> list:
    """Of several working copies of a feature, the one the active product
    links, or none."""
    product = context.active_app(workspace)
    if not product:
        return []
    for found_ns, path in copies:
        for org in {found_ns, owner_of(path) or found_ns}:
            link = os.path.join(workspace, product, "features", org, name)
            if os.path.realpath(link) == os.path.realpath(path):
                return [(found_ns, path)]
    return []


def _ambiguous(copies, name: str):
    folders = "\n".join(f"    {path}" for _, path in copies)
    raise SystemExit(
        f"  error: the workspace holds {len(copies)} working copies of {name}:\n"
        f"{folders}\n"
        "  and the active product links none of them, so which one to release\n"
        "  is not clear. Remove the copies you do not mean to release, or select\n"
        "  the product that uses the one you do."
    )


def resolve_feature_path(feature_ref: str, workspace: str):
    """The working copy of the feature *feature_ref* names, at the workspace
    root: ``(path, namespace, name)``.

    Found by what it holds, never by its folder's name: the folder whose
    pyproject has a ``[tool.splent.contract]`` and whose package is the
    feature, whatever the folder is called. A short name (``orcid``) stands
    for the feature called that, else for ``splent_feature_orcid``. The
    namespace is the one the reference gives, else the working copy's. Of
    several working copies, the one the active product links; when it links
    none, nothing is guessed.
    """
    try:
        ns, name, ver_in_ref = parse_feature_ref(feature_ref)
    except ValueError:
        raise SystemExit(
            f"  error: '{feature_ref}' is not a valid feature reference.\n"
            "  Use namespace/name or name, for example splent-io/splent_feature_notes."
        )

    if ver_in_ref:
        raise SystemExit(
            f"  error: cannot release a versioned reference: '{feature_ref}'\n"
            f"  Use: {ns}/{name}"
        )

    from splent_cli.utils.feature_utils import (
        editable_feature_dirs,
        get_normalize_feature_name_in_splent_format,
    )

    name = get_normalize_feature_name_in_splent_format(name)
    explicit_ns = "/" in local_ref(feature_ref)
    wanted = normalize_namespace(ns) if explicit_ns else None
    copies = [
        (found_ns, path)
        for found_ns, leaf, path in editable_feature_dirs(workspace)
        if leaf == name and answers_to(wanted, found_ns, path)
    ]
    if len(copies) > 1:
        copies = _the_linked_copy(copies, workspace, name) or _ambiguous(copies, name)
    if copies:
        found_ns, path = copies[0]
        return _within_workspace(path, workspace), ns if explicit_ns else found_ns, name

    cached = str(features_cache(workspace, normalize_namespace(ns), name))
    if os.path.exists(cached):
        return _within_workspace(cached, workspace), ns, name

    raise SystemExit(
        f"  error: no working copy of {ns}/{name} in {workspace}.\n"
        "  A working copy is a folder at the workspace root whose pyproject.toml\n"
        "  has a [tool.splent.contract] and whose package is that feature.\n\n"
        "  Clone it with:  splent workspace:sync\n"
        f"  or create it:   splent feature:create {ns}/{name}"
    )


# ── Contract inference ────────────────────────────────────────────────


def _extract_routes(routes_path: Path) -> list[str]:
    if not routes_path.exists():
        return []
    text = routes_path.read_text()
    # A group's screens say what follows its path:
    #   admin = notes_bp.group("/admin/notes", ...)
    #   @admin.get("/new")  ->  /admin/notes/new
    groups = {
        name: path.rstrip("/")
        for name, path in re.findall(
            r"""(\w+)\s*=\s*\w+\.group\s*\(\s*['"]([^'"]*)['"]""", text
        )
    }
    found = re.findall(r"""@(\w+)\.(?:route|get|post)\s*\(\s*['"]([^'"]*)['"]""", text)
    return sorted({groups.get(name, "") + rule for name, rule in found} - {""})


def _extract_blueprints(init_path: Path) -> list[str]:
    if not init_path.exists():
        return []
    text = init_path.read_text()
    # create_blueprint(__name__) is what the scaffold writes and what every
    # feature uses; missing it left blueprints empty and routes not
    # extensible for all of them.
    return sorted(
        set(
            re.findall(
                r"""(\w+)\s*=\s*(?:BaseBlueprint|Blueprint|create_blueprint)\s*\(""",
                text,
            )
        )
    )


def _extract_models(models_path: Path) -> list[str]:
    if not models_path.exists():
        return []
    text = models_path.read_text()
    return sorted(set(re.findall(r"""class\s+(\w+)\s*\([^)]*db\.Model[^)]*\)""", text)))


def _extract_hooks(hooks_path: Path) -> list[str]:
    if not hooks_path.exists():
        return []
    text = hooks_path.read_text()
    # Real calls only. The scaffold's docstring shows two example
    # registrations, and a text search reported them as hooks the feature
    # registers, in every feature that kept the docstring.
    import ast

    try:
        tree = _parse(text)
    except SyntaxError:
        return sorted(
            set(re.findall(r"""register_template_hook\s*\(\s*['"]([^'"]+)['"]""", text))
        )
    found = set()
    for node in _nodes(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
        first = node.args[0]
        if (
            name == "register_template_hook"
            and isinstance(first, ast.Constant)
            and isinstance(first.value, str)
        ):
            found.add(first.value)
    return sorted(found)


def _extract_services(services_path: Path) -> list[str]:
    if not services_path.exists():
        return []
    text = services_path.read_text()
    return sorted(
        set(
            re.findall(
                r"""class\s+(\w+)\s*\([^)]*(?:BaseService|Service)[^)]*\)""", text
            )
        )
    )


def _extract_registered_services(init_path: Path) -> list[str]:
    """Service names registered in the locator via register_service(app, "X", …).

    This is the authoritative provider signal: whatever is registered here is
    exactly what other features can reach through service_proxy, including
    plain classes that extend nothing (e.g. MailService).
    """
    if not init_path.exists():
        return []
    text = init_path.read_text()
    return sorted(
        set(re.findall(r"""register_service\s*\(\s*\w+\s*,\s*['"](\w+)['"]""", text))
    )


def _extract_registered_providers(init_path: Path) -> list[str]:
    """Classes handed to another feature's ``register_<kind>_provider(app, X)``.

    dataset's register_deposition_provider and captcha's
    register_captcha_provider put the class in the service locator for the
    feature that calls them (zenodo, recaptcha), so it is a service that
    feature provides, as one it registers with register_service is. Only a
    class named in the call counts, not one built there.
    """
    if not init_path.exists():
        return []
    try:
        tree = _parse(init_path.read_text())
    except (SyntaxError, OSError, UnicodeDecodeError):
        return []
    found: set[str] = set()
    for node in _nodes(tree):
        if not isinstance(node, ast.Call) or len(node.args) < 2:
            continue
        name = _call_name(node).rsplit(".", 1)[-1]
        provider = node.args[1]
        if _PROVIDER_REGISTRATION.fullmatch(name) and isinstance(provider, ast.Name):
            found.add(provider.id)
    return sorted(found)


_PROVIDER_REGISTRATION = re.compile(r"register_\w+_provider")


def _extract_templates(src_dir: Path) -> list[str]:
    templates_dir = src_dir / "templates"
    if not templates_dir.exists():
        return []
    return sorted(
        str(p.relative_to(templates_dir))
        for p in templates_dir.rglob("*.html")
        if not p.name.startswith("_")
    )


_SLOT_CALL = re.compile(r"""(?:get|render)_template_hooks\s*\(\s*['"]([^'"]+)['"]""")
_SLOT_FUNCTIONS = ("get_template_hooks", "render_template_hooks")
_MACRO = re.compile(
    r"\{%-?\s*macro\s+(\w+)\s*\(\s*(\w+)(.*?)\{%-?\s*endmacro", re.DOTALL
)


def _python_slot_helpers(source: str) -> set[str]:
    """The functions of SOURCE that open the slot their first argument
    names: they hand it to get_template_hooks or render_template_hooks."""
    # A helper calls one of them by name, so a source that never writes
    # either has none. Most do not, and parsing and walking every module of
    # every cached release took most of feature:contract's 40 seconds.
    if not any(name in source for name in _SLOT_FUNCTIONS):
        return set()
    return set(_python_slot_helpers_of(source))


@functools.lru_cache(maxsize=4096)
def _python_slot_helpers_of(source: str) -> frozenset[str]:
    """_python_slot_helpers for a source that names a slot function.

    Memoised by the text: the cached releases of a feature share most of
    their modules word for word.
    """
    try:
        tree = _parse(source)
    except SyntaxError:
        return frozenset()
    helpers = set()
    for node in _nodes(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        params = [arg.arg for arg in node.args.posonlyargs + node.args.args]
        if params[:1] in (["self"], ["cls"]):
            params = params[1:]
        if not params:
            continue
        for call in ast.walk(node):
            if not isinstance(call, ast.Call) or not call.args:
                continue
            called = call.func
            if isinstance(called, ast.Attribute):
                name = called.attr
            elif isinstance(called, ast.Name):
                name = called.id
            else:
                name = None
            first = call.args[0]
            if (
                name in _SLOT_FUNCTIONS
                and isinstance(first, ast.Name)
                and first.id == params[0]
            ):
                helpers.add(node.name)
                break
    return frozenset(helpers)


def _template_slot_helpers(source: str) -> set[str]:
    """The macros of SOURCE that open the slot their first argument names."""
    helpers = set()
    for name, param, body in _MACRO.findall(source):
        opens = re.compile(
            r"(?:get|render)_template_hooks\s*\(\s*" + re.escape(param) + r"\s*[,)]"
        )
        if opens.search(body):
            helpers.add(name)
    return helpers


def _helper_calls(helpers: set[str]) -> re.Pattern | None:
    """A call of one of HELPERS with a slot name as its first argument, as
    a template writes it: ``hub.slot_of("x.y", …)`` or ``slot_of('x.y')``."""
    if not helpers:
        return None
    names = "|".join(re.escape(name) for name in sorted(helpers))
    return re.compile(r"""\b(?:""" + names + r""")\s*\(\s*['"]([^'"]+)['"]""")


def _extract_template_hook_slots(src_dir: Path) -> list[str]:
    """Extract hook slot names declared in templates and in the code.

    A template opens a slot either by iterating ``get_template_hooks(name)``
    or by asking for the joined output with ``render_template_hooks(name)``
    (the form used when the template keeps a fallback for an empty slot).
    The feature's Python opens one the same way, a helper that stacks what
    the slot's hooks return and hands it to its templates as a global, and
    that slot is as much the feature's: a scan of the templates alone left
    it out of ``extensible.hooks``. Tests are not the feature's code, and a
    layout.* slot the code reads is the product's.

    A helper may also take the slot's name from its caller: a function of
    the feature's Python, or a macro of its templates, that hands its first
    argument to one of the two. Then the slot is the literal a template
    (or the code) passes it, ``shell.slot_of("layout.sidebar", …)``.
    """
    if not src_dir.exists():
        return []
    slots: set[str] = set()
    templates_dir = src_dir / "templates"
    templates = {}
    if templates_dir.exists():
        for html_file in templates_dir.rglob("*.html"):
            templates[html_file] = html_file.read_text()
    sources = {}
    for py_file in _feature_sources(src_dir):
        try:
            sources[py_file] = py_file.read_text()
        except (OSError, UnicodeDecodeError):
            continue
    helpers = set()
    for text in sources.values():
        helpers |= _python_slot_helpers(text)
    for text in templates.values():
        helpers |= _template_slot_helpers(text)
    calls = _helper_calls(helpers)
    for text in templates.values():
        slots.update(_SLOT_CALL.findall(text))
        if calls:
            slots.update(calls.findall(text))
    for text in sources.values():
        found = _SLOT_CALL.findall(text) + (calls.findall(text) if calls else [])
        slots.update(s for s in found if not s.startswith(_PRODUCT_SLOT_PREFIX))
    return sorted(slots)


# What a template guard and a link are called, as the framework's Jinja
# globals name them (managers/jinja_manager.py).
_ENDPOINT_GUARD = "has_endpoint"
_LINK = "url_for"


def _template_env():
    """A Jinja environment that parses a feature's templates, never renders.

    With the extensions a SPLENT product's templates may use, so a
    ``{% trans %}`` or a ``{% do %}`` does not stop the parse.
    """
    from jinja2 import Environment

    return Environment(
        extensions=["jinja2.ext.i18n", "jinja2.ext.do", "jinja2.ext.loopcontrols"]
    )


def _guard_blueprints(test) -> tuple[set[str], set[str]]:
    """The blueprints a template test asserts the product serves, and the
    ones it asserts the product does not serve, as ``(when true, when
    false)``.

    ``has_endpoint("x.y")`` says x serves y. ``and`` holds both sides when
    true, ``or`` neither side alone, and ``not`` turns them over, so the
    ``{% else %}`` of ``{% if not has_endpoint("x.y") %}`` is guarded too.
    """
    from jinja2 import nodes

    if isinstance(test, nodes.Not):
        when_true, when_false = _guard_blueprints(test.node)
        return when_false, when_true
    if isinstance(test, nodes.And):
        left, right = _guard_blueprints(test.left), _guard_blueprints(test.right)
        return left[0] | right[0], set()
    if isinstance(test, nodes.Or):
        left, right = _guard_blueprints(test.left), _guard_blueprints(test.right)
        return set(), left[1] | right[1]
    if (
        isinstance(test, nodes.Call)
        and isinstance(test.node, nodes.Name)
        and test.node.name == _ENDPOINT_GUARD
        and test.args
        and isinstance(test.args[0], nodes.Const)
        and isinstance(test.args[0].value, str)
        and "." in test.args[0].value
    ):
        return {test.args[0].value.split(".", 1)[0]}, set()
    return set(), set()


def _guarded_links(node, guarded: frozenset, found: set[str]) -> None:
    """Add to FOUND the blueprint of every ``url_for("x.y")`` under NODE
    that a ``has_endpoint`` on the same blueprint guards."""
    from jinja2 import nodes

    if isinstance(node, nodes.If):
        when_true, when_false = _guard_blueprints(node.test)
        _guarded_links(node.test, guarded, found)
        for child in node.body:
            _guarded_links(child, guarded | when_true, found)
        # An elif runs where every test above it failed.
        failed = set(when_false)
        for branch in node.elif_:
            branch_true, branch_false = _guard_blueprints(branch.test)
            _guarded_links(branch.test, guarded | failed, found)
            for child in branch.body:
                _guarded_links(child, guarded | failed | branch_true, found)
            failed |= branch_false
        for child in node.else_:
            _guarded_links(child, guarded | failed, found)
        return
    if isinstance(node, nodes.CondExpr):
        when_true, when_false = _guard_blueprints(node.test)
        _guarded_links(node.test, guarded, found)
        _guarded_links(node.expr1, guarded | when_true, found)
        if node.expr2 is not None:
            _guarded_links(node.expr2, guarded | when_false, found)
        return
    if (
        isinstance(node, nodes.Call)
        and isinstance(node.node, nodes.Name)
        and node.node.name == _LINK
        and node.args
        and isinstance(node.args[0], nodes.Const)
        and isinstance(node.args[0].value, str)
        and "." in node.args[0].value
    ):
        blueprint = node.args[0].value.split(".", 1)[0]
        if blueprint in guarded:
            found.add(blueprint)
    for child in node.iter_child_nodes():
        _guarded_links(child, guarded, found)


def _extract_guarded_links(src_dir: Path) -> set[str]:
    """The blueprints the feature's templates link to only where a
    ``has_endpoint`` on that blueprint says the product serves it.

    ``{% if has_endpoint("x.y") %}<a href="{{ url_for("x.y") }}">``
    renders the link only in a product that has x, and the page works
    without it: an optional dependency on x. A template that does not
    parse is left out.
    """
    from jinja2 import TemplateSyntaxError

    templates_dir = src_dir / "templates"
    if not templates_dir.exists():
        return set()
    env = _template_env()
    found: set[str] = set()
    for html_file in sorted(templates_dir.rglob("*.html")):
        try:
            tree = env.parse(html_file.read_text())
        except (OSError, UnicodeDecodeError, TemplateSyntaxError):
            continue
        _guarded_links(tree, frozenset(), found)
    return found


def _extract_docker(feature_root: Path) -> list[str]:
    """List docker-compose filenames (legacy field for provides.docker)."""
    found = []
    docker_dir = feature_root / "docker"
    if not docker_dir.is_dir():
        return found
    for pattern in ("docker-compose*.yml", "docker-compose*.yaml"):
        found.extend(p.name for p in docker_dir.glob(pattern))
    return sorted(found)


def _extract_docker_contract(feature_root: Path) -> dict:
    """Parse docker-compose files and extract structured Docker metadata.

    Returns dict with: services, ports, volumes, networks, build, healthcheck,
    depends_on_services.
    """
    docker_dir = feature_root / "docker"
    result = {
        "services": [],
        "ports": [],
        "volumes": [],
        "networks": [],
        "build": False,
        "healthcheck": False,
        "depends_on_services": [],
    }

    if not docker_dir.is_dir():
        return result

    # Parse all compose files (prefer default, merge info from all variants)
    compose_files = sorted(docker_dir.glob("docker-compose*.yml")) + sorted(
        docker_dir.glob("docker-compose*.yaml")
    )
    if not compose_files:
        return result

    try:
        import yaml
    except ImportError:
        return result

    services_seen: set[str] = set()
    ports_seen: set[str] = set()
    volumes_seen: set[str] = set()
    networks_seen: set[str] = set()
    depends_seen: set[str] = set()

    for cf in compose_files:
        try:
            with open(cf) as f:
                data = yaml.safe_load(f) or {}
        except Exception:
            continue

        for svc_name, svc_def in data.get("services", {}).items():
            if not isinstance(svc_def, dict):
                continue
            services_seen.add(svc_name)

            if "build" in svc_def:
                result["build"] = True

            if "healthcheck" in svc_def:
                result["healthcheck"] = True

            for p in svc_def.get("ports", []):
                ports_seen.add(str(p))

            for dep_svc in svc_def.get("depends_on") or {}:
                if isinstance(dep_svc, str):
                    depends_seen.add(dep_svc)

            for net in svc_def.get("networks", []):
                if isinstance(net, str):
                    networks_seen.add(net)

        for vol_name in data.get("volumes", {}):
            volumes_seen.add(vol_name)

        for net_name in data.get("networks", {}):
            networks_seen.add(net_name)

    result["services"] = sorted(services_seen)
    result["ports"] = sorted(ports_seen)
    result["volumes"] = sorted(v for v in volumes_seen if v != "default")
    result["networks"] = sorted(networks_seen)
    result["depends_on_services"] = sorted(depends_seen - services_seen)

    return result


def _extract_translations(translations_dir: Path) -> list[str]:
    if not translations_dir.is_dir():
        return []
    locales = []
    for entry in sorted(translations_dir.iterdir()):
        if entry.is_dir() and not entry.name.startswith("."):
            lc = entry / "LC_MESSAGES"
            if lc.is_dir():
                locales.append(entry.name)
    return locales


def _strip_docstrings_and_comments(text: str) -> str:
    """Remove triple-quoted strings (docstrings) and ``#`` comments.

    Signal inference scans for ``define_signal("...")`` / ``connect_signal("...")``
    calls. The scaffolded ``signals.py`` ships *examples* of those calls inside a
    module docstring; without stripping them the inferred contract would list
    example signal names the feature never actually emits (e.g. ``item-created``),
    causing spurious collisions in ``feature:xray --validate``.
    """
    # Drop triple-quoted blocks (both ''' and """).
    text = re.sub(r'""".*?"""', "", text, flags=re.DOTALL)
    text = re.sub(r"'''.*?'''", "", text, flags=re.DOTALL)
    # Drop full-line and trailing comments.
    text = re.sub(r"#.*", "", text)
    return text


def _extract_signals(signals_path: Path) -> tuple[list[str], list[str]]:
    if not signals_path.exists():
        return [], []
    text = _strip_docstrings_and_comments(signals_path.read_text())
    provided = sorted(
        set(re.findall(r"""define_signal\s*\(\s*['"]([^'"]+)['"]""", text))
    )
    required = sorted(
        set(re.findall(r"""connect_signal\s*\(\s*['"]([^'"]+)['"]""", text))
    )
    return provided, required


def _extract_commands(commands_path: Path) -> list[str]:
    if not commands_path.exists():
        return []
    text = commands_path.read_text()
    return sorted(set(re.findall(r"""@click\.command\s*\(\s*['"]([^'"]+)['"]""", text)))


def _call_name(node) -> str:
    """``click.command`` for the decorator call ``@click.command(...)``."""
    func = node.func if isinstance(node, ast.Call) else node
    parts = []
    while isinstance(func, ast.Attribute):
        parts.append(func.attr)
        func = func.value
    if isinstance(func, ast.Name):
        parts.append(func.id)
    return ".".join(reversed(parts))


def _literal(node):
    try:
        return ast.literal_eval(node)
    except (ValueError, SyntaxError, TypeError):
        return None


def _first_line(text) -> str:
    for line in (text or "").strip().splitlines():
        if line.strip():
            return line.strip()
    return ""


def _extract_command_help(commands_path: Path) -> dict:
    """What each command a feature adds is for, and how it is called.

    ``{name: {"usage": "EMAIL ROLE [OPTIONS]", "help": "..."}}``, read from
    the source without importing it: the arguments in the order they are
    declared, in click's uppercase, ``[OPTIONS]`` when there are any, and the
    first line of ``short_help``, ``help`` or the docstring. The marketplace
    shows it next to each command, which used to be a bare name.
    """
    if not commands_path.exists():
        return {}
    try:
        tree = _parse(commands_path.read_text())
    except SyntaxError:
        return {}
    found = {}
    for node in _nodes(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        name, help_text, usage, has_options = None, "", [], False
        for deco in node.decorator_list:
            if not isinstance(deco, ast.Call):
                continue
            kind = _call_name(deco)
            if kind.endswith("command") and deco.args:
                name = _literal(deco.args[0])
                kwargs = {k.arg: _literal(k.value) for k in deco.keywords}
                help_text = kwargs.get("short_help") or kwargs.get("help") or ""
            elif kind.endswith("argument") and deco.args:
                arg = _literal(deco.args[0])
                if not isinstance(arg, str):
                    continue
                kwargs = {k.arg: _literal(k.value) for k in deco.keywords}
                metavar = arg.upper().replace("-", "_")
                if kwargs.get("nargs") == -1:
                    metavar += "..."
                optional = kwargs.get("required") is False or "default" in kwargs
                usage.append(f"[{metavar}]" if optional else metavar)
            elif kind.endswith("option"):
                has_options = True
        if not isinstance(name, str):
            continue
        if has_options:
            usage.append("[OPTIONS]")
        found[name] = {
            "usage": " ".join(usage),
            "help": _first_line(help_text) or _first_line(ast.get_docstring(node)),
        }
    return dict(sorted(found.items()))


@functools.lru_cache(maxsize=256)
def _parse(source: str) -> ast.Module:
    """``ast.parse`` of SOURCE, shared by the scans of one contract.

    Each scan of a feature parses its modules again, two hundred times for a
    large feature. The trees are read, never changed. A SyntaxError is not
    kept and is raised again.
    """
    return ast.parse(source)


@functools.lru_cache(maxsize=512)
def _nodes(tree: ast.AST) -> tuple[ast.AST, ...]:
    """Every node of TREE, in the order ``ast.walk`` gives them.

    The trees are shared (:func:`_parse`) and never changed, and the scans
    of one contract walked each module a dozen times, most of a contract's
    time on a large feature.
    """
    return tuple(ast.walk(tree))


def _feature_sources(src_dir: Path):
    """The feature's own Python files, without its tests.

    A test that imports another feature to build a scenario (an account that
    owns an SPL) is not something the feature needs to run, and counting it
    made auth's released contract require spl_registry.
    """
    yield from _files_under(src_dir, ".py")


#: Folders of a feature that hold none of its code: its tests, bytecode and
#: npm packages. Walking into them was three quarters of a scan on a Docker
#: Desktop bind mount, where each directory listed costs.
_NOT_SOURCES = frozenset({"tests", "__pycache__", "node_modules"})


def _files_under(root: Path, suffix: str) -> list[Path]:
    """The files under ROOT ending in SUFFIX, sorted, outside _NOT_SOURCES."""
    found = []
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in _NOT_SOURCES]
        found += [Path(folder, f) for f in files if f.endswith(suffix)]
    return sorted(found)


# What a setting is called: the names os.getenv is searched for, and the
# app.config keys below.
_SETTING_NAME = re.compile(r"[A-Z][A-Z0-9_]+")

# How a feature names the app whose config it reads: app, current_app, and
# an attribute such as self.app or self._app.
_APP_NAMES = frozenset({"app", "current_app", "_app"})


def _is_app_config(node) -> bool:
    """Whether ``node`` is ``app.config``, ``current_app.config`` and the like."""
    if not (isinstance(node, ast.Attribute) and node.attr == "config"):
        return False
    owner = node.value
    if isinstance(owner, ast.Name):
        return owner.id in _APP_NAMES
    return isinstance(owner, ast.Attribute) and owner.attr in _APP_NAMES


def _spelled_string(node, constants: dict[str, str]) -> str | None:
    """A string the source spells out: a literal, or a module-level name
    bound to one."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return constants.get(node.id)
    return None


def _is_param_call(node) -> bool:
    """Whether ``node`` is ``param("feature", "KEY")``, the reader of the
    parameters a feature declares (splent_framework.params)."""
    if not isinstance(node, ast.Call) or len(node.args) < 2:
        return False
    func = node.func
    name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
    return name == "param"


def _config_keys(tree) -> tuple[set[str], set[str]]:
    """``(read, written)``: the app.config keys a module reads and sets.

    Read: ``.config.get("KEY")``, ``.config["KEY"]`` and
    ``param("feature", "KEY")``. Set: ``.config["KEY"] = ...``,
    ``.config.setdefault("KEY", ...)`` and the literal keys of
    ``.config.update(...)`` or ``.config.from_mapping(...)``.
    """
    constants = _module_string_constants(tree)
    read: set[str] = set()
    written: set[str] = set()
    for node in _nodes(tree):
        if _is_param_call(node):
            key = _spelled_string(node.args[1], constants)
            if key:
                read.add(key)
            continue
        if isinstance(node, ast.Subscript) and _is_app_config(node.value):
            key = _spelled_string(node.slice, constants)
            if key and isinstance(node.ctx, ast.Store):
                written.add(key)
            elif key and isinstance(node.ctx, ast.Load):
                read.add(key)
            continue
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and _is_app_config(node.func.value)
        ):
            continue
        method = node.func.attr
        if method in ("get", "setdefault"):
            key = _literal_first_arg(node, constants)
            if key:
                (read if method == "get" else written).add(key)
        elif method in ("update", "from_mapping"):
            for arg in node.args:
                if isinstance(arg, ast.Dict):
                    keys = (_spelled_string(k, constants) for k in arg.keys if k)
                    written.update(k for k in keys if k)
            written.update(kw.arg for kw in node.keywords if kw.arg)
    for scope in _scopes(tree):
        written |= _written_through_a_dict(scope, constants)
    named = _SETTING_NAME.fullmatch
    return {k for k in read if named(k)}, {k for k in written if named(k)}


def _scopes(tree):
    """The statements of the module, outside its functions, and the body of
    each function, where a local name means one thing."""
    defs = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    yield [node for node in tree.body if not isinstance(node, defs)]
    for node in _nodes(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node.body


def _dict_keys_by_name(scope, constants) -> dict[str, set[str]]:
    """The keys a scope spells out for each dict it builds in a local name:
    ``values = {"K": ...}``, ``dict(K=...)``, ``values["K"] = ...``,
    ``values.update({"K": ...})`` and ``values.setdefault("K", ...)``."""
    keys: dict[str, set[str]] = {}
    for node in (n for stmt in scope for n in ast.walk(stmt)):
        if isinstance(node, ast.Assign):
            literal: set[str] = set()
            if isinstance(node.value, ast.Dict):
                spelled = (_spelled_string(k, constants) for k in node.value.keys if k)
                literal = {k for k in spelled if k}
            elif (
                isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Name)
                and node.value.func.id == "dict"
            ):
                literal = {kw.arg for kw in node.value.keywords if kw.arg}
            for target in node.targets:
                if isinstance(target, ast.Name):
                    keys.setdefault(target.id, set()).update(literal)
        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.ctx, ast.Store)
            and isinstance(node.value, ast.Name)
        ):
            key = _spelled_string(node.slice, constants)
            if key:
                keys.setdefault(node.value.id, set()).add(key)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
        ):
            owner = node.func.value.id
            if node.func.attr == "setdefault":
                key = _literal_first_arg(node, constants)
                if key:
                    keys.setdefault(owner, set()).add(key)
            elif node.func.attr == "update":
                for arg in node.args:
                    if isinstance(arg, ast.Dict):
                        spelled = (_spelled_string(k, constants) for k in arg.keys if k)
                        keys.setdefault(owner, set()).update(k for k in spelled if k)
                keys.setdefault(owner, set()).update(
                    kw.arg for kw in node.keywords if kw.arg
                )
    return keys


def _sets_an_unspelled_key(body, constants) -> bool:
    """Whether some statement sets app.config under a key it does not spell
    out: ``app.config[key] = value`` or ``app.config.setdefault(key, value)``."""
    for node in (n for stmt in body for n in ast.walk(stmt)):
        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.ctx, ast.Store)
            and _is_app_config(node.value)
            and _spelled_string(node.slice, constants) is None
        ):
            return True
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "setdefault"
            and _is_app_config(node.func.value)
            and _literal_first_arg(node, constants) is None
        ):
            return True
    return False


def _written_through_a_dict(scope, constants) -> set[str]:
    """The app.config keys a scope sets through a dict it fills first.

    theme's inject_config puts ``values["SITE_NAME"]`` and the rest in a
    dict, then runs ``for key, value in values.items():
    app.config.setdefault(key, value)``, so no key is spelled out where the
    config is written, and every one of them looked read and never set,
    by theme and by any feature reading SITE_NAME. ``app.config.update(values)``
    is the same. The keys are taken from the dict.
    """
    sources: set[str] = set()
    for node in (n for stmt in scope for n in ast.walk(stmt)):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("update", "from_mapping")
            and _is_app_config(node.func.value)
        ):
            sources.update(a.id for a in node.args if isinstance(a, ast.Name))
            sources.update(
                kw.value.id
                for kw in node.keywords
                if kw.arg is None and isinstance(kw.value, ast.Name)
            )
        elif isinstance(node, ast.For) and _sets_an_unspelled_key(node.body, constants):
            # for key in values / values.keys() / values.items()
            loop = node.iter
            if (
                isinstance(loop, ast.Call)
                and isinstance(loop.func, ast.Attribute)
                and loop.func.attr in ("items", "keys")
            ):
                loop = loop.func.value
            if isinstance(loop, ast.Name):
                sources.add(loop.id)
    if not sources:
        return set()
    keys = _dict_keys_by_name(scope, constants)
    return {key for name in sources for key in keys.get(name, ())}


# The keys of the Flask extensions the framework sets up for every app:
# Flask-WTF, Flask-SQLAlchemy and Flask-Babel by the namespace each owns,
# and Flask-Session by name. None of them lists its keys the way
# Flask.default_config does. A feature reading WTF_CSRF_TIME_LIMIT asks how
# the app is configured, as with SECRET_KEY, and offers no setting.
_EXTENSION_KEY_PREFIXES = ("WTF_", "SQLALCHEMY_", "BABEL_")
_EXTENSION_KEYS = frozenset(
    {
        "SESSION_TYPE",
        "SESSION_PERMANENT",
        "SESSION_USE_SIGNER",
        "SESSION_KEY_PREFIX",
        "SESSION_ID_LENGTH",
        "SESSION_SERIALIZATION_FORMAT",
        "SESSION_CLEANUP_N_REQUESTS",
        "SESSION_REDIS",
        "SESSION_MEMCACHED",
        "SESSION_CACHELIB",
        "SESSION_FILE_DIR",
        "SESSION_FILE_THRESHOLD",
        "SESSION_FILE_MODE",
        "SESSION_MONGODB",
        "SESSION_MONGODB_DB",
        "SESSION_MONGODB_COLLECT",
        "SESSION_SQLALCHEMY",
        "SESSION_SQLALCHEMY_TABLE",
        "SESSION_SQLALCHEMY_SEQUENCE",
        "SESSION_SQLALCHEMY_SCHEMA",
        "SESSION_SQLALCHEMY_BIND_KEY",
        "SESSION_DYNAMODB",
        "SESSION_DYNAMODB_TABLE",
    }
)


def _is_extension_key(key: str) -> bool:
    return key in _EXTENSION_KEYS or key.startswith(_EXTENSION_KEY_PREFIXES)


@functools.lru_cache(maxsize=1)
def _framework_config_keys() -> frozenset[str]:
    """The keys Flask and the framework's default config set for every app.

    A feature reading SECRET_KEY or TESTING asks about the app it runs in;
    those are not settings it offers. Read from the framework's own
    default_config.py, so the list follows the installed framework. The
    keys of the extensions it sets up are :func:`_is_extension_key`.
    """
    keys: set[str] = set()
    try:
        from flask import Flask

        keys.update(Flask.default_config)
    except ImportError:
        pass
    try:
        from splent_framework.configuration import default_config

        tree = ast.parse(Path(default_config.__file__).read_text(encoding="utf-8"))
    except (ImportError, OSError, SyntaxError):
        tree = None
    if tree is not None:
        for node in _nodes(tree):
            targets = []
            if isinstance(node, ast.Assign):
                targets = node.targets
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
                targets = [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    keys.add(target.id)
                elif isinstance(target, ast.Attribute):
                    keys.add(target.attr)
                elif isinstance(target, ast.Subscript):
                    keys.add(_spelled_string(target.slice, {}) or "")
    return frozenset(k for k in keys if _SETTING_NAME.fullmatch(k))


@functools.lru_cache(maxsize=4096)
def _config_keys_of_source(text: str) -> tuple[frozenset[str], frozenset[str]]:
    """``(read, written)`` app.config keys of one module, memoised by its
    text: the cached releases of a feature share most modules."""
    # Most modules never touch the config, and parsing is the cost.
    if ".config" not in text and "param(" not in text:
        return frozenset(), frozenset()
    try:
        read, written = _config_keys(_parse(text))
    except SyntaxError:
        return frozenset(), frozenset()
    return frozenset(read), frozenset(written)


def _config_keys_of(py_files) -> tuple[set[str], set[str]]:
    """``(read, written)`` app.config keys over some Python files."""
    read: set[str] = set()
    written: set[str] = set()
    for py_file in py_files:
        try:
            text = py_file.read_text()
        except (OSError, UnicodeDecodeError):
            continue
        module_read, module_written = _config_keys_of_source(text)
        read |= module_read
        written |= module_written
    return read, written


def config_reads(
    src_dir: Path, others: dict[str, frozenset[str]] | None = None
) -> set[str]:
    """The settings a feature reads from app.config and sets nowhere itself.

    Such a key is a parameter of the feature as much as an ``os.getenv``
    is (AUTH_LANDING_ENDPOINT in auth), but it was invisible: the contract
    only listed environment reads. A key the feature sets is left out (its
    config.py reads it from the environment, which the os.getenv scan
    already finds, or computes it), and so are the keys of Flask and the
    framework and of the extensions it sets up, and, with ``others`` (key →
    the features that set it, see :func:`build_config_map`), a key another
    feature sets: SITE_NAME is theme's, whoever reads it.

    These are not environment variables, and the contract lists them apart,
    in ``requires.config_keys``: most are read with a default
    (``.get("KEY", default)``), and a list or a table, which no environment
    variable holds, can only come from a product's config.py.
    """
    read, written = _config_keys_of(_feature_sources(src_dir))
    read |= _template_param_reads(src_dir)
    own_short = short_name(src_dir.name)
    taken = {key for key, shorts in (others or {}).items() if shorts - {own_short}}
    left = read - written - taken - _framework_config_keys()
    return {key for key in left if not _is_extension_key(key)}


# {{ param('media', 'MEDIA_PUBLIC_GALLERY') }} in a template.
_TEMPLATE_PARAM = re.compile(
    r"""\bparam\(\s*['"][\w.]+['"]\s*,\s*['"]([A-Z][A-Z0-9_]+)['"]"""
)


def _template_param_reads(src_dir: Path) -> set[str]:
    """The parameters the feature's templates read with param()."""
    keys: set[str] = set()
    for path in _files_under(src_dir, ".html"):
        try:
            text = path.read_text(errors="replace")
        except OSError:
            continue
        if "param(" in text:
            keys.update(_TEMPLATE_PARAM.findall(text))
    return keys


#: Parsed pyproject.toml files by path, with the mtime and size they were
#: read at. The workspace maps read the pyproject of every feature in reach,
#: several hundred with the cache's releases, once per map.
_PYPROJECTS: dict[str, tuple[int, int, dict]] = {}


def _pyproject_data(path: Path) -> dict:
    """The parsed pyproject at PATH, read again only once it changed; an
    empty table when it cannot be read. Callers must not change it."""
    try:
        st = path.stat()
        cached = _PYPROJECTS.get(str(path))
        if cached and cached[:2] == (st.st_mtime_ns, st.st_size):
            return cached[2]
        data = tomllib.loads(path.read_text())
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return {}
    _PYPROJECTS[str(path)] = (st.st_mtime_ns, st.st_size, data)
    return data


def declared_param_keys(feature_root: Path) -> set[str]:
    """The keys the feature declares in [tool.splent.config_schema]. The
    framework sets them on its behalf, so it reads them as its own."""
    data = _pyproject_data(Path(feature_root) / "pyproject.toml")
    schema = data.get("tool", {}).get("splent", {}).get("config_schema", {})
    return set(schema) if isinstance(schema, dict) else set()


def default_config_map() -> dict[str, frozenset[str]]:
    """:func:`build_config_map` over the workspace in reach, built once per
    process, or empty without one."""
    return _default_map(build_config_map)


def build_config_map(
    workspace: str, facts: list[dict] | None = None
) -> dict[str, frozenset[str]]:
    """Map app.config key → the feature shorts that set it.

    Read from each feature's config.py and __init__.py, where a feature
    configures the app (inject_config, init_feature), and from the
    parameters it declares, which the framework sets on its behalf.
    """
    owners: dict[str, set[str]] = {}
    for feature in _facts_or_scan(workspace, facts):
        for key in [*feature["params"], *feature["config"]]:
            owners.setdefault(key, set()).add(feature["short"])
    return {key: frozenset(shorts) for key, shorts in owners.items()}


def _scan_dependencies(
    src_dir: Path, own_feature_name: str
) -> tuple[list[str], list[str]]:
    required_features: set[str] = set()
    env_vars: set[str] = set()

    for py_file in _feature_sources(src_dir):
        text = py_file.read_text()
        # Comments and docstrings are not code: a usage example in a
        # docstring became a hard dependency that product:validate and
        # feature:install then demanded.
        code = _strip_docstrings_and_comments(text)

        try:
            tree = _parse(text)
        except SyntaxError:
            tree = None
        if tree is not None:
            # An import inside a try that carries on without the module, or
            # under an if that asks whether the product has the feature, is an
            # optional dependency (_extract_guarded_imports), not a hard one.
            guarded = _guarded_ranges(tree, _IMPORT_TOLERANT_HANDLERS)
            present = _presence_guards(tree, _module_string_constants(tree))
            imported: list[str] = []
            for node in _nodes(tree):
                if not isinstance(node, (ast.Import, ast.ImportFrom)):
                    continue
                if _in_ranges(node.lineno, guarded):
                    continue
                imported.extend(
                    name
                    for name in _imported_names(node)
                    if not any(
                        _in_ranges(node.lineno, present.get(short, ()))
                        for short in re.findall(r"splent_feature_(\w+)", name)
                    )
                )
        else:
            # Unparseable file: the line scan, on the code alone.
            imported = [
                line
                for line in code.splitlines()
                if line.lstrip().startswith(("import ", "from "))
            ]
        for item in imported:
            for short in re.findall(r"splent_feature_(\w+)", item):
                if f"splent_feature_{short}" != own_feature_name:
                    required_features.add(short)

        for var in re.findall(
            r"""os\.(?:getenv|environ\.get)\s*\(\s*['"]([A-Z][A-Z0-9_]+)['"]""",
            code,
        ):
            env_vars.add(var)
        for var in re.findall(
            r"""os\.environ\s*\[\s*['"]([A-Z][A-Z0-9_]+)['"]""", code
        ):
            env_vars.add(var)

    return sorted(required_features), sorted(env_vars)


def _imported_names(node) -> list[str]:
    """The dotted names an import statement mentions."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    return [node.module or "", *(alias.name for alias in node.names)]


def _extract_guarded_imports(src_dir: Path, own_feature_name: str) -> set[str]:
    """Other features an import statement names only inside a tolerant try.

    ``try: from splent_io.splent_feature_x import y`` with a handler that
    catches ``ImportError`` (``ModuleNotFoundError``, ``Exception``, a bare
    ``except``) and carries on is the static spelling of the optional
    import :func:`_extract_dynamic_imports` reads, and so is the statement
    under an ``if`` that asks whether the product has x
    (:func:`_presence_guards`). The same statement outside both fails
    without the feature, so it stays a hard requirement there
    (:func:`_scan_dependencies`).
    """
    found: set[str] = set()
    for _, tree in _parsed_sources(src_dir):
        guarded = _guarded_ranges(tree, _IMPORT_TOLERANT_HANDLERS)
        present = _presence_guards(tree, _module_string_constants(tree))
        for node in _nodes(tree):
            if not isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            for item in _imported_names(node):
                for short in re.findall(r"splent_feature_(\w+)", item):
                    if f"splent_feature_{short}" == own_feature_name:
                        continue
                    if _in_ranges(node.lineno, guarded) or _in_ranges(
                        node.lineno, present.get(short, ())
                    ):
                        found.add(short)
    return found


def _extract_service_proxies(src_dir: Path) -> tuple[set[str], set[str]]:
    """Service class names looked up via ``service_proxy("XService")``,
    split into ``(hard, soft)`` dependencies.

    Cross-feature usage in SPLENT goes through the service locator, not
    imports (e.g. recaptcha calling ``service_proxy("SettingsService")``),
    so import scanning alone misses real feature dependencies.

    A usage wrapped in ``try:`` is the codebase idiom for a SOFT dependency
    (the feature tolerates the service being absent, e.g. public showing
    events only when installed): those become requires.features_optional.
    Only a try whose handler catches what an absent service raises, and does
    not end by raising again, counts.
    The lazy proxy raises KeyError when it is used and the service is not
    registered, so a bare ``except``, ``Exception``, ``BaseException``,
    ``LookupError`` or ``KeyError`` tolerates it; ``except ValueError`` or a
    try with only ``finally`` does not. Bare usages are hard requirements.

    For proxies bound to a name (``svc = service_proxy("X")``) hardness is
    decided by where the name is used, since creating the lazy proxy is
    always safe. Comparing the name with None (``svc is not None``) is not a
    use either: identity never resolves the proxy. Truthiness does
    (``if svc:`` looks the service up), so it still counts.
    """
    names: set[str] = set()
    soft: set[str] = set()
    for py_file in _feature_sources(src_dir):
        text = py_file.read_text()
        try:
            tree = _parse(text)
        except SyntaxError:
            # Unparseable file: fall back to the conservative regex (all
            # calls count) rather than silently dropping dependencies.
            names.update(
                re.findall(
                    r"""service_proxy\s*\(\s*['"](\w+)['"]""",
                    _strip_docstrings_and_comments(text),
                )
            )
            continue

        guarded_ranges = _guarded_ranges(tree, _TOLERANT_HANDLERS)

        # `svc is None` and `svc is not None` compare identities and never
        # resolve the proxy, so the name there is not a use of the service.
        none_checks: set[int] = set()
        for node in _nodes(tree):
            if isinstance(node, ast.Compare) and all(
                isinstance(op, (ast.Is, ast.IsNot)) for op in node.ops
            ):
                operands = [node.left, *node.comparators]
                if any(
                    isinstance(o, ast.Constant) and o.value is None for o in operands
                ):
                    none_checks.update(
                        id(o) for o in operands if isinstance(o, ast.Name)
                    )

        def _guarded(line: int) -> bool:
            return any(a <= line <= b for a, b in guarded_ranges)

        def _is_proxy_call(node) -> bool:
            return (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "service_proxy"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            )

        # Proxies bound to a name (`events_service = service_proxy("X")`):
        # creating the lazy proxy is always safe, so hardness is decided by
        # where the NAME is used, not where it is assigned.
        assigned: dict[str, str] = {}  # var name -> service name
        assigned_calls: set[ast.Call] = set()
        for node in _nodes(tree):
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and _is_proxy_call(node.value)
            ):
                assigned[node.targets[0].id] = node.value.args[0].value
                assigned_calls.add(node.value)

        for node in _nodes(tree):
            if _is_proxy_call(node) and node not in assigned_calls:
                target = names if not _guarded(node.lineno) else soft
                target.add(node.args[0].value)
            elif (
                isinstance(node, ast.Name)
                and isinstance(node.ctx, ast.Load)
                and node.id in assigned
                and id(node) not in none_checks
            ):
                target = names if not _guarded(node.lineno) else soft
                target.add(assigned[node.id])
    return names, soft - names


# What a missing service raises when its lazy proxy is used (the locator's
# KeyError), and the handlers that catch it.
_TOLERANT_HANDLERS = frozenset(
    {"Exception", "BaseException", "LookupError", "KeyError"}
)
# What importing the module of a feature that is not installed raises, and
# the handlers that catch it.
_IMPORT_TOLERANT_HANDLERS = frozenset(
    {"Exception", "BaseException", "ImportError", "ModuleNotFoundError"}
)
_TRY_NODES = (ast.Try, ast.TryStar)


def _tolerates_missing_service(handler) -> bool:
    """Whether an ``except`` clause catches the error of an absent service."""
    return _handler_tolerates(handler, _TOLERANT_HANDLERS)


def _leaves_without_raising(body) -> bool:
    """Whether a handler body has a way out other than raising.

    A body that ends by raising (``raise``, ``raise e`` or ``raise
    Other(...) from e``) lets the error through, unless something before
    that raise returns, breaks or continues first, as profile does when the
    module missing is the one it asked for. Nested functions do not count:
    their return leaves the function, not the handler. Neither does a
    ``break`` or ``continue`` in the body of a loop inside the handler: it
    leaves that loop and the handler still reaches its raise. A ``return``
    there does leave, and so does a ``break`` in the loop's ``else``, which
    belongs to the loop around the handler.
    """
    if not body or not isinstance(body[-1], ast.Raise):
        return True
    # (node, inside the body of a loop the handler holds)
    pending = [(node, False) for node in body[:-1]]
    while pending:
        node, in_loop = pending.pop()
        if isinstance(node, ast.Return):
            return True
        if isinstance(node, (ast.Break, ast.Continue)):
            if not in_loop:
                return True
            continue
        if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
        ):
            continue
        if isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
            pending.extend((child, True) for child in node.body)
            pending.extend((child, in_loop) for child in node.orelse)
            continue
        pending.extend((child, in_loop) for child in ast.iter_child_nodes(node))
    return False


def _handler_tolerates(handler, caught_names: frozenset) -> bool:
    """Whether an ``except`` clause catches one of ``caught_names`` and has a
    way to carry on without raising again."""
    if not _leaves_without_raising(handler.body):
        return False
    if handler.type is None:
        return True
    caught = (
        handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    )
    for node in caught:
        name = (
            node.id
            if isinstance(node, ast.Name)
            else node.attr
            if isinstance(node, ast.Attribute)
            else None
        )
        if name in caught_names:
            return True
    return False


def _guarded_ranges(tree, caught_names: frozenset) -> list[tuple[int, int]]:
    """Line ranges of every ``try`` body one of whose handlers tolerates
    ``caught_names``."""
    ranges: list[tuple[int, int]] = []
    for node in _nodes(tree):
        if isinstance(node, _TRY_NODES) and any(
            _handler_tolerates(h, caught_names) for h in node.handlers
        ):
            for child in node.body:
                ranges.append((child.lineno, child.end_lineno or child.lineno))
    return ranges


def _in_ranges(line: int, ranges: list[tuple[int, int]]) -> bool:
    return any(a <= line <= b for a, b in ranges)


def _parsed_sources(src_dir: Path):
    """``(path, tree)`` for every source of the feature that parses."""
    for py_file in _feature_sources(src_dir):
        try:
            yield py_file, _parse(py_file.read_text())
        except (SyntaxError, OSError, UnicodeDecodeError):
            continue


def _literal_first_arg(node, constants: dict[str, str] | None = None) -> str | None:
    """The first argument of a call when it is a string the source spells
    out: a literal, or a module-level name bound to one."""
    if not node.args:
        return None
    arg = node.args[0]
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return arg.value
    if constants and isinstance(arg, ast.Name):
        return constants.get(arg.id)
    return None


def _module_string_constants(tree) -> dict[str, str]:
    """Module-level names bound to a string (``_FORMS = "a.b.c"``)."""
    found: dict[str, str] = {}
    for node in tree.body:
        target = value = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign):
            target, value = node.target, node.value
        if (
            isinstance(target, ast.Name)
            and isinstance(value, ast.Constant)
            and isinstance(value.value, str)
        ):
            found[target.id] = value.value
    return found


#: Where a module name has a part only known at run time.
_UNKNOWN = "\0"


def _spelled_module(node, names: dict[str, str]) -> str | None:
    """The module name NODE spells, with :data:`_UNKNOWN` for each part only
    known at run time, or None when it spells nothing.

    A literal, a name NAMES binds to one, an f-string and a ``+`` of those:
    ``f"splent_io.splent_feature_x.{module}"`` names x whatever module is,
    and ``f"splent_io.{_X}"`` names what the constant _X spells.
    """
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.Name):
        return names.get(node.id)
    if isinstance(node, ast.JoinedStr):
        parts = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
                continue
            spelled = None
            if (
                isinstance(value, ast.FormattedValue)
                and value.conversion == -1
                and value.format_spec is None
            ):
                spelled = _spelled_module(value.value, names)
            parts.append(_UNKNOWN if spelled is None else spelled)
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _spelled_module(node.left, names)
        right = _spelled_module(node.right, names)
        if left is None and right is None:
            return None
        return (left or _UNKNOWN) + (right or _UNKNOWN)
    return None


def _named_features(module: str, own_feature_name: str) -> set[str]:
    """The other features MODULE names: the short name of each dotted
    segment ``splent_feature_<x>`` it spells out whole. A segment with a
    part only known at run time (``splent_feature_{name}``) names none."""
    found = set()
    for segment in module.split("."):
        short = short_name(segment)
        if (
            short != segment
            and segment != own_feature_name
            and re.fullmatch(r"\w+", short)
        ):
            found.add(short)
    return found


def _local_strings(function, names: dict[str, str]) -> dict[str, str]:
    """The names FUNCTION binds to a module name it spells, as
    :func:`_spelled_module` reads it, in its own body (not in the functions
    it defines)."""
    found: dict[str, str] = {}
    pending = list(function.body)
    while pending:
        node = pending.pop(0)
        if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
        ):
            continue
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            spelled = _spelled_module(node.value, {**names, **found})
            if spelled is not None:
                found[node.targets[0].id] = spelled
        pending.extend(ast.iter_child_nodes(node))
    return found


#: The framework's lookups of a module whose feature the product may not have
#: (splent_framework.optional): what they name is always an optional feature.
_OPTIONAL_LOOKUPS = ("optional_module", "optional_attr")


def _import_module_calls(tree, constants: dict[str, str]):
    """``(call, names)`` for every ``importlib.import_module`` call of TREE,
    and every call of the framework's ``optional_module``/``optional_attr``,
    NAMES being what its module may be spelled through: the module's string
    constants, and the names the function around the call binds."""

    def visit(node, names):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                yield from visit(child, {**names, **_local_strings(child, names)})
                continue
            if isinstance(child, ast.Call) and (
                _call_name(child) in ("import_module", "importlib.import_module")
                or _call_name(child).rsplit(".", 1)[-1] in _OPTIONAL_LOOKUPS
            ):
                yield child, names
            yield from visit(child, names)

    yield from visit(tree, constants)


def _present_when(test, constants: dict[str, str]) -> tuple[set[str], set[str]]:
    """The features an ``if`` test says the product has, as ``(when true,
    when false)`` short names.

    ``"splent_feature_x" in current_app.extensions``, or a membership test
    with any other container (the framework's registry of the features it
    loaded), asks for x by its package name, spelled out or through a
    constant. ``not in`` and ``not`` turn it over, ``and`` holds both sides
    when true and ``or`` both sides when false.
    """
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        when_true, when_false = _present_when(test.operand, constants)
        return when_false, when_true
    if isinstance(test, ast.BoolOp):
        sides = [_present_when(value, constants) for value in test.values]
        if isinstance(test.op, ast.And):
            return set().union(*(side[0] for side in sides)), set()
        return set(), set().union(*(side[1] for side in sides))
    if (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and isinstance(test.ops[0], (ast.In, ast.NotIn))
    ):
        spelled = _spelled_module(test.left, constants)
        named = _named_features(spelled, "") if spelled else set()
        return (set(), named) if isinstance(test.ops[0], ast.NotIn) else (named, set())
    return set(), set()


def _presence_guards(
    tree, constants: dict[str, str]
) -> dict[str, list[tuple[int, int]]]:
    """Line ranges of the code that runs only when the product has a
    feature, by its short name: the body of an ``if`` whose test asks for
    the feature by name (:func:`_present_when`), or its ``else`` when the
    test asks for its absence.

    ``importlib.util.find_spec`` is not such a test. It says whether the
    package is installed, and an installed feature is not one the product
    loads.
    """
    ranges: dict[str, list[tuple[int, int]]] = {}
    for node in _nodes(tree):
        if not isinstance(node, ast.If):
            continue
        when_true, when_false = _present_when(node.test, constants)
        for shorts, body in ((when_true, node.body), (when_false, node.orelse)):
            if not body:
                continue
            span = (body[0].lineno, body[-1].end_lineno or body[-1].lineno)
            for short in shorts:
                ranges.setdefault(short, []).append(span)
    return ranges


def _extract_dynamic_imports(
    src_dir: Path, own_feature_name: str
) -> tuple[set[str], set[str]]:
    """Other features imported by name with ``importlib.import_module``, or
    looked up with the framework's ``optional_module``/``optional_attr``
    (always soft), split into ``(hard, soft)`` short names.

    A feature that wants another one only when the product has it imports
    it by name inside a ``try`` whose handler catches ``ImportError`` (or
    ``ModuleNotFoundError``, ``Exception``, a bare ``except``) and carries
    on, or under an ``if`` that asks whether the product has it
    (:func:`_presence_guards`): that is an optional dependency. The same
    call outside both fails when the feature is missing, as an import
    statement does, so it is a hard one.

    The module may be a literal, a constant of the module or of the function
    around the call, or a name built from them at run time, as long as the
    feature's own segment is spelled out (:func:`_spelled_module`). A module
    whose feature is only known at run time names none: such a dependency
    belongs in ``requires.features_manual``.
    """
    hard: set[str] = set()
    soft: set[str] = set()
    for _, tree in _parsed_sources(src_dir):
        constants = _module_string_constants(tree)
        ranges = _guarded_ranges(tree, _IMPORT_TOLERANT_HANDLERS)
        present = _presence_guards(tree, constants)
        for node, names in _import_module_calls(tree, constants):
            module = _spelled_module(node.args[0], names) if node.args else None
            if not module:
                continue
            looked_up = _call_name(node).rsplit(".", 1)[-1] in _OPTIONAL_LOOKUPS
            for short in _named_features(module, own_feature_name):
                optional = (
                    looked_up
                    or _in_ranges(node.lineno, ranges)
                    or _in_ranges(node.lineno, present.get(short, ()))
                )
                (soft if optional else hard).add(short)
    return hard, soft - hard


def _extract_calls_named(src_dir: Path, function: str) -> set[str]:
    """The literal first argument of every call to ``function`` (by its
    last dotted name) in the feature's sources, decorators included."""
    found: set[str] = set()
    for _, tree in _parsed_sources(src_dir):
        for node in _nodes(tree):
            if (
                isinstance(node, ast.Call)
                and _call_name(node).rsplit(".", 1)[-1] == function
            ):
                value = _literal_first_arg(node)
                if value:
                    found.add(value)
    return found


# The product's own layout opens the layout.* slots (its base template), so
# filling one says nothing about another feature.
_PRODUCT_SLOT_PREFIX = "layout."


def build_service_map(
    workspace: str, facts: list[dict] | None = None
) -> dict[str, str]:
    """Map service class name → feature short, from every feature in reach.

    The classes each feature registers in its __init__.py (what
    service_proxy can actually resolve), and the contract's
    provides.services for features without sources. Ambiguous names
    (provided by two different features) are dropped, inference must never
    guess.
    """
    mapping: dict[str, str] = {}
    ambiguous: set[str] = set()
    for feature in _facts_or_scan(workspace, facts):
        for svc in feature["services"]:
            if svc in mapping and mapping[svc] != feature["short"]:
                ambiguous.add(svc)
            else:
                mapping[svc] = feature["short"]
    return {k: v for k, v in mapping.items() if k not in ambiguous}


def _feature_dirs_in_reach(workspace: str) -> list[Path]:
    """Every feature in reach: the editable copies at the workspace root
    and the release snapshots in ``.splent_cache``."""
    from splent_cli.utils.workspace_entities import editable_features

    ws = Path(workspace)
    editable = [f.path for f in editable_features(ws)]
    # The cache holds features only, whatever they are called.
    cached = [d for d in ws.glob(".splent_cache/features/*/*") if d.is_dir()]
    return [*editable, *cached]


def _feature_facts(feature_dir: Path) -> dict:
    """What the workspace maps read from one feature, as plain lists: the
    slots its templates and code open, the config keys it sets and the
    parameters it declares, the services it registers, the signals it
    defines and the tables its models declare."""
    from splent_cli.utils.workspace_entities import entity_at

    # The feature's name is its package's, whatever its folder is called.
    found = entity_at(feature_dir).feature
    dir_name = found.name if found else unpinned(feature_dir.name)
    short = short_name(dir_name)
    data = _pyproject_data(feature_dir / "pyproject.toml")
    contract = data.get("tool", {}).get("splent", {}).get("contract", {})
    provides = contract.get("provides", {}) if isinstance(contract, dict) else {}
    if not isinstance(provides, dict):
        provides = {}
    packages = sorted(p for p in feature_dir.glob(f"src/*/{dir_name}") if p.is_dir())
    package = packages[0] if packages else None

    services = []
    for package in packages:
        init_path = package / "__init__.py"
        services += _extract_registered_services(init_path)
        services += _extract_registered_providers(init_path)
    services += provides.get("services", None) or []

    signals = list(provides.get("signals", None) or [])
    slots: list[str] = []
    config: list[str] = []
    if package is not None:
        signals += _extract_signals(package / "signals.py")[0]
        slots = [
            slot
            for slot in _extract_template_hook_slots(package)
            if not slot.startswith(_PRODUCT_SLOT_PREFIX)
        ]
        files = (package / "config.py", package / "__init__.py")
        config = sorted(_config_keys_of(f for f in files if f.is_file())[1])

    tables = []
    for models_path in sorted(feature_dir.glob("src/*/*/models.py")):
        owner = short_name(models_path.parent.name)
        tables += [[owner, table] for table in sorted(_model_tables(models_path))]

    return {
        "short": short,
        "services": [s for s in services if isinstance(s, str)],
        "signals": [s for s in signals if isinstance(s, str)],
        "slots": slots,
        "config": config,
        "params": sorted(declared_param_keys(feature_dir)),
        "tables": tables,
    }


def _is_snapshot(feature_dir: Path) -> bool:
    """Whether FEATURE_DIR is a release snapshot, ``name@version`` under
    ``.splent_cache/features``: a tag checked out, never edited."""
    return "@" in feature_dir.name and feature_dir.parent.parent.name == "features"


#: Where the facts of the release snapshots are kept between runs, under
#: the workspace's .splent_cache.
_SNAPSHOT_FACTS_FILE = "contract_scans.json"


@functools.cache
def _scanner_stamp() -> str:
    """A digest of this module: facts kept by another scanner are read again."""
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:16]


def _snapshot_facts(workspace: str, snapshots: list[Path]) -> dict[Path, dict]:
    """:func:`_feature_facts` of the release snapshots, read from disk.

    Scanning the hundreds of snapshots a workspace gathers was most of a
    contract, and a snapshot is a release that does not change. So what was
    found in each is kept in ``.splent_cache`` with the size and time of its
    pyproject.toml, and only a snapshot that is new, or was checked out
    again, is scanned. The file is rewritten in one go, and a workspace it
    cannot be written to scans every time.
    """
    path = cache_dir(workspace, _SNAPSHOT_FACTS_FILE)
    kept: dict = {}
    try:
        data = json.loads(path.read_text())
        if isinstance(data, dict) and data.get("scanner") == _scanner_stamp():
            kept = data.get("snapshots") or {}
    except (OSError, ValueError):
        pass

    stamps: dict[Path, list[int] | None] = {}
    for feature_dir in snapshots:
        try:
            st = (feature_dir / "pyproject.toml").stat()
            stamps[feature_dir] = [st.st_mtime_ns, st.st_size]
        except OSError:
            stamps[feature_dir] = None

    def is_kept(feature_dir: Path) -> bool:
        entry = kept.get(str(feature_dir.relative_to(workspace)))
        stamp = stamps[feature_dir]
        return (
            isinstance(entry, dict)
            and stamp is not None
            and entry.get("pyproject") == stamp
        )

    scanned = _scan_all([d for d in snapshots if not is_kept(d)])
    found: dict[Path, dict] = {}
    entries: dict[str, dict] = {}
    for feature_dir in snapshots:
        key = str(feature_dir.relative_to(workspace))
        if feature_dir in scanned:
            found[feature_dir] = scanned[feature_dir]
            if stamps[feature_dir] is not None:
                entries[key] = {
                    "pyproject": stamps[feature_dir],
                    "facts": scanned[feature_dir],
                }
        else:
            entries[key] = kept[key]
            found[feature_dir] = kept[key]["facts"]

    if entries != kept:
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        try:
            tmp.write_text(
                json.dumps({"scanner": _scanner_stamp(), "snapshots": entries})
            )
            os.replace(tmp, path)
        except OSError:
            tmp.unlink(missing_ok=True)
    return found


def _facts_or_scan(workspace: str, facts: list[dict] | None) -> list[dict]:
    return facts if facts is not None else _workspace_facts(workspace)


#: Below this many features to scan, starting processes costs more than it saves.
_SCAN_IN_PROCESSES_FROM = 32


def _scan_all(feature_dirs: list[Path]) -> dict[Path, dict]:
    """:func:`_feature_facts` of each of FEATURE_DIRS.

    Many at once, a workspace's snapshots the first time or after a new
    scanner, are scanned in as many processes as there are processors:
    fifteen seconds in one. Only from a process with one thread, which a
    fork copies safely.
    """
    if (
        len(feature_dirs) < _SCAN_IN_PROCESSES_FROM
        or threading.active_count() > 1
        or "fork" not in multiprocessing.get_all_start_methods()
    ):
        return {d: _feature_facts(d) for d in feature_dirs}
    context = multiprocessing.get_context("fork")
    try:
        with ProcessPoolExecutor(mp_context=context) as pool:
            return dict(
                zip(feature_dirs, pool.map(_feature_facts, feature_dirs, chunksize=8))
            )
    except (OSError, BrokenProcessPool):
        return {d: _feature_facts(d) for d in feature_dirs}


def _workspace_facts(workspace: str) -> list[dict]:
    """:func:`_feature_facts` of every feature in reach, the editable copies
    scanned now and the snapshots read from :func:`_snapshot_facts`."""
    dirs = _feature_dirs_in_reach(workspace)
    kept = _snapshot_facts(workspace, [d for d in dirs if _is_snapshot(d)])
    return [kept[d] if d in kept else _feature_facts(d) for d in dirs]


def build_signal_map(workspace: str, facts: list[dict] | None = None) -> dict[str, str]:
    """Map signal name → the feature short that defines it.

    Read from ``define_signal`` calls in each feature's ``signals.py`` and
    from ``provides.signals`` in its contract. A signal two features define
    is dropped rather than guessed.
    """
    owners: dict[str, set[str]] = {}
    for feature in _facts_or_scan(workspace, facts):
        for name in feature["signals"]:
            owners.setdefault(name, set()).add(feature["short"])
    return {name: next(iter(s)) for name, s in owners.items() if len(s) == 1}


def build_slot_map(workspace: str, facts: list[dict] | None = None) -> dict[str, str]:
    """Map template hook slot → the feature short whose templates open it.

    A slot several features open belongs to the one its first segment names
    (``auth.login.providers`` is auth's, whoever else opens it too), and is
    dropped when none does. The product's own ``layout.*`` slots are left
    out: its base template opens them.
    """
    owners: dict[str, set[str]] = {}
    for feature in _facts_or_scan(workspace, facts):
        for slot in feature["slots"]:
            owners.setdefault(slot, set()).add(feature["short"])
    mapping: dict[str, str] = {}
    for slot, shorts in owners.items():
        if len(shorts) == 1:
            mapping[slot] = next(iter(shorts))
        elif slot.split(".", 1)[0] in shorts:
            mapping[slot] = slot.split(".", 1)[0]
    return mapping


def build_blueprint_map(
    workspace: str, facts: list[dict] | None = None
) -> dict[str, str]:
    """Map blueprint name → the feature short that registers it.

    create_blueprint names a feature's blueprint after the feature, so the
    endpoint ``x.y`` is feature x's when x is in reach. Any other
    blueprint (the product's, Flask's static) names no feature.
    """
    return {f["short"]: f["short"] for f in _facts_or_scan(workspace, facts)}


def _model_tables(models_path: Path) -> set[str]:
    """Tables a models.py declares, by the SQLAlchemy naming convention."""
    try:
        text = models_path.read_text()
    except OSError:
        return set()
    return {
        re.sub(r"(?<!^)(?=[A-Z])", "_", cls).lower()
        for cls in re.findall(r"""class\s+(\w+)\s*\([^)]*db\.Model[^)]*\)""", text)
    }


def build_table_map(workspace: str, facts: list[dict] | None = None) -> dict[str, str]:
    """Map table name → feature short, for every feature in reach.

    A table two features claim is dropped rather than guessed.
    """
    mapping: dict[str, str] = {}
    ambiguous: set[str] = set()
    for feature in _facts_or_scan(workspace, facts):
        for short, table in feature["tables"]:
            if table in mapping and mapping[table] != short:
                ambiguous.add(table)
            mapping[table] = short
    return {k: v for k, v in mapping.items() if k not in ambiguous}


def _workspace_in_reach() -> str | None:
    """The workspace, found without a word.

    context.workspace() prints "Workspace not found" before it exits, and
    a contract inferred with no workspace in reach (a unit test, a feature
    checked out on its own) printed it for every map it could not build.
    Without a workspace the scan maps no names and infers less, which is
    not an error.
    """
    workspace = context.workspace_in_reach()
    return str(workspace) if workspace is not None else None


def _default_table_map() -> dict[str, str]:
    return _default_map(build_table_map)


def _default_service_map() -> dict[str, str]:
    # Without a workspace, inference degrades to imports only.
    return _default_map(build_service_map)


#: The workspace maps already built in this process, by builder and
#: workspace, and the facts of the features in reach they are built from.
#: Each one reads the sources and templates of every feature in reach, and a
#: command that infers many contracts would build it once per feature: the
#: stale-contract refresh of feature:xray, product:diagram and check:product
#: updates every stale editable feature, and feature:refine the features it
#: touches.
_MAPS: dict[tuple[object, str], object] = {}


def _default_map(builder) -> dict:
    """``builder`` over the workspace, built once per process and workspace,
    or empty when there is none in reach (:func:`_workspace_in_reach`)."""
    workspace = _workspace_in_reach()
    if workspace is None:
        return {}
    key = (builder, workspace)
    if key not in _MAPS:
        facts_key = (_workspace_facts, workspace)
        if facts_key not in _MAPS:
            _MAPS[facts_key] = _workspace_facts(workspace)
        _MAPS[key] = builder(workspace, _MAPS[facts_key])
    return _MAPS[key]


def clear_default_maps() -> None:
    """Forget the memoised workspace maps, for a process that changes
    the features in reach after inferring a contract."""
    _MAPS.clear()


def infer_contract(
    feature_path: str,
    namespace: str,
    feature_name: str,
    service_map: dict[str, str] | None = None,
    table_map: dict[str, str] | None = None,
    signal_map: dict[str, str] | None = None,
    slot_map: dict[str, str] | None = None,
    config_map: dict[str, frozenset[str]] | None = None,
    blueprint_map: dict[str, str] | None = None,
) -> dict:
    feature_root = Path(feature_path)
    src_dir = package_dir(feature_root, feature_name, namespace)

    routes = _extract_routes(src_dir / "routes.py")
    blueprints = _extract_blueprints(src_dir / "__init__.py")
    models = _extract_models(src_dir / "models.py")
    hooks = _extract_hooks(src_dir / "hooks.py")
    services = sorted(
        set(_extract_services(src_dir / "services.py"))
        | set(_extract_registered_services(src_dir / "__init__.py"))
        | set(_extract_registered_providers(src_dir / "__init__.py"))
    )
    templates = _extract_templates(src_dir)
    template_hook_slots = _extract_template_hook_slots(src_dir)
    commands = _extract_commands(src_dir / "commands.py")
    commands_help = _extract_command_help(src_dir / "commands.py")
    docker = _extract_docker(feature_root)
    docker_contract = _extract_docker_contract(feature_root)
    req_features, env_vars = _scan_dependencies(src_dir, feature_name)
    # A key declared in [tool.splent.config_schema] is read from the
    # environment by the framework on the feature's behalf, with no
    # os.getenv left in its code to find: it is as much an environment
    # variable of the feature as one it reads itself.
    env_vars = sorted(set(env_vars) | declared_param_keys(feature_root))
    # And the settings it reads from app.config, which are as much its
    # parameters as what it reads from the environment, but are not
    # environment variables: check:product requires every env_var, and a
    # key read with a default, or one only a product's config.py can set,
    # is not one a product must put in its .env.
    if config_map is None:
        config_map = default_config_map()
    config_keys = sorted(
        config_reads(src_dir, config_map)
        - set(env_vars)
        - declared_param_keys(feature_root)
    )
    signals_provided, signals_required = _extract_signals(src_dir / "signals.py")
    translations = _extract_translations(src_dir / "translations")
    front = front_marks(src_dir)

    # Cross-feature usage via the service locator: resolve every
    # service_proxy("XService") call against the other features' contracts.
    if service_map is None:
        service_map = _default_service_map()
    own_short = short_name(feature_name)
    own_services = set(services)
    hard_proxies, soft_proxies = _extract_service_proxies(src_dir)
    for svc in hard_proxies:
        if svc in own_services:
            continue
        dep_short = service_map.get(svc)
        if dep_short and dep_short != own_short and dep_short not in req_features:
            req_features.append(dep_short)
    # importlib.import_module("splent_io.splent_feature_x...") outside a
    # tolerant try fails without x, exactly like an import statement.
    hard_imports, soft_imports = _extract_dynamic_imports(src_dir, feature_name)
    for dep_short in sorted(hard_imports):
        if dep_short not in req_features:
            req_features.append(dep_short)
    # A foreign key names another feature's table as a string, which no
    # import scan sees: notes' user_id → user.id is a hard dependency on auth
    # that the contract left out, although spl:add-feature finds it.
    if table_map is None:
        table_map = _default_table_map()
    own_tables = _model_tables(src_dir / "models.py")
    try:
        models_text = (src_dir / "models.py").read_text()
    except OSError:
        models_text = ""
    for table in re.findall(r"""ForeignKey\s*\(\s*['"](\w+)\.\w+['"]""", models_text):
        dep_short = table_map.get(table)
        if (
            dep_short
            and table not in own_tables
            and dep_short != own_short
            and dep_short not in req_features
        ):
            req_features.append(dep_short)
    req_features = sorted(req_features)

    # Optional dependencies: what the feature uses only when the product has
    # it. A service reached inside a tolerant try, a feature imported by name
    # inside one, a signal of another feature it listens to (connect_signal
    # never fails when the producer is absent: the handler simply never
    # runs), a slot of another feature's templates it fills (the hook
    # simply never renders) and a page of another feature its templates
    # link to only where has_endpoint says the product serves it.
    if signal_map is None:
        signal_map = _default_map(build_signal_map)
    if slot_map is None:
        slot_map = _default_map(build_slot_map)
    if blueprint_map is None:
        blueprint_map = _default_map(build_blueprint_map)
    candidates = {service_map.get(svc) for svc in soft_proxies - own_services}
    candidates |= soft_imports
    candidates |= _extract_guarded_imports(src_dir, feature_name)
    candidates |= {
        signal_map.get(name)
        for name in _extract_calls_named(src_dir, "connect_signal")
        if name not in signals_provided
    }
    own_slots = set(template_hook_slots)
    candidates |= {
        slot_map.get(slot)
        for slot in _extract_calls_named(src_dir, "register_template_hook")
        if slot not in own_slots and not slot.startswith(_PRODUCT_SLOT_PREFIX)
    }
    candidates |= {
        blueprint_map.get(blueprint) for blueprint in _extract_guarded_links(src_dir)
    }
    req_optional = [
        dep_short
        for dep_short in candidates
        if dep_short and dep_short != own_short and dep_short not in req_features
    ]

    return {
        "archetype": detect_archetype(str(src_dir)),
        "routes": routes,
        "blueprints": blueprints,
        "models": models,
        "commands": commands,
        "commands_help": commands_help,
        "hooks": hooks,
        "services": services,
        "signals": signals_provided,
        "translations": translations,
        "docker": docker,
        "requires_features": req_features,
        "requires_features_optional": sorted(req_optional),
        "env_vars": env_vars,
        "config_keys": config_keys,
        "requires_signals": signals_required,
        "extensible_services": services,
        "extensible_templates": templates,
        "extensible_models": models,
        "extensible_hooks": sorted(set(hooks + template_hook_slots)),
        "extensible_routes": bool(blueprints),
        "docker_contract": docker_contract,
        "front": front,
        "frontend": _frontend_contract(feature_root, src_dir),
    }


def _frontend_contract(feature_root: Path, src_dir: Path) -> dict:
    """``[tool.splent.contract.frontend]``, a projection of the manifest the
    feature's last build wrote. Empty for a feature without frontend/."""
    from splent_cli.services import frontend

    return frontend.contract_projection(feature_root, src_dir)


def _sections_not_owned_by_the_contract(tail: str) -> str:
    """The TOML sections below the contract that the contract did not write.

    ``[tool.splent.contract]`` and its subtables are regenerated from source
    and go; anything else a maintainer put there stays, with the comments
    written above it, since a comment above a table is about that table.
    """
    chunks: list[list[str]] = []
    lead: list[str] = []
    current: list[str] | None = None

    for line in tail.splitlines():
        if line.startswith("["):
            if current is not None:
                chunks.append(current)
            current = [*lead, line]
            lead = []
        elif current is None:
            # Before the first table: comments introducing whatever follows.
            lead.append(line)
        elif line.strip().startswith("#") or not line.strip():
            # Might introduce the next table rather than close this one, so
            # it is held until the next line says which.
            lead.append(line)
        else:
            current.extend(lead)
            lead = []
            current.append(line)

    if current is not None:
        chunks.append(current)

    kept = []
    for chunk in chunks:
        header = next((line for line in chunk if line.startswith("[")), "")
        if header.startswith("[tool.splent.contract"):
            continue
        body = "\n".join(chunk).strip()
        if body:
            kept.append(body)
    return "\n\n".join(kept)


_KEY_LINE = re.compile(r"^\s*([A-Za-z0-9_-]+|\"[^\"]*\")\s*=(.*)$")


def _inline_comment(rest: str) -> str:
    """The comment after a value written on one line, ``""`` without one.

    ``rest`` is what follows the ``=``. A ``#`` inside a string is not a
    comment, so the cut is the first one before which the value parses.
    """
    for index, char in enumerate(rest):
        if char != "#":
            continue
        value = rest[:index].strip()
        if not value:
            return ""
        try:
            tomllib.loads(f"v = {value}")
        except tomllib.TOMLDecodeError:
            continue
        return rest[index:].strip()
    return ""


def _contract_comments(region: str) -> dict:
    """The comments a maintainer wrote inside the contract's tables.

    ``{(table, key): (lines above, inline comment)}``, where ``key`` is None
    for the comments above a subtable's header. The contract is written
    again from the source, so the comments go with what they are about: the
    key under or after them in the same table. The banner earlier writers
    put above ``[tool.splent.contract]`` is not kept.
    """
    comments: dict = {}
    table = None
    above: list[str] = []
    for line in region.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            header = stripped.split("#", 1)[0].strip()
            if not header.startswith("[tool.splent.contract"):
                break
            if above and header != "[tool.splent.contract]":
                comments[(header, None)] = (above, "")
            table, above = header, []
        elif stripped.startswith("#"):
            above.append(stripped)
        elif stripped:
            match = _KEY_LINE.match(line)
            if match and table is not None:
                inline = _inline_comment(match.group(2))
                if above or inline:
                    comments[(table, match.group(1))] = (above, inline)
            above = []
    return comments


def _with_comments(block: str, comments: dict) -> str:
    """BLOCK, the contract as written from the source, with COMMENTS back
    above and after the keys and subtables they were written for."""
    if not comments:
        return block
    out: list[str] = []
    table = None
    for line in block.split("\n"):
        stripped = line.strip()
        if stripped.startswith("["):
            table = stripped
            above, _ = comments.get((table, None), ([], ""))
            out.extend(above)
            out.append(line)
            continue
        match = _KEY_LINE.match(line)
        if match and (table, match.group(1)) in comments:
            above, inline = comments[(table, match.group(1))]
            out.extend(above)
            out.append(f"{line}  {inline}" if inline else line)
            continue
        out.append(line)
    return "\n".join(out)


def _toml_value(value) -> str:
    """One value as TOML, escaped: lists inline, everything else via tomli_w.

    Every string the contract writes goes through here. Emitting them with
    bare f-strings broke the pyproject on the first quote or backslash.
    """
    import tomli_w

    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    if isinstance(value, dict):
        return (
            "{ "
            + ", ".join(
                f"{_toml_value(str(k))} = {_toml_value(v)}" for k, v in value.items()
            )
            + " }"
            if value
            else "{}"
        )
    return tomli_w.dumps({"v": value})[len("v = ") :].rstrip("\n")


def _string_list(table, key: str) -> list[str]:
    value = table.get(key, []) if isinstance(table, dict) else []
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def requirement_problems(contract: dict) -> list[str]:
    """Why each requires entry of a merged contract does not parse, once
    each: merge_preserved copies features_manual into requires.features,
    and an entry is reported under the list it was written in."""
    problems = []
    seen: set[str] = set()
    for key, label in (
        ("requires_features_manual", "requires.features_manual"),
        ("requires_features", "requires.features"),
        ("requires_features_optional", "requires.features_optional"),
    ):
        entries = contract.get(key, [])
        for entry in entries if isinstance(entries, list) else []:
            for why in invalid_requirements([entry]):
                if why not in seen:
                    seen.add(why)
                    problems.append(f"{label}: {why}")
    return problems


#: What alembic_version.version_num holds, varchar(32). The upgrade to a
#: longer revision id runs the migration and then fails to record it, and
#: MariaDB does not roll DDL back: the tables are there, the database says
#: they are not, and every later upgrade stops on them.
REVISION_ID_MAX = 32


def revision_id_problems(feature_path: str, feature_name: str) -> list[str]:
    """The migrations of the feature whose revision id is longer than
    :data:`REVISION_ID_MAX`, one line each.

    Read from the scripts under ``migrations/versions``, without importing
    them. A checkout without the package has none to report: the steps
    that build it say what is missing.
    """
    from splent_cli.utils.upgrade_plan import LookupFailed, migrations_in_dir

    try:
        migrations = migrations_in_dir(feature_path, feature_name)
    except LookupFailed:
        return []
    return [
        f"{m.filename}: {m.revision!r} is {len(m.revision)} characters"
        for m in sorted(migrations.values(), key=lambda m: m.filename)
        if len(m.revision) > REVISION_ID_MAX
    ]


def merge_preserved(contract: dict, existing: dict) -> dict:
    """The inferred contract with what a rewrite keeps from the written one.

    ``existing`` is the ``[tool.splent.contract]`` table as it is written now.
    feature:contract shows exactly this in its dry run, and write_contract
    writes it.

    - ``requires.features_manual`` lists dependencies invisible to static
      analysis (team storing photos through the media admin UI). They join
      ``requires.features``, and keeping them apart lets the inferred
      entries there expire when the code stops using them.
    - ``provides.routes_manual``: routes a feature builds at registration
      time from configuration, which a source scan cannot find.
    - ``requires.features_optional`` is kept as written, with the inferred
      entries added. An optional dependency is often declared by hand (a
      feature that reads another's table only when it is there), and a
      rewrite used to drop it. An entry that became a hard requirement
      leaves the list.
    - A version specifier written after a name (``auth>=1.20.0``) stays on
      that name while the name stays, whether it was written in
      ``features``, ``features_manual`` or ``features_optional``, and goes
      with it when an optional entry becomes a hard requirement. The one in
      ``features_manual`` wins over the one in ``features``, which wins over
      the one in ``features_optional``.
    """
    requires = existing.get("requires", {}) if isinstance(existing, dict) else {}
    provides = existing.get("provides", {}) if isinstance(existing, dict) else {}
    manual_requires = _string_list(requires, "features_manual")
    manual_routes = _string_list(provides, "routes_manual")
    written_features = _string_list(requires, "features")
    written_optional = _string_list(requires, "features_optional")

    hard = set(requirement_names(contract.get("requires_features", []))) | set(
        requirement_names(manual_requires)
    )
    optional = (
        set(requirement_names(contract.get("requires_features_optional", [])))
        | set(requirement_names(written_optional))
    ) - hard
    merged_requires = with_specifiers(
        hard, manual_requires, written_features, written_optional
    )
    merged_optional = with_specifiers(optional, written_optional)
    merged_routes = sorted(set(contract.get("routes", [])) | set(manual_routes))
    return {
        **contract,
        "routes": merged_routes,
        "routes_manual": sorted(set(manual_routes)),
        "requires_features": merged_requires,
        "requires_features_manual": sorted(set(manual_requires)),
        "requires_features_optional": merged_optional,
    }


def write_contract(pyproject_path: str, contract: dict, feature_name: str) -> None:
    path = Path(pyproject_path)
    text = path.read_text()

    existing_description = f"{feature_name} feature"
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        # Falling back to defaults here rewrote the contract without the
        # description, category, tags, env and manual entries it preserves,
        # and nobody was told.
        raise click.ClickException(
            f"{pyproject_path} is not valid TOML ({exc}), so the contract was "
            "not rewritten. Fix the file and run the command again."
        )
    splent_contract = data.get("tool", {}).get("splent", {}).get("contract", {})
    desc = splent_contract.get("description")
    if desc:
        existing_description = desc
    existing_env = splent_contract.get("env")
    existing_category = splent_contract.get("category")
    existing_tags = splent_contract.get("tags", [])
    contract = merge_preserved(contract, splent_contract)
    problems = requirement_problems(contract)
    if problems:
        raise click.ClickException(
            f"{pyproject_path} has requirements that are not valid, so the "
            "contract was not rewritten:\n  "
            + "\n  ".join(problems)
            + "\nWrite them as a short name with an optional PEP 440 "
            'specifier, such as "notes>=1.20.0".'
        )

    match = re.search(r"^# ── Feature Contract\b.*$", text, re.MULTILINE)
    if not match:
        match = re.search(r"^\[tool\.splent\.contract\b", text, re.MULTILINE)

    # Whatever a maintainer wrote below the contract is theirs, and the
    # contract is refreshed by truncating from its header and writing a new
    # block: everything after it went with it. That is how
    # [tool.splent.config] vanished from five features the moment they were
    # released, silently taking every declared default with them.
    refinement_block = ""
    comments: dict = {}
    if match:
        comments = _contract_comments(text[match.start() :])
        preserved = _sections_not_owned_by_the_contract(text[match.start() :])
        if preserved:
            refinement_block = "\n" + preserved + "\n"
        text = text[: match.start()]
    # Normalize trailing whitespace on both paths so a first write and a
    # rewrite produce byte-identical output.
    text = text.rstrip()

    # Always use inferred extensible values — they reflect current source code
    ext_services = contract.get("extensible_services", [])
    ext_templates = contract.get("extensible_templates", [])
    ext_models = contract.get("extensible_models", [])
    ext_hooks = contract.get("extensible_hooks", [])
    ext_routes = contract.get("extensible_routes", False)

    contract_block = (
        "\n\n"
        "[tool.splent.contract]\n"
        f"description = {_toml_value(existing_description)}\n"
        + (
            f"archetype = {_toml_value(contract['archetype'])}\n"
            if contract.get("archetype")
            else ""
        )
        + (
            f"category = {_toml_value(existing_category)}\n"
            if existing_category
            else ""
        )
        + (f"tags = {_toml_value(existing_tags)}\n" if existing_tags else "")
        + (f"env = {_toml_value(existing_env)}\n" if existing_env else "")
        + "\n"
        "[tool.splent.contract.provides]\n"
        f"routes     = {_toml_value(contract['routes'])}\n"
        + (
            f"routes_manual = {_toml_value(contract['routes_manual'])}\n"
            if contract.get("routes_manual")
            else ""
        )
        + f"blueprints = {_toml_value(contract['blueprints'])}\n"
        f"models     = {_toml_value(contract['models'])}\n"
        f"commands   = {_toml_value(contract['commands'])}\n"
        f"hooks      = {_toml_value(contract['hooks'])}\n"
        f"services   = {_toml_value(contract['services'])}\n"
        f"signals    = {_toml_value(contract.get('signals', []))}\n"
        f"translations = {_toml_value(contract.get('translations', []))}\n"
        f"docker     = {_toml_value(contract['docker'])}\n"
        + _commands_help_block(contract.get("commands_help") or {})
        + "\n"
        "[tool.splent.contract.requires]\n"
        f"features = {_toml_value(contract['requires_features'])}\n"
        + (
            f"features_manual = {_toml_value(contract['requires_features_manual'])}\n"
            if contract.get("requires_features_manual")
            else ""
        )
        + (
            f"features_optional = {_toml_value(contract['requires_features_optional'])}\n"
            if contract.get("requires_features_optional")
            else ""
        )
        + f"env_vars = {_toml_value(contract['env_vars'])}\n"
        + (
            f"config_keys = {_toml_value(contract['config_keys'])}\n"
            if contract.get("config_keys")
            else ""
        )
        + f"signals  = {_toml_value(contract.get('requires_signals', []))}\n"
        "\n"
        "[tool.splent.contract.extensible]\n"
        f"services  = {_toml_value(ext_services)}\n"
        f"templates = {_toml_value(ext_templates)}\n"
        f"models    = {_toml_value(ext_models)}\n"
        f"hooks     = {_toml_value(ext_hooks)}\n"
        f"routes    = {'true' if ext_routes else 'false'}\n"
    )

    # What its views need of the server in front (only if one says so)
    if contract.get("front"):
        contract_block += "\n[tool.splent.contract.front]\n" + "".join(
            f"{mark} = {_toml_value(rules)}\n"
            for mark, rules in contract["front"].items()
        )

    # Docker contract (only if feature has docker infrastructure)
    dc = contract.get("docker_contract", {})
    if dc.get("services"):
        contract_block += (
            "\n"
            "[tool.splent.contract.docker]\n"
            f"services   = {_toml_value(dc.get('services', []))}\n"
            f"ports      = {_toml_value(dc.get('ports', []))}\n"
            f"volumes    = {_toml_value(dc.get('volumes', []))}\n"
            f"networks   = {_toml_value(dc.get('networks', []))}\n"
            f"build      = {'true' if dc.get('build') else 'false'}\n"
            f"healthcheck = {'true' if dc.get('healthcheck') else 'false'}\n"
            "\n"
            "[tool.splent.contract.docker.depends_on]\n"
            f"services = {_toml_value(dc.get('depends_on_services', []))}\n"
        )

    # The frontend projection (only for a feature with frontend/). Without a
    # manifest to project, a fresh clone that has built nothing yet, the
    # one written by the last release stays.
    fe = contract.get("frontend") or (
        splent_contract.get("frontend")
        if (path.parent / "frontend" / "package.json").is_file()
        else None
    )
    if fe:
        contract_block += (
            "\n"
            "[tool.splent.contract.frontend]\n"
            + "".join(
                f"{key:<8} = {_toml_value(fe.get(key, {}))}\n"
                for key in ("entries", "peers", "shell", "provides", "consumes", "csp")
            )
            + f"bundled  = {_toml_value(fe.get('bundled', {}))}\n"
            + f"manifest_sha256 = {_toml_value(fe.get('manifest_sha256', ''))}\n"
        )

    path.write_text(text + _with_comments(contract_block, comments) + refinement_block)


def _commands_help_block(commands_help: dict) -> str:
    """The ``[tool.splent.contract.provides.commands_help]`` table, or nothing."""
    if not commands_help:
        return ""
    lines = ["\n[tool.splent.contract.provides.commands_help]\n"]
    for name, entry in commands_help.items():
        key = name if re.fullmatch(r"[A-Za-z0-9_-]+", name) else json.dumps(name)
        lines.append(
            f"{key} = {{ usage = {json.dumps(entry.get('usage', ''))}, "
            f"help = {json.dumps(entry.get('help', ''))} }}\n"
        )
    return "".join(lines)


# ── Frontend bundle ───────────────────────────────────────────────────


# How long the production build of one feature may take. A build cut short
# stops the release, so the bound is generous: TinyMCE's takes seconds.
_BUNDLE_TIMEOUT = 600


def _assets_dir(feature_path: str, namespace: str, feature_name: str) -> Path:
    """``src/<org>/<feature>/assets``: the webpack config is in js/, and
    webpack writes the bundle to dist/."""
    return package_dir(feature_path, feature_name, namespace) / "assets"


def _bundle_files(feature_path: str, *dirs: Path) -> dict[str, str]:
    """The sha256 of every file under *dirs*, by path relative to the feature."""
    import hashlib

    return {
        path.relative_to(feature_path).as_posix(): hashlib.sha256(
            path.read_bytes()
        ).hexdigest()
        for directory in dirs
        if directory.is_dir()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


def _refuse_bundle(
    feature_ref: str, reason: str, output: str = "", *, toolchain: bool = False
) -> None:
    click.secho(
        f"  error: the frontend bundle of {feature_ref} was not built: {reason}.",
        fg="red",
    )
    lines = [line for line in output.splitlines() if line.strip()][-8:]
    for line in lines:
        click.secho(f"     {line}", fg="bright_black")
    where = (
        "  It builds in the SPLENT toolchain image, from frontend/ (Docker runs it).\n"
        if toolchain
        else "  webpack runs in the product's web container (splent product:up "
        "--dev starts it).\n"
    )
    click.echo(
        "  The release tags the bundle with the code, so it does not go on "
        "without one.\n"
        + where
        + f"  Try the build on its own with: splent feature:compile {feature_ref} "
        "--release\n"
        "  No version bump, no commit, no tag, no release."
    )
    raise SystemExit(1)


def _build_frontend_bundle(
    feature_path: str, namespace: str, feature_name: str, version: str | None
):
    """The release's build of a feature with frontend/ (SD-01), and its gates.

    In the SPLENT toolchain: ``npm ci`` and ``npm audit`` with the network,
    then the production build offline. The manifest has to match the files,
    every package the bundle ships has to have a licence the feature's own
    allows (or an exception that has not expired), and no dependency may
    have a critical vulnerability (a high one is a warning). Any of it
    stops the release before anything versioned changes. The sha256 of each
    file of assets/dist and assets/meta, for :func:`_stage_bundle`.
    """
    from splent_cli.services import frontend

    feature_ref = f"{namespace}/{feature_name}"
    click.echo(
        "  bundle   building assets/dist in production mode, in the SPLENT toolchain..."
    )
    try:
        built = frontend.release_build(
            feature_path, namespace, feature_name, version or "0.0.0"
        )
    except click.ClickException as e:
        _refuse_bundle(feature_ref, e.format_message(), toolchain=True)
    for warning in built.warnings:
        click.secho(f"  warning: {warning}", fg="yellow")
    if "the production build failed" in built.problems:
        _refuse_bundle(
            feature_ref, "the production build failed", built.output, toolchain=True
        )
    if built.problems:
        for problem in built.problems:
            click.secho(f"  error: {problem}", fg="red")
        _refuse_bundle(feature_ref, "its gates did not pass", toolchain=True)
    licences = ", ".join(
        f"{name} x{count}" for name, count in sorted(built.licenses.items())
    )
    click.echo(
        f"  bundle   built, {len(built.files)} file(s) in assets/dist and "
        f"assets/meta; {len(built.bundled)} package(s) shipped"
        + (f" ({licences})" if licences else "")
    )
    if built.audit and built.audit.ran:
        click.echo(
            f"  bundle   npm audit: {built.audit.counts.get('total', 0)} known "
            "vulnerabilities in the dependencies"
        )
    return built.files


def _build_bundle(
    feature_path: str, namespace: str, feature_name: str, version: str | None = None
):
    """Build the frontend bundle the release ships, or stop the release.

    None for a feature without ``assets/js/webpack.config.js``, which has no
    bundle. Otherwise the sha256 of every file the build left in
    ``assets/dist``, by path relative to the feature, for
    :func:`_stage_bundle`.

    Every channel installs what the tag holds: the snapshot in .splent_cache
    is a clone of it, pip builds a git+ install from it, and the wheel is
    built from the same tree. assets/dist is gitignored, so the tags of 13
    of one product's 14 webpack features carried no bundle. Development served it
    from the working copy at the workspace root, and the forge CI and an
    image that installed from a tag answered 404. The release builds the
    bundle in production mode, into an emptied assets/dist, before the
    tests, and its commit carries it, so the tag, the wheel and the sdist
    hold the same bytes (SD-01: what is verified is what is deployed).

    A build that cannot run, fails, or writes no bundle stops the release
    before anything versioned changes. It used to go on, and the package
    then shipped whatever bundle the working tree had, stale or none.

    A feature with frontend/ builds in the SPLENT toolchain instead
    (:func:`_build_frontend_bundle`), and its assets/meta goes with the
    bundle.
    """
    from splent_cli.services import frontend

    if frontend.declares(feature_path):
        return _build_frontend_bundle(feature_path, namespace, feature_name, version)
    assets = _assets_dir(feature_path, namespace, feature_name)
    if not (assets / "js" / "webpack.config.js").is_file():
        return None
    feature_ref = f"{namespace}/{feature_name}"
    click.echo("  bundle   building assets/dist in production mode...")
    # This same CLI (sys.executable -m splent_cli), not whatever splent is
    # first on PATH, and webpack runs in the product's web container, found
    # from the host too.
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "splent_cli",
                "feature:compile",
                feature_ref,
                "--release",
            ],
            capture_output=True,
            text=True,
            timeout=_BUNDLE_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        _refuse_bundle(
            feature_ref, f"webpack did not finish within {_BUNDLE_TIMEOUT} seconds"
        )
    except OSError as e:
        _refuse_bundle(feature_ref, f"the CLI could not run ({e})")
    if result.returncode != 0:
        output = "\n".join(part for part in (result.stdout, result.stderr) if part)
        _refuse_bundle(feature_ref, "feature:compile --release failed", output)

    built = _bundle_files(feature_path, assets / "dist")
    if not any(path.endswith(".js") for path in built):
        _refuse_bundle(feature_ref, "webpack wrote no bundle to assets/dist")
    click.echo(f"  bundle   built, {len(built)} file(s) in assets/dist")
    return built


def _stage_bundle(feature_path: str, namespace: str, feature_name: str, built) -> None:
    """Put the bundle :func:`_build_bundle` built into the release commit.

    assets/dist is gitignored, and the release commit stages what git tracks
    and the new files it does not ignore, so the bundle is added here by
    name (``git add -f``). A file the build no longer writes, a bundle
    renamed or a source map dropped, is a tracked file gone, which the
    commit stages as a deletion.

    The commit has to carry the bundle the build wrote. Anything that
    rewrote assets/dist since (a watch build of the same working copy)
    would tag another one, and that stops the release here.

    A feature with frontend/ carries assets/meta too, the manifest, the
    licences and the SBOM of that bundle, and its manifest still has to
    match the files (feature:compile --verify).
    """
    from splent_cli.services import frontend

    assets = _assets_dir(feature_path, namespace, feature_name)
    dirs = [assets / "dist"]
    if frontend.declares(feature_path):
        dirs.append(assets / "meta")
    if _bundle_files(feature_path, *dirs) != built:
        click.secho(
            "  error: assets/dist changed after the release built it, so the "
            "release commit would carry another bundle.",
            fg="red",
        )
        click.echo(
            "  Stop whatever rebuilds it (feature:compile --watch) and release "
            "again.\n"
            "  The version was bumped but not committed."
        )
        raise SystemExit(1)
    if frontend.declares(feature_path):
        problems = frontend.verify(
            feature_path, namespace, feature_name, production=True
        )
        if problems:
            click.secho("  error: the bundle does not match its manifest:", fg="red")
            for problem in problems:
                click.secho(f"     {problem}", fg="red")
            click.echo("  The version was bumped but not committed.")
            raise SystemExit(1)
    try:
        git(feature_path, "add", "-f", "--", *built, check=True)
    except subprocess.CalledProcessError as e:
        click.secho(
            f"  error: git could not stage the bundle: {(e.stderr or '').strip() or e}",
            fg="red",
        )
        click.echo("  The version was bumped but not committed.")
        raise SystemExit(1)
    click.echo("  bundle   assets/dist goes into the release commit")


# ── Versioned snapshot ────────────────────────────────────────────────


def _remove_snapshot_dir(path: str) -> None:
    """Best-effort removal of a (possibly partial / read-only) snapshot dir.

    git writes read-only pack files under ``.git/objects``; ``rmtree`` would die
    with PermissionError on those, leaving partial state. The onerror handler
    chmods the offending path writable and retries so cleanup always completes.
    """

    if not os.path.exists(path):
        return

    def _on_rm_error(func, p, _exc):
        try:
            os.chmod(p, stat.S_IWUSR | stat.S_IRUSR)
            func(p)
        except OSError:
            pass

    shutil.rmtree(path, onerror=_on_rm_error)


def _is_clone_of_tag(path: str, tag: str) -> bool:
    """Whether ``path`` is a git checkout whose HEAD carries ``tag``."""
    if not os.path.isdir(os.path.join(path, ".git")):
        return False
    try:
        result = run(
            ["git", "-C", path, "tag", "--points-at", "HEAD"],
            check=False,
            capture=True,
            timeout=30,
        )
    except click.ClickException:
        return False
    return result.returncode == 0 and tag in (result.stdout or "").split()


def create_versioned_snapshot(namespace, feature_name, version, workspace, repo=None):
    """Clone the released tag into the cache, read-only.

    ``repo`` is the ``org/name`` the tag was pushed to, which is origin. It is
    not always the reference's namespace: a release of one's own of
    splent_feature_notes lives under one's own account on the forge while the
    package keeps its splent_io namespace.
    """
    namespace_fs = normalize_namespace(namespace)
    org, repo_name = (
        repo.split("/", 1) if repo else (namespace.replace("_", "-"), feature_name)
    )

    cache_root = str(features_cache(workspace, namespace_fs))
    leaf = f"{feature_name}@{version}"
    snapshot_path = os.path.join(cache_root, leaf)

    # The path is created here and removed again if the clone fails, so it
    # must be a direct child of the cache, whatever the name and tag say.
    # Checked on the leaf itself, before any normalisation: "v1/../x" would
    # normalise to a sibling snapshot and the cleanup would remove it.
    separators = [os.sep] + ([os.altsep] if os.altsep else [])
    if (
        any(sep in leaf for sep in separators)
        or leaf in (".", "..")
        or os.path.dirname(snapshot_path) != cache_root
    ):
        click.secho(
            f"  error: {feature_name}@{version} is not a valid snapshot name "
            f"inside {cache_root}",
            fg="red",
        )
        raise SystemExit(1)

    if os.path.lexists(snapshot_path):
        # Never clone over it and never clean it up: this call did not create
        # it, and a product may be linked to it.
        if _is_clone_of_tag(snapshot_path, version):
            click.echo(
                f"  snapshot {snapshot_path} already exists as a clone of "
                f"{version}, reusing it"
            )
            return
        click.secho(
            f"  error: {snapshot_path} already exists and is not a clone of "
            f"{version}.\n"
            "  It was left untouched. Move it aside or remove it, then run "
            f"splent release:resume {feature_name}",
            fg="red",
        )
        raise SystemExit(1)

    from splent_cli.services import remote

    clone_url, display_url = remote.lookup(org, repo_name).git_url()

    click.echo(f"  snapshot cloning {feature_name}@{version}...")

    try:
        run(
            [
                "git",
                "clone",
                "--branch",
                version,
                "--depth",
                "1",
                clone_url,
                snapshot_path,
            ],
            check=True,
            capture=True,
            timeout=300,
            tool_hint="Install git: https://git-scm.com/downloads",
        )
    except click.ClickException as exc:
        # run() already translated missing-git / non-zero exit / timeout into an
        # actionable message. Remove any partially-cloned directory so we never
        # leave a half-baked snapshot behind, then surface the cause. The path
        # did not exist before the clone (checked above), so whatever is there
        # now is this clone's.
        _remove_snapshot_dir(snapshot_path)
        click.secho(
            f"  error: failed to clone snapshot for {feature_name}@{version}\n"
            f"  {exc.message}",
            fg="red",
        )
        raise SystemExit(1)

    from splent_cli.utils.cache_utils import make_feature_readonly

    make_feature_readonly(snapshot_path)

    click.echo(f"  snapshot {snapshot_path} (read-only)")


# ── Command ───────────────────────────────────────────────────────────


@click.command(
    "feature:release",
    short_help="Release a feature: bump version, tag, publish to the forge/PyPI, and snapshot.",
)
@click.argument("feature_ref")
@click.argument("version", required=False, default=None)
@click.option(
    "--bump",
    type=click.Choice(release.BUMP_TYPES),
    default=None,
    help="Bump the current version instead of asking (patch, minor or major).",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Rehearse the release: version, gates, lint, tests and build, then stop "
    "before changing anything and print what a real run would do.",
)
@click.option(
    "--attach",
    is_flag=True,
    help="Pin the released version in the active product without asking.",
)
@click.option(
    "--skip-checks",
    is_flag=True,
    help="Skip the pre-release lint + tests gate (emergencies only).",
)
@click.option(
    "--no-pypi",
    is_flag=True,
    help="Publish to the git forge only. The feature will NOT exist on PyPI for this version.",
)
@no_forge_option(
    "Publish to PyPI only. Nothing at all is pushed to the git forge for this version."
)
@click.option(
    "--allow-unfinished",
    is_flag=True,
    help="Release even though the previous version never finished publishing.",
)
@click.option(
    "--wait",
    is_flag=True,
    help="If PyPI's new-project limit is spent, wait for it however long it takes.",
)
@click.option(
    "--neutral",
    is_flag=True,
    help="Gate on the tests in a neutral app (the framework, the feature, the "
    "releases of what it requires, the default configuration), and run them in "
    "the active product as a check that does not block. Automatic when the "
    "product does not declare the feature.",
)
def feature_release(
    feature_ref,
    version,
    bump,
    dry_run,
    attach,
    skip_checks,
    no_pypi,
    no_forge,
    allow_unfinished,
    wait,
    neutral,
):
    workspace = str(context.workspace())

    if version and bump:
        raise click.UsageError("Pass either a VERSION or --bump, not both.")

    # A real release ends by offering to pin the version in the active
    # product. The rehearsal changes nothing and works without one.
    if not dry_run and context.is_detached():
        click.secho(
            "  No product selected. Run: splent product:select <name>",
            fg="red",
        )
        raise SystemExit(1)

    feature_path, namespace, feature_name = resolve_feature_path(feature_ref, workspace)
    ns_hosted = namespace.replace("_", "-")

    channels = release.resolve_channels(
        feature_path, no_forge=no_forge, no_pypi=no_pypi
    )

    if dry_run:
        _dry_run(
            feature_path=feature_path,
            namespace=namespace,
            feature_name=feature_name,
            version=version,
            bump=bump,
            channels=channels,
            no_forge=no_forge,
            no_pypi=no_pypi,
            skip_checks=skip_checks,
            attach=attach,
            workspace=workspace,
            neutral=neutral,
        )
        return

    # The contract the release writes, refused here when one of its
    # requirements does not parse, before the version and the gate.
    # write_contract refuses it too, but only in the pre-commit hook, after
    # the version bump. The dry run reports it in its contract step.
    _refuse_invalid_requirements(feature_path, namespace, feature_name)
    # A migration no database can record, refused the same way.
    _refuse_long_revision_ids(feature_path, feature_name)
    # SQL or markup built from a variable string, and a template that runs
    # inline code, refused the same way.
    _refuse_security_findings(feature_path, feature_name)
    # An image its compose files run that can be other bytes tomorrow. Only
    # said: the feature may be on its way to pinning it.
    _warn_floating_images(feature_path, feature_name)

    release.confirm_single_channel(channels, no_forge=no_forge, no_pypi=no_pypi)

    # The version already released is read where the release will push,
    # which is origin. A release of one's own lives under one's own account
    # while the reference keeps the splent-io namespace.
    tags_org, tags_repo = _origin_or(feature_path, ns_hosted, feature_name)

    if not version and bump:
        version = release.next_version(
            tags_org,
            tags_repo,
            bump,
            package=release.read_project_name(
                os.path.join(feature_path, "pyproject.toml")
            )
            or feature_name,
            channels=channels,
            resume_target=feature_name,
            path=feature_path,
        )
    if not version:
        version = release.semver_wizard(
            tags_org,
            tags_repo,
            package=release.read_project_name(
                os.path.join(feature_path, "pyproject.toml")
            )
            or feature_name,
            channels=channels,
            resume_target=feature_name,
            path=feature_path,
        )

    normalized = version.lstrip("v")
    tag = f"v{normalized}"

    # A parameter change that breaks a product needs the version to say so,
    # before anything is bumped, committed or tagged.
    _refuse_breaking_params(feature_path, feature_name, tag)
    _refuse_an_invalid_model(feature_path, feature_name)

    # Why the forge is off decides the advice: with --no-forge, release:resume
    # pushes the tag later; a package that does not publish to the forge
    # never gets its tag there, release:resume included.
    forge_off_by_flag = release_gate.FORGE not in channels and (
        release_gate.FORGE in release.resolve_channels(feature_path)
    )
    forge_off_reason = (
        "--no-forge"
        if forge_off_by_flag
        else "this package does not publish to the forge"
    )

    # The bundle the release ships, by path: built before the tests, so they
    # run against it, and staged into the release commit, so the tag, the
    # wheel and the sdist all carry it.
    bundle: dict = {}

    def _build(path, ver):
        bundle["files"] = _build_bundle(path, namespace, feature_name, ver)

    def _pre_commit(path, ver):
        click.echo("  contract updating from source code...")
        from splent_cli.commands.feature.feature_contract import update_contract

        update_contract(path, namespace, feature_name)
        click.echo("  contract written to pyproject.toml")
        if bundle.get("files") is not None:
            _stage_bundle(path, namespace, feature_name, bundle["files"])

    def _post_pypi(path, ver):
        if release_gate.FORGE in channels:
            create_versioned_snapshot(
                namespace,
                feature_name,
                tag,
                workspace,
                repo=release.get_repo_from_path(path),
            )
            # Before the index rebuild the pipeline asks for next, so the
            # build that follows already reads it.
            from splent_cli.services import feature_listing

            feature_listing.list_released_feature(path)
        else:
            # The snapshot is a clone of the tag from the forge, and with the
            # forge channel off the tag never left this machine.
            click.secho(
                f"  snapshot SKIPPED, {tag} is local only ({forge_off_reason})",
                fg="yellow",
            )

    release.run_release_pipeline(
        f"{namespace}/{feature_name}",
        feature_path,
        version,
        kind="feature",
        skip_checks=skip_checks,
        channels=channels,
        resume_target=feature_name,
        allow_unfinished=allow_unfinished,
        build_hook=_build,
        pre_commit_hook=_pre_commit,
        post_pypi_hook=_post_pypi,
        wait=wait,
        neutral=neutral,
    )

    # The feature the release resolved, never the short name typed: attach
    # clones namespace/name from the forge.
    released = f"{namespace}/{feature_name}"
    attach_cmd = f"splent feature:attach {released} {tag}"

    if release_gate.FORGE not in channels:
        # feature:attach clones the tag from the forge, and this tag never
        # left the machine, so attaching now could only fail a release that
        # went through.
        click.echo()
        if not forge_off_by_flag:
            if attach:
                click.secho(
                    f"  warning: --attach ignored, {tag} is not on the forge.",
                    fg="yellow",
                )
            click.secho(
                f"  attach   skipped, {forge_off_reason} and feature:attach "
                f"needs {tag} there.",
                fg="yellow",
            )
            return
        if attach:
            click.secho(
                f"  warning: --attach ignored, {tag} is not on the forge yet.",
                fg="yellow",
            )
        click.secho(
            f"  attach   skipped, the forge is off for this release and "
            f"feature:attach needs {tag} there.",
            fg="yellow",
        )
        click.echo(
            f"           Once splent release:resume {feature_name} has pushed "
            "the tag, pin it with\n"
            f"             {attach_cmd}"
        )
        return

    if not attach:
        product = context.require_app()
        if not _interactive():
            # Nobody to ask (CI, a pipe): the release is done, and a prompt
            # here turned it into exit 1.
            click.echo()
            click.echo(
                f"  attach   not asked, there is no terminal. To pin {tag} in "
                f"{product}, run\n"
                f"             {attach_cmd}"
            )
            return
        attach = click.confirm(
            f"\n  Attach {feature_name}@{tag} to {product}?", default=True
        )

    if attach:
        click.echo("  attach   linking to product...")
        ctx = click.get_current_context()
        ctx.invoke(feature_attach, feature_identifier=released, version=tag)


def _refuse_breaking_params(feature_path, feature_name, tag) -> None:
    """Stop the release when the parameters the feature declares changed in
    a way that breaks a product (a key removed, a type changed, choices or a
    range narrowed, a key made required) and ``tag`` does not bump the
    version that says so: the major, or the minor below 1.0.0.

    Compared with the pyproject.toml of the latest release tag in the
    feature's repository. A feature never released, or without a schema
    then and now, has nothing to compare.
    """
    from splent_cli.utils.feature_params import release_compatibility

    compat = release_compatibility(feature_path, feature_name)
    if compat.allows(tag):
        return
    click.secho(
        f"  error: since {compat.previous} the parameters of {feature_name} "
        "changed in a way that breaks a product that sets them:",
        fg="red",
    )
    for change in compat.changes:
        click.secho(f"     {change}", fg="red")
    click.echo(
        f"     {tag} keeps the {compat.required_bump()} version of "
        f"{compat.previous}. Release it with --bump {compat.required_bump()}"
        + (" (or major)" if compat.required_bump() == "minor" else "")
        + ", or keep the old declaration compatible."
    )
    click.echo("  Nothing was changed. No version bump, no commit, no tag, no release.")
    raise SystemExit(1)


def _refuse_an_invalid_model(feature_path, feature_name) -> None:
    """Stop the release when the feature publishes a model (feature.uvl)
    that a line could not take."""
    from splent_cli.services import feature_model

    problems = feature_model.problems(feature_path, feature_name)
    if not problems:
        return
    click.secho(
        f"  error: a line could not take {feature_model.FEATURE_MODEL}:", fg="red"
    )
    for problem in problems:
        click.secho(f"     {problem}", fg="red")
    click.echo("  Nothing was changed. No version bump, no commit, no tag, no release.")
    raise SystemExit(1)


def _refuse_invalid_requirements(feature_path, namespace, feature_name) -> None:
    """Stop the release, before it changes anything, when the contract it
    would write has a requirement that does not parse (``auth>=soon``).

    The contract is the one the pre-commit hook writes: inferred from the
    source and merged with what is written. A pyproject that does not parse
    is left to the steps that read it, which say so.
    """
    pyproject = Path(feature_path) / "pyproject.toml"
    try:
        data = tomllib.loads(pyproject.read_text())
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return
    written = data.get("tool", {}).get("splent", {}).get("contract", {})
    contract = merge_preserved(
        infer_contract(feature_path, namespace, feature_name),
        written if isinstance(written, dict) else {},
    )
    problems = requirement_problems(contract)
    if not problems:
        return
    click.echo()
    click.secho(
        "  error: these requirements of the contract are not valid, so the "
        "release did not start:",
        fg="red",
    )
    for problem in problems:
        click.secho(f"    {problem}", fg="red")
    click.echo(
        "  Write a short name with an optional PEP 440 specifier, such as "
        '"notes>=1.20.0", in pyproject.toml.\n'
        "  Nothing was changed. No version bump, no commit, no tag, no release."
    )
    raise SystemExit(1)


def _refuse_long_revision_ids(feature_path, feature_name) -> None:
    """Stop the release, before it changes anything, when a migration's
    revision id is longer than alembic_version.version_num holds
    (:func:`revision_id_problems`): no product could apply that release.
    """
    problems = revision_id_problems(feature_path, feature_name)
    if not problems:
        return
    click.echo()
    click.secho(
        f"  error: these revision ids are longer than the {REVISION_ID_MAX} "
        "characters alembic_version.version_num holds, so the release did not "
        "start:",
        fg="red",
    )
    for problem in problems:
        click.secho(f"    {problem}", fg="red")
    click.echo(
        "  The upgrade would run the migration and then fail to record it.\n"
        "  Shorten the revision id, and every down_revision that names it.\n"
        "  Nothing was changed. No version bump, no commit, no tag, no release."
    )
    raise SystemExit(1)


def _refuse_security_findings(feature_path, feature_name) -> None:
    """Stop the release, before it changes anything, when the feature's
    sources build SQL or markup from a variable string, render a template
    from one, or have a template that escapes nothing or runs inline code
    (splent_cli.services.security_scan). --skip-checks does not skip it.
    """
    from splent_cli.services import security_scan

    findings = security_scan.scan_feature(feature_path)
    if not findings:
        return
    click.echo()
    click.secho(
        f"  error: {feature_name} has {len(findings)} SQL or XSS sink(s) the "
        "toolchain refuses, so the release did not start.",
        fg="red",
    )
    security_scan.echo_findings(findings)
    click.echo(
        f"  {security_scan.ALLOW_HINT}\n"
        "  Nothing was changed. No version bump, no commit, no tag, no release."
    )
    raise SystemExit(1)


def _warn_floating_images(feature_path, feature_name) -> None:
    """Say, before the release changes anything, which images the feature's
    compose files run by a tag or ``latest`` instead of a digest. Every product
    that pins this release would build and deploy whatever that name points
    to on the day, so the same version would not be the same service. A
    warning, not a refusal."""
    from splent_cli.utils import image_pins

    findings = image_pins.feature_findings(feature_path)
    if not findings:
        return
    click.echo()
    click.secho(
        f"  WARNING  {feature_name} runs {len(findings)} image(s) that can be "
        "different bytes on every pull, so this release is not reproducible.",
        fg="yellow",
    )
    for finding in findings:
        click.secho(f"    {finding}", fg="yellow")
    click.echo(
        "  Pin each one by version and digest (name:1.2.3@sha256:...), and give a\n"
        "  service that builds its own image pull_policy: build."
    )
    click.echo()


def _interactive() -> bool:
    """Whether someone can answer a prompt on stdin."""
    import sys

    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


def _origin_or(path: str, org: str, repo: str) -> tuple[str, str]:
    """``(org, repo)`` of origin, or the given pair when there is no usable origin."""
    from splent_cli.services import release_dry_run

    found = release_dry_run.read_git_state(path, "v0.0.0").repo
    return tuple(found.split("/", 1)) if found else (org, repo)


def _dry_run(
    *,
    feature_path,
    namespace,
    feature_name,
    version,
    bump,
    channels,
    no_forge,
    no_pypi,
    skip_checks,
    attach,
    workspace,
    neutral=False,
):
    """feature:release --dry-run. Changes nothing, exits 1 if a real run would stop."""
    from splent_cli.services import release_dry_run

    click.echo()
    click.secho(
        "  DRY RUN  nothing will be written, committed, tagged, pushed or uploaded.",
        fg="cyan",
        bold=True,
    )
    if no_forge or no_pypi:
        off = "the forge" if no_forge else "PyPI"
        click.secho(
            f"  {off} is turned off for this rehearsal, as it would be for the "
            "real run.",
            fg="yellow",
        )
    if not channels:
        click.secho("  error: that leaves no channel at all.", fg="red")
        raise SystemExit(1)

    # The tags, the gate and the plan are about the repository the release
    # would push to, which is origin. Before there is one, it is the repository
    # the reference names.
    org, repo_name = _origin_or(feature_path, namespace.replace("_", "-"), feature_name)
    repo = f"{org}/{repo_name}"

    if not version:
        if bump:
            # The unfinished-release check is the gate's job in a rehearsal,
            # where it is reported instead of stopping everything.
            version = release.next_version(
                org, repo_name, bump, path=feature_path, guard=False
            )
        elif _interactive():
            # package=None leaves out the wizard's early copy of the
            # unfinished-release check, as guard=False does above: the
            # rehearsal's gate reports it along with everything else.
            version = release.semver_wizard(
                org,
                repo_name,
                package=None,
                channels=channels,
                resume_target=feature_name,
                path=feature_path,
            )
        else:
            raise click.UsageError(
                "Nobody can answer the version wizard here. Pass the version "
                "(e.g. v1.0.0) or --bump patch|minor|major."
            )

    tag = f"v{version.lstrip('v')}"
    git_state = release_dry_run.read_git_state(feature_path, tag)
    product = context.active_app()

    rehearsal = release_dry_run.rehearse_feature_release(
        feature_path=feature_path,
        namespace=namespace,
        feature_name=feature_name,
        version=version,
        repo=repo,
        git_state=git_state,
        channels=channels,
        skip_checks=skip_checks,
        workspace=workspace,
        product=product,
        attach=attach,
        neutral=neutral,
    )
    if rehearsal.blockers:
        raise SystemExit(1)


cli_command = feature_release
