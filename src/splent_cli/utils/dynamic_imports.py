import os
import sys
import importlib
import click
from dotenv import load_dotenv

import splent_cli
from splent_framework.utils.path_utils import PathUtils
from splent_framework.utils.workspace_env import load_workspace_env

# Precedence: shell environment > product .env > workspace .env.
#
# "Shell" is splent_cli.SHELL_ENV, taken when the package is imported and
# before anything reads a .env. A snapshot taken here would be too late:
# cli.py and the framework have already loaded the workspace .env by the time
# this module is imported, and its values would pass for the shell's and be
# put back over the product's docker/.env.
#
# These keys are the exception. On the host they often come from the
# workspace .env alone, and a product .env carries the container's
# WORKING_DIR=/workspace/, so whatever value they have when the product .env
# is read is kept, wherever it came from.
_HOST_KEYS = ("WORKING_DIR", "SPLENT_APP", "SPLENT_HOST_PROJECT_DIR")

load_workspace_env()

_app_instance = None
_app_failure: BaseException | None = None
_module_cache = None

# The product of context.active_app, read where the framework reads it: the
# app is built for the one in the environment, which load_workspace_env() above has
# just filled from the workspace .env unless the process already had one.
module_name = os.getenv("SPLENT_APP")
dotenv_path = None

# The product env files this process has read, and what reading them changed
# in os.environ: for each key, the value it had before (None when unset) and
# the value the files gave it. reload_product_env undoes exactly that.
_product_env_files: set[str] = set()
_product_env_changes: dict[str, tuple[str | None, str | None]] = {}
# The environment use_product_env asked for, over what docker/.env says.
_chosen_env: str | None = None


def _kept_over_product_env() -> dict:
    """The values a product .env must not replace: what the shell exported
    (as it stands now) and the host keys, wherever they came from."""
    shell = splent_cli.SHELL_ENV
    kept = {k: v for k, v in os.environ.items() if k in shell}
    kept.update({k: os.environ[k] for k in _HOST_KEYS if k in os.environ})
    return kept


def _load_product_env() -> str:
    """Load the product's environment files and return the last one read."""
    before = dict(os.environ)
    path = PathUtils.get_app_env_file()
    kept = _kept_over_product_env()
    if os.path.exists(path):
        _product_env_files.add(os.path.realpath(path))
        # The product's .env beats the workspace .env, hence override=True.
        # But it must never beat the process environment: a product .env
        # carries container paths (WORKING_DIR=/workspace/), and blindly
        # overriding made the CLI unusable from the host, because whatever
        # WORKING_DIR the operator exported was clobbered on import.
        load_dotenv(path, override=True)
        os.environ.update(kept)
        if _chosen_env:
            os.environ["SPLENT_ENV"] = _chosen_env

    # product:deploy marks the product's docker/.env with SPLENT_ENV=prod.
    # The file to read was chosen above, BEFORE that line was read, so the
    # CLI built a production app (ProductionConfig) out of the development
    # .env: no SECRET_KEY, the dev database credentials, and every command
    # that builds the app, down to `splent db:seed --help`, died with
    # "SECRET_KEY must be set in production". While production is what is
    # deployed, its environment is deploy/.env, and the CLI reads it too.
    from splent_cli.services import deploy_bundle

    product_dir = os.path.dirname(os.path.dirname(path))
    deploy_env = deploy_bundle.operator_env_file(product_dir) or ""
    if (
        production_active()
        and deploy_env
        and os.path.realpath(path) != os.path.realpath(deploy_env)
    ):
        _product_env_files.add(os.path.realpath(deploy_env))
        load_dotenv(deploy_env, override=True)
        os.environ.update(kept)
        path = deploy_env

    for key in before.keys() | os.environ.keys():
        now = os.environ.get(key)
        if now != before.get(key):
            original = _product_env_changes.get(key, (before.get(key), None))[0]
            _product_env_changes[key] = (original, now)
    return path


def reload_product_env(written: str) -> None:
    """Read the product's env files again when *written* is one of them.

    The process reads them once, on import, and Compose lets the process
    environment beat --env-file. product:derive merges a new docker/.env and
    starts the stacks from that same process, so a pin moved from nginx 1.2.0
    to 1.6.0 still mounted 1.2.0's template: NGINX_FEATURE_HOST_DIR came from
    the copy taken on import, not from the file.
    """
    if os.path.realpath(written) not in _product_env_files:
        return
    _read_product_env_again()


