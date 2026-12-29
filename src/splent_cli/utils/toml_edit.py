"""Write a parsed TOML file back by editing only what changed.

The commands that edit a product's pyproject.toml load it with tomllib,
change the dict and used to write it back with ``tomli_w.dumps``, which
drops every comment, blank line and quote style. The comments in
``[tool.splent.config]`` explain why each value is what it is, and one
``feature:unlock`` was enough to erase them.

:func:`edit_toml` takes the original text and the data the command wants and
returns the text with the smallest edits that get there.

* A string in a list that changes is rewritten between its quotes, in the
  quote style it had, so a comment after it stays.
* A new entry in a list goes on a line of its own after the entry before it,
  with that entry's indentation (or after it, inline, in a one-line list).
* An entry that goes takes its own line with it, comment included, when it
  sits on a line of its own, and only itself otherwise.
* A new key goes after the last key of its table, and a new table after the
  last table of its parent, in the format tomli_w would give them. A table
  that so far was only implied by its sub-tables (``[tool.splent.config]``
  with no ``[tool.splent]``) gets its header just before the first of them.
* Lines it adds use the file's own line ending, so a CRLF file stays CRLF.
* When a run of entries is replaced by a different number of entries, the
  old lines go, comments and all, so no comment ends up on an unrelated one.
* A key or a table that goes takes its lines and nothing else.
* Any other value that changes is rewritten where it is.

The result is parsed and compared with the data asked for. Anything else,
including a layout this editor does not know how to change (an array of
tables, a table built from dotted keys), raises :class:`TomlEditError` and
nothing is written. ``upgrade_plan.replace_feature_pins`` rewrites the
feature pins of ``feature:upgrade`` on the same scan, through
:func:`array_strings`.

:func:`key_comments` reads the same scan the other way round. It returns
the comment written above each key of a table, which is how a feature
documents its settings, so the marketplace can show it.

No third party round-trip library is needed. tomlkit would keep the
formatting too, but it is one more dependency every CLI install and image
has to carry, and replacing a list through it still loses the comments
inside that list, which are the ones this module is for.
"""

from __future__ import annotations

import copy
import difflib
import os
import re
import tomllib
from dataclasses import dataclass, field

import click
import tomli_w

from splent_cli.utils.io_utils import atomic_write
from splent_cli.utils import project_toml


class TomlEditError(click.ClickException):
    """The file cannot be edited in place into exactly the data asked for."""


_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")
_SCALAR = re.compile(r"[^\s,\]\}#]+")
_LINE_SCALAR = re.compile(r"[^\n#]*")
_ESCAPES = {"b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", '"': '"', "\\": "\\"}


# ── What the text holds ───────────────────────────────────────────────


@dataclass
class _Item:
    """One element of an array, its span and, for a one-line string, its quote."""

    start: int
    end: int
    quote: str | None


@dataclass
class _Array:
    open: int
    close: int
    items: list[_Item] = field(default_factory=list)


@dataclass
class _KeyValue:
    path: tuple[str, ...]
    table: tuple[str, ...]
    line_start: int
    value_start: int
    value_end: int
    line_end: int
    array: _Array | None
    in_aot: bool


@dataclass
class _Table:
    path: tuple[str, ...]
    start: int
    header_end: int
    body_end: int
    aot: bool


@dataclass
class _Doc:
    text: str
    tables: list[_Table]
    kvs: list[_KeyValue]

    def kv(self, path: tuple[str, ...]) -> _KeyValue | None:
        for kv in self.kvs:
            if kv.path == path and not kv.in_aot:
                return kv
        return None

    def table(self, path: tuple[str, ...]) -> _Table | None:
        for table in self.tables:
            if table.path == path and not table.aot:
                return table
        return None

    def under(self, path: tuple[str, ...]) -> tuple[list[_KeyValue], list[_Table]]:
        """Every key and table that lives at *path* or below it."""
        n = len(path)
        kvs = [kv for kv in self.kvs if kv.path[:n] == path]
        tables = [t for t in self.tables if t.path[:n] == path]
        return kvs, tables


