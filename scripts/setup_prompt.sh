#!/bin/bash
set -e

HOME_DIR="/home/splent"
BASHRC="$HOME_DIR/.bashrc"

mkdir -p "$HOME_DIR"
touch "$BASHRC"

# ------------------------------------------------------------
# Clean previous SPLENT injections
# ------------------------------------------------------------
sed -i '/# --- SPLENT CLI enhancements ---/,/# --- END SPLENT CLI ---/d' "$BASHRC"

# ------------------------------------------------------------
# Inject clean SPLENT block
# ------------------------------------------------------------
cat <<'EOF' >> "$BASHRC"

# --- SPLENT CLI enhancements ---

# The .env is read by python-dotenv, the parser the CLI itself uses, and
# never sourced. Sourcing ran it as shell code: '$' and backticks in a secret
# were expanded and an unquoted space ran the next word as a command, and the
# mangled value then won, because the CLI never lets .env override a variable
# the shell already exports.
load_splent_env() {
  if [ -z "${SPLENT_ENV_LOADED:-}" ] && [ -f /workspace/.env ]; then
    local exports
    # -P keeps the current directory off sys.path, so a stray re.py or
    # dotenv.py in /workspace can never be imported and run here.
    exports="$(python3 -P -c '
import re, shlex, sys
from dotenv import dotenv_values
for key, value in dotenv_values(sys.argv[1]).items():
    if value is not None and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
        print("export %s=%s" % (key, shlex.quote(value)))
' /workspace/.env 2>/dev/null)" || return 0
    eval "$exports"
    export SPLENT_ENV_LOADED=1
  fi
}

enter_workspace() {
  if [ -d /workspace ] && [ "$PWD" = "$HOME" ]; then
    cd /workspace
  fi
}

set_prompt() {
  # The folder of the product: SPLENT_APP_DIR, or its name when unset.
  local app="${SPLENT_APP_DIR:-$SPLENT_APP}"
  local app_path="/workspace/${app}"

  if [ -n "$app" ] && [ -d "$app_path" ]; then
    PS1="\[\e[1;32m\](${app})\[\e[0m\] \w\$ "
  elif [ -n "$app" ] && [ ! -d "$app_path" ]; then
    PS1="\[\e[1;33m\](${app}?)\[\e[0m\] \w\$ "
  else
    PS1="\[\e[90m\](detached)\[\e[0m\] \w\$ "
  fi
}

splent() {
  if [ "$1" = "product:select" ]; then
    shift
    eval "$(SPLENT_SILENT=1 command splent product:select "$@" --shell)"
  elif [ "$1" = "product:deselect" ]; then
    shift
    eval "$(command splent product:deselect --shell "$@")"
  else
    command splent "$@"
  fi
}

load_splent_env
enter_workspace
PROMPT_COMMAND=set_prompt

# Bash autocompletion for splent CLI
# We override the generated completion to use `command splent` (the binary)
# instead of the shell function wrapper.
_splent_completion() {
    local IFS=$'\n'
    local response
    response=$(COMP_WORDS="${COMP_WORDS[*]}" COMP_CWORD=$COMP_CWORD _SPLENT_COMPLETE=bash_complete /usr/local/bin/splent)
    for completion in $response; do
        IFS=',' read type value <<< "$completion"
        if [[ $type == 'plain' ]]; then
            COMPREPLY+=($value)
        fi
    done
    return 0
}
complete -o nosort -F _splent_completion splent

# --- END SPLENT CLI ---
EOF