#!/usr/bin/env bash
#
# env_tools.sh — Host-side .env management for the SPLENT CLI workspace.
#
# The workspace `.env` (one level ABOVE splent_cli/) drives two things:
#   - the Docker bind-mount  (SPLENT_HOST_PROJECT_DIR → /workspace)
#   - the in-container environment (WORKING_DIR, SPLENT_APP, credentials, …)
#
# These helpers keep that file sane WITHOUT entering the container. They are the
# host-side counterpart of `splent check:env`, which runs INSIDE the container
# and cannot see/repair the host path or rewrite the file.
#
# Commands:
#   check        Validate .env (read-only). Flags:
#                  - duplicate keys           (KEY defined more than once)
#                  - overlapping/unknown keys (not in .env.example)
#                  - malformed lines          (not BLANK / #comment / KEY=value)
#                  - stale host path          (SPLENT_HOST_PROJECT_DIR ≠ real dir)
#                  - dangling product         (SPLENT_APP points to a missing dir)
#                  - missing keys             (present in .env.example, absent here)
#                Exit 1 if any hard problem is found.
#   fix-workdir  Re-point SPLENT_HOST_PROJECT_DIR at the REAL workspace path and
#                ensure WORKING_DIR=/workspace. Idempotent.
#   fix-app      Clear SPLENT_APP when it points to a product that no longer
#                exists on disk (returns to detached mode). Idempotent.
#   fix-env      Run fix-workdir + fix-app, then check.
#   tokens       Copy to .env the sessions that gh and glab have open, for the
#                hosts without a token there. The container cannot see them.
#
# Usage:
#   env_tools.sh <check|fix-workdir|fix-app|fix-env|tokens> [--embed] [--quiet]
#
#   --embed   Print only the check lines (no banner / no summary) so the output
#             blends into a host pre-flight run. Exit code still reflects hard
#             problems. Used by preflight_cli.sh — single source of truth.
#   --quiet   Suppress passing [✔] lines (warnings/errors still print).
#
# Exit code: 0 = OK / nothing to fix, 1 = hard problem found (check / fix-env).

set -uo pipefail

# ----------------------------------------------------------------------------
# Arg parsing — first non-flag token is the command.
# ----------------------------------------------------------------------------
CMD=""
EMBED=0
QUIET=0
for a in "$@"; do
    case "$a" in
        --embed) EMBED=1 ;;
        --quiet) QUIET=1 ;;
        --*)     ;;            # ignore unknown flags
        *)       [ -z "$CMD" ] && CMD="$a" ;;
    esac
done
CMD="${CMD:-check}"

# In --quiet mode, passing [✔] lines are muted; warnings/errors and repair
# actions still print (see act/warn/fail).
SUPPRESS_OK="$QUIET"

# ----------------------------------------------------------------------------
# Paths — resolved relative to THIS script so it works from any CWD.
#   splent_cli/scripts/env_tools.sh  →  ../..  =  workspace root
# ----------------------------------------------------------------------------
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"
ENV_FILE="$WORKSPACE_DIR/.env"
ENV_EXAMPLE="$SCRIPT_DIR/../.env.example"

# Inside a Vagrant box the workspace is always mounted at /workspace, so the
# host path injected into .env must be /workspace rather than the real dir.
if [ -d "$WORKSPACE_DIR/.vagrant" ]; then
    EXPECTED_HOST_DIR="/workspace"
else
    EXPECTED_HOST_DIR="$WORKSPACE_DIR"
fi

# ----------------------------------------------------------------------------
# Output helpers (same vocabulary as preflight_cli.sh)
# ----------------------------------------------------------------------------
if [ -t 1 ]; then
    C_RESET="\033[0m"; C_RED="\033[31m"; C_GREEN="\033[32m"
    C_YELLOW="\033[33m"; C_CYAN="\033[36m"; C_BOLD="\033[1m"
else
    C_RESET=""; C_RED=""; C_GREEN=""; C_YELLOW=""; C_CYAN=""; C_BOLD=""
fi

