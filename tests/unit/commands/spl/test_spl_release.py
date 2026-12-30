"""spl:release, from the command line to splent.line.toml."""

import copy
import tomllib

import pytest
from click.testing import CliRunner

from splent_cli.commands.spl.spl_release import spl_release
from splent_cli.services import line_matrix, spl_store
from splent_cli.utils.io_utils import load_toml
from tests.unit.commands.spl.test_spl_test import INDEX, FakeLab, lab  # noqa: F401

AUTH = "splent_io/splent_feature_auth"
CACHE = "splent_io/splent_feature_cache"
RUNTIME = '[tool.splent.runtime]\nsplent_framework = "1.46.0"\n'


def _versions_in(spec):
    return {
        e.split("splent_feature_")[1].split("@")[0]: e.split("@")[1]
        for entries in spec["features"].values()
        for e in entries
    }


@pytest.fixture
def line(lab, tmp_path, monkeypatch):  # noqa: F811
    index = copy.deepcopy(INDEX)
    monkeypatch.setattr(line_matrix, "index_for", lambda workspace: index)
    monkeypatch.setattr(
        "splent_cli.commands.product.product_build.runtime_pins",
        lambda workspace: {"splent_framework": "1.47.0", "splent_cli": "1.83.0"},
    )

    class Line:
        path = (
            tmp_path / spl_store.working_copy_dirname("shop_spl") / "splent.line.toml"
        )

        def run(self, *args):
            return CliRunner().invoke(spl_release, ["shop_spl", *args])

        def read(self):
            return tomllib.loads(self.path.read_text())

        def publish(self, short, version):
            next(f for f in index["features"] if f["short"] == short)["version"] = (
                version
            )

        def follower(self, name, *shorts, release="1.0.0", version="v1.0.0"):
            index["products"].append(
                {
                    "name": name,
                    "spl": {"name": "shop_spl", "release": release},
                    "features": [
                        {"package": f"splent_feature_{s}", "version": version}
                        for s in shorts
                    ],
                }
            )

        def product(self, name, *features, extra=RUNTIME):
            (tmp_path / name).mkdir(exist_ok=True)
            listed = ", ".join(f'"{f}"' for f in features)
            (tmp_path / name / "pyproject.toml").write_text(
                f'[project]\nname = "{name}"\n[tool.splent]\nspl = "shop_spl"\n'
                f"features = [{listed}]\n{extra}"
            )
            return tmp_path / name

        def breaks(self, how):
            monkeypatch.setattr(FakeLab, "breaks", staticmethod(how))

    return Line()


def test_the_first_release_has_the_newest_of_everything(line):
    result = line.run()
    assert result.exit_code == 0, result.output
    release = line.read()
    assert release["line"].pop("date")
    assert release["line"] == {"name": "shop_spl", "version": "1.0.0"}
    assert release["features"]["auth"] == {
        "package": AUTH,
        "version": "v1.0.0",
        "always": True,
    }
    assert release["features"]["mail"]["env"] == "dev"
    assert release["runtime"]["splent_framework"] == "1.47.0"


def test_a_line_can_start_where_its_products_are(line):
    line.product("one", f"{AUTH}@v0.9.0")
    line.product("two", f"{CACHE}@v0.8.0", f"{AUTH}@v0.9.0")
    result = line.run("--from", "one", "--from", "two")
    assert result.exit_code == 0, result.output
    release = line.read()
    features = release["features"]
    assert features["auth"]["version"] == "v0.9.0"
    assert features["digest"]["version"] == "v1.0.0"
    assert list(features).index("cache") < list(features).index("auth")
    # The framework it was tested with, not the one the products had.
    assert release["runtime"]["splent_framework"] == "1.47.0"


def test_products_with_different_versions_cannot_start_it(line):
    line.product("one", f"{AUTH}@v0.9.0")
    line.product("two", f"{AUTH}@v0.8.0")
    result = line.run("--from", "one", "--from", "two")
    assert result.exit_code == 1
    assert "one has auth v0.9.0 and two has v0.8.0" in result.output
    assert not line.path.exists()


@pytest.mark.parametrize(
    "version, number", [("v1.0.1", "1.0.1"), ("v1.1.0", "1.1.0"), ("v2.0.0", "2.0.0")]
)
def test_the_number_follows_from_what_changes(line, version, number):
    line.run()
    line.publish("cache", version)
    result = line.run()
    assert result.exit_code == 0, result.output
    assert line.read()["line"]["version"] == number
    assert line.read()["features"]["cache"]["version"] == version


def test_with_nothing_new_there_is_no_release(line):
    line.run()
    before = line.path.read_text()
    result = line.run()
    assert "has the newest of everything" in result.output
    assert line.path.read_text() == before


