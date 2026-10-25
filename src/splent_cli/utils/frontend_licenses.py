"""Which licences a feature's frontend bundle may ship (SD-01, D8).

A bundle is combined with the feature's own code, so what it ships has to
be compatible with the licence the feature declares in ``[project].license``.
SPLENT's core and catalog are LGPL-3.0-or-later and its UVL layer
GPL-3.0-or-later (D8): a GPL library in an LGPL feature would make the
combined bundle GPL, and the declaration would mislead.

Each package of ``assets/meta/third_party.json`` (what webpack put in the
bundle, read from the package itself, see services/frontend.py) gets a
verdict:

* ``allowed``: ships.
* ``review``: ships, with a warning (fonts under OFL, CC-BY data and icons,
  LaTeX packages under LPPL, AGPL in a GPL feature).
* ``blocked``: stops the release. So does a licence the policy does not know,
  a package without one, ``UNLICENSED`` and ``SEE LICENSE IN ...``, unless
  ``splent.licenseExceptions`` in frontend/package.json names the package
  with a reason and an expiry that has not passed.

An SPDX ``OR`` takes the best of its options (jszip's ``(MIT OR GPL-3.0)``
ships as MIT), an ``AND`` the worst, and ``WITH`` is judged by the licence
before it.
"""

from __future__ import annotations

import dataclasses
import datetime
import re

ALLOWED = "allowed"
REVIEW = "review"
BLOCKED = "blocked"
_RANK = {ALLOWED: 0, REVIEW: 1, BLOCKED: 2}

# The feature's own licence, as the columns of the policy.
LGPL = "LGPL"
GPL = "GPL"
AGPL = "AGPL"

PERMISSIVE = frozenset(
    {
        "MIT",
        "ISC",
        "BSD-2-Clause",
        "BSD-3-Clause",
        "0BSD",
        "Apache-2.0",
        "Zlib",
        "CC0-1.0",
        "Unlicense",
        "BlueOak-1.0.0",
        "Python-2.0",
    }
)
WEAK_COPYLEFT = frozenset(
    {
        "MPL-2.0",
        "LGPL-2.1-only",
        "LGPL-2.1-or-later",
        "LGPL-3.0-only",
        "LGPL-3.0-or-later",
    }
)
GPL_COMPATIBLE_WITH_3 = frozenset(
    {"GPL-2.0-or-later", "GPL-3.0-only", "GPL-3.0-or-later"}
)
GPL_2_ONLY = frozenset({"GPL-2.0-only"})
AFFERO = frozenset({"AGPL-3.0-only", "AGPL-3.0-or-later"})
# Fonts, icons and data, and LaTeX packages (LPPL, a free licence with terms
# of its own on modified copies), which a feature ships beside its code.
NEEDS_REVIEW = frozenset({"OFL-1.1", "CC-BY-4.0", "LPPL-1.3c"})

_KNOWN = (
    PERMISSIVE
    | WEAK_COPYLEFT
    | GPL_COMPATIBLE_WITH_3
    | GPL_2_ONLY
    | AFFERO
    | NEEDS_REVIEW
)
_BY_LOWER = {name.lower(): name for name in _KNOWN}

# Identifiers SPDX deprecated, which old package.json files still carry.
_DEPRECATED = {
    "gpl-2.0": "GPL-2.0-only",
    "gpl-3.0": "GPL-3.0-only",
    "lgpl-2.1": "LGPL-2.1-only",
    "lgpl-3.0": "LGPL-3.0-only",
    "agpl-3.0": "AGPL-3.0-only",
}

# How many days before an exception expires the release starts saying so.
EXPIRY_NOTICE_DAYS = 30


def policy_of(feature_license: str | None) -> str:
    """The column of the policy for a feature licensed FEATURE_LICENSE.

    GPL and AGPL features take what their licence allows. Anything else,
    LGPL and a licence the policy has no column for included, takes the
    strictest one, LGPL's.
    """
    text = (feature_license or "").upper()
    if "AGPL" in text:
        return AGPL
    if re.search(r"(^|[^L])GPL", text):
        return GPL
    return LGPL


def canonical(identifier: str) -> str | None:
    """The SPDX id IDENTIFIER stands for, or None when the policy does not
    know it. ``GPL-3.0+`` is ``GPL-3.0-or-later``, and a deprecated bare
    ``GPL-3.0`` is ``GPL-3.0-only``."""
    name = identifier.strip()
    later = name.endswith("+")
    if later:
        name = name[:-1]
    lower = name.lower()
    if later:
        lower = re.sub(r"-only$", "", lower) + "-or-later"
    else:
        lower = _DEPRECATED.get(lower, lower).lower()
    return _BY_LOWER.get(lower)


def _verdict_of_id(identifier: str, policy: str) -> str:
    name = canonical(identifier)
    if name is None:
        return BLOCKED
    if name in PERMISSIVE or name in WEAK_COPYLEFT:
        return ALLOWED
    if name in NEEDS_REVIEW:
        return REVIEW
    if name in GPL_2_ONLY:
        return BLOCKED
    if name in GPL_COMPATIBLE_WITH_3:
        return BLOCKED if policy == LGPL else ALLOWED
    if name in AFFERO:
        return {LGPL: BLOCKED, GPL: REVIEW, AGPL: ALLOWED}[policy]
    return BLOCKED