class _Scanner:
    """Just enough of TOML to know where each key, table and array item is."""

    def __init__(self, text: str):
        self.text = text
        self.n = len(text)

    def _fail(self, at: int, what: str):
        line = self.text.count("\n", 0, at) + 1
        raise TomlEditError(f"line {line} of the file, {what}")

    def _inline_ws(self, i: int) -> int:
        while i < self.n and self.text[i] in " \t":
            i += 1
        return i

    def _blank(self, i: int) -> int:
        while i < self.n:
            c = self.text[i]
            if c in " \t\r\n":
                i += 1
            elif c == "#":
                end = self.text.find("\n", i)
                i = self.n if end < 0 else end
            else:
                break
        return i

    def _line_end(self, i: int) -> int:
        """Past the newline that ends the line of a value ending at *i*."""
        i = self._inline_ws(i)
        if i < self.n and self.text[i] == "#":
            end = self.text.find("\n", i)
            return self.n if end < 0 else end + 1
        if i < self.n and self.text[i] == "\r" and self.text.startswith("\r\n", i):
            return i + 2
        if i < self.n and self.text[i] == "\n":
            return i + 1
        if i < self.n:
            self._fail(i, "unexpected text after a value")
        return i

    def _string(self, i: int) -> tuple[int, bool]:
        """End of the string at *i*, and whether it is a multi-line one."""
        text = self.text
        quote = text[i]
        if text.startswith(quote * 3, i):
            close = text.find(quote * 3, i + 3)
            while quote == '"' and close > 0 and _escaped(text, close):
                close = text.find(quote * 3, close + 1)
            if close < 0:
                self._fail(i, "a multi-line string never closes")
            end = close + 3
            while end < self.n and text[end] == quote and end - close < 5:
                end += 1
            return end, True
        j = i + 1
        while j < self.n:
            c = text[j]
            if c == "\n":
                self._fail(i, "a string runs to the end of the line")
            if quote == '"' and c == "\\":
                j += 2
                continue
            if c == quote:
                return j + 1, False
            j += 1
        self._fail(i, "a string never closes")

    def _key(self, i: int) -> tuple[list[str], int]:
        parts: list[str] = []
        while True:
            i = self._inline_ws(i)
            if i < self.n and self.text[i] in "\"'":
                end, multiline = self._string(i)
                if multiline:
                    self._fail(i, "a key cannot be a multi-line string")
                raw = self.text[i + 1 : end - 1]
                parts.append(_decode_basic(raw) if self.text[i] == '"' else raw)
                i = end
            else:
                match = _BARE_KEY.match(self.text, i)
                if not match:
                    self._fail(i, "a key was expected")
                parts.append(match.group(0))
                i = match.end()
            i = self._inline_ws(i)
            if i < self.n and self.text[i] == ".":
                i += 1
                continue
            return parts, i

    def _value(self, i: int, top: bool) -> tuple[int, _Array | None]:
        c = self.text[i] if i < self.n else ""
        if c in ("'", '"'):
            end, _ = self._string(i)
            return end, None
        if c == "[":
            return self._array(i)
        if c == "{":
            return self._inline_table(i + 1), None
        match = (_LINE_SCALAR if top else _SCALAR).match(self.text, i)
        if not match or match.end() == i:
            self._fail(i, "a value was expected")
        end = match.end()
        while top and end > i and self.text[end - 1] in " \t\r":
            end -= 1
        return end, None

    def _array(self, open_at: int) -> tuple[int, _Array]:
        array = _Array(open=open_at, close=-1)
        i = open_at + 1
        while True:
            i = self._blank(i)
            if i >= self.n:
                self._fail(i, "an array never closes")
            if self.text[i] == "]":
                array.close = i
                return i + 1, array
            start = i
            quote = None
            if self.text[i] in "\"'":
                i, multiline = self._string(i)
                if not multiline:
                    quote = self.text[start]
            else:
                i, _ = self._value(i, False)
            array.items.append(_Item(start, i, quote))
            i = self._blank(i)
            if i < self.n and self.text[i] == ",":
                i += 1
            elif i < self.n and self.text[i] == "]":
                array.close = i
                return i + 1, array
            else:
                self._fail(i, "a comma or a closing bracket was expected")

    def _inline_table(self, i: int) -> int:
        while True:
            i = self._blank(i)
            if i < self.n and self.text[i] == "}":
                return i + 1
            _, i = self._key(i)
            if i >= self.n or self.text[i] != "=":
                self._fail(i, "an equals sign was expected")
            i, _ = self._value(self._inline_ws(i + 1), False)
            i = self._blank(i)
            if i < self.n and self.text[i] == ",":
                i += 1
            elif i < self.n and self.text[i] == "}":
                return i + 1
            else:
                self._fail(i, "a comma or a closing brace was expected")

    def scan(self) -> _Doc:
        tables: list[_Table] = []
        kvs: list[_KeyValue] = []
        current = _Table((), 0, 0, 0, False)
        tables_root = current
        i = 1 if self.text.startswith("﻿") else 0
        while True:
            i = self._blank(i)
            if i >= self.n:
                break
            line_start = self.text.rfind("\n", 0, i) + 1
            if self.text[i] == "[":
                double = self.text.startswith("[[", i)
                parts, i = self._key(i + (2 if double else 1))
                close = "]]" if double else "]"
                if not self.text.startswith(close, i):
                    self._fail(i, "a table header never closes")
                end = self._line_end(i + len(close))
                current = _Table(tuple(parts), line_start, end, end, double)
                tables.append(current)
                i = end
                continue
            parts, i = self._key(i)
            if i >= self.n or self.text[i] != "=":
                self._fail(i, "an equals sign was expected")
            value_start = self._inline_ws(i + 1)
            value_end, array = self._value(value_start, True)
            end = self._line_end(value_end)
            kvs.append(
                _KeyValue(
                    current.path + tuple(parts),
                    current.path,
                    line_start,
                    value_start,
                    value_end,
                    end,
                    array,
                    current.aot or any(t.aot for t in tables if _inside(current, t)),
                )
            )
            current.body_end = end
            i = end
        return _Doc(self.text, [tables_root, *tables], kvs)


