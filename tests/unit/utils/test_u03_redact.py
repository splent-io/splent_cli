"""One masking rule for every command that prints a secret.

check:forge, check:pypi, env:show, env:list and product:config each had a mask
of their own, and the short end of every one of them leaked: check:forge
printed a token of eight characters or fewer whole, check:pypi showed eight of
nine, env:show ten of eleven. They now share utils/redact.py.
"""

import pytest

from splent_cli.utils.redact import (
    is_secret_key,
    mask_value,
    redact,
    redact_uri,
)

ALPHABET = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"


def _secret(n: int) -> str:
    return ALPHABET[:n]


class TestMaskValue:
    @pytest.mark.parametrize("length", [1, 6, 8, 9, 11])
    def test_short_values_print_as_stars_only(self, length):
        assert mask_value(_secret(length)) == "****"

    @pytest.mark.parametrize("length", [1, 6, 8, 9, 12, 13, 16, 24, 31, 32, 40, 64])
    def test_the_raw_value_never_appears(self, length):
        value = _secret(length)
        assert value not in mask_value(value)

    @pytest.mark.parametrize("length", [12, 13, 15, 16, 20, 24, 31, 32, 40, 64])
    def test_never_reveals_more_than_a_quarter(self, length):
        value = _secret(length)
        masked = mask_value(value)
        shown = len(masked) - len("****")
        assert masked.count("****") == 1
        assert shown <= length // 4
        assert shown <= 8

    def test_a_long_token_keeps_its_first_and_last_four(self):
        token = "3f9a" + "x" * 32 + "0b1c"
        assert mask_value(token) == "3f9a****0b1c"

    def test_the_mask_does_not_tell_the_length(self):
        assert len(mask_value("a" * 40)) == len(mask_value("a" * 400))

    def test_an_empty_value_stays_empty(self):
        assert mask_value("") == ""


class TestIsSecretKey:
    @pytest.mark.parametrize(
        "key",
        [
            "SECRET_KEY",
            "MAIL_PASSWORD",
            "GITHUB_TOKEN",
            "TURNSTILE_SECRET_KEY",
            "api_key",
            "GOOGLE_CREDENTIALS",
            "DB_PASS",
            "MARIADB_PWD",
        ],
    )
    def test_secret_looking_names(self, key):
        assert is_secret_key(key)

    @pytest.mark.parametrize("key", ["SPLENT_APP", "DB_HOST", "MAIL_SERVER", ""])
    def test_ordinary_names(self, key):
        assert not is_secret_key(key)


class TestRedactUri:
    def test_drops_the_password_and_keeps_the_rest(self):
        uri = "mysql+pymysql://innosoft:S3cr3tPw@db:3306/innosoft_db"
        assert redact_uri(uri) == "mysql+pymysql://innosoft:****@db:3306/innosoft_db"

    def test_a_uri_inside_a_larger_text(self):
        text = "{'default': 'redis://:hunter2@redis:6379/0'}"
        assert "hunter2" not in redact_uri(text)
        assert "redis://:****@redis:6379/0" in redact_uri(text)

    @pytest.mark.parametrize(
        "text",
        [
            "redis://redis:6379/0",
            "https://git.splent.io:443/splent-io",
            "http://host:8080/path@x",
            "plain text",
            "",
        ],
    )
    def test_text_without_a_password_is_unchanged(self, text):
        assert redact_uri(text) == text


class TestRedact:
    def test_secret_key_is_masked(self):
        assert redact("MAIL_PASSWORD", "hunter2mail") == "****"

    def test_uri_password_is_dropped_under_any_key(self):
        assert (
            redact("SQLALCHEMY_DATABASE_URI", "mysql://u:pw123@db/x")
            == "mysql://u:****@db/x"
        )

    def test_ordinary_value_is_unchanged(self):
        assert redact("SPLENT_APP", "my_app") == "my_app"
