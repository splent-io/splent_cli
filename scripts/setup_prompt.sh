#!/bin/bash
# Installs the SPLENT block (prompt, product:select wrapper, .env loading,
# completion) in the .bashrc of each home given, by default the runtime
# user's and root's: `make cli` enters as splent, while a plain docker exec,
# or an editor attaching to the container, opens a root shell.
#
# The image runs it when it is built and the entrypoint again at every start,
# from the mounted CLI, so a change to the block reaches the shells without
# rebuilding the image.
set -e

install_block() {
  local home="$1"
  local BASHRC="$home/.bashrc"

  mkdir -p "$home"
  touch "$BASHRC"

  # ------------------------------------------------------------
  # Clean previous SPLENT injections, and the blank lines they leave at the
  # end of the file: this runs at every start, and each run would otherwise
  # add one more.
  # ------------------------------------------------------------
  # awk rather than sed -i, whose syntax differs between GNU and BSD, and the
  # file is rewritten in place so it keeps its owner when root runs this.
  local cleaned
  cleaned=$(mktemp)
  awk '
    /# --- SPLENT CLI enhancements ---/ { skip = 1 }
    !skip {
      if ($0 == "") { blank++ }
      else { while (blank > 0) { print ""; blank-- } print }
    }
    /# --- END SPLENT CLI ---/ { skip = 0 }
  ' "$BASHRC" > "$cleaned"
  cat "$cleaned" > "$BASHRC"
  rm -f "$cleaned"

  # ------------------------------------------------------------
  # Inject clean SPLENT block
  # ------------------------------------------------------------
  cat <<'EOF' >> "$BASHRC"

# --- SPLENT CLI enhancements ---

# Interactive shells only. splent's skeleton .bashrc returns before this for
# any other shell, but root's has no such guard and root's .profile reads it,
# so every `bash -lc` run in the container, make enter's among them, would
# load the .env and export it to whatever it starts.
case $- in
  *i*) ;;
  *) return 0 ;;
esac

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
}

if [ "$#" -eq 0 ]; then
  set -- /home/splent /root
fi

for home in "$@"; do
  install_block "$home"
done