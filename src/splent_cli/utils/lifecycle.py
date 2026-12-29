"""
Feature lifecycle state machine, single source of truth for valid transitions.

State machine
─────────────

    (absent) → [cached] → [declared] → [installed] → [migrated] → [active]
                                                                       ↕
                                                                   [disabled]

Each transition has:
  - A minimum required state (precondition)
  - A target state (postcondition)
  - An optional list of blocked states

Usage from any CLI command:

    from splent_cli.utils.lifecycle import require_state, advance_state

    # Guard: abort if feature is not at least "installed"
    require_state(product_path, key, min_state="installed", command="db:migrate")

    # Advance: set state to "migrated" after successful migration
    advance_state(product_path, product, key, to="migrated", **feature_info)
"""

import os

import click

from splent_cli.utils.feature_package import package_dir
from splent_cli.utils.feature_utils import local_ref, normalize_namespace
from splent_cli.utils.manifest import (
    STATES,
    get_feature_state,
    set_feature_state,
    read_manifest,
    feature_key,
)


# ---------------------------------------------------------------------------
# State ordering (index = rank)
# ---------------------------------------------------------------------------

_STATE_RANK: dict[str, int] = {s: i for i, s in enumerate(STATES)}
_STATE_RANK["disabled"] = _STATE_RANK[
    "active"
]  # disabled ≈ active (installed + migrated)


def state_rank(state: str | None) -> int:
    """Return the numeric rank of a state (-1 for unknown/None)."""
    if state is None:
        return -1
    return _STATE_RANK.get(state, -1)


# ---------------------------------------------------------------------------
# Valid transitions table
# ---------------------------------------------------------------------------

# For each target state, what is the minimum required current state?
# None means "any state is fine" (initial declaration).
REQUIRED_MIN_STATE: dict[str, str | None] = {
    "declared": None,  # feature:add / feature:attach
    "installed": "declared",  # pip install
    # A feature added to a running product is pip-installed in the web
    # container without the manifest ever recording 'installed', and a
    # successful db:upgrade proves the package imports, so 'declared' is
    # enough to record applied migrations.
    "migrated": "declared",  # db:upgrade / db:migrate
    "active": "migrated",  # Flask startup
    "disabled": "installed",  # can disable if at least installed
}

# States that block certain operations (command → blocked states)
BLOCKED_STATES: dict[str, set[str]] = {
    "feature:add": set(),  # always ok
    "feature:attach": set(),  # always ok
    "feature:remove": {"migrated", "active"},  # must rollback first
    "feature:detach": {"migrated", "active"},  # must rollback first
    "feature:unlock": {"migrated", "active"},  # must rollback first
    # feature:upgrade is not guarded by state. What keeps a migrated database
    # safe is migration continuity: the new version has to ship every
    # revision of the pinned one (splent_cli.utils.upgrade_plan), and its new
    # migrations are listed for db:upgrade to apply.
    "feature:rename": {"migrated", "active"},  # must rollback first
    "db:migrate": set(),  # needs "installed" min (handled by require_state)
    "db:upgrade": set(),  # needs "installed" min
    "db:rollback": set(),  # needs "migrated" min
    "db:seed": set(),  # needs "migrated" min
}

# Guidance messages for blocked states
BLOCKED_GUIDANCE: dict[str, str] = {
    "migrated": "Run 'splent db:rollback <feature>' first to undo migrations.",
    "active": "Stop the application first, then run 'splent db:rollback <feature>'.",
}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def require_state(
    product_path: str,
    key: str,
    *,
    min_state: str | None = None,
    command: str = "",
    force: bool = False,
) -> str | None:
    """Validate that a feature is in an acceptable state for a command.

    Args:
        product_path: Path to the product directory.
        key: Manifest key (from feature_key()).
        min_state: Minimum required state (e.g., "installed" for db:migrate).
        command: Command name for error messages and blocked-state lookup.
        force: If True, warn but don't abort.

    Returns:
        The current state (str) or None if not tracked.

    Raises:
        SystemExit if the feature is in a blocked or insufficient state (unless force=True).
    """
    current = get_feature_state(product_path, key)

    # Check blocked states for this command
    blocked = BLOCKED_STATES.get(command, set())
    if current in blocked:
        guidance = BLOCKED_GUIDANCE.get(current, "")
        msg = f"Feature '{key}' is in state '{current}', cannot run '{command}'."
        if guidance:
            msg += f"\n   {guidance}"

        if force:
            click.secho(f"⚠️  {msg} (--force: continuing anyway)", fg="yellow")
        else:
            click.secho(f"❌ {msg}", fg="red")
            raise SystemExit(1)

    # Check minimum state
    if min_state is not None and current is not None:
        if state_rank(current) < state_rank(min_state):
            msg = (
                f"Feature '{key}' is in state '{current}' but '{command}' "
                f"requires at least '{min_state}'."
            )
            if force:
                click.secho(f"⚠️  {msg} (--force: continuing anyway)", fg="yellow")
            else:
                click.secho(f"❌ {msg}", fg="red")
                raise SystemExit(1)

    return current


