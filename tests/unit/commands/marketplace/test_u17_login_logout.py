"""login and logout leave nothing behind (P12-27, P12-28)."""

import os

import pytest
from click.testing import CliRunner

from splent_cli.commands.marketplace.login import login
from splent_cli.commands.marketplace.logout import logout
from splent_cli.services import credentials, marketplace_api

from .conftest import LOCAL, PROD, error

CREDS = "dev@example.com\nhunter2\n"


# ── P12-27: an unreadable store is reset by logout ───────────────────────


class TestLogoutUnreadableStore:
    def test_logout_resets_unreadable_store(self, api, store):
        credentials.save(PROD, token="tok-prod")
        credentials.save(LOCAL, token="tok-local")
        store.write_text('{\n  "schem')

        result = CliRunner().invoke(logout, [])

        assert result.exit_code == 0, result.output
        assert "Nothing stored" not in result.output
        assert "reset" in result.output
        assert "every registry" in result.output
        assert credentials.registries() == []
        assert "tok-prod" not in store.read_text()

    def test_logout_reports_a_store_it_cannot_reset(self, api, store, monkeypatch):
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_text("not json")

        def _fail(url):
            raise credentials.CredentialsError("Could not write the store.")

        monkeypatch.setattr(credentials, "delete", _fail)
        result = CliRunner().invoke(logout, [])

        assert result.exit_code == 1
        assert "Could not write the store." in result.output

    def test_logout_never_resets_a_store_it_cannot_read(self, api, store):
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            pytest.skip("root reads files whatever their mode")
        credentials.save(PROD, token="tok-prod")
        credentials.save(LOCAL, token="tok-local")
        before = store.read_text()
        store.chmod(0)
        try:
            result = CliRunner().invoke(logout, [])
        finally:
            store.chmod(0o600)

        assert result.exit_code == 1
        assert "Could not read the credential store" in result.output
        assert "was reset" not in result.output
        # A valid store that is only unreadable to this user is kept whole.
        assert store.read_text() == before


# ── P12-28: a minted token that is not stored is revoked ─────────────────


class TestLoginRevokesDiscardedToken:
    def test_login_revokes_minted_token_when_whoami_fails(self, api):
        api.whoami_error = error(marketplace_api.CODE_SERVER_ERROR, status=500)

        result = CliRunner().invoke(login, [], input=CREDS)

        assert result.exit_code == 1
        assert "Nothing was stored" in result.output
        assert api.revoke_calls == [{"base_url": PROD, "token": "tok-123"}]
        assert credentials.get(PROD) is None
        assert "tok-123" not in result.output

    def test_login_revokes_minted_token_when_save_fails(self, api, monkeypatch):
        def _fail(*a, **k):
            raise credentials.CredentialsError("Could not write the store.")

        monkeypatch.setattr(credentials, "save", _fail)
        result = CliRunner().invoke(login, [], input=CREDS)

        assert result.exit_code == 1
        assert "Could not write the store." in result.output
        assert api.revoke_calls == [{"base_url": PROD, "token": "tok-123"}]

    def test_a_failed_revoke_does_not_change_the_outcome(self, api):
        api.whoami_error = error(marketplace_api.CODE_SERVER_ERROR, status=500)
        api.revoke_error = error(marketplace_api.CODE_UNREACHABLE)

        result = CliRunner().invoke(login, [], input=CREDS)

        assert result.exit_code == 1
        assert "Traceback" not in result.output
        assert api.revoke_calls
        assert "Revoke it from the marketplace" in result.output

    def test_token_stdin_is_never_revoked(self, api):
        api.whoami_error = error(marketplace_api.CODE_SERVER_ERROR, status=500)

        result = CliRunner().invoke(login, ["--token-stdin"], input="pasted-token\n")

        assert result.exit_code == 1
        assert api.revoke_calls == []