def _inside(table: _Table, other: _Table) -> bool:
    """Whether *table* is a sub-table of an array of tables declared before it."""
    return other is not table and table.path[: len(other.path)] == other.path


def _escaped(text: str, at: int) -> bool:
    backslashes = 0
    while at - backslashes - 1 >= 0 and text[at - backslashes - 1] == "\\":
        backslashes += 1
    return backslashes % 2 == 1


def _decode_basic(raw: str) -> str:
    if "\\" not in raw:
        return raw
    out, i = [], 0
    while i < len(raw):
        c = raw[i]
        if c != "\\" or i + 1 >= len(raw):
            out.append(c)
            i += 1
            continue
        nxt = raw[i + 1]
        if nxt in _ESCAPES:
            out.append(_ESCAPES[nxt])
            i += 2
        elif nxt in "uU":
            width = 4 if nxt == "u" else 8
            try:
                out.append(chr(int(raw[i + 2 : i + 2 + width], 16)))
            except ValueError:
                out.append(raw[i : i + 2 + width])
            i += 2 + width
        else:
            out.append(raw[i : i + 2])
            i += 2
    return "".join(out)


# ── Rendering new values ──────────────────────────────────────────────


def _scalar(value) -> str:
    return tomli_w.dumps({"v": value})[len("v = ") :].rstrip("\n")


def _key(key: str) -> str:
    return key if _BARE_KEY.fullmatch(key) else _scalar(key)


def _inline(value) -> str:
    """A value on one line, tables inline, for a spot that holds a value."""
    if isinstance(value, dict):
        if not value:
            return "{}"
        body = ", ".join(f"{_key(k)} = {_inline(v)}" for k, v in value.items())
        return "{ " + body + " }"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_inline(v) for v in value) + "]"
    return _scalar(value)


