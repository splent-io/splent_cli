"""spl:release --publish, against a repository of the line of its own."""

import subprocess
import tomllib
from datetime import date, timedelta

import pytest
import tomli_w

from splent_cli.services import line_publish, remote
from splent_cli.services.published_status import read
from tests.unit.commands.spl.test_spl_release import (  # noqa: F401
    FakeLab,
    _versions_in,
    lab,
    line,
)


def _git(where, *args):
    return subprocess.run(
        ["git", *args], cwd=where, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def shop(line, tmp_path, monkeypatch):  # noqa: F811
    """The line at 1.0.0, tagged, with its origin and its issues."""
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "ci")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "ci@example.com")
    folder = line.path.parent
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(folder, "init", "-q", "-b", "main")
    _git(folder, "remote", "add", "origin", str(origin))
    assert line.run().exit_code == 0
    _git(folder, "add", "-A")
    _git(folder, "commit", "-qm", "Release 1.0.0")
    _git(folder, "tag", "v1.0.0")
    _git(folder, "push", "-q", "origin", "main", "v1.0.0")

    issues = []
    monkeypatch.setattr(
        "splent_cli.commands.spl.spl_release._repository",
        lambda folder: remote.Repository("acme", "splent_spl_shop"),
    )

    def keep(self, marker, *, title, body):
        issues[:] = [(title, body)]
        return "https://forge/issues/1"

    monkeypatch.setattr(remote.Repository, "keep_issue", keep)
    monkeypatch.setattr(
        remote.Repository, "close_issue", lambda self, marker: issues.clear()
    )

    class Shop:
        def publish(self, *args):
            FakeLab.ran.clear()
            result = line.run("--publish", *args)
            self.tested = len(FakeLab.ran)
            return result

        def tags(self):
            return _git(origin, "tag").split()

        def at(self, ref, path="splent.line.toml"):
            return tomllib.loads(_git(origin, "show", f"{ref}:{path}"))

        def clean(self):
            return _git(folder, "status", "--porcelain") == ""

        def protect(self, *refs):
            hook = origin / "hooks/update"
            tests = " || ".join(f'[ "$1" = refs/heads/{r} ]' for r in refs)
            hook.write_text(f"#!/bin/sh\nif {tests}; then exit 1; fi\n")
            hook.chmod(0o755)

    shop = Shop()
    shop.line, shop.issues = line, issues
    return shop


def _cache_breaks(features, spec):
    return ["cache"] if _versions_in(spec).get("cache") == "v1.0.1" else []


def test_what_passes_is_committed_tagged_and_pushed(shop):
    shop.line.publish("auth", "v1.0.1")
    result = shop.publish()
    assert result.exit_code == 0, result.output
    assert shop.tags() == ["v1.0.0", "v1.0.1"]
    assert shop.at("main") == shop.at("v1.0.1")
    assert shop.at("main")["features"]["auth"]["version"] == "v1.0.1"
    assert shop.clean() and not shop.issues


def test_what_breaks_stays_out_with_an_issue_that_says_why(shop):
    shop.line.publish("auth", "v1.0.1")
    shop.line.publish("cache", "v1.0.1")
    shop.line.breaks(_cache_breaks)
    result = shop.publish()
    assert result.exit_code == 0, result.output
    released = shop.at("v1.0.1")["features"]
    assert (released["auth"]["version"], released["cache"]["version"]) == (
        "v1.0.1",
        "v1.0.0",
    )
    ((title, body),) = shop.issues
    assert title == "cache v1.0.1 does not pass in shop_spl"
    assert "cache integration test_x.py::test_it" in body
    assert "auth" not in body


def test_the_same_versions_are_tested_once(shop):
    shop.line.publish("cache", "v1.0.1")
    shop.line.breaks(_cache_breaks)
    shop.publish()
    assert shop.tested and shop.tags() == ["v1.0.0"]
    result = shop.publish()
    assert result.exit_code == 0 and shop.tested == 0
    assert "nothing newer is published" in result.output
    assert shop.issues, "the issue is still there"
    shop.publish("--retry")
    assert shop.tested
    # Something newer may be what it needed.
    shop.line.publish("auth", "v1.0.1")
    shop.publish()
    assert shop.tested


def test_it_tries_again_after_a_week(shop, monkeypatch):
    shop.line.publish("cache", "v1.0.1")
    shop.line.breaks(_cache_breaks)
    shop.publish()

    class Later(date):
        @classmethod
        def today(cls):
            return date.today() + timedelta(days=7)

    monkeypatch.setattr(line_publish, "date", Later)
    shop.line.breaks(lambda features, spec: [])
    result = shop.publish()
    assert shop.tested, result.output
    assert shop.tags() == ["v1.0.0", "v1.0.1"]
    assert not shop.issues


