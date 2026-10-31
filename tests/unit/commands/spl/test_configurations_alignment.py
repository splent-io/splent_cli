"""spl:configurations lines its Size column up whatever the colours."""

import re

from splent_cli.commands.spl.spl_configurations import _row

HEADER = f"  {'#':<4} {'Features':<60} Size"


def _visible(text):
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def test_the_size_column_starts_where_the_header_says():
    rows = [
        _row(1, ["a"], core={"a"}, dead=set()),
        _row(12, ["a", "bb", "ccc"], core={"a"}, dead={"ccc"}),
    ]
    for row in rows:
        shown = _visible(row)
        assert shown.rstrip().endswith(("base", "+2"))
        assert shown.index(shown.split()[-1]) == HEADER.index("Size")
