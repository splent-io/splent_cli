"""
The keys a product's [tool.splent.layout.menu] names, checked against the
menu entries its features register (product:validate, phase 5).

A key in hide or order that no entry has is ignored when the shell draws
the menus, so a typo, or a feature that left the product, hides nothing and
nobody is told. The entries exist only once every feature's init_feature
has run, so the check builds the product's app: in a process of its own, so
that the app's logging and imports stay out of the command that asked, and
in the product's web container when the features need packages this
container does not have (see services/web_container.py).

A key that only a feature of features_dev registers is not unknown: it has
an entry in development and none in production, which is what the product
declared, and the same goes for features_prod. The app is built for one
environment, so the entries of the other one's features are read from their
source. A key no feature registers, while one of those has no local copy
to read, was not checked rather than found unknown.

    python -m splent_cli.utils.menu_keys

builds the app of SPLENT_APP and prints what collect() found, as JSON, on a
line of its own after REPORT_PREFIX. The keys checked are those of the table
in LAYOUT_ENV, the one the CLI read, or else the app's own.
"""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass, field

MODULE = "splent_cli.utils.menu_keys"
REPORT_PREFIX = "SPLENT_MENU_REPORT "
LAYOUT_ENV = "SPLENT_MENU_LAYOUT"
ENVIRONMENTS = ("dev", "prod")

# Building the app imports every feature; a product whose boot hangs on a
# server it cannot reach must not hang product:validate with it.
BOOT_TIMEOUT = 300

# register_menu_item("key", ...) and register_user_menu_item(key="key", ...),
# as features write them in init_feature.
_REGISTRATION = re.compile(
    r"register_(?:user_)?menu_item\(\s*(?:key\s*=\s*)?(['\"])([^'\"\n]+)\1"
)


class Unavailable(Exception):
    """The app could not be built to check the keys. The message says why."""


@dataclass
class MenuCheck:
    """What phase 5 reports about the keys of [tool.splent.layout.menu]."""

    hide: list[str]
    order: list[str]
    unknown: list[str] = field(default_factory=list)
    # key -> (environments where it has an entry, features that register it)
    env_only: dict[str, tuple[list[str], list[str]]] = field(default_factory=dict)
    # key -> features of one environment the app did not load and whose
    # source could not be read, for a key no other feature registers: it
    # may still be theirs, so it was not checked.
    unchecked: dict[str, list[str]] = field(default_factory=dict)
    container: str | None = None

    @property
    def named(self) -> list[str]:
        return sorted(set(self.hide) | set(self.order))


# ── The product's table ──────────────────────────────────────────────


def layout_table(data: dict) -> dict:
    """``{"hide": [...], "order": {...}}`` from a parsed pyproject.toml.

    Read with the framework's own parser, so a table the boot would refuse
    is refused here with the same reason (ValueError). A framework older
    than the menu registry ignores the table, and it is read as written.
    """
    raw = data.get("tool", {}).get("splent", {}).get("layout", {})
    raw = raw.get("menu") if isinstance(raw, dict) else None
    try:
        from splent_framework.nav.menu_registry import parse_layout_menu
    except ImportError:
        raw = raw if isinstance(raw, dict) else {}
        hide = raw.get("hide", [])
        order = raw.get("order", {})
        return {
            "hide": [k for k in hide if isinstance(k, str)]
            if isinstance(hide, list)
            else [],
            "order": dict(order) if isinstance(order, dict) else {},
        }
    return parse_layout_menu(raw)


# ── In the product's environment ─────────────────────────────────────


def _missing_module(exc: BaseException | None) -> str | None:
    """The module whose absence made building the app fail, if that is why."""
    while exc is not None:
        if isinstance(exc, ModuleNotFoundError) and exc.name:
            return exc.name
        exc = exc.__cause__ or exc.__context__
    return None


def _snapshot(menus) -> dict:
    """{key: (sidebar entry, user menu entry)}, the objects themselves."""
    entries = {item.key: (item, None) for item in menus.get_menu_items()}
    for item in menus.get_user_menu_items():
        entries[item.key] = (entries.get(item.key, (None, None))[0], item)
    return entries


def _registered_by(before: dict, after: dict) -> list[str]:
    """The keys whose entries were registered between the two snapshots.

    Compared by identity: registering a key again, as a refiner does with
    its base's, makes a new entry under the same key.
    """
    keys = []
    for key, (item, user_item) in after.items():
        old_item, old_user_item = before.get(key, (None, None))
        if old_item is not item or old_user_item is not user_item:
            keys.append(key)
    return keys


