"""Tests for the product's official repository, when it is not the forge.

Real git, with a bare repository in place of the mirror, since what matters is
what the branches and the tag end up being. The API is the only thing stubbed.

  * a branch only moves forward, and a mirror ahead of this repository refuses
    the release at the gate, before anything changes
  * the push is all or nothing
  * publishing again does only what is missing, so release:resume can finish it
  * the pipeline publishes before the image, so a version never reaches
    production before the page the app links to
"""

import base64
import http.server
import subprocess
import threading
from unittest.mock import patch

import click
import pytest
from click.testing import CliRunner

from splent_cli.services import registry, release, release_gate, remote, source_mirror


def _git(path, *args):
    return subprocess.run(
        ["git", *args], cwd=path, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(path, name):
    (path / name).write_text(name)
    _git(path, "add", name)
    _git(path, "commit", "-q", "-m", name)
    return _git(path, "rev-parse", "HEAD")


@pytest.fixture
def repos(tmp_path):
    """A clone with main at one commit, and a bare mirror holding that commit."""
    bare = tmp_path / "mirror.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    _git(work, "config", "user.email", "t@example.org")
    _git(work, "config", "user.name", "t")
    _commit(work, "first")
    _git(
        work, "push", "-q", str(bare), "main:refs/heads/main", "main:refs/heads/develop"
    )
    mirror = source_mirror.SourceMirror(
        host="github.com",
        org="org",
        repo="repo",
        branches=("main", "develop"),
        push_url=str(bare),
    )
    return work, bare, mirror


@pytest.fixture
def api():
    """The mirror's API: this token can push, and there is no release yet."""
    created = registry.ReleaseResult(status=201, created=True, url="https://x/r")

    def _json(url, token=None, timeout=10, **kw):
        return None if "/releases/tags/" in url else {"permissions": {"push": True}}

    with (
        patch.object(source_mirror, "token", return_value="secret"),
        patch.object(registry, "github_json", side_effect=_json) as asks,
        patch.object(registry, "github_create_release", return_value=created) as make,
    ):
        yield {"json": asks, "create": make}


def _refs(bare):
    out = _git(bare, "for-each-ref", "--format=%(refname) %(objectname)")
    return dict(line.split() for line in out.splitlines())


def _release_tag(work, tag="v1.0.0"):
    head = _commit(work, "release")
    _git(work, "tag", "-a", tag, "-m", tag)
    return head


def _pyproject(tmp_path, section):
    path = tmp_path / "pyproject.toml"
    path.write_text(section)
    return str(path)


class TestDeclaration:
    def test_nothing_declared(self, tmp_path):
        assert (
            source_mirror.declared(_pyproject(tmp_path, "[project]\nname='x'\n"))
            is None
        )

    def test_the_web_address_and_the_branches(self, tmp_path):
        mirror = source_mirror.declared(
            _pyproject(
                tmp_path,
                "[tool.splent.release.source_mirror]\n"
                'url = "https://github.com/org/repo.git"\n'
                'branches = ["main", "develop"]\n',
            )
        )
        assert mirror.web_url == "https://github.com/org/repo"
        assert mirror.push_url == "git@github.com:org/repo.git"
        assert mirror.https_url == "https://github.com/org/repo.git"
        assert mirror.branches == ("main", "develop")
        assert mirror.repository.host == "github.com"

    def test_main_when_it_names_no_branch(self, tmp_path):
        mirror = source_mirror.declared(
            _pyproject(
                tmp_path,
                '[tool.splent.release.source_mirror]\nurl = "https://x.org/o/r"\n',
            )
        )
        assert mirror.branches == ("main",)
        assert mirror.repository.host == "x.org"
        assert mirror.push_url.startswith("git@x.org")

    def test_declaring_a_mirror_does_not_move_the_repository_it_mirrors(self, tmp_path):
        """A mirror often shares its org and name with the forge repository."""
        source_mirror.declared(
            _pyproject(
                tmp_path,
                '[tool.splent.release.source_mirror]\nurl = "https://x.org/org/repo"\n',
            )
        )
        assert remote.lookup("org", "repo").host == "github.com"

    @pytest.mark.parametrize(
        "body",
        [
            "",
            'url = "git@github.com:org/repo.git"',
            'url = "https://github.com/org"',
            'url = "https://github.com/o/r"\nbranches = []',
            'url = "https://github.com/o/r"\nbranches = "main"',
        ],
    )
    def test_what_a_release_could_not_use_is_refused(self, tmp_path, body):
        with pytest.raises(source_mirror.MirrorDeclarationError):
            source_mirror.declared(
                _pyproject(tmp_path, f"[tool.splent.release.source_mirror]\n{body}\n")
            )


class TestCheck:
    def test_ready_when_every_branch_can_move_forward(self, repos, api):
        work, _, mirror = repos
        _commit(work, "second")
        assert source_mirror.check(mirror, str(work), "v1.0.0").ok

    def test_a_branch_the_mirror_does_not_have_yet_is_no_obstacle(self, repos, api):
        work, _, mirror = repos
        wider = source_mirror.SourceMirror(
            mirror.host, mirror.org, mirror.repo, ("main", "new"), mirror.push_url
        )
        assert source_mirror.check(wider, str(work), "v1.0.0").ok

    def test_a_mirror_ahead_of_this_repository_is_blocked(self, repos, api, tmp_path):
        work, bare, mirror = repos
        other = tmp_path / "other"
        subprocess.run(["git", "clone", "-q", str(bare), str(other)], check=True)
        _git(other, "config", "user.email", "t@example.org")
        _git(other, "config", "user.name", "t")
        _commit(other, "theirs")
        _git(other, "push", "-q", "origin", "HEAD:refs/heads/develop")

        status = source_mirror.check(mirror, str(work), "v1.0.0")

        assert status.blocked
        assert "develop" in status.summary and "main" not in status.summary
        assert any("-s ours" in hint for hint in status.hints)

    def test_a_tag_already_there_is_blocked(self, repos, api):
        work, bare, mirror = repos
        _git(work, "tag", "v1.0.0")
        _git(work, "push", "-q", str(bare), "v1.0.0")
        assert source_mirror.check(mirror, str(work), "v1.0.0").blocked

    def test_no_token_is_blocked(self, repos):
        work, _, mirror = repos
        with patch.object(source_mirror, "token", return_value=None):
            assert source_mirror.check(mirror, str(work), "v1.0.0").blocked

    def test_a_token_that_cannot_push_is_blocked(self, repos):
        work, _, mirror = repos
        with (
            patch.object(source_mirror, "token", return_value="secret"),
            patch.object(
                registry, "github_json", return_value={"permissions": {"push": False}}
            ),
        ):
            assert source_mirror.check(mirror, str(work), "v1.0.0").blocked

    def test_an_unreachable_mirror_is_blocked(self, repos, api, tmp_path):
        work, _, mirror = repos
        gone = source_mirror.SourceMirror(
            mirror.host, mirror.org, mirror.repo, mirror.branches, str(tmp_path / "no")
        )
        assert source_mirror.check(gone, str(work), "v1.0.0").blocked


class TestAddress:
    """SSH first, HTTPS with the mirror's token when SSH does not get in."""

    def _mirror(self, mirror, ssh, https):
        return source_mirror.SourceMirror(
            mirror.host, mirror.org, mirror.repo, mirror.branches, ssh, https
        )

    def test_https_publishes_what_ssh_cannot(self, repos, api, tmp_path):
        work, bare, mirror = repos
        head = _release_tag(work)
        both = self._mirror(mirror, str(tmp_path / "no-key"), str(bare))

        assert source_mirror.publish(both, str(work), "v1.0.0") is None
        assert _refs(bare)["refs/heads/main"] == head

    def test_neither_says_what_each_answered(self, repos, api, tmp_path):
        work, _, mirror = repos
        gone = self._mirror(mirror, str(tmp_path / "a"), str(tmp_path / "b"))
        with pytest.raises(source_mirror.MirrorUnreachable) as raised:
            source_mirror.missing(gone, str(work), "v1.0.0")
        assert str(tmp_path / "a") in str(raised.value)
        assert str(tmp_path / "b") in str(raised.value)

    @pytest.mark.parametrize(
        "transport, urls", [("", ["s", "h"]), ("ssh", ["s"]), ("https", ["h"])]
    )
    def test_the_transport_the_user_asks_for(self, monkeypatch, transport, urls):
        monkeypatch.setenv("SPLENT_CLONE_TRANSPORT", transport)
        mirror = source_mirror.SourceMirror("x.org", "o", "r", ("main",), "s", "h")
        assert mirror.push_urls == urls

    def test_git_sends_the_mirrors_token_and_no_other(self, repos, monkeypatch):
        """The host's own token is one more header git would send with it."""
        work, bare, _ = repos
        _git(bare, "update-server-info")
        seen = []

        class Host(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *args):
                super().__init__(*args, directory=str(bare))

            def do_GET(self):
                seen.append(self.headers.get_all("Authorization"))
                super().do_GET()

            def log_message(self, *args):
                pass

        with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Host) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            host = f"127.0.0.1:{server.server_port}"
            url = f"http://{host}/"
            monkeypatch.setenv("SPLENT_CLONE_TRANSPORT", "https")
            monkeypatch.setenv("SPLENT_SOURCE_MIRROR_TOKEN", "mine")
            monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
            monkeypatch.setenv("GIT_CONFIG_KEY_0", f"http.http://{host}/.extraHeader")
            monkeypatch.setenv("GIT_CONFIG_VALUE_0", "Authorization: Basic b3RoZXI=")
            mirror = source_mirror.SourceMirror(
                "github.com", "o", "r", ("main",), "s", url
            )
            _, refs = source_mirror._remote_refs(mirror, str(work))
            server.shutdown()

        assert "refs/heads/main" in refs
        credential = base64.b64encode(b"x-access-token:mine").decode()
        assert seen and all(sent == [f"Basic {credential}"] for sent in seen)