def _key_value(key: str, value) -> str:
    """``key = value`` lines as tomli_w writes them, lists one item per line."""
    if isinstance(value, dict) or (
        isinstance(value, list) and any(isinstance(v, dict) for v in value)
    ):
        return f"{_key(key)} = {_inline(value)}\n"
    return tomli_w.dumps({key: value})


def _string_like(item: _Item, value: str) -> str:
    """*value* as a string in the quote style of the item it replaces."""
    if (
        item.quote == "'"
        and "'" not in value
        and not any(ord(c) < 32 or ord(c) == 127 for c in value)
    ):
        return f"'{value}'"
    return _scalar(value)


def _section(path: tuple[str, ...], values: dict) -> str:
    """A new table at *path* holding *values*, as tomli_w writes it."""
    wrapped: dict = values
    for part in reversed(path):
        wrapped = {part: wrapped}
    return tomli_w.dumps(wrapped)


# ── Working out the edits ─────────────────────────────────────────────


class _Editor:
    def __init__(self, doc: _Doc):
        self.doc = doc
        self.text = doc.text
        self.edits: list[tuple[int, int, int, str]] = []

    def _edit(self, start: int, end: int, replacement: str):
        self.edits.append((start, end, len(self.edits), replacement))

    def _refuse(self, path: tuple[str, ...], why: str):
        raise TomlEditError(f"{'.'.join(path) or 'the top level'} {why}")

    # Dicts

    def diff(self, old: dict, new: dict, path: tuple[str, ...]):
        for key in old:
            if key not in new:
                self.delete(path + (key,))
        for key in new:
            if key in old and old[key] != new[key]:
                self.change(path + (key,), old[key], new[key])
        added = {k: v for k, v in new.items() if k not in old}
        if added:
            self.add(path, added)

    def change(self, path: tuple[str, ...], old, new):
        kv = self.doc.kv(path)
        if kv is not None:
            if (
                kv.array is not None
                and isinstance(old, list)
                and isinstance(new, list)
                and len(kv.array.items) == len(old)
                and all(isinstance(v, str) for v in old + new)
                and all(item.quote for item in kv.array.items)
            ):
                self.edit_array(kv.array, old, new)
            elif isinstance(old, str) and isinstance(new, str):
                quote = self.text[kv.value_start]
                single = not self.text.startswith(quote * 3, kv.value_start)
                item = _Item(0, 0, quote if single else None)
                self._edit(kv.value_start, kv.value_end, _string_like(item, new))
            else:
                self._edit(kv.value_start, kv.value_end, _value_text(new))
            return
        if isinstance(old, dict) and isinstance(new, dict):
            self.diff(old, new, path)
            return
        self._refuse(path, "is not a plain key or table")

    def delete(self, path: tuple[str, ...]):
        kvs, tables = self.doc.under(path)
        spans = [(kv.line_start, kv.line_end) for kv in kvs]
        spans += [(t.start, t.body_end) for t in tables]
        if not spans:
            self._refuse(path, "could not be found to remove it")
        spans.sort()
        merged: list[list[int]] = []
        for start, end in spans:
            if merged and start <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])
        for start, end in merged:
            self._edit(start, end, "")

    def add(self, path: tuple[str, ...], added: dict):
        table = self.doc.table(path)
        if table is None:
            kvs, tables = self.doc.under(path)
            # A table with no header of its own is either spelled with dotted
            # keys under a shorter header (``[tool]`` then ``splent.x = 1``),
            # which this editor does not extend, or only implied by the
            # headers of its sub-tables (``[tool.splent.config]``), which is
            # plain TOML and takes a header of its own like any new table.
            if any(_strict_prefix(kv.table, path) for kv in kvs):
                self._refuse(path, "is written with dotted keys")
            section = _section(path, added)
            if tables:
                at = self._lead_start(min(t.start for t in tables))
                before = self.text[:at].replace("\r\n", "\n")
                lead = "\n" if before and not before.endswith("\n\n") else ""
                self._edit(at, at, lead + section + "\n")
            else:
                self._insert_section(path, section)
            return
        keys = {k: v for k, v in added.items() if not isinstance(v, dict)}
        subtables = {k: v for k, v in added.items() if isinstance(v, dict)}
        if keys:
            at = table.body_end
            if path == () and not any(kv.path[:-1] == () for kv in self.doc.kvs):
                headers = [t for t in self.doc.tables if t.path]
                at = headers[0].start if headers else len(self.text)
            block = "".join(_key_value(k, v) for k, v in keys.items())
            self._edit(at, at, self._newline_before(at) + block)
        for key, value in subtables.items():
            self._insert_section(path + (key,), _section(path + (key,), value))

    def _lead_start(self, at: int) -> int:
        """Where the comment lines written right above the line at *at* start."""
        text = self.text
        while at > 0:
            start = text.rfind("\n", 0, at - 1) + 1
            if not text[start:at].strip().startswith("#"):
                break
            at = start
        return at

    def _newline_before(self, at: int) -> str:
        if at > 0 and at == len(self.text) and not self.text.endswith("\n"):
            return "\n"
        return ""

    def _insert_section(self, path: tuple[str, ...], section: str):
        """Put a new table after the last table of its closest parent."""
        for depth in range(len(path) - 1, -1, -1):
            parent = path[:depth]
            if not parent:
                break
            _, tables = self.doc.under(parent)
            if tables:
                at = max(t.body_end for t in tables)
                self._edit(at, at, self._newline_before(at) + "\n" + section)
                return
        at = len(self.text)
        lead = "" if not self.text else ("\n" if self.text.endswith("\n") else "\n\n")
        self._edit(at, at, lead + section)

    # Lists of strings

    def edit_array(self, array: _Array, old: list[str], new: list[str]):
        items = array.items
        matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
        for op, i1, i2, j1, j2 in matcher.get_opcodes():
            if op == "equal":
                continue
            if op == "replace" and i2 - i1 != j2 - j1:
                if self._replace_lines(items[i1:i2], new[j1:j2]):
                    continue
            paired = min(i2 - i1, j2 - j1) if op == "replace" else 0
            for k in range(paired):
                item = items[i1 + k]
                self._edit(
                    item.start,
                    item.end,
                    _string_like(item, new[j1 + k]),
                )
            if i2 - i1 > paired:
                self._remove_items(array, i1 + paired, i2)
            if j2 - j1 > paired:
                anchor = i1 + paired - 1
                self._insert_items(array, anchor, new[j1 + paired : j2])

    def _replace_lines(self, old: list[_Item], values: list[str]) -> bool:
        """Swap entries that each sit on a line of their own for new lines.

        Used when a run of entries is replaced by a different number of
        them. Rewriting them in place by position would leave the comment
        written about one entry on the line of an unrelated one, so the old
        lines go, comments and all, and the new ones take their place.
        """
        lines = [self._own_line(item) for item in old]
        if not all(lines):
            return False
        at = lines[0][0]
        indent = _indent(self.text, at)
        quote = _Item(0, 0, '"')
        block = "".join(f"{indent}{_string_like(quote, v)},\n" for v in values)
        self._edit(at, at, block)
        for start, end in lines:
            self._edit(start, end, "")
        return True

    def _own_line(self, item: _Item) -> tuple[int, int] | None:
        """The line an item sits on alone (comment included), or None."""
        text = self.text
        line_start = text.rfind("\n", 0, item.start) + 1
        if text[line_start : item.start].strip(" \t"):
            return None
        match = re.compile(r"[ \t]*,?[ \t]*(#[^\n]*)?\r?(\n|$)").match(text, item.end)
        if not match:
            return None
        return line_start, match.end()

    def _remove_items(self, array: _Array, first: int, stop: int):
        items = array.items
        lines = [self._own_line(items[k]) for k in range(first, stop)]
        if all(lines):
            for start, end in lines:
                self._edit(start, end, "")
            return
        if stop < len(items):
            self._edit(items[first].start, items[stop].start, "")
        elif first > 0:
            self._edit(items[first - 1].end, items[stop - 1].end, "")
        else:
            self._edit(array.open + 1, array.close, "")

    def _insert_items(self, array: _Array, anchor: int, values: list[str]):
        items = array.items
        text = self.text
        quote = _Item(0, 0, '"')
        if anchor >= 0:
            item = items[anchor]
            own = self._own_line(item)
            if own is not None:
                indent = _indent(text, own[0])
                if not re.match(r"[ \t]*,", text[item.end :]):
                    self._edit(item.end, item.end, ",")
                block = "".join(f"{indent}{_string_like(quote, v)},\n" for v in values)
                at = own[1]
                if at == len(text) or text[at - 1] != "\n":
                    block = "\n" + block
                self._edit(at, at, block)
            else:
                joined = "".join(f", {_string_like(quote, v)}" for v in values)
                self._edit(item.end, item.end, joined)
            return
        if items:
            first = items[0]
            own = self._own_line(first)
            if own is not None:
                indent = _indent(text, own[0])
                block = "".join(f"{indent}{_string_like(quote, v)},\n" for v in values)
                self._edit(own[0], own[0], block)
            else:
                joined = "".join(f"{_string_like(quote, v)}, " for v in values)
                self._edit(first.start, first.start, joined)
            return
        close_line = text.rfind("\n", array.open, array.close)
        if close_line >= 0 and not text[close_line + 1 : array.close].strip(" \t"):
            indent = _indent(text, close_line + 1) + "    "
            block = "".join(f"{indent}{_string_like(quote, v)},\n" for v in values)
            self._edit(close_line + 1, close_line + 1, block)
        else:
            joined = ", ".join(_string_like(quote, v) for v in values)
            self._edit(array.open + 1, array.close, joined)

    def apply(self) -> str:
        out: list[str] = []
        pos = 0
        first = self.text.find("\n")
        crlf = first > 0 and self.text[first - 1] == "\r"
        for start, end, _, replacement in sorted(self.edits):
            if start < pos:
                raise TomlEditError("two of the changes would overlap")
            if crlf:
                # New lines take the file's own line ending.
                replacement = replacement.replace("\n", "\r\n")
            out.append(self.text[pos:start])
            out.append(replacement)
            pos = end
        out.append(self.text[pos:])
        return "".join(out)