def use_product_env(env: str) -> None:
    """Read the product's env files for a run in ENV other than production,
    whatever docker/.env says.

    A deployed product's docker/.env says SPLENT_ENV=prod, so the process
    read deploy/.env on import, over the development values. product:up
    --dev writes SPLENT_ENV=dev back only once the feature stacks are up,
    and Compose lets the process environment beat --env-file, so a feature's
    development service started with the production secrets: Redis asked
    for deploy/.env's password and the development app had none.
    """
    global _chosen_env
    if env == "prod" or not production_active():
        return
    _chosen_env = env
    _read_product_env_again()


def _read_product_env_again() -> None:
    """Undo what reading the product's env files changed, and read them again."""
    global dotenv_path
    for key, (original, loaded) in _product_env_changes.items():
        if os.environ.get(key) != loaded:
            continue  # set since by something else, not the files' to undo
        if original is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = original
    _product_env_files.clear()
    _product_env_changes.clear()
    dotenv_path = _load_product_env()


def production_active() -> bool:
    """Whether the product the CLI builds is the production deployment."""
    from splent_cli.services.context import normalize_env

    return normalize_env(os.getenv("SPLENT_ENV")) == "prod"


if module_name:
    dotenv_path = _load_product_env()


def get_app_module():
    global _module_cache
    if not module_name:
        raise RuntimeError(
            "❌ No SPLENT_APP defined, cannot import application module."
        )
    if _module_cache:
        return _module_cache

    # Nothing is installed here. Features are linked by product:derive and
    # installed by the product pipeline; a read-only command such as
    # db:status must never run pip.
    src_path = os.path.join(PathUtils.get_working_dir(), module_name, "src")
    if src_path not in sys.path:
        sys.path.insert(0, src_path)

    try:
        _module_cache = importlib.import_module(module_name)
        return _module_cache
    except ImportError as e:
        raise RuntimeError(f"❌ Failed to import module '{module_name}'\n{e}")


def get_create_app():
    mod = get_app_module()
    if hasattr(mod, "create_app"):
        return mod.create_app
    raise RuntimeError(f"❌ The module '{mod.__name__}' does not define `create_app()`")


def get_create_app_in_testing_mode():
    mod = get_app_module()
    if not hasattr(mod, "create_app"):
        raise RuntimeError(f"❌ The module '{mod.__name__}' no define create_app()")
    return mod.create_app("testing")


def get_app():
    """The product's app, built once per process. An app that could not be
    built is not built again: what failed is raised again, at once, as the
    second attempt took as long to fail the same way (the help asks for it
    for the features' commands and then for the product's)."""
    global _app_instance, _app_failure
    if _app_instance is not None:
        return _app_instance
    if _app_failure is not None:
        raise _app_failure
    from splent_cli.utils import app_elsewhere

    try:
        _app_instance = _build_app()
    except Exception as e:
        _app_failure = e
        missing = app_elsewhere.missing_module(e)
        if module_name and missing:
            app_elsewhere.remember(module_name, missing)
        raise
    if module_name:
        app_elsewhere.forget(module_name)
    return _app_instance


def _build_app():
    # Anything that builds the product's app is about to reach the product's
    # services by name: its database, and the servers its features run. Each
    # product now has a network of its own, so the CLI's container has to be
    # on it. Silent and idempotent; when it cannot be done the command below
    # fails with its own message about the service it could not reach, which
    # is more use than one about networks.
    join_the_products_network()

    create_app = get_create_app()
    try:
        return create_app()
    except RuntimeError as e:
        if "SECRET_KEY" not in str(e):
            raise
        raise click.ClickException(_production_without_deploy_env())


def _production_without_deploy_env() -> str:
    product = module_name or "the product"
    return (
        f"{product} is marked as deployed to production (SPLENT_ENV=prod in "
        f"{product}/docker/.env), but there is no {product}/deploy/.env "
        "to read its SECRET_KEY and database settings from.\n"
        "  Deploy it again (splent product:deploy), or go back to development "
        "(splent product:down --prod, then splent product:up --dev)."
    )


def join_the_products_network() -> None:
    try:
        from splent_cli.services import compose

        if module_name:
            compose.attach_self_to_network(compose.network_name(module_name))
            if production_active():
                # The deploy bundle runs on a network of its own, which
                # Compose creates for its project.
                from splent_cli.services import deploy_bundle

                compose.attach_self_to_network(deploy_bundle.network_name(module_name))
    except Exception:
        pass


def get_current_app_config_value(key: str):
    app = get_create_app_in_testing_mode()
    return app.config.get(key)
