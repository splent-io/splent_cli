"""One rule for printing values that may be secrets.

Every command that shows a credential (check:forge, check:pypi, env:list,
env:list, product:config) masks it with these helpers, so output pasted into
an issue or a CI log never carries a token, a password or the password inside
a database URI. The rule is deliberately stingy at the short end, where the
older per-command masks leaked most:

* a value shorter than 12 characters prints as ``****``;
* a longer one keeps at most its first and last four characters, and never
  more than a quarter of it, with ``****`` in between (so the length is not
  told either).

A key is a secret when its name says so (SECRET, PASS, TOKEN, KEY...) or
when the feature that declares it marks it ``type = "secret"`` in its
[tool.splent.config_schema], whatever it is called.
"""

import re

MASK = "****"

# Below this many characters nothing of the value is shown.
_MIN_REVEAL_LENGTH = 12

# Names that hold a secret. PASS also covers PASSWORD and PASSPHRASE.
_SECRET_MARKERS = ("SECRET", "PASS", "PWD", "TOKEN", "KEY", "CREDENTIAL")

# scheme://user:password@ ... The password stops at '@', '/', whitespace or a
# quote, so "http://host:8080/path@x" (a port, not a password) is left alone.
_URI_PASSWORD = re.compile(
    r"(?P<head>\b[A-Za-z][A-Za-z0-9+.\-]*://[^/\s:@'\"]*:)"
    r"(?P<password>[^@\s/'\"]+)"
    r"(?P<at>@)"
)


def mask_value(value: str) -> str:
    """Mask *value*, showing at most a quarter of it and never its length."""
    if not value:
        return ""
    if len(value) < _MIN_REVEAL_LENGTH:
        return MASK
    keep = min(4, len(value) // 8)
    return value[:keep] + MASK + value[-keep:]


def is_secret_key(key: str, secrets=()) -> bool:
    """Whether a variable or config key named *key* holds a secret.

    ``secrets`` are the keys a feature's [tool.splent.config_schema] marks
    ``type = "secret"``, which are secrets whatever they are called. Any
    other key is judged by its name.
    """
    if key in secrets:
        return True
    upper = (key or "").upper()
    return any(marker in upper for marker in _SECRET_MARKERS)


def redact_uri(text: str) -> str:
    """Replace the password of every ``scheme://user:password@`` in *text*."""
    if not text:
        return text
    return _URI_PASSWORD.sub(lambda m: m.group("head") + MASK + m.group("at"), text)


def redact(key: str, value: str, secrets=()) -> str:
    """The value of *key* as it may be printed: masked when the name or the
    schema (``secrets``) says it is a secret, with any URI password dropped
    otherwise."""
    if is_secret_key(key, secrets):
        return mask_value(value)
    return redact_uri(value)
