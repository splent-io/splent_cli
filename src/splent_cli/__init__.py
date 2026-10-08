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