def test_the_upgrade_that_breaks_stays_out_and_the_others_go_in(line):
    line.run()
    for short, version in (("auth", "v1.0.1"), ("cache", "v1.0.1"), ("mail", "v1.1.0")):
        line.publish(short, version)
    line.breaks(
        lambda features, spec: (
            ["cache"] if _versions_in(spec).get("cache") == "v1.0.1" else []
        )
    )
    result = line.run()
    assert result.exit_code == 0, result.output
    assert "cache v1.0.1, stays at v1.0.0" in result.output
    release = line.read()
    assert release["line"]["version"] == "1.1.0"
    assert {n: f["version"] for n, f in release["features"].items()} == {
        "auth": "v1.0.1",
        "cache": "v1.0.0",
        "digest": "v1.0.0",
        "mail": "v1.1.0",
    }


def test_what_no_upgrade_explains_stops_the_release(line):
    line.run()
    before = line.path.read_text()
    line.publish("cache", "v1.0.1")
    line.breaks(lambda features, spec: ["auth"])
    result = line.run()
    assert result.exit_code == 1
    assert "Nothing was written" in result.output
    assert line.path.read_text() == before


def test_the_products_of_the_workspace_are_tested_too(line):
    line.run()
    folder = line.product(
        "one", extra='line = "shop_spl@1.0.0"\nselect = ["cache", "mail", "digest"]\n'
    )
    text = (folder / "pyproject.toml").read_text().replace("features = []\n", "")
    (folder / "pyproject.toml").write_text(text)
    (folder / "splent.line.toml").write_text(line.path.read_text())
    assert len(load_toml(folder / "pyproject.toml")["tool"]["splent"]["features"]) == 3
    line.publish("cache", "v1.0.1")
    result = line.run("--list")
    assert result.exit_code == 0, result.output
    assert "cache v1.0.0 -> v1.0.1" in result.output
    assert "one among them" in result.output
    assert line.read()["line"]["version"] == "1.0.0"


def test_the_published_products_that_follow_the_line_are_tested_too(line):
    line.run()
    line.follower("far_shop", "auth", "cache", "own")
    line.follower("old_shop", "cache", release=None)
    line.publish("cache", "v1.0.1")
    result = line.run("--list")
    assert result.exit_code == 0, result.output
    assert "far_shop among them" in result.output


def test_it_says_what_no_product_has_and_who_goes_its_own_way(line):
    line.run()
    assert "Not at the release" not in line.run("--list").output
    line.follower("good_shop", "auth", "cache")
    line.follower("old_shop", "auth", release="0.9.0")
    line.follower("free_shop", "auth", release=None)
    line.follower("hasty_shop", "auth", "cache", version="v1.0.9")
    output = line.run("--list").output
    unused, apart = output.split("Not at the release of the line")
    assert "In no product" in unused and "digest" in unused
    assert "cache" not in unused and "auth" not in unused
    assert "old_shop is at 0.9.0" in apart
    assert "free_shop follows no release" in apart
    assert "hasty_shop has its own auth v1.0.9, cache v1.0.9" in apart
    assert "good_shop" not in apart


def test_a_major_release_asks_for_the_steps_by_hand(line):
    line.run()
    line.publish("cache", "v1.1.0")
    assert "by hand" not in line.run().output
    line.publish("cache", "v2.0.0")
    assert "by hand" in line.run().output


def _fails_once(when=lambda versions: True):
    """A test that fails the first time *when* holds, and passes from then on."""
    left = [1]

    def how(features, spec):
        if left and when(_versions_in(spec)):
            left.clear()
            return ["cache"]
        return []

    return how


def test_a_test_that_fails_once_keeps_no_upgrade_out(line):
    line.run()
    for short in ("auth", "cache", "mail"):
        line.publish(short, "v1.0.1")
    line.breaks(_fails_once())
    result = line.run()
    assert result.exit_code == 0, result.output
    assert "Bisecting" not in result.output and "Left out" not in result.output
    assert "Passed the second time" in result.output
    assert "cache integration test_x.py::test_it" in result.output
    assert {n: f["version"] for n, f in line.read()["features"].items()} == {
        "auth": "v1.0.1",
        "cache": "v1.0.1",
        "digest": "v1.0.0",
        "mail": "v1.0.1",
    }


def test_an_upgrade_is_tested_again_before_it_stays_out(line):
    line.run()
    for short in ("auth", "cache", "mail"):
        line.publish(short, "v1.0.1")
    once = _fails_once(
        lambda v: v.get("auth") == "v1.0.1" and v.get("cache") == "v1.0.0"
    )
    line.breaks(
        lambda features, spec: (
            ["cache"]
            if _versions_in(spec).get("cache") == "v1.0.1"
            else once(features, spec)
        )
    )
    result = line.run()
    assert result.exit_code == 0, result.output
    assert "cache v1.0.1, stays at v1.0.0" in result.output
    versions = {n: f["version"] for n, f in line.read()["features"].items()}
    assert (versions["auth"], versions["mail"], versions["cache"]) == (
        "v1.0.1",
        "v1.0.1",
        "v1.0.0",
    )
