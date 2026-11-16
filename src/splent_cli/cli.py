import contextlib
import importlib
import logging
import os

import click

from splent_framework.utils.workspace_env import load_workspace_env

from splent_cli.services import context
from splent_cli.utils import app_commands_cache, app_elsewhere, command_loader

# From here on os.environ holds the workspace .env as well. What the shell
# itself exported is splent_cli.SHELL_ENV, taken before this line ran.
# Nothing exported is replaced, so a SPLENT_APP given to one command beats
# the selection in the file (context.active_app has the whole rule).
load_workspace_env()

# SPLENT_APP names the product and SPLENT_APP_DIR its folder. Whatever the
# environment or the workspace .env say, the framework this process builds
# and every subprocess and container it starts see the two in step.
try:
    from splent_cli.services import context as _context

    _context.export_app(_context.active_app())
except Exception:  # never stop the CLI from starting over the selection
    pass


@contextlib.contextmanager
def _quiet_unless(debug: bool):
    """The framework's logging muted while the app is built for discovery.

    Discovery runs before every command, including the ones a product that
    is not built yet (selected, not configured or derived) runs while
    getting there. Building its app then fails, and the framework logged
    that failure with a full traceback on every single command, although
    nothing was wrong. The failure is expected there and handled, so the
    framework's logging is muted for the attempt.
    """
    if debug:
        yield
        return
    logging.disable(logging.CRITICAL)
    try:
        yield
    finally:
        logging.disable(logging.NOTSET)


@contextlib.contextmanager
def _held_logs(debug: bool):
    """Hold what is logged while the app is built here, for a command that
    may run in the product's web container instead.

    A build that fails on a package the CLI's image lacks hands the command
    to the web container, which builds the app again and says there all
    the build has to say. What the attempt here logged first (the features'
    warnings, the traceback of the import that failed) came before it, as
    if the command had failed. Yields the records held, which
    :func:`_replay` hands to their loggers when the command does not move
    after all. SPLENT_DEBUG shows them as they happen.
    """
    held: list[tuple[logging.Logger, logging.LogRecord]] = []
    if debug:
        yield held
        return
    handle = logging.Logger.handle

    def hold(logger, record):
        held.append((logger, record))

    logging.Logger.handle = hold
    try:
        yield held
    finally:
        logging.Logger.handle = handle


def _replay(held) -> None:
    """Log what :func:`_held_logs` held, as it would have been logged."""
    for logger, record in held:
        logger.handle(record)


