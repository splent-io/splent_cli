"""What many commands need is done in one place.

Each of these was once written again in dozens of files, and the copies did
not agree. ``product:port`` kept the quotes of a .env value, for one.
"""

import re
from pathlib import Path

import pytest

import splent_cli
from splent_cli.utils.io_utils import read_env_file
from splent_cli.utils.refs import bare_name, short_name, unpinned

SOURCE = Path(splent_cli.__file__).parent

ONE_PLACE = [
    (
        r"open\([^)\n]*pyproject[^)\n]*\)[^\n]*\n[^\n]*tomllib\.load\(",
        "project_toml.load, or a product that follows its line has no features",
        (),
    ),
    (
        r'(?:removeprefix|replace)\("splent_feature_"',
        "refs.short_name",
        ("utils/refs.py",),
    ),
    (
        r'split\("/"\)\[-1\]\.split\("@"',
        "refs.bare_name",
        (),
    ),
    (
        r'(?:, |/ )"\.splent_cache"',
        "cache_utils.features_cache or cache_dir",
        (),
    ),
    (
        r'\("features", "features_dev", "features_prod"\)',
        "refs.FEATURE_LIST_KEYS",
        ("utils/refs.py",),
    ),
]


@pytest.mark.parametrize("copy, use, home", ONE_PLACE, ids=[u for _, u, _ in ONE_PLACE])
def test_nobody_writes_their_own(copy, use, home):
    found = [
        path.relative_to(SOURCE).as_posix()
        for path in SOURCE.rglob("*.py")
        if re.search(copy, path.read_text(encoding="utf-8"))
    ]
    assert sorted(set(found) - set(home)) == [], f"Use {use}."


@pytest.mark.parametrize(
    "ref",
    [
        "auth",
        "splent_feature_auth",
        "splent_feature_auth@v1.2.7",
        "splent-io/splent_feature_auth@v1.2.7",
        "forge.example.org/splent-io/splent_feature_auth@v1.2.7",
    ],
)
def test_the_short_name_of_any_spelling(ref):
    assert short_name(ref) == "auth"


def test_the_other_names():
    ref = "splent-io/splent_feature_auth@v1.2.7"
    assert bare_name(ref) == "splent_feature_auth"
    assert unpinned(ref) == "splent-io/splent_feature_auth"


def test_an_env_file_is_read_as_docker_reads_it(tmp_path):
    env = tmp_path / ".env"
    assert read_env_file(env) == {}
    env.write_text('# note\nexport A=1\nLABEL="My wiki"\nTOKEN=a=b#c\n\nbroken\n')
    assert read_env_file(env) == {"A": "1", "LABEL": "My wiki", "TOKEN": "a=b#c"}