# ok()  passing check — muted by --quiet (already-seen / nothing-to-do noise).
# act() a repair actually happened — ALWAYS prints, even under --quiet.
# warn()/fail() problems — always print.
ok()   { [ "${SUPPRESS_OK:-0}" = "1" ] && return 0; printf "  ${C_GREEN}[✔]${C_RESET} %b\n" "$1"; }
act()  { printf "  ${C_GREEN}[✔]${C_RESET} %b\n" "$1"; }
warn() { printf "  ${C_YELLOW}[⚠]${C_RESET} %b\n" "$1"; }
fail() { printf "  ${C_RED}[✖]${C_RESET} %b\n" "$1"; }
hint() { printf "      ${C_CYAN}%b${C_RESET}\n" "$1"; }
info() { printf "  ${C_CYAN}•${C_RESET} %b\n" "$1"; }

FAILED=0
WARNED=0

# ----------------------------------------------------------------------------
# .env primitives
# ----------------------------------------------------------------------------

# What counts as a line defining KEY, shared by every primitive and by check:
# optional leading whitespace and an optional `export ` (python-dotenv and
# bash both accept it), then KEY=. One rule everywhere, or a line one helper
# counts is one another never rewrites.
KEY_PREFIX_RE='^[[:space:]]*(export[[:space:]]+)?'
KEY_NAME_RE='[A-Za-z_][A-Za-z0-9_]*'

# Read the value of KEY from .env (first match), empty string if absent.
# Matching single or double quotes around the value are removed, so a value
# env_upsert quoted reads back as written.
env_get() {
    local key="$1"
    [ -f "$ENV_FILE" ] || return 0
    local line val
    line="$(grep -m1 -E "${KEY_PREFIX_RE}${key}=" "$ENV_FILE" 2>/dev/null || true)"
    val="${line#*=}"
    case "$val" in
        \'*\') [ "${#val}" -ge 2 ] && val="${val:1:${#val}-2}" ;;
        \"*\") [ "${#val}" -ge 2 ] && val="${val:1:${#val}-2}" ;;
    esac
    printf '%s' "$val"
}

# Count how many times KEY is defined in .env (0 if absent / no file).
env_count() {
    local key="$1"
    [ -f "$ENV_FILE" ] || { printf '0'; return 0; }
    # grep -c already prints 0 when nothing matches, but exits 1. Chaining
    # `|| printf 0` printed a second 0, and the resulting "0\n0" broke every
    # numeric test ("integer expected") on a freshly created .env.
    local n
    n="$(grep -cE "${KEY_PREFIX_RE}${key}=" "$ENV_FILE" 2>/dev/null)"
    printf '%s' "${n:-0}"
}

# A value as it must appear after KEY=. Characters bash treats specially
# (spaces, $, `, quotes, ...) are single-quoted, so the line survives a shell
# that sources the file; python-dotenv and docker compose both strip single
# quotes and read the value literally. Plain values, the usual case, stay
# bare so existing files do not churn. A value that itself holds a single
# quote cannot be quoted that way for all three readers and is left as is.
env_quote() {
    local val="$1"
    case "$val" in
        *\'*) printf '%s' "$val" ;;
        *[!A-Za-z0-9_./:@%+,=-]*) printf "'%s'" "$val" ;;
        *) printf '%s' "$val" ;;
    esac
}

# Stop before touching a .env this user cannot both read and write. Reading
# it through a failed redirect used to yield an empty file, and the rewrite
# then replaced every credential with the one or two keys being set.
require_env_rw() {
    [ -e "$ENV_FILE" ] || return 0
    if [ ! -f "$ENV_FILE" ] || [ ! -r "$ENV_FILE" ] || [ ! -w "$ENV_FILE" ]; then
        fail "Cannot read and write ${ENV_FILE}, so it was left untouched."
        hint "Make it a regular file you own (for example: chmod 600 ${ENV_FILE}), then re-run."
        exit 1
    fi
}

# Create ENV_TMP, a temp file NEXT TO .env (same filesystem, so the final mv
# is an atomic rename) with the mode of the file it will replace.
ENV_TMP=""
env_tmp() {
    local mode
    ENV_TMP="$(mktemp "${ENV_FILE}.XXXXXX")" || {
        fail "Could not create a temporary file next to ${ENV_FILE}; it was left untouched."
        exit 1
    }
    if [ -f "$ENV_FILE" ]; then
        # -L: when .env is a symlink, copy the mode of the file it points to,
        # never the link's own 777/755.
        mode="$(stat -L -c %a "$ENV_FILE" 2>/dev/null || stat -L -f %Lp "$ENV_FILE" 2>/dev/null || true)"
        [ -n "$mode" ] && chmod "$mode" "$ENV_TMP" 2>/dev/null
    fi
    return 0
}

