"""advance_state enforces REQUIRED_MIN_STATE, and only applied migrations
block feature:upgrade.

'migrated' only needs 'declared'. 'active' requires 'migrated'. A feature that ships no migrations/ directory
has nothing to migrate, so it satisfies that requirement as it is; a feature
whose package cannot be found keeps the requirement. An untracked feature
counts as 'declared', since every caller reads it from the pyproject.
"""

import pytest

from splent_cli.utils.lifecycle import BLOCKED_STATES, advance_state, require_state
from splent_cli.utils.manifest import feature_key, get_feature_state, set_feature_state

NS = "splent_io"
NAME = "splent_feature_notes"
VERSION = "v1.0.0"
KEY = feature_key(NS, NAME, VERSION)


@pytest.fixture
def product(tmp_path):
    product_path = tmp_path / "test_app"
    product_path.mkdir()
    return product_path


def _package(product, *, migrations):
    """Link a feature package into the product the way attach does."""
    root = product.parent / ".splent_cache" / "features" / NS / f"{NAME}@{VERSION}"
    pkg = root / "src" / NS / NAME
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    if migrations:
        (pkg / "migrations").mkdir()
    links = product / "features" / NS
    links.mkdir(parents=True)
    (links / f"{NAME}@{VERSION}").symlink_to(root)


def _set(product, state):
    set_feature_state(
        str(product),
        "test_app",
        KEY,
        state,
        namespace=NS,
        name=NAME,
        version=VERSION,
        mode="pinned",
    )


def _advance(product, to):
    return advance_state(
        str(product),
        "test_app",
        KEY,
        to=to,
        namespace=NS,
        name=NAME,
        version=VERSION,
    )


class TestRequiredMinState:
    def test_installed_feature_with_migrations_does_not_become_active(self, product):
        _package(product, migrations=True)
        _set(product, "installed")

        assert _advance(product, "active") is False
        assert get_feature_state(str(product), KEY) == "installed"

    def test_untracked_feature_with_migrations_does_not_become_active(self, product):
        _package(product, migrations=True)

        assert _advance(product, "active") is False
        assert get_feature_state(str(product), KEY) is None

    def test_feature_whose_package_is_missing_keeps_the_requirement(self, product):
        _set(product, "installed")

        assert _advance(product, "active") is False
        assert get_feature_state(str(product), KEY) == "installed"

    def test_migrated_feature_becomes_active(self, product):
        _package(product, migrations=True)
        _set(product, "migrated")

        assert _advance(product, "active") is True
        assert get_feature_state(str(product), KEY) == "active"

    def test_feature_without_migrations_becomes_active_from_installed(self, product):
        _package(product, migrations=False)
        _set(product, "installed")

        assert _advance(product, "active") is True
        assert get_feature_state(str(product), KEY) == "active"

    def test_declared_feature_is_marked_migrated(self, product):
        """A feature added to a running product is never recorded 'installed'
        (it is pip-installed in the container), so db:upgrade must still be
        able to record its migrations."""
        _package(product, migrations=True)
        _set(product, "declared")

        assert _advance(product, "migrated") is True
        assert get_feature_state(str(product), KEY) == "migrated"

    def test_untracked_feature_is_marked_migrated(self, product):
        _package(product, migrations=True)

        assert _advance(product, "migrated") is True
        assert get_feature_state(str(product), KEY) == "migrated"

    def test_applied_migrations_of_a_declared_feature_block_remove(self, product):
        """attach records 'declared', db:upgrade applies the tables: the
        remove and upgrade guards must then hold."""
        _package(product, migrations=True)
        _set(product, "declared")
        _advance(product, "migrated")

        with pytest.raises(SystemExit):
            require_state(str(product), KEY, command="feature:remove")
        with pytest.raises(SystemExit):
            require_state(str(product), KEY, command="feature:upgrade")

    def test_untracked_feature_can_be_marked_installed(self, product):
        assert _advance(product, "installed") is True
        assert get_feature_state(str(product), KEY) == "installed"

    def test_declared_feature_cannot_be_disabled(self, product):
        _set(product, "declared")

        assert _advance(product, "disabled") is False
        assert get_feature_state(str(product), KEY) == "declared"

    def test_rollback_to_installed_still_goes_through(self, product):
        _set(product, "active")

        assert _advance(product, "installed") is True
        assert get_feature_state(str(product), KEY) == "installed"


class TestUpgradeGuard:
    def test_active_is_not_a_blocker_for_upgrade(self, product):
        """Every started feature is 'active', migrations or not."""
        _set(product, "active")
        assert "active" not in BLOCKED_STATES["feature:upgrade"]
        assert require_state(str(product), KEY, command="feature:upgrade") == "active"

    def test_applied_migrations_still_block_upgrade(self, product):
        _set(product, "migrated")
        with pytest.raises(SystemExit):
            require_state(str(product), KEY, command="feature:upgrade")