def _strict_prefix(prefix: tuple[str, ...], path: tuple[str, ...]) -> bool:
    return len(prefix) < len(path) and path[: len(prefix)] == prefix


def _indent(text: str, line_start: int) -> str:
    match = re.compile(r"[ \t]*").match(text, line_start)
    return match.group(0) if match else ""


def _value_text(value) -> str:
    if isinstance(value, list) and all(not isinstance(v, dict) for v in value):
        return tomli_w.dumps({"v": value})[len("v = ") :].rstrip("\n")
    return _inline(value)


def _target(old, new):
    """*new* without the empty tables it gained, as plain dicts and lists.

    ``data.setdefault("tool", {}).setdefault("splent", {})`` leaves an empty
    table behind in a file that had none. tomli_w wrote it as an empty
    header; it is not something the command meant to add.
    """
    if isinstance(new, dict):
        result = {}
        for key, value in new.items():
            before = old.get(key) if isinstance(old, dict) else None
            value = _target(before, value)
            if isinstance(value, dict) and not value and not isinstance(before, dict):
                continue
            result[key] = value
        return result
    if isinstance(new, (list, tuple)):
        return [_target(None, v) for v in new]
    return new


# ── Public API ────────────────────────────────────────────────────────


def edit_toml(text: str, data: dict) -> str:
    """Return *text* edited so that it parses to *data*, comments and all.

    Raises :class:`TomlEditError` when *text* does not parse, when a change
    is not one this editor makes in place, or when the result does not parse
    to exactly *data* (without the empty tables only touched on the way).
    """
    try:
        before = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise TomlEditError(f"the file is not valid TOML ({e})")
    wanted = _target(before, copy.deepcopy(data))
    if before == wanted:
        return text
    editor = _Editor(_Scanner(text).scan())
    editor.diff(before, wanted, ())
    result = editor.apply()
    try:
        after = tomllib.loads(result)
    except tomllib.TOMLDecodeError as e:
        raise TomlEditError(f"the edited file would not parse ({e})")
    if after != wanted:
        raise TomlEditError("the edit would have changed more than was asked")
    return result


