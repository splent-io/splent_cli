#!/usr/bin/env bash
set -e

USER_NAME="splent"
SOCKET="/var/run/docker.sock"

# The host user the workspace belongs to. make passes HOST_UID/HOST_GID; when
# compose is run without them, the owner of the bind-mounted workspace is the
# answer, and 1000 only when that owner is root or cannot be read.
workspace_owner() {
    local value
    value="$(stat -c "$1" /workspace 2>/dev/null || true)"
    case "$value" in
        ""|0|*[!0-9]*) printf '1000' ;;
        *) printf '%s' "$value" ;;
    esac
}
USER_UID="${HOST_UID:-$(workspace_owner %u)}"
USER_GID="${HOST_GID:-$(workspace_owner %g)}"

echo "→ Preparing runtime user..."

CURRENT_UID="$(id -u "$USER_NAME")"
CURRENT_GID="$(id -g "$USER_NAME")"

# ------------------------------------------------------------
# Remap UID safely
# ------------------------------------------------------------
if [ "$CURRENT_UID" != "$USER_UID" ]; then
    usermod -u "$USER_UID" "$USER_NAME" 2>/dev/null || true
fi

# ------------------------------------------------------------
# Remap primary GID only if safe
# If HOST_GID already belongs to another group, do not force it.
# This avoids collisions on macOS (e.g. GID 20 -> dialout).
# ------------------------------------------------------------
EXISTING_GROUP_NAME="$(getent group "$USER_GID" | cut -d: -f1 || true)"

if [ -n "$EXISTING_GROUP_NAME" ]; then
    if [ "$EXISTING_GROUP_NAME" = "$USER_NAME" ]; then
        if [ "$CURRENT_GID" != "$USER_GID" ]; then
            usermod -g "$USER_GID" "$USER_NAME" 2>/dev/null || true
        fi
    else
        echo "→ HOST_GID $USER_GID already exists as group '$EXISTING_GROUP_NAME'; keeping primary group unchanged"
    fi
else
    if [ "$CURRENT_GID" != "$USER_GID" ]; then
        groupmod -g "$USER_GID" "$USER_NAME" 2>/dev/null || true
        usermod -g "$USER_GID" "$USER_NAME" 2>/dev/null || true
    fi
fi

# Refresh current ids after possible remap
CURRENT_UID="$(id -u "$USER_NAME")"
CURRENT_GID="$(id -g "$USER_NAME")"

HOME_PATH="/home/$USER_NAME"
mkdir -p "$HOME_PATH"/.ssh
touch "$HOME_PATH"/.gitconfig || true

# The shell block (prompt, product:select wrapper) comes from the mounted CLI,
# not from the image, so a change to it reaches every shell at the next start
# without a rebuild. Root's .bashrc gets it too: a plain docker exec, or an
# editor attaching to the container, opens a root shell. It runs before the
# chown below, which hands the rewritten .bashrc back to the user.
PROMPT_SCRIPT="${SPLENT_PROMPT_SCRIPT:-/workspace/splent_cli/scripts/setup_prompt.sh}"
if [ -f "$PROMPT_SCRIPT" ]; then
    bash "$PROMPT_SCRIPT" "$HOME_PATH" /root \
        || echo "→ Could not refresh the shell prompt; keeping the image's"
fi

# Hand the home directory to the runtime user, but never what is bind-mounted
# into it from the host (~/.gitconfig, ~/.ssh): those are the host user's own
# files. A mount shows up as a different device; -xdev keeps the walk off
# every other mount as well.
HOME_DEV="$(stat -c %d "$HOME_PATH" 2>/dev/null || true)"
PRUNE=()
for entry in .gitconfig .ssh; do
    dev="$(stat -c %d "$HOME_PATH/$entry" 2>/dev/null || true)"
    if [ -z "$HOME_DEV" ] || [ "$dev" != "$HOME_DEV" ]; then
        PRUNE+=(-path "$HOME_PATH/$entry" -prune -o)
    fi
done
find "$HOME_PATH" -xdev "${PRUNE[@]}" ! -user "$CURRENT_UID" \
    -exec chown -h "$CURRENT_UID:$CURRENT_GID" {} + 2>/dev/null || true

# In the workspace only what root left behind (an earlier run as root) goes
# back to the user, and the walk stays on the workspace's own filesystem.
if [ "$CURRENT_UID" != "0" ]; then
    find /workspace -xdev -user 0 \
        -exec chown -h "$CURRENT_UID:$CURRENT_GID" {} + 2>/dev/null || true
fi

# ------------------------------------------------------------
# Docker socket supplementary group
# ------------------------------------------------------------
if [ -S "$SOCKET" ]; then
    echo "→ Docker socket detected"

    SOCKET_GID="$(stat -c %g "$SOCKET" 2>/dev/null || stat -f %g "$SOCKET" 2>/dev/null || true)"

    if [ -n "$SOCKET_GID" ]; then
        echo "→ Docker socket GID: $SOCKET_GID"

        SOCKET_GROUP="$(getent group "$SOCKET_GID" | cut -d: -f1 || true)"

        if [ -z "$SOCKET_GROUP" ]; then
            SOCKET_GROUP="dockerhost"
            groupadd -f -g "$SOCKET_GID" "$SOCKET_GROUP" 2>/dev/null || true
        fi

        usermod -aG "$SOCKET_GROUP" "$USER_NAME" 2>/dev/null || true
        echo "→ Added $USER_NAME to group $SOCKET_GROUP"
    fi
fi

git config --system safe.directory '*' || true

echo "Git safe.directory configured."

echo "→ Container ready. Running as $USER_NAME"
exec runuser -u "$USER_NAME" -- tail -f /dev/null