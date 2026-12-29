"""How a feature is named, in its one place.

A product declares ``splent-io/splent_feature_auth@v1.2.7``. Its package is
``splent_feature_auth`` and its short name, the one people read and type, is
``auth``. ``feature_utils.parse_feature_entry`` reads the namespace too.
"""

FEATURE_PREFIX = "splent_feature_"

# Every list a feature entry may be declared in, in declaration order.
FEATURE_LIST_KEYS = ("features", "features_dev", "features_prod")


def unpinned(ref: str) -> str:
    """*ref* without its version, ``splent-io/splent_feature_auth``."""
    return ref.partition("@")[0]


def bare_name(ref: str) -> str:
    """The package *ref* names, ``splent_feature_auth``."""
    return unpinned(ref).rpartition("/")[2]


def short_name(ref: str) -> str:
    """The name people use for *ref*, ``auth``."""
    return bare_name(ref).removeprefix(FEATURE_PREFIX)
