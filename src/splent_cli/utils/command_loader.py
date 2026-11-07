import copy
import hashlib
import importlib
import json
import os
import sys

import click


def _missing_dependency(exc: Exception) -> str | None:
    """The third-party package a command needs and cannot find.

    A ModuleNotFoundError naming something outside splent means the
    environment is missing a declared dependency, which is a different
    problem from a broken command and has a single fix. Anything else is
    reported as-is.
    """
    if not isinstance(exc, ModuleNotFoundError) or not exc.name:
        return None
    root = exc.name.split(".")[0]
    if root.startswith("splent"):
        return None
    return root


def _commands_root() -> str:
    """The commands package of the CLI that is running.

    Modules are imported as ``splent_cli.commands.<...>`` from the installed
    package, so they must be listed from that same package. A workspace
    checkout of splent_cli may be older, newer or partial, and walking it
    would hide commands or warn about modules that do not exist here.
    """
    import splent_cli.commands

    return os.path.dirname(os.path.abspath(splent_cli.commands.__file__))


def old_name(name: str, command: click.Command) -> click.Command:
    """COMMAND under the name it used to have, out of the help listing, so the
    scripts and CI workflows already written against that name keep working."""
    alias = copy.copy(command)
    alias.name = name
    alias.hidden = True
    return alias


def _module_names(commands_path: str) -> list[str]:
    """Every command module under COMMANDS_PATH, in the order they load."""
    names = []
    for root, _, files in os.walk(commands_path):
        for file in files:
            if file.endswith(".py") and not file.startswith("__"):
                rel_path = os.path.relpath(os.path.join(root, file), commands_path)
                names.append(
                    "splent_cli.commands." + rel_path.replace(os.sep, ".")[:-3]
                )
    return names


def commands_of(module) -> list[click.Command]:
    """The commands a command module gives the CLI.

    An explicit declaration wins when present: ``cli_commands`` may name one
    command, or several when a command answers to more than one name.
    Otherwise every Click command in the module counts.
    """
    declared = getattr(module, "cli_commands", None)
    if declared is None:
        declared = getattr(module, "cli_command", None)
    if declared is not None:
        commands = declared if isinstance(declared, (list, tuple)) else [declared]
        found = [c for c in commands if isinstance(c, click.Command)]
        if found:
            return found
    return [
        attr
        for attr in (getattr(module, name) for name in dir(module))
        if isinstance(attr, click.Command)
    ]


def load_commands(cli_group) -> tuple[dict[str, str], bool]:
    """Import every command module and add its commands to CLI_GROUP.

    Returns the module each command name came from, and whether every module
    imported. The index is only worth keeping when they all did.
    """
    commands_path = _commands_root()
    # Missing package -> the commands it made unavailable. Several commands
    # import the same package, so reporting each one separately prints the
    # same line over and over on every invocation.
    missing_deps: dict[str, list[str]] = {}
    index: dict[str, str] = {}
    complete = True

    for module_name in _module_names(commands_path):
        try:
            module = importlib.import_module(module_name)
        except Exception as e:
            complete = False
            dependency = _missing_dependency(e)
            if dependency:
                missing_deps.setdefault(dependency, []).append(module_name)
            else:
                click.secho(f"⚠  Skipping {module_name}: {e}", fg="yellow", err=True)
            if os.getenv("SPLENT_DEBUG"):
                import traceback

                traceback.print_exc()
            continue

        for command in commands_of(module):
            cli_group.add_command(command)
            index[command.name] = module_name

    _report_missing_dependencies(missing_deps)
    return index, complete


# ── Index of command names ─────────────────────────────────────────
#
# Importing all 150-odd command modules took most of a second on every
# invocation, mostly in the third-party packages a few of them import (Alembic
# for the db:* commands). The CLI only needs the one module of the command it
# runs, and Click asks for it by name, so the names are kept in an index that
# says which module defines each. It lives in the user's cache, and any change
# to a command module (added, removed, edited) makes a new one.