class SPLENTCLI(click.Group):
    """
    Main SPLENT CLI class.

    - Automatically injects the Flask app context for commands marked with `requires_app = True`.
    - Checks DB connectivity for commands marked with `requires_db = True`.
    - Discovers CLI commands contributed by features via ``app.extensions["splent_feature_commands"]``.
    - Discovers the product's own commands, ``product:<name>`` (services/own_commands.py).
    - Displays commands grouped by category for a cleaner, more readable help output.
    """

    # The module of each built-in command not imported yet (see
    # command_loader.install_commands). self.commands holds the imported ones.
    lazy_commands: dict[str, str] = {}
    # What the help listing shows of each built-in, [short help, hidden],
    # kept in the same index, and the key the index was kept under.
    lazy_help: dict[str, list] = {}
    commands_key: str = ""

    def builtin_names(self) -> set[str]:
        """The names of the CLI's own commands, imported or not."""
        return set(self.commands) | set(self.lazy_commands)

    def _builtin(self, name: str | None) -> click.Command | None:
        """The CLI's own command NAME, importing its module the first time."""
        command = self.commands.get(name) if name else None
        if command is not None or name not in self.lazy_commands:
            return command
        try:
            module = importlib.import_module(self.lazy_commands[name])
            for found in command_loader.commands_of(module):
                self.add_command(found)
                self.lazy_commands.pop(found.name, None)
        except Exception:
            pass
        if name not in self.commands:
            # A module that no longer imports, or no longer has the command.
            # The full load reports it the way it always did, and with the
            # index gone the next runs load everything until it is fixed.
            self.lazy_commands = {}
            self.lazy_help = {}
            command_loader.forget_index()
            command_loader.load_commands(self)
        return self.commands.get(name)

    def _may_belong_to_a_feature(self, name: str | None) -> bool:
        """Whether only the product's app can say what command NAME is.

        Feature commands are found by building the app, which takes a second
        or more, so it is built only for a ``feature:`` name the CLI has no
        command of its own for, or for one of the CLI's whose short name is a
        feature the product declares (get_command says why that one goes to
        the feature).
        """
        if not name or not name.startswith("feature:"):
            return False
        if name not in self.builtin_names():
            return True
        declared = _declared_feature_names()
        return declared is None or name[len("feature:") :] in declared

    # ── Feature-contributed commands ──────────────────────────────

    def _load_feature_commands(self) -> dict[str, click.BaseCommand]:
        """Return ``{"feature:<name>": click.Group, ...}`` from the Flask app.

        Each feature that defines CLI commands gets a Click Group registered
        as ``feature:<short_name>``.  Individual commands become subcommands::

            splent feature:mail config
            splent feature:mail check --to user@example.com

        Commands are only available when a product is active and the app can
        be built, which is not tried again where it failed for a missing
        package (utils.app_elsewhere). On any failure the result is an empty
        dict, and built-in CLI commands are never affected.
        """
        if hasattr(self, "_feature_cmds_cache"):
            return self._feature_cmds_cache

        self._feature_cmds_cache: dict[str, click.BaseCommand] = {}
        if app_elsewhere.lacks_packages(context.active_app()):
            return self._feature_cmds_cache
        debug = bool(os.getenv("SPLENT_DEBUG"))
        try:
            with _quiet_unless(debug):
                from splent_cli.utils.dynamic_imports import get_app

                app = get_app()
                with app.app_context():
                    registry = app.extensions.get("splent_feature_commands", {})
                    for feature_short, commands in registry.items():
                        cmd_names = ", ".join(c.name for c in commands if c.name)
                        group = click.Group(
                            name=f"feature:{feature_short}",
                            help=f"Commands contributed by splent_feature_{feature_short}.",
                            short_help=f"Subcommands: {cmd_names}"
                            if cmd_names
                            else f"Commands from splent_feature_{feature_short}.",
                        )
                        group.requires_app = True  # type: ignore[attr-defined]
                        for cmd in commands:
                            group.add_command(cmd)
                        self._feature_cmds_cache[group.name] = group
            self._app_built = True
        except Exception as e:
            if debug:
                click.secho(
                    f"  ⚠ Feature commands not loaded: {e}", fg="yellow", err=True
                )
        return self._feature_cmds_cache

    def load_own_commands(self):
        """The product's own commands, ``product:<name>``, as an
        :class:`~splent_cli.services.own_commands.OwnCommands`.

        Found like a feature's: once the product's app is built, which
        fails quietly here for a product that cannot be built yet. The
        CLI's own product:* commands win over a product's.
        """
        if hasattr(self, "_own_cmds_cache"):
            return self._own_cmds_cache

        from splent_cli.services import own_commands

        self._own_cmds_cache = own_commands.NONE
        if app_elsewhere.lacks_packages(context.active_app()):
            return self._own_cmds_cache
        debug = bool(os.getenv("SPLENT_DEBUG"))
        try:
            with _quiet_unless(debug):
                from splent_cli.utils.dynamic_imports import get_app

                app = get_app()
                with app.app_context():
                    self._own_cmds_cache = own_commands.collect(
                        context.active_app(), self.builtin_names()
                    )
            self._app_built = True
        except Exception as e:
            if debug:
                click.secho(
                    f"  ⚠ Product commands not loaded: {e}", fg="yellow", err=True
                )
        return self._own_cmds_cache

    def get_command(self, ctx, cmd_name):
        # "feature:<short>" belongs to the feature called <short> whenever the
        # product installs one. Built-ins win everywhere else.
        #
        # Without this rule a feature can be silently unreachable: the CLI
        # ships feature:search for finding features in the marketplace, and a
        # product installing splent_feature_search got that command instead of
        # its own, with nothing said. The feature's name is not something the
        # CLI gets to reserve, and the built-in has an unambiguous name of its
        # own (marketplace:search) for the case where it loses.
        if self._may_belong_to_a_feature(cmd_name):
            feat_cmds = self._load_feature_commands()
            if cmd_name in feat_cmds:
                return feat_cmds[cmd_name]
        command = self._builtin(cmd_name)
        # "product:<name>" is the product's only where the CLI has no
        # command of that name, so asking for a built-in never imports it.
        if command is None and cmd_name and cmd_name.startswith("product:"):
            command = self.load_own_commands().commands.get(cmd_name)
        return command

    def _app_listing(self) -> dict[str, dict[str, list]]:
        """What the help shows of the commands the product's app gives the
        CLI: ``feature`` and ``own``, each name to [short help, hidden].

        Kept between runs (utils.app_commands_cache), so the help builds the
        app only when something the listing was read from has changed.
        """
        if hasattr(self, "_app_listing_cache"):
            return self._app_listing_cache
        product = context.active_app()
        listing = cache_key = None
        if product and not hasattr(self, "_feature_cmds_cache"):
            try:
                cache_key = app_commands_cache.key(product, self.commands_key)
                listing = app_commands_cache.read(product, cache_key)
            except Exception:
                cache_key = None
        if listing is None:
            feat = self._load_feature_commands()
            own = self.load_own_commands().commands
            listing = {
                "feature": {n: command_loader.listed(c) for n, c in feat.items()},
                "own": {n: command_loader.listed(c) for n, c in own.items()},
            }
            if cache_key is not None and getattr(self, "_app_built", False):
                packages = [f"{ns}.{name}" for ns, name in _declared_features() or ()]
                app_commands_cache.write(
                    product, cache_key, [*packages, product], listing
                )
        self._app_listing_cache = listing
        return listing

    def _shown(self, name: str) -> list | None:
        """[short help, hidden] of command NAME, the one get_command gives,
        without importing it where the listing was kept."""
        app = self._app_listing()
        if name in app["feature"]:
            return app["feature"][name]
        if name in self.commands:
            return command_loader.listed(self.commands[name])
        if name in self.lazy_help:
            return self.lazy_help[name]
        if name in app["own"]:
            return app["own"][name]
        command = self._builtin(name)
        return command_loader.listed(command) if command is not None else None

    def list_commands(self, ctx):
        builtin = sorted(self.builtin_names())
        app = self._app_listing()
        feat = sorted(app["feature"])
        own = sorted(app["own"])
        # A name a feature claimed is listed once, as the feature's.
        return [name for name in builtin if name not in feat] + feat + own

    # ── App context injection ─────────────────────────────────────

    def _delegate_to_the_product(self, ctx) -> None:
        """Run this command in the product's web container, and exit with its
        code; return when that container is not running.

        Called only when the app cannot be built here: building it imports
        what the features declare, which the product's image installs and the
        CLI's may not (see services/web_container.py).
        """
        from splent_cli.services import web_container

        product = context.active_app()
        if not product or web_container.is_product_container():
            return
        if not web_container.running(web_container.name(product)):
            return
        argv = [*ctx.protected_args, *ctx.args]
        raise SystemExit(web_container.delegate(product, argv))

    def _needs_the_app(self, ctx, cmd_name: str | None) -> bool:
        """Whether running CMD_NAME builds the product's app: to find the
        command, as for a feature's or the product's own, or to run it."""
        if not cmd_name:
            return False
        if self._may_belong_to_a_feature(cmd_name):
            return True
        command = self._builtin(cmd_name)
        if command is None:
            return cmd_name.startswith("product:")
        return bool(getattr(command, "requires_app", False)) and not (
            self._asks_for_help(ctx, command)
        )

    @staticmethod
    def _asks_for_help(ctx, command) -> bool:
        """Whether click answers this call with the command's help.

        The help needs no app, and building one took a second, and as long
        again to find out the database was down. Scripts ask for it to find
        out whether a command exists.
        """
        names = set(command.get_help_option_names(ctx))
        for arg in [*ctx.protected_args[1:], *ctx.args]:
            if arg == "--":
                return False
            if arg in names:
                return True
        return False

    def invoke(self, ctx):
        # Importing it reads the product's env files into os.environ, which
        # every command reads its settings from.
        from splent_cli.utils import dynamic_imports

        cmd_name = ctx.protected_args[0] if ctx.protected_args else None

        # Where the app could not be built here last time for a package
        # the features need, building it again only to fail the same way
        # took seconds before the command went to the web container anyway.
        if app_elsewhere.lacks_packages(context.active_app()) and self._needs_the_app(
            ctx, cmd_name
        ):
            self._delegate_to_the_product(ctx)

        command = self.get_command(ctx, cmd_name)

        # A feature's commands, and the product's own, are only found by
        # building the app, so here they may be missing although the
        # product has them.
        if (
            command is None
            and cmd_name
            and cmd_name.startswith(("feature:", "product:"))
        ):
            self._delegate_to_the_product(ctx)

        if (
            command
            and getattr(command, "requires_app", False)
            and not self._asks_for_help(ctx, command)
        ):
            from splent_cli.utils.dynamic_imports import get_app
            from splent_cli.utils.db_utils import check_db_connection

            # The environment a command that boots the app builds it in when
            # nothing says which (utils.decorators.boots_the_app).
            boot_env = getattr(command, "boot_env", None)
            if boot_env:
                os.environ.setdefault("SPLENT_ENV", boot_env)

            # For another product than the selection the CLI's container stays
            # on the selection's network (compose.attach_self_to_network), so
            # what reaches this product's services runs where they are.
            if context.is_override():
                self._delegate_to_the_product(ctx)

            debug = bool(os.getenv("SPLENT_DEBUG"))
            try:
                with _held_logs(debug) as held:
                    app = get_app()
            except Exception as exc:
                missing = app_elsewhere.missing_module(exc)
                if missing is None:
                    _replay(held)
                    raise
                # Only then: where the app builds here, the command runs here
                # with the tools the CLI image has (ruff formats migrations).
                # The web container builds it again and logs what it logs.
                self._delegate_to_the_product(ctx)
                product = context.active_app() or "The product"
                raise click.ClickException(
                    f"{product}'s features need {missing}, which the product's "
                    "image installs and the CLI's does not.\n"
                    "  Start the product (splent product:up --dev) and run the "
                    "command again: it then runs in the product's web container."
                ) from exc
            _replay(held)
            if getattr(command, "requires_db", False):
                if not check_db_connection(app):
                    raise SystemExit(1)
            with app.app_context():
                return super().invoke(ctx)

        if command and getattr(command, "reaches_product_services", False):
            dynamic_imports.join_the_products_network()

        return super().invoke(ctx)

    def format_commands(self, ctx, formatter):
        """Group SPLENT commands by category in the CLI help output."""
        all_cmds = self.list_commands(ctx)
        feat_cmds = self._app_listing()["feature"]
        own_cmds = self._app_listing()["own"]
        groups = {
            "🗂️ Workspace": [cmd for cmd in all_cmds if cmd.startswith("workspace:")],
            "🌿 Feature Management": [
                cmd
                for cmd in all_cmds
                if cmd.startswith("feature:") and cmd not in feat_cmds
            ],
            "🏗️ Product Management": [
                cmd
                for cmd in all_cmds
                if cmd.startswith("product:") and cmd not in own_cmds
            ],
            "🧬 SPL & Variability": [
                cmd for cmd in all_cmds if cmd.startswith(("spl:", "uvl:"))
            ],
            "🛒 Marketplace": [
                cmd
                for cmd in all_cmds
                # login/logout/whoami are bare on purpose (docker-login
                # ergonomics), so they are listed by name next to the
                # namespaced marketplace commands they belong with.
                if cmd.startswith("marketplace:")
                or cmd in ("login", "logout", "whoami")
            ],
            "🧱 Database": [cmd for cmd in all_cmds if cmd.startswith("db:")],
            "💾 Cache": [cmd for cmd in all_cmds if cmd.startswith("cache:")],
            "🔍 Checks": [cmd for cmd in all_cmds if cmd.startswith("check:")],
            "📦 Export": [cmd for cmd in all_cmds if cmd.startswith("export:")],
            "🚀 Release": [cmd for cmd in all_cmds if cmd.startswith("release:")],
            "🧰 Utilities": [
                cmd
                for cmd in all_cmds
                if cmd.startswith(("clear:", "command:", "env:", "env"))
                or cmd in ("doctor", "tokens:setup", "version")
            ],
            "🐍 Development & QA": [
                cmd
                for cmd in all_cmds
                if cmd in ("lint", "coverage", "selenium", "locust", "locust:stop")
            ],
            "🔌 Feature Commands": [cmd for cmd in all_cmds if cmd in feat_cmds],
            "🔌 Product Commands": [cmd for cmd in all_cmds if cmd in own_cmds],
        }
        total = 0
        for title, cmds in groups.items():
            if not cmds:
                continue

            with formatter.section(f"{title} ({len(cmds)})"):
                rows = []
                for cmd_name in sorted(cmds):
                    shown = self._shown(cmd_name)
                    if shown is None or shown[1]:
                        continue
                    rows.append((cmd_name, shown[0]))
                if rows:
                    formatter.write_dl(rows)
            total += len(cmds)

        formatter.write(f"\n  {total} commands available.\n")


def _declared_feature_names() -> set[str] | None:
    """The short names of the features the active product declares, in any
    environment, or None when they cannot be read."""
    declared = _declared_features()
    if declared is None:
        return None
    return {name.removeprefix("splent_feature_") for _, name in declared}


def _declared_features() -> list[tuple[str, str]] | None:
    """(namespace, name) of each feature the active product declares, in any
    environment, or None when they cannot be read."""
    product = context.active_app()
    if not product:
        return []
    try:
        from splent_cli.utils.feature_utils import (
            load_product_pyproject,
            parse_feature_entry,
            read_all_feature_entries,
        )
        from splent_cli.utils.path_utils import PathUtils

        data = load_product_pyproject(
            os.path.join(PathUtils.get_working_dir(), product)
        )
        return [
            parse_feature_entry(entry)[:2] for entry in read_all_feature_entries(data)
        ]
    except Exception:
        return None


@click.group(cls=SPLENTCLI)
def cli():
    """Command-line interface for managing SPLENT products, features, environments, and development workflows."""
    pass


command_loader.install_commands(cli)


if __name__ == "__main__":
    cli()
