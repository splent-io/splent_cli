"""Where something that was named without its host lives.

A host is a fact of each repository, so nobody has to choose one for the whole
workspace. What the product declares comes first, and then what the
marketplace knows. The answer is written in the reference, with its host, so
it is looked up once and is the same for everyone who has the product.
"""

from splent_cli.services import context, marketplace
from splent_cli.utils import forge
from splent_cli.utils.feature_utils import normalize_namespace


def full_ref(entry: str) -> str:
    """*entry* with its host in front, when it is not SPLENT's own and the
    marketplace knows it. As it came otherwise.

    Raises ``remote.BadReference`` when the marketplace has one on each of
    several hosts.
    """
    host, local = forge.split_source(entry)
    name = local.partition("@")[0]
    namespace, _, repo = name.rpartition("/")
    if host or not namespace or forge.chosen_by_variable():
        return entry
    if forge.declared(namespace, repo) or _is_official(namespace):
        return entry
    hosts = _hosts(namespace, repo)
    if len(hosts) > 1:
        raise forge.ForgeConfigError(
            f"{name} is on {' and on '.join(sorted(hosts))}. Write the one you "
            f"want in front, such as {sorted(hosts)[0]}/{local}"
        )
    found = next(iter(hosts), None)
    if found is None or found == forge.DEFAULT_HOST:
        return entry
    return forge.join_source(found, local)


def _is_official(namespace: str) -> bool:
    return normalize_namespace(namespace).lower() == "splent_io"


def _hosts(namespace: str, repo: str) -> set[str]:
    """The hosts where the marketplace has it. The copy in the workspace
    answers, and the published index when that one does not have it."""
    root = context.workspace_in_reach()
    if root is None:
        return set()
    cache = marketplace.index_cache_path(str(root))
    index = marketplace.load_index_file(cache)
    found = _hosts_in(index, namespace, repo)
    if not found:
        found = _hosts_in(_published_index(), namespace, repo)
    return found


def _published_index() -> dict | None:
    from splent_cli.services import workspace_sync

    return marketplace.fetch_remote_index(workspace_sync.index_url())


def _hosts_in(index: dict | None, namespace: str, repo: str) -> set[str]:
    wanted = (normalize_namespace(namespace).lower(), repo.lower())
    return {
        entry["host"].lower()
        for kind in ("features", "products")
        for entry in (index or {}).get(kind) or []
        if entry.get("host") and _named(entry) == wanted
    }


def _named(entry: dict) -> tuple[str, str]:
    org, _, repo = str(entry.get("id") or "").rpartition("/")
    return normalize_namespace(org).lower(), repo.lower()