class TestPublish:
    def test_branches_tag_and_release(self, repos, api):
        work, bare, mirror = repos
        head = _release_tag(work)

        assert source_mirror.publish(mirror, str(work), "v1.0.0") is None

        refs = _refs(bare)
        assert refs["refs/heads/main"] == head
        assert refs["refs/heads/develop"] == head
        assert "refs/tags/v1.0.0" in refs
        make = api["create"].call_args
        assert make.args == ("org", "repo")
        assert make.kwargs["tag"] == "v1.0.0"
        assert make.kwargs["f"].host == "github.com"
        assert make.kwargs["token"] == "secret"
        assert make.kwargs["generate_notes"] is True

    def test_a_mirror_on_another_host_is_asked_there(self, repos, api):
        work, bare, mirror = repos
        _release_tag(work)
        elsewhere = source_mirror.SourceMirror(
            "x.org", mirror.org, mirror.repo, mirror.branches, mirror.push_url
        )

        assert source_mirror.publish(elsewhere, str(work), "v1.0.0") is None
        assert api["create"].call_args.kwargs["f"].host == "x.org"
        assert remote.lookup("org", "repo").host == "github.com"

    def test_publishing_again_changes_nothing(self, repos, api):
        work, bare, mirror = repos
        _release_tag(work)
        source_mirror.publish(mirror, str(work), "v1.0.0")
        before = _refs(bare)
        api["create"].return_value = registry.ReleaseResult(
            status=422, already_exists=True
        )

        assert source_mirror.publish(mirror, str(work), "v1.0.0") is None
        assert _refs(bare) == before

    def test_a_refusal_moves_nothing(self, repos, api, tmp_path):
        work, bare, mirror = repos
        other = tmp_path / "other"
        subprocess.run(["git", "clone", "-q", str(bare), str(other)], check=True)
        _git(other, "config", "user.email", "t@example.org")
        _git(other, "config", "user.name", "t")
        _commit(other, "theirs")
        _git(other, "push", "-q", "origin", "HEAD:refs/heads/develop")
        before = _refs(bare)
        _release_tag(work)

        failure = source_mirror.publish(mirror, str(work), "v1.0.0")

        assert failure
        assert _refs(bare) == before
        api["create"].assert_not_called()

    def test_a_branch_already_past_the_tag_is_left_alone(self, repos, api):
        work, bare, mirror = repos
        _release_tag(work)
        past = _commit(work, "after")
        _git(work, "push", "-q", str(bare), "HEAD:refs/heads/develop")

        assert source_mirror.publish(mirror, str(work), "v1.0.0") is None
        assert _refs(bare)["refs/heads/develop"] == past

    def test_there_has_to_be_a_tag(self, repos, api):
        work, _, mirror = repos
        assert "v1.0.0" in source_mirror.publish(mirror, str(work), "v1.0.0")

    def test_a_release_refused_is_reported(self, repos, api):
        work, _, mirror = repos
        _release_tag(work)
        api["create"].return_value = registry.ReleaseResult(status=403)
        assert "403" in source_mirror.publish(mirror, str(work), "v1.0.0")

    def test_the_token_is_not_in_what_it_says(self, repos, api):
        work, _, mirror = repos
        _release_tag(work)
        api["create"].return_value = registry.ReleaseResult(status=401)
        assert "secret" not in source_mirror.publish(mirror, str(work), "v1.0.0")