# Replace .env with TMP, or remove TMP and stop if that fails.
env_commit() {
    local tmp="$1"
    if ! mv -f "$tmp" "$ENV_FILE"; then
        rm -f "$tmp"
        fail "Could not replace ${ENV_FILE}; it was left untouched."
        exit 1
    fi
}

# Insert-or-replace KEY=VALUE in .env (no sed: values may contain slashes).
# If the key was accidentally defined more than once, the duplicates are
# collapsed into the single (first) rewritten line.
env_upsert() {
    local key="$1" val
    val="$(env_quote "$2")"
    local tmp line found=0 re="${KEY_PREFIX_RE}${key}="
    require_env_rw
    env_tmp
    tmp="$ENV_TMP"
    if [ -f "$ENV_FILE" ]; then
        if ! while IFS= read -r line || [ -n "$line" ]; do
                if [[ $line =~ $re ]]; then
                    if [ "$found" -eq 0 ]; then
                        printf '%s=%s\n' "$key" "$val"
                        found=1
                    fi                          # drop further duplicates
                else
                    printf '%s\n' "$line"
                fi
            done < "$ENV_FILE" > "$tmp"; then
            rm -f "$tmp"
            fail "Could not read ${ENV_FILE}; it was left untouched."
            exit 1
        fi
    fi
    if [ "$found" -eq 0 ] && ! printf '%s=%s\n' "$key" "$val" >> "$tmp"; then
        rm -f "$tmp"
        fail "Could not write the new ${ENV_FILE}; it was left untouched."
        exit 1
    fi
    env_commit "$tmp"
}

# Delete every line defining KEY.
env_delete() {
    local key="$1" tmp rc
    [ -f "$ENV_FILE" ] || return 0
    require_env_rw
    env_tmp
    tmp="$ENV_TMP"
    grep -v -E "${KEY_PREFIX_RE}${key}=" "$ENV_FILE" > "$tmp"
    rc=$?
    # grep exits 1 when every line was removed, 2 on a real error.
    if [ "$rc" -gt 1 ]; then
        rm -f "$tmp"
        fail "Could not read ${ENV_FILE}; it was left untouched."
        exit 1
    fi
    env_commit "$tmp"
}

# Copy the template if .env does not exist yet (shared by every fix command).
ensure_env_file() {
    require_env_rw
    if [ ! -f "$ENV_FILE" ]; then
        if [ -f "$ENV_EXAMPLE" ]; then
            cp "$ENV_EXAMPLE" "$ENV_FILE"
            info "Created .env from .env.example"
        else
            : > "$ENV_FILE"
            info "Created empty .env"
        fi
    fi
}

