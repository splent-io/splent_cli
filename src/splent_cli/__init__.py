"""The SPLENT command-line interface."""

import os as _os
from types import MappingProxyType as _MappingProxyType

# What the operator actually exported, taken before anything reads a .env.
#
# This must stay the first thing the package does. cli.py runs load_dotenv(),
# and so do framework modules it imports (path_utils, configuration), which
# puts every workspace .env key into os.environ before any command runs. Read
# afterwards, the shell and the file look identical: env:show could never say
# "not loaded", env:list never showed "·", and the workspace .env passed for
# shell values and beat the product's docker/.env. Compare against this
# instead of os.environ whenever the question is "what did the shell export".
SHELL_ENV = _MappingProxyType(dict(_os.environ))


def _bytecode_away_from_the_working_copies() -> None:
    """Write root's bytecode outside the workspace.

    A ``docker exec`` into the CLI's container runs as root unless it says
    ``-u``, and root's __pycache__ directories in the working copies of the
    CLI, the framework and the features were the ones the owner's next
    release could not rewrite. Root's go under /tmp instead; everyone else's
    stay where Python puts them. A PYTHONPYCACHEPREFIX already set wins, and
    so does a workspace root itself owns. What the CLI runs (pytest, the
    release build) inherits it through the environment.
    """
    import sys

    if sys.pycache_prefix or not hasattr(_os, "geteuid") or _os.geteuid() != 0:
        return
    try:
        owner = _os.stat(_os.environ.get("WORKING_DIR") or "/workspace").st_uid
    except OSError:
        return
    if owner != 0:
        sys.pycache_prefix = "/tmp/splent-root-pycache"
        _os.environ.setdefault("PYTHONPYCACHEPREFIX", sys.pycache_prefix)


_bytecode_away_from_the_working_copies()
