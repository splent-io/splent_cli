"""A UVL model as a person reads it: without comments, nor the package each
feature comes from, which says its name again."""

import re

#: A quoted name, a comment, or an attribute block, whichever comes first, so
#: that a // inside quotes is not taken for a comment.
_TOKEN = re.compile(r"""'[^'\n]*'|"[^"\n]*"|//[^\n]*|/\*.*?\*/""", re.DOTALL)
_BLOCK = re.compile(r"""\s*\{((?:'[^'\n]*'|"[^"\n]*"|[^{}'"])*)\}""")
_ATTRIBUTE = re.compile(r"""(?:'[^'\n]*'|"[^"\n]*"|[^,'"])+""")
_PACKAGE = ("org", "package")


def _no_comment(match) -> str:
    return "" if match[0].startswith(("//", "/*")) else match[0]


def _other_attributes(match) -> str:
    kept = [
        attribute.strip()
        for attribute in _ATTRIBUTE.findall(match[1])
        if attribute.split(maxsplit=1)[:1] and attribute.split()[0] not in _PACKAGE
    ]
    return f" {{{', '.join(kept)}}}" if kept else ""


def readable(text: str, rules: bool = True) -> str:
    """The model, still valid UVL. ``rules=False`` leaves the tree alone."""
    text = _BLOCK.sub(_other_attributes, _TOKEN.sub(_no_comment, text))
    lines = [line.rstrip().expandtabs(4) for line in text.splitlines()]
    lines = [line for line in lines if line]
    if "constraints" in lines:
        at = lines.index("constraints")
        lines = lines[:at] + (["", *lines[at:]] if rules else [])
    return "\n".join(lines) + "\n"