def test_when_nothing_passes_it_is_said_once_and_nothing_is_published(shop):
    shop.line.publish("cache", "v1.0.1")
    shop.line.breaks(lambda features, spec: ["auth"])
    result = shop.publish()
    assert result.exit_code == 0, result.output
    assert "does not pass with framework 1.47.0 and CLI 1.83.0" in shop.issues[0][0]
    assert shop.tags() == ["v1.0.0"] and shop.clean()
    shop.publish()
    assert shop.tested == 0


def test_an_issue_nobody_can_open_fails_the_run(shop, monkeypatch):
    def refuse(self, marker, **_):
        raise remote.RemoteError("no")

    monkeypatch.setattr(remote.Repository, "keep_issue", refuse)
    shop.line.publish("cache", "v1.0.1")
    shop.line.breaks(_cache_breaks)
    result = shop.publish()
    assert result.exit_code == 1 and "cache v1.0.1 does not pass" in result.output


def test_a_major_waits_for_a_person(shop):
    shop.line.publish("cache", "v2.0.0")
    result = shop.publish()
    assert result.exit_code == 0 and "for a person" in result.output
    assert shop.tags() == ["v1.0.0"]
    assert shop.line.read()["line"]["version"] == "2.0.0" and not shop.clean()


def test_a_protected_branch_leaves_it_for_a_person(shop):
    shop.protect("main")
    shop.line.publish("auth", "v1.0.1")
    result = shop.publish()
    assert result.exit_code == 0, result.output
    assert "for a person" in result.output
    assert shop.tags() == ["v1.0.0"]
    folder = shop.line.path.parent
    assert _git(folder, "tag") == "v1.0.0"
    assert _git(folder, "status", "--porcelain") == "M splent.line.toml"


def test_the_status_says_why_something_stays_out(shop):
    shop.line.publish("cache", "v1.0.1")
    shop.line.breaks(_cache_breaks)
    shop.publish()
    tried = shop.at(line_publish.TRIED_BRANCH, line_publish.TRIED_FILE)
    index = {
        "features": [
            {"short": "cache", "repo": "splent_feature_cache", "version": "v1.0.1"}
        ],
        "spls": [
            {
                "name": "shop_spl",
                "held": line_publish.held(tried),
                "releases": [
                    {
                        "version": "1.0.0",
                        "features": [
                            {
                                "short": "cache",
                                "package": "splent_feature_cache",
                                "version": "v1.0.0",
                            }
                        ],
                    }
                ],
            }
        ],
    }
    (behind,) = read(index, None, None).lines[0].behind
    assert "does not pass cache integration test_x.py::test_it" in str(behind)


@pytest.mark.parametrize("extra", ["--list", "--from=one"])
def test_it_goes_alone(shop, extra):
    assert shop.publish(extra).exit_code == 2
    assert shop.line.run("--retry").exit_code == 2


@pytest.fixture
def somebody(shop, tmp_path):
    """Another copy of the line, that publishes 1.0.1 with auth v1.0.1."""
    copy = tmp_path / "copy"

    def publish():
        _git(tmp_path, "clone", "-q", str(tmp_path / "origin.git"), str(copy))
        path = copy / "splent.line.toml"
        release = tomllib.loads(path.read_text())
        release["line"]["version"] = "1.0.1"
        release["features"]["auth"]["version"] = "v1.0.1"
        path.write_text(tomli_w.dumps(release))
        _git(copy, "commit", "-qam", "Release 1.0.1")
        _git(copy, "tag", "v1.0.1")
        _git(copy, "push", "-q", "origin", "main", "v1.0.1")

    return publish


def test_a_run_that_waited_starts_from_what_is_published_now(shop, somebody):
    shop.line.publish("auth", "v1.0.1")
    somebody()
    result = shop.publish()
    assert result.exit_code == 0, result.output
    assert "1.0.1 has the newest of everything" in result.output
    assert shop.tested == 0 and shop.tags() == ["v1.0.0", "v1.0.1"]


def test_a_release_somebody_publishes_meanwhile_wins(shop, somebody):
    shop.line.publish("auth", "v1.0.1")
    done = []

    def meanwhile(features, spec):
        if not done:
            done.append(somebody())
        return []

    shop.line.breaks(meanwhile)
    result = shop.publish()
    assert result.exit_code == 0, result.output
    assert "changed during the tests" in result.output
    assert shop.tags() == ["v1.0.0", "v1.0.1"]
    # Nothing is left for a pull request, and the next run looks again.
    assert shop.clean()
    shop.line.publish("cache", "v1.0.1")
    assert shop.publish().exit_code == 0
    assert shop.at("v1.0.2")["features"]["cache"]["version"] == "v1.0.1"