class TestMissing:
    def test_everything_when_nothing_is_there(self, repos, api):
        work, _, mirror = repos
        _release_tag(work)
        steps = source_mirror.missing(mirror, str(work), "v1.0.0")
        assert len(steps) == 3
        assert "main, develop" in steps[0]

    def test_nothing_once_it_is_complete(self, repos):
        work, _, mirror = repos
        _release_tag(work)
        with (
            patch.object(source_mirror, "token", return_value="secret"),
            patch.object(registry, "github_json", return_value={"tag_name": "v1.0.0"}),
            patch.object(
                registry,
                "github_create_release",
                return_value=registry.ReleaseResult(status=201, created=True),
            ),
        ):
            source_mirror.publish(mirror, str(work), "v1.0.0")
            assert source_mirror.missing(mirror, str(work), "v1.0.0") == []

    def test_it_cannot_tell_when_the_mirror_does_not_answer(self, repos, tmp_path):
        work, _, mirror = repos
        gone = source_mirror.SourceMirror(
            mirror.host, mirror.org, mirror.repo, mirror.branches, str(tmp_path / "no")
        )
        with pytest.raises(source_mirror.MirrorUnreachable):
            source_mirror.missing(gone, str(work), "v1.0.0")


class TestToken:
    def test_the_explicit_one_comes_first(self, monkeypatch):
        monkeypatch.setenv("SPLENT_SOURCE_MIRROR_TOKEN", "mine")
        monkeypatch.setenv("GITHUB_TOKEN", "other")
        mirror = source_mirror.SourceMirror("github.com", "o", "r", ("main",), "u")
        assert source_mirror.token(mirror) == "mine"

    def test_a_token_is_not_sent_to_another_host(self, monkeypatch):
        monkeypatch.delenv("SPLENT_SOURCE_MIRROR_TOKEN", raising=False)
        monkeypatch.setenv("GITHUB_TOKEN", "other")
        mirror = source_mirror.SourceMirror("x.org", "o", "r", ("main",), "u")
        assert source_mirror.token(mirror) is None

    def test_without_the_explicit_one_it_is_the_hosts_own(self, monkeypatch):
        monkeypatch.delenv("SPLENT_SOURCE_MIRROR_TOKEN", raising=False)
        monkeypatch.setenv("GITHUB_TOKEN", "github-token")
        monkeypatch.setenv("SPLENT_TOKEN_x_org", "x-token")
        on_x = source_mirror.SourceMirror("x.org", "o", "r", ("main",), "u")
        on_github = source_mirror.SourceMirror("github.com", "o", "r", ("main",), "u")
        assert source_mirror.token(on_x) == "x-token"
        assert source_mirror.token(on_github) == "github-token"

    def test_no_token_names_both_variables(self, monkeypatch, tmp_path):
        monkeypatch.delenv("SPLENT_SOURCE_MIRROR_TOKEN", raising=False)
        mirror = source_mirror.SourceMirror("x.org", "o", "r", ("main",), "u")
        st = source_mirror.check(mirror, str(tmp_path), "v1.0.0")
        assert st.blocked
        assert "SPLENT_SOURCE_MIRROR_TOKEN or SPLENT_TOKEN_x_org" in " ".join(st.hints)