def collect(build_app=None, layout: dict | None = None) -> dict:
    """Build the product's app and report its menu keys, as plain data.

    ``loaded`` lists the features the app loaded, ``named`` the keys of
    ``layout`` (a parsed [tool.splent.layout.menu]; the app's own when
    None), ``unknown`` those of them no entry has, and ``owners`` the
    features that registered each named key, told apart by wrapping the
    step of the boot that runs init_feature. When the app cannot be built,
    ``ok`` is False, ``error`` says why and ``missing`` names the package it
    lacked, if that was the reason.

    ``build_app`` builds the app; the product's create_app() by default.
    """
    try:
        from splent_framework.nav import menu_registry as menus

        menus.unknown_menu_keys  # noqa: B018 - 1.20.0 brought the registry
    except (ImportError, AttributeError):
        return {
            "ok": False,
            "error": "the framework this product runs has no menu registry, "
            "which splent_framework 1.20.0 brought",
            "missing": None,
        }
    from splent_framework.managers.feature_loader import FeatureIntegrator

    if build_app is None:
        from splent_cli.utils.dynamic_imports import get_app as build_app

    loaded: list[str] = []
    owners: dict[str, list[str]] = {}
    integrate = FeatureIntegrator.integrate

    def integrate_and_record(self, module, import_name):
        before = _snapshot(menus)
        try:
            return integrate(self, module, import_name)
        finally:
            feature = import_name.rsplit(".", 1)[-1]
            loaded.append(feature)
            for key in _registered_by(before, _snapshot(menus)):
                owners.setdefault(key, []).append(feature)

    FeatureIntegrator.integrate = integrate_and_record
    try:
        app = build_app()
    except Exception as e:  # noqa: BLE001 - every failure is reported
        return {
            "ok": False,
            "error": str(e).strip() or type(e).__name__,
            "missing": _missing_module(e),
        }
    finally:
        FeatureIntegrator.integrate = integrate

    if layout is None:
        layout = menus.layout_menu(app)
    named = sorted(set(layout.get("hide", [])) | set(layout.get("order", {})))
    return {
        "ok": True,
        "env": os.getenv("SPLENT_ENV") or "",
        "loaded": loaded,
        "named": named,
        "unknown": menus.unknown_menu_keys(app, layout),
        "owners": {key: owners[key] for key in named if key in owners},
    }


def main() -> int:
    raw = os.getenv(LAYOUT_ENV)
    report = collect(layout=json.loads(raw) if raw else None)
    sys.stdout.flush()
    print(REPORT_PREFIX + json.dumps(report), flush=True)
    return 0


# ── From the CLI ─────────────────────────────────────────────────────


def _run(cmd: list[str], *, where: str, timeout: float, env=None) -> dict:
    """The report the command prints. Raises Unavailable without one."""
    import click

    from splent_cli.utils.proc import CommandTimeout, run

    try:
        result = run(cmd, check=False, capture=True, timeout=timeout, env=env)
    except CommandTimeout:
        raise Unavailable(f"building the app {where} took longer than {timeout}s")
    except click.ClickException as e:
        raise Unavailable(e.format_message())
    for line in reversed((result.stdout or "").splitlines()):
        if line.startswith(REPORT_PREFIX):
            try:
                return json.loads(line[len(REPORT_PREFIX) :])
            except ValueError:
                break
    output = (result.stderr or result.stdout or "").strip()
    if "No module named" in output and MODULE in output:
        raise Unavailable(
            f"the CLI {where} cannot check menu keys, it needs splent_cli "
            "1.37.0 or later"
        )
    last = output.splitlines()[-1] if output else f"exit {result.returncode}"
    raise Unavailable(f"building the app {where} failed: {last}")


def _child_env(product: str, layout: str) -> dict:
    """The environment of the process that builds the app here.

    What the shell exported, not os.environ: this process has read the
    workspace .env by now, and handed down as if exported its values would
    beat the product's .env there (see dynamic_imports). The keys that
    locate the product are kept wherever they came from, as there.
    """
    import splent_cli

    env = dict(splent_cli.SHELL_ENV)
    for key in ("WORKING_DIR", "SPLENT_APP", "SPLENT_HOST_PROJECT_DIR"):
        if key in os.environ:
            env[key] = os.environ[key]
    env["SPLENT_APP"] = product
    env[LAYOUT_ENV] = layout
    return env


def _web_container_running(container: str) -> bool:
    import click

    from splent_cli.services import web_container

    try:
        return web_container.running(container)
    except click.ClickException:  # no docker here
        return False


def _lacked_packages_mark(product: str) -> str:
    """The file that says the app of ``product`` could not be built here,
    last time, for a package the features need."""
    import hashlib

    from splent_cli.utils.user_cache import user_cache_path

    key = hashlib.sha256(f"{sys.executable}\0{product}".encode()).hexdigest()
    return user_cache_path("menus-built-in-container", key[:16])


def _exec_command(container: str, product: str, table: str) -> list[str]:
    from splent_cli.services import web_container

    # As the workspace's owner, as the tests run there: the build imports
    # every feature, and as root its bytecode stayed root's in their copies.
    return [
        "docker",
        "exec",
        "-i",
        *web_container.workspace_user(container),
        "-e",
        f"SPLENT_APP={product}",
        "-e",
        f"{LAYOUT_ENV}={table}",
        container,
        "bash",
        "-lc",
        f"python -m {MODULE}",
    ]