# ----------------------------------------------------------------------------
# check
# ----------------------------------------------------------------------------
do_check() {
    [ "$EMBED" = 1 ] || printf "\n${C_BOLD}🩺 SPLENT .env check${C_RESET}  (%s)\n\n" "$ENV_FILE"

    if [ ! -f "$ENV_FILE" ]; then
        # Inside the pre-flight a missing .env is the normal state of a new
        # workspace: make setup creates it right after this check. Failing here
        # made "make preflight" fail for everyone who ran it before setup,
        # which is exactly when the installation guide tells them to run it.
        if [ "$EMBED" = 1 ]; then
            info ".env not created yet (make setup creates it from .env.example)"
            summary; return
        fi
        fail ".env not found at ${ENV_FILE}"
        hint "Create it with: make env-prepare"
        FAILED=1
        summary; return
    fi
    if [ ! -r "$ENV_FILE" ]; then
        fail "Cannot read ${ENV_FILE}."
        hint "Make it a file you own (for example: chmod 600 ${ENV_FILE})."
        FAILED=1
        summary; return
    fi

    # 1. Duplicate keys -------------------------------------------------------
    local dupes
    dupes="$(grep -E "${KEY_PREFIX_RE}${KEY_NAME_RE}=" "$ENV_FILE" \
        | sed -E "s/${KEY_PREFIX_RE}(${KEY_NAME_RE})=.*/\\2/" \
        | sort | uniq -d)"
    if [ -n "$dupes" ]; then
        while IFS= read -r k; do
            [ -z "$k" ] && continue
            local lines
            lines="$(grep -nE "${KEY_PREFIX_RE}${k}=" "$ENV_FILE" | cut -d: -f1 | paste -sd, - | sed 's/,/, /g')"
            fail "Duplicate variable '${k}' (lines ${lines}), last one silently wins."
            FAILED=1
        done <<< "$dupes"
        hint "Remove the redundant line(s); keep a single definition per key."
    else
        ok "No duplicate variables"
    fi

    # 2. Malformed lines ------------------------------------------------------
    # The same KEY rule the primitives use, so a line they would rewrite is
    # never reported as malformed and 'DB HOST=db' is not taken for a key.
    local malformed=""
    local n=0
    local blank_re='^[[:space:]]*(#.*)?$'
    local key_re="${KEY_PREFIX_RE}${KEY_NAME_RE}="
    while IFS= read -r line || [ -n "$line" ]; do
        n=$((n + 1))
        if [[ $line =~ $blank_re ]]; then
            :                                             # blank / comment
        elif [[ $line =~ $key_re ]]; then
            :                                             # valid KEY=value
        else
            malformed="${malformed}${n} "
        fi
    done < "$ENV_FILE"
    if [ -n "$malformed" ]; then
        fail "Malformed line(s): ${malformed%% }"
        hint "Each entry must be a comment (#…), blank, or KEY=value with no spaces around =."
        FAILED=1
    else
        ok "No malformed lines"
    fi

    # 3. Host path (SPLENT_HOST_PROJECT_DIR) ----------------------------------
    local host_dir; host_dir="$(env_get SPLENT_HOST_PROJECT_DIR)"
    if [ -z "$host_dir" ]; then
        warn "SPLENT_HOST_PROJECT_DIR is not set, the bind-mount source is unknown."
        hint "Fix it with: make fix-workdir"
        WARNED=1
    elif [ "$host_dir" != "$EXPECTED_HOST_DIR" ]; then
        warn "SPLENT_HOST_PROJECT_DIR is stale (breaks product bind-mounts):"
        hint "  in .env  : ${host_dir}"
        hint "  expected : ${EXPECTED_HOST_DIR}"
        hint "Repair it with: make fix-workdir"
        WARNED=1
    else
        ok "SPLENT_HOST_PROJECT_DIR = ${host_dir}"
    fi

    # 4. WORKING_DIR ----------------------------------------------------------
    local wd; wd="$(env_get WORKING_DIR)"
    if [ -z "$wd" ]; then
        warn "WORKING_DIR is not set (container expects /workspace)."
        hint "Fix it with: make fix-workdir"
        WARNED=1
    elif [ "$wd" != "/workspace" ]; then
        warn "WORKING_DIR = ${wd} (expected /workspace inside the container)."
        WARNED=1
    else
        ok "WORKING_DIR = ${wd}"
    fi

    # 5. SPLENT_APP (active product) -----------------------------------------
    # SPLENT_APP is the product's name, SPLENT_APP_DIR the folder it is in
    # (the name, when unset).
    local app; app="$(env_get SPLENT_APP)"
    local dir; dir="$(env_get SPLENT_APP_DIR)"
    dir="${dir:-$app}"
    if [ -z "$app" ] && [ -z "$dir" ]; then
        ok "SPLENT_APP unset (detached mode)"
    elif [ -d "$WORKSPACE_DIR/$dir" ]; then
        ok "SPLENT_APP = ${app:-$dir}${dir:+ (folder ${dir})}"
    else
        warn "SPLENT_APP = ${app} but '${WORKSPACE_DIR}/${dir}' does not exist (dangling)."
        hint "Repair it with: make fix-app   (returns to detached mode)"
        WARNED=1
    fi

    # 6. Drift vs .env.example -----------------------------------------------
    if [ -f "$ENV_EXAMPLE" ]; then
        local example_keys env_keys missing unknown
        example_keys="$(grep -E '^[A-Za-z_][A-Za-z0-9_]*=' "$ENV_EXAMPLE" | cut -d= -f1 | sort -u)"
        env_keys="$(grep -E "${KEY_PREFIX_RE}${KEY_NAME_RE}=" "$ENV_FILE" \
            | sed -E "s/${KEY_PREFIX_RE}(${KEY_NAME_RE})=.*/\\2/" | sort -u)"

        # Keys the template defines that this .env is missing.
        missing="$(comm -23 <(printf '%s\n' "$example_keys") <(printf '%s\n' "$env_keys"))"
        if [ -n "$missing" ]; then
            warn "Keys present in .env.example but missing here: $(printf '%s' "$missing" | paste -sd, - | sed 's/,/, /g')"
            hint "These are runtime defaults, add them if a command complains."
            WARNED=1
        fi

        # Keys here that the template does not know about. A small allow-list of
        # keys injected at runtime (not part of the template) is expected.
        unknown="$(comm -13 <(printf '%s\n' "$example_keys") <(printf '%s\n' "$env_keys"))"
        # Each host has its token, SPLENT_TOKEN_<host> or the name its own
        # tools use.
        # SPLENT_FORGE_HOST and its details are read for older workspaces.
        # DOCKERHUB_* and PYPI_* are optional keys the
        # tokens guide tells users to add by hand (commented in .env.example).
        # SPLENT_MARKETPLACE_TOKEN is deliberately absent: it never goes here.
        local KNOWN_EXTRA=" SPLENT_HOST_PROJECT_DIR SPLENT_APP SPLENT_APP_DIR SPLENT_ENV GITHUB_USER GITHUB_TOKEN GH_TOKEN GITLAB_USER GITLAB_TOKEN SPLENT_FORGE_HOST SPLENT_FORGE_SSH_HOST SPLENT_FORGE_SSH_PORT SPLENT_FORGE_API SPLENT_FORGE_KIND DOCKERHUB_USERNAME DOCKERHUB_PASSWORD PYPI_USERNAME PYPI_PASSWORD "
        local reported=""
        while IFS= read -r k; do
            [ -z "$k" ] && continue
            case "$KNOWN_EXTRA" in
                *" $k "*) ;;                       # expected runtime key
                *) case "$k" in SPLENT_TOKEN_*|SPLENT_USER_*) continue ;; esac
                   reported="${reported}${k} " ;;
            esac
        done <<< "$unknown"
        if [ -n "$reported" ]; then
            warn "Overlapping/unknown keys not in .env.example: ${reported%% }"
            hint "Confirm they are intentional, typos here are a common silent bug."
            WARNED=1
        fi
        [ -z "$missing" ] && [ -z "$reported" ] && ok "No drift versus .env.example"
    fi

    summary
}

