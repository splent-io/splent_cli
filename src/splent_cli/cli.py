import contextlib
import logging
import os

import click
from dotenv import load_dotenv

from splent_cli.services import context
from splent_cli.utils.command_loader import load_commands

# From here on os.environ holds the workspace .env as well. What the shell
# itself exported is splent_cli.SHELL_ENV, taken before this line ran.
# Nothing exported is replaced, so a SPLENT_APP given to one command beats
# the selection in the file (context.active_app has the whole rule).
load_dotenv()


def _missing_module(exc: BaseException) -> str | None:
    """The module whose absence made building the app fail, if that is why."""
    while exc is not None:
        if isinstance(exc, ModuleNotFoundError) and exc.name:
            return exc.name
        exc = exc.__cause__ or exc.__context__
    return None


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

    # ── Feature-contributed commands ──────────────────────────────

    def _load_feature_commands(self) -> dict[str, click.BaseCommand]:
        """Return ``{"feature:<name>": click.Group, ...}`` from the Flask app.

        Each feature that defines CLI commands gets a Click Group registered
        as ``feature:<short_name>``.  Individual commands become subcommands::

            splent feature:mail config
            splent feature:mail check --to user@example.com

        Commands are only available when a product is active and the app can
        be built.  On any failure the result is an empty dict — built-in CLI
        commands are never affected.
        """
        if hasattr(self, "_feature_cmds_cache"):
            return self._feature_cmds_cache

        self._feature_cmds_cache: dict[str, click.BaseCommand] = {}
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
        debug = bool(os.getenv("SPLENT_DEBUG"))
        try:
            with _quiet_unless(debug):
                from splent_cli.utils.dynamic_imports import get_app

                app = get_app()
                with app.app_context():
                    self._own_cmds_cache = own_commands.collect(
                        context.active_app(), set(self.commands)
                    )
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
        feat_cmds = self._load_feature_commands()
        if cmd_name in feat_cmds:
            return feat_cmds[cmd_name]
        command = super().get_command(ctx, cmd_name)
        # "product:<name>" is the product's only where the CLI has no
        # command of that name, so asking for a built-in never imports it.
        if command is None and cmd_name and cmd_name.startswith("product:"):
            command = self.load_own_commands().commands.get(cmd_name)
        return command

    def list_commands(self, ctx):
        builtin = super().list_commands(ctx)
        feat = sorted(self._load_feature_commands().keys())
        own = sorted(self.load_own_commands().commands)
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

    def invoke(self, ctx):
        cmd_name = ctx.protected_args[0] if ctx.protected_args else None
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

        if command and getattr(command, "requires_app", False):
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
                missing = _missing_module(exc)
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

        return super().invoke(ctx)

    def format_commands(self, ctx, formatter):
        """Group SPLENT commands by category in the CLI help output."""
        all_cmds = self.list_commands(ctx)
        feat_cmds = self._load_feature_commands()
        own_cmds = self.load_own_commands().commands
        groups = {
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
                    cmd = self.get_command(ctx, cmd_name)
                    if cmd is None or cmd.hidden:
                        continue
                    rows.append((cmd_name, cmd.get_short_help_str()))
                if rows:
                    formatter.write_dl(rows)
            total += len(cmds)

        formatter.write(f"\n  {total} commands available.\n")


@click.group(cls=SPLENTCLI)
def cli():
    """Command-line interface for managing SPLENT products, features, environments, and development workflows."""
    pass


# Automatically load all command modules
load_commands(cli)


if __name__ == "__main__":
    cli()