def _fingerprint(commands_path: str) -> str:
    entries = [sys.version, os.path.realpath(commands_path)]
    for root, dirs, files in os.walk(commands_path):
        dirs.sort()
        for file in sorted(files):
            if file.endswith(".py"):
                path = os.path.join(root, file)
                st = os.stat(path)
                rel = os.path.relpath(path, commands_path)
                entries.append(f"{rel}:{st.st_mtime_ns}:{st.st_size}")
    return hashlib.sha256("\n".join(entries).encode()).hexdigest()


def index_path(commands_path: str) -> str:
    """Where the index of the commands under COMMANDS_PATH is kept."""
    from splent_cli.utils.user_cache import user_cache_path

    tag = hashlib.sha256(os.path.realpath(commands_path).encode()).hexdigest()[:12]
    return user_cache_path(f"commands-{tag}.json")


def _read_index(path: str, key: str) -> dict | None:
    """The index kept at PATH for KEY: ``commands``, the module of each
    command name, and ``help``, what the help listing shows of each."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("key") != key:
        return None
    commands, shown = data.get("commands"), data.get("help")
    if not isinstance(commands, dict) or not commands or not isinstance(shown, dict):
        return None
    return data


def listed(command: click.Command) -> list:
    """What the help listing shows of COMMAND: its short help, and whether
    it is hidden."""
    return [command.get_short_help_str(), bool(command.hidden)]


def _write_index(path: str, key: str, index: dict[str, str], cli_group) -> None:
    """Keep the index for the next run. A cache that cannot be written (a
    read-only home, no home at all) only means the next run loads it all."""
    from splent_cli.utils.user_cache import write_atomically

    shown = {name: listed(cli_group.commands[name]) for name in index}
    body = {"key": key, "commands": index, "help": shown}
    write_atomically(path, json.dumps(body).encode())


def forget_index() -> None:
    try:
        os.remove(index_path(_commands_root()))
    except OSError:
        pass


def install_commands(cli_group) -> None:
    """Give CLI_GROUP its built-in commands, imported when asked for.

    With an index that matches the command modules, the group gets the names
    only (``lazy_commands``) and imports a module the first time one of its
    commands is looked up. Without one, every module is imported as before and
    the index is written for the next run, with what the help listing
    shows of each command (``lazy_help``), so listing them imports none.
    """
    commands_path = _commands_root()
    key = _fingerprint(commands_path)
    path = index_path(commands_path)
    cli_group.commands_key = key
    data = _read_index(path, key)
    if data is not None:
        cli_group.lazy_commands = data["commands"]
        cli_group.lazy_help = data["help"]
        return
    index, complete = load_commands(cli_group)
    if complete:
        _write_index(path, key, index, cli_group)


def _reinstall_hint() -> str:
    """How to reinstall THIS CLI, editable checkout or published package.

    A workspace checkout is upgraded from its own directory; anything else
    came from PyPI and is upgraded from there.
    """
    from splent_cli.utils.path_utils import _BasePathUtils

    try:
        cli_root = os.path.join(_BasePathUtils.get_working_dir(), "splent_cli")
    except Exception:
        cli_root = ""
    if cli_root and os.path.isfile(os.path.join(cli_root, "pyproject.toml")):
        return f"pip install -e {cli_root}"
    return "pip install --upgrade splent_cli"


def _report_missing_dependencies(missing_deps: dict[str, list[str]]) -> None:
    """One actionable line per missing package, not one per command.

    The commands are simply absent from --help when this happens, so saying
    how many were dropped and how to get them back is the whole point.
    """
    for dependency, modules in sorted(missing_deps.items()):
        count = len(modules)
        commands = "command" if count == 1 else "commands"
        click.secho(
            f"⚠  {count} {commands} unavailable: this environment has no "
            f"'{dependency}' package.",
            fg="yellow",
            err=True,
        )
        click.secho(
            "   The CLI is running newer code than the environment it was "
            "installed into. Reinstall it with its dependencies:",
            fg="yellow",
            err=True,
        )
        click.secho(f"     {_reinstall_hint()}", fg="yellow", err=True)
        if os.getenv("SPLENT_DEBUG"):
            for module_name in sorted(modules):
                click.secho(f"     - {module_name}", fg="yellow", err=True)