summary() {
    # Embedded in preflight: no summary banner, just propagate the exit code.
    if [ "$EMBED" = 1 ]; then
        [ "$FAILED" -ne 0 ] && exit 1
        exit 0
    fi
    echo
    if [ "$FAILED" -ne 0 ]; then
        printf "${C_RED}${C_BOLD}❌ .env has problems, resolve the items above.${C_RESET}\n\n"
        exit 1
    fi
    if [ "$WARNED" -ne 0 ]; then
        printf "${C_YELLOW}${C_BOLD}⚠ .env usable, with warnings.${C_RESET}\n\n"
    else
        printf "${C_GREEN}${C_BOLD}✅ .env looks good.${C_RESET}\n\n"
    fi
    exit 0
}

# ----------------------------------------------------------------------------
# fix-workdir
# ----------------------------------------------------------------------------
do_fix_workdir() {
    [ "$QUIET" = 1 ] || printf "\n${C_BOLD}🛠️  SPLENT fix-workdir${C_RESET}\n\n"
    ensure_env_file

    local cur_host dup_host; cur_host="$(env_get SPLENT_HOST_PROJECT_DIR)"
    dup_host="$(env_count SPLENT_HOST_PROJECT_DIR)"
    if [ "$cur_host" = "$EXPECTED_HOST_DIR" ] && [ "$dup_host" -le 1 ]; then
        ok "SPLENT_HOST_PROJECT_DIR already correct (${EXPECTED_HOST_DIR})"
    else
        env_upsert SPLENT_HOST_PROJECT_DIR "$EXPECTED_HOST_DIR"
        if [ "$dup_host" -gt 1 ]; then
            act "SPLENT_HOST_PROJECT_DIR collapsed ${dup_host} duplicate definitions → ${EXPECTED_HOST_DIR}"
        elif [ -z "$cur_host" ]; then
            act "SPLENT_HOST_PROJECT_DIR set to ${EXPECTED_HOST_DIR}"
        else
            act "SPLENT_HOST_PROJECT_DIR re-pointed: ${cur_host} → ${EXPECTED_HOST_DIR}"
        fi
    fi

    local cur_wd dup_wd; cur_wd="$(env_get WORKING_DIR)"
    dup_wd="$(env_count WORKING_DIR)"
    if [ "$cur_wd" = "/workspace" ] && [ "$dup_wd" -le 1 ]; then
        ok "WORKING_DIR already correct (/workspace)"
    else
        env_upsert WORKING_DIR "/workspace"
        if [ "$dup_wd" -gt 1 ]; then
            act "WORKING_DIR collapsed ${dup_wd} duplicate definitions → /workspace"
        else
            act "WORKING_DIR set to /workspace${cur_wd:+ (was ${cur_wd})}"
        fi
    fi
    [ "$QUIET" = 1 ] || echo
}