def key_comments(text: str, table: tuple[str, ...]) -> dict[str, str]:
    """The comment that documents each key written directly in *table*.

    A key's comment is the block of ``#`` lines right above it, each line
    without its leading ``#`` and joined into one paragraph. When there is no
    block, it is the comment trailing the key's value instead. A blank line
    ends a block, so a comment separated from the key by one documents
    something else, and so does one above the table header. A key with
    neither maps to ``""``. Keys of sub-tables and of arrays of tables are
    left out.

    Raises :class:`TomlEditError` for a file the scanner cannot read.
    """
    doc = _Scanner(text).scan()
    # By TOML's grammar, what lies between the end of one statement and the
    # start of the next is only blank lines and comments.
    ends = sorted(
        [t.header_end for t in doc.tables[1:]] + [kv.line_end for kv in doc.kvs]
    )
    depth = len(table) + 1
    out: dict[str, str] = {}
    for kv in doc.kvs:
        if kv.in_aot or len(kv.path) != depth or kv.path[:-1] != table:
            continue
        gap_start = max((end for end in ends if end <= kv.line_start), default=0)
        block: list[str] = []
        for line in text[gap_start : kv.line_start].splitlines():
            stripped = line.lstrip("\ufeff").strip()
            block = (
                [*block, _comment_text(stripped)] if stripped.startswith("#") else []
            )
        comment = " ".join(part for part in block if part)
        if not comment:
            tail = text[kv.value_end : kv.line_end].strip()
            comment = _comment_text(tail) if tail.startswith("#") else ""
        out[kv.path[-1]] = comment
    return out