class TestPipeline:
    MIRROR = source_mirror.SourceMirror("github.com", "o", "r", ("main",), "u")

    def _run(self, tmp_path, *, mirror_status, publish_returns=None, channels=None):
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "demo"\nversion = "0.1.0"\n'
        )
        order = []

        def _record(name, result=None):
            def _fn(*a, **k):
                order.append(name)
                return result

            return _fn

        report = release_gate.GateReport(
            statuses=[
                release_gate.ChannelStatus(release_gate.FORGE, ok=True, summary="forge")
            ]
        )
        with (
            patch.object(release, "validate_release_env"),
            patch.object(release, "get_repo_from_path", return_value="org/repo"),
            patch.object(release_gate, "run_gate", return_value=report),
            patch.object(source_mirror, "check", return_value=mirror_status),
            patch.object(release, "run_pre_release_checks"),
            patch.object(release, "update_version", side_effect=_record("bump")),
            patch.object(release, "commit_locally"),
            patch.object(release, "push_main", side_effect=_record("push")),
            patch.object(release, "release_branch", return_value="main"),
            patch.object(release, "create_and_push_tag", side_effect=_record("tag")),
            patch.object(
                release, "create_forge_release", side_effect=_record("forge release")
            ),
            patch.object(
                source_mirror,
                "publish",
                side_effect=_record("mirror", publish_returns),
            ),
            patch(
                "splent_cli.services.index_refresh.request_rebuild",
            ),
        ):

            @click.command()
            def cmd():
                release.run_release_pipeline(
                    "demo",
                    str(tmp_path),
                    "1.0.0",
                    kind="product",
                    channels=channels or (release_gate.FORGE,),
                    post_pypi_hook=_record("image"),
                    source_mirror=self.MIRROR,
                )

            result = CliRunner(mix_stderr=False).invoke(cmd)
        return result, order

    def _ready(self):
        return release_gate.ChannelStatus(source_mirror.CHANNEL, ok=True, summary="ok")

    def test_the_mirror_goes_before_the_image(self, tmp_path):
        result, order = self._run(tmp_path, mirror_status=self._ready())
        assert result.exit_code == 0, result.stderr
        assert order == ["bump", "push", "tag", "forge release", "mirror", "image"]

    def test_a_blocked_mirror_stops_before_anything_changes(self, tmp_path):
        result, order = self._run(
            tmp_path,
            mirror_status=release_gate.ChannelStatus(
                source_mirror.CHANNEL, summary="blocked, no"
            ),
        )
        assert result.exit_code == 1
        assert order == []

    def test_a_mirror_that_fails_later_is_reported_as_diverged(self, tmp_path):
        result, order = self._run(
            tmp_path, mirror_status=self._ready(), publish_returns="refused"
        )
        assert result.exit_code == 1
        assert "image" in order
        assert "release:resume" in result.output
        assert "refused" in result.output