# ----------------------------------------------------------------------------
# fix-app
# ----------------------------------------------------------------------------
do_fix_app() {
    [ "$QUIET" = 1 ] || printf "\n${C_BOLD}🛠️  SPLENT fix-app${C_RESET}\n\n"
    ensure_env_file

    local app; app="$(env_get SPLENT_APP)"
    local dir; dir="$(env_get SPLENT_APP_DIR)"
    dir="${dir:-$app}"
    if [ -z "$app" ] && [ -z "$dir" ]; then
        ok "No product selected (already detached), nothing to fix"
    elif [ -d "$WORKSPACE_DIR/$dir" ]; then
        ok "SPLENT_APP = ${app:-$dir} is valid, nothing to fix"
    else
        env_delete SPLENT_APP
        env_delete SPLENT_APP_DIR
        act "Cleared dangling SPLENT_APP='${app}' → detached mode"
        hint "Re-select a product later with: splent product:select <name>"
    fi
    [ "$QUIET" = 1 ] || echo
}

# ----------------------------------------------------------------------------
# tokens
# ----------------------------------------------------------------------------

# session_to_env HOST TOKEN_KEY USER_KEY TOKEN USER. Never prints the token.
session_to_env() {
    if [ -n "$(env_get "$2")" ]; then
        ok "$1 has a token in .env already ($2)"
        return
    fi
    env_upsert "$2" "$4"
    [ -n "$5" ] && [ -z "$(env_get "$3")" ] && env_upsert "$3" "$5"
    act "$1 takes the session you have open${5:+ as $5} ($2)"
    TAKEN=1
}

do_tokens() {
    [ "$QUIET" = 1 ] || printf "\n${C_BOLD}🔑 SPLENT tokens${C_RESET}\n\n"
    ensure_env_file
    TAKEN=0
    local token
    if command -v gh >/dev/null 2>&1 \
        && token="$(gh auth token --hostname github.com 2>/dev/null)" && [ -n "$token" ]; then
        session_to_env github.com GITHUB_TOKEN GITHUB_USER "$token" \
            "$(gh api --hostname github.com user --jq .login 2>/dev/null)"
    else
        info "github.com has no session of gh open. Open one with: gh auth login"
    fi
    if command -v glab >/dev/null 2>&1 \
        && token="$(glab config get token --host gitlab.com 2>/dev/null)" && [ -n "$token" ]; then
        session_to_env gitlab.com GITLAB_TOKEN GITLAB_USER "$token" \
            "$(glab config get user --host gitlab.com 2>/dev/null)"
    else
        info "gitlab.com has no session of glab open. Open one with: glab auth login"
    fi
    [ "$TAKEN" = 1 ] && hint "Check them in the CLI with: splent check:forge"
    [ "$QUIET" = 1 ] || echo
}

# ----------------------------------------------------------------------------
# Dispatch
# ----------------------------------------------------------------------------
case "$CMD" in
    check)        do_check ;;
    fix-workdir)  do_fix_workdir ;;
    fix-app)      do_fix_app ;;
    fix-env)      do_fix_workdir; do_fix_app; do_check ;;
    tokens)       do_tokens ;;
    *)
        fail "Unknown command: '${CMD}'"
        hint "Usage: env_tools.sh <check|fix-workdir|fix-app|fix-env|tokens>"
        exit 2 ;;
esac