def _comment_text(line: str) -> str:
    """A comment line without its leading ``#`` marks and spaces."""
    return line.lstrip("#").strip()


@dataclass(frozen=True)
class ArrayString:
    """A one-line string of an array: its key, its value and where it is."""

    path: tuple[str, ...]
    value: str
    start: int
    end: int
    quote: str


def array_strings(text: str, paths) -> list[ArrayString]:
    """The one-line strings of the arrays at *paths*, in the order they appear.

    For an edit that rewrites an entry between its quotes and nothing else,
    such as ``upgrade_plan.replace_feature_pins``. ``start`` and ``end`` span
    the quotes. Multi-line strings, nested arrays, other values and keys of
    arrays of tables are left out.

    Raises :class:`TomlEditError` for a file the scanner cannot read.
    """
    found: list[ArrayString] = []
    for kv in _Scanner(text).scan().kvs:
        if kv.in_aot or kv.array is None or kv.path not in paths:
            continue
        for item in kv.array.items:
            if item.quote is None:
                continue
            raw = text[item.start + 1 : item.end - 1]
            value = _decode_basic(raw) if item.quote == '"' else raw
            found.append(ArrayString(kv.path, value, item.start, item.end, item.quote))
    return found


def write_toml(path: str | os.PathLike, data: dict) -> None:
    """Write *data* to the TOML file at *path*, keeping its comments and layout.

    The file is edited in place with :func:`edit_toml` and written atomically.
    When the edit cannot be made exactly, nothing is written and the
    :class:`TomlEditError` names the file.
    """
    # newline="" keeps CRLF as it is, so the lines the edit does not touch
    # are written back byte for byte.
    with open(path, encoding="utf-8", newline="") as f:
        text = f.read()
    data = project_toml.as_written(data, text, os.path.dirname(os.fspath(path)))
    try:
        result = edit_toml(text, data)
    except TomlEditError as e:
        raise TomlEditError(
            f"{path} was left as it was, because {e.message}. Make the change "
            "by hand, or move that part into a plain [table] with one key per "
            "line and run the command again."
        )
    if result != text:
        atomic_write(path, result, newline="")