def run_report(
    product: str, layout: dict, *, timeout: float = BOOT_TIMEOUT
) -> tuple[dict, str | None]:
    """collect() for ``product`` and the parsed ``layout``, and the
    container it ran in (None: here).

    It runs here first. When the app cannot be built here for a package the
    features need, it runs again in the product's web container, if that
    container is up. A product whose app could not be built here last time
    is built in both places at once, and the report from here still wins
    when it can be built here now. Raises Unavailable when no report comes
    back.
    """
    from splent_cli.services import web_container

    table = json.dumps(layout)
    here = [sys.executable, "-m", MODULE]
    env = _child_env(product, table)
    container = (
        None if web_container.is_product_container() else (web_container.name(product))
    )
    mark = _lacked_packages_mark(product)

    if container and os.path.exists(mark) and _web_container_running(container):
        from splent_cli.utils import background

        there = background.start(
            _run,
            _exec_command(container, product, table),
            where=f"in {container}",
            timeout=timeout,
        )
        report = _run(here, where="here", timeout=timeout, env=env)
        if report.get("ok") or not report.get("missing"):
            _forget(mark)
            return report, None
        return there.result(), container

    report = _run(here, where="here", timeout=timeout, env=env)
    if report.get("ok") or not report.get("missing"):
        return report, None
    if container is None:
        return report, None
    _remember(mark)
    if not _web_container_running(container):
        return report, None
    return _run(
        _exec_command(container, product, table),
        where=f"in {container}",
        timeout=timeout,
    ), container


def _remember(mark: str) -> None:
    from splent_cli.utils.user_cache import write_atomically

    write_atomically(mark, b"")


def _forget(mark: str) -> None:
    try:
        os.remove(mark)
    except OSError:
        pass


# ── Verdict ──────────────────────────────────────────────────────────


def _feature_names(data: dict, env: str | None = None) -> list[tuple[str, str]]:
    """(entry, package name) for each feature the product loads in ``env``
    (None: the base list alone)."""
    from splent_cli.utils.feature_utils import (
        parse_feature_entry,
        read_features_from_data,
    )

    return [
        (entry, parse_feature_entry(entry)[1])
        for entry in read_features_from_data(data, env)
    ]


def _registered_keys(workspace: str, product_dir: str, entry: str) -> set[str] | None:
    """The menu keys a feature's source registers, read without importing it,
    or None when there is no local copy of it."""
    from splent_cli.utils.refinement_facts import product_source

    package = product_source(workspace, product_dir, entry).package_dir()
    if package is None:
        return None
    keys: set[str] = set()
    for root, dirs, files in os.walk(package):
        dirs[:] = [d for d in dirs if d not in ("tests", "__pycache__")]
        for name in files:
            if not name.endswith(".py"):
                continue
            try:
                with open(os.path.join(root, name), encoding="utf-8") as f:
                    text = f.read()
            except (OSError, UnicodeDecodeError):
                continue
            keys.update(m.group(2) for m in _REGISTRATION.finditer(text))
    return keys


def classify(
    report: dict,
    data: dict,
    workspace: str,
    product_dir: str,
    container: str | None = None,
) -> MenuCheck:
    """Sort the named keys of a collect() report into the phase's verdict.

    A key has an entry in an environment when a feature of the base list
    registers it, or a feature of that environment's list does. Features
    of an environment the app was not built for are read from source, and
    a key with no entry is unknown only when every one of them was read.
    """
    layout = layout_table(data)
    check = MenuCheck(
        hide=list(layout["hide"]), order=sorted(layout["order"]), container=container
    )
    base = {name for _, name in _feature_names(data)}
    by_env = {
        env: [(e, n) for e, n in _feature_names(data, env) if n not in base]
        for env in ENVIRONMENTS
    }
    loaded = set(report.get("loaded", []))
    owners = report.get("owners", {})
    unknown_here = set(report.get("unknown", []))

    read: dict[str, set[str] | None] = {}

    def registered(entry: str) -> set[str] | None:
        if entry not in read:
            read[entry] = _registered_keys(workspace, product_dir, entry)
        return read[entry]

    for key in report.get("named", []):
        if key not in unknown_here and not owners.get(key):
            # Registered outside every init_feature, so by no feature in
            # particular: it has an entry wherever the app is built.
            continue
        homes: dict[str, set[str]] = {}
        for feature in owners.get(key, []):
            envs = [
                env for env in ENVIRONMENTS if feature in {n for _, n in by_env[env]}
            ]
            for env in envs or ENVIRONMENTS:
                homes.setdefault(env, set()).add(feature)
        unread: set[str] = set()
        for env in ENVIRONMENTS:
            if env in homes:
                continue
            for entry, name in by_env[env]:
                if name in loaded:
                    continue
                keys = registered(entry)
                if keys is None:
                    unread.add(name)
                elif key in keys:
                    homes.setdefault(env, set()).add(name)
        if not homes and unread:
            check.unchecked[key] = sorted(unread)
        elif not homes:
            check.unknown.append(key)
        elif len(homes) < len(ENVIRONMENTS):
            features = sorted(set().union(*homes.values()))
            check.env_only[key] = (sorted(homes), features)
    return check


if __name__ == "__main__":
    raise SystemExit(main())