_TOKEN = re.compile(r"\s*(\(|\)|[^\s()]+)")


class _Parser:
    """A recursive descent over an SPDX expression: OR binds loosest, then
    AND, then WITH."""

    def __init__(self, text: str, policy: str):
        self.tokens = [t for t in _TOKEN.findall(text) if t.strip()]
        self.at = 0
        self.policy = policy

    def peek(self) -> str | None:
        return self.tokens[self.at] if self.at < len(self.tokens) else None

    def take(self) -> str | None:
        token = self.peek()
        self.at += 1
        return token

    def expression(self) -> str:
        best = self.term()
        while (self.peek() or "").upper() == "OR":
            self.take()
            option = self.term()
            best = min(best, option, key=_RANK.get)
        return best

    def term(self) -> str:
        worst = self.factor()
        while (self.peek() or "").upper() == "AND":
            self.take()
            part = self.factor()
            worst = max(worst, part, key=_RANK.get)
        return worst

    def factor(self) -> str:
        token = self.take()
        if token is None or token == ")":
            raise ValueError("incomplete expression")
        if token == "(":
            inner = self.expression()
            if self.take() != ")":
                raise ValueError("unbalanced parentheses")
            verdict = inner
        else:
            verdict = _verdict_of_id(token, self.policy)
        if (self.peek() or "").upper() == "WITH":
            self.take()
            if self.take() in (None, "(", ")"):
                raise ValueError("WITH names no exception")
        return verdict


def verdict(expression: str | None, policy: str) -> str:
    """ALLOWED, REVIEW or BLOCKED for a package licensed EXPRESSION in a
    feature of POLICY. No licence, ``UNLICENSED``, ``SEE LICENSE IN ...`` and
    an expression that does not parse are BLOCKED."""
    text = (expression or "").strip()
    if (
        not text
        or text.upper() == "UNLICENSED"
        or text.upper().startswith("SEE LICENSE")
    ):
        return BLOCKED
    parser = _Parser(text, policy)
    try:
        result = parser.expression()
    except ValueError:
        return BLOCKED
    return BLOCKED if parser.peek() is not None else result


@dataclasses.dataclass
class LicenseReport:
    """What the licence gate found. ``problems`` stop the release."""

    problems: list[str] = dataclasses.field(default_factory=list)
    warnings: list[str] = dataclasses.field(default_factory=list)
    licenses: dict[str, int] = dataclasses.field(default_factory=dict)
    checked: int = 0


def _exception_for(name: str, exceptions) -> dict | None:
    for entry in exceptions or []:
        if isinstance(entry, dict) and entry.get("package") == name:
            return entry
    return None


def check(
    third_party: dict,
    feature_license: str | None,
    exceptions=(),
    today: datetime.date | None = None,
) -> LicenseReport:
    """The licence gate over THIRD_PARTY (``assets/meta/third_party.json``).

    EXCEPTIONS is ``splent.licenseExceptions``: ``[{package, reason,
    expires}]``. One lets a blocked or reviewed package ship until its
    ``expires`` (an ISO date); without a reason or an expiry, or past it, it
    lets nothing through.
    """
    today = today or datetime.date.today()
    policy = policy_of(feature_license)
    own = feature_license or "no licence"
    report = LicenseReport()
    entries = [
        *((p, "") for p in third_party.get("packages", [])),
        *((v, " (vendored)") for v in third_party.get("vendored", [])),
    ]
    for entry, kind in entries:
        name = entry.get("name") or "?"
        version = entry.get("version") or "?"
        license_ = entry.get("license")
        report.checked += 1
        report.licenses[license_ or "none"] = (
            report.licenses.get(license_ or "none", 0) + 1
        )
        found = verdict(license_, policy)
        if found == ALLOWED:
            continue
        what = f"{name} {version}{kind} is {license_ or 'without a licence'}"
        exception = _exception_for(name, exceptions)
        if exception is not None:
            allowed, note = _exception_allows(exception, today)
            if allowed:
                report.warnings.append(f"{what}, shipped by an exception {note}")
                continue
            report.problems.append(f"{what}, and its exception {note}")
            continue
        if found == REVIEW:
            report.warnings.append(f"{what}, which needs a review in a {own} feature")
        else:
            report.problems.append(f"{what}, which a {own} feature cannot ship")
    return report


def _exception_allows(entry: dict, today: datetime.date) -> tuple[bool, str]:
    """Whether a licenceException lets its package through, and what to say."""
    reason = str(entry.get("reason") or "").strip()
    expires = entry.get("expires")
    if not reason:
        return False, "gives no reason"
    try:
        until = datetime.date.fromisoformat(str(expires))
    except (TypeError, ValueError):
        return False, f"has no expiry date ({expires!r}): write one as YYYY-MM-DD"
    if until < today:
        return False, f"expired on {until.isoformat()}"
    left = (until - today).days
    soon = f", in {left} day(s)" if left <= EXPIRY_NOTICE_DAYS else ""
    return True, f"until {until.isoformat()}{soon} ({reason})"