# Targets advance_state may also move a feature back to (rollback, disable).
_REGRESSION_TARGETS = ("declared", "installed", "disabled")


def _ships_migrations(
    product_path: str, namespace: str, name: str, version: str | None
) -> bool:
    """True if the feature linked into the product has a migrations/ directory.

    The package is looked up through the product's own link,
    ``features/<org>/<name>[@<version>]/src/<namespace>/<name>``. When it cannot be
    found the answer is True, so a requirement on 'migrated' is kept rather
    than skipped.
    """
    ns = normalize_namespace(namespace)
    leaf = f"{name}@{version}" if version else name
    package = package_dir(os.path.join(product_path, "features", ns, leaf), name, ns)
    if not os.path.isdir(package):
        return True
    return os.path.isdir(os.path.join(package, "migrations"))


def _meets_min_state(
    product_path: str,
    current: str | None,
    to: str,
    namespace: str,
    name: str,
    version: str | None,
) -> bool:
    """Whether *current* allows moving forward to *to* (REQUIRED_MIN_STATE).

    An untracked feature counts as 'declared': every caller reads it from the
    product's pyproject. A requirement on 'migrated' is met by a feature that
    ships no migrations, since there is nothing to migrate.
    """
    min_state = REQUIRED_MIN_STATE.get(to)
    if min_state is None:
        return True
    effective = current if current is not None else "declared"
    if state_rank(effective) >= state_rank(min_state):
        return True
    if min_state == "migrated":
        return not _ships_migrations(product_path, namespace, name, version)
    return False


def advance_state(
    product_path: str,
    product_name: str,
    key: str,
    *,
    to: str,
    namespace: str,
    name: str,
    version: str | None = None,
    mode: str | None = None,
) -> bool:
    """Advance a feature to a new lifecycle state in the manifest.

    Only advances forward, and only from the state REQUIRED_MIN_STATE asks
    for: 'active' needs 'migrated' (or a feature without migrations),
    'disabled' needs 'installed'. It will not regress state unless explicitly
    moving to "declared" or "installed" (rollback) or "disabled".

    Args:
        to: Target state.
        Other args: passed through to set_feature_state().

    Returns:
        True if the manifest was written, False if the move was refused.
    """
    current = get_feature_state(product_path, key)

    forward = current is None or state_rank(to) > state_rank(current)
    if not forward and to not in _REGRESSION_TARGETS:
        return False
    if forward and not _meets_min_state(
        product_path, current, to, namespace, name, version
    ):
        return False

    # Determine mode from existing entry if not provided
    if mode is None:
        manifest = read_manifest(product_path)
        entry = manifest.get("features", {}).get(key, {})
        mode = entry.get("mode", "pinned" if version else "editable")

    set_feature_state(
        product_path,
        product_name,
        key,
        to,
        namespace=namespace,
        name=name,
        version=version,
        mode=mode,
    )
    return True


def resolve_feature_key_from_entry(entry: str) -> tuple[str, str, str, str | None]:
    """Parse a pyproject feature entry into (key, namespace, name, version).

    Handles formats like:
        "splent-io/splent_feature_auth@v1.2.2"
        "splent_feature_auth@v1.2.2"
        "splent_feature_auth"
        "github.com/acme/splent_feature_x@v1.0.0" (the host is left out)
    """
    raw = local_ref(entry.strip())
    if "/" in raw:
        org_raw, rest = raw.split("/", 1)
        ns = normalize_namespace(org_raw)
    else:
        ns = "splent_io"
        rest = raw

    name, _, version = rest.partition("@")
    version = version or None
    key = feature_key(ns, name, version)
    return key, ns, name, version


def require_editable(
    product_path: str,
    key: str,
    *,
    command: str = "",
) -> None:
    """Abort if the feature is pinned (read-only).

    Pinned features are versioned snapshots that must not be modified
    in place.  Use ``feature:unlock`` to create an editable copy first.
    """
    manifest = read_manifest(product_path)
    entry = manifest.get("features", {}).get(key, {})
    mode = entry.get("mode", "editable")

    if mode == "pinned":
        click.secho(
            f"❌ Feature '{key}' is pinned (read-only). "
            f"Run 'splent feature:unlock {entry.get('name', key)}' first to create an editable copy.",
            fg="red",
        )
        raise SystemExit(1)
