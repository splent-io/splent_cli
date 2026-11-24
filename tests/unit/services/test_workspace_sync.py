"""workspace:sync updates what it safely can and clones what is missing.

The update half runs real git against bare repositories in a temporary
directory, because what matters is how git answers: a fast-forward, a
refusal, a divergence. The clone half stubs the facade, so no test reaches a
forge.
"""

import os
import subprocess
from pathlib import Path

import pytest

from splent_cli.services import remote
from splent_cli.services import workspace_sync as ws


def _git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def git_env(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for var in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{var}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{var}_EMAIL", "test@example.com")


class World:
    """Bare upstreams under ``remotes/``, checkouts under ``workspace/``."""

    def __init__(self, root: Path):
        self.root = root
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        (root / "remotes").mkdir()

    def upstream(self, name: str) -> Path:
        return self.root / "remotes" / f"{name}.git"

    def repo(self, name: str, files: dict[str, str] | None = None) -> Path:
        """A checkout of a fresh upstream, with one commit pushed."""
        bare = self.upstream(name)
        _git(self.root, "init", "--bare", "-q", "-b", "main", str(bare))
        seed = self.root / "seed" / name
        seed.mkdir(parents=True)
        _git(seed, "init", "-q", "-b", "main")
        for path, text in (files or {"README.md": "one\n"}).items():
            (seed / path).write_text(text)
        _git(seed, "add", "-A")
        _git(seed, "commit", "-q", "-m", "first")
        _git(seed, "remote", "add", "origin", str(bare))
        _git(seed, "push", "-q", "-u", "origin", "main")
        checkout = self.workspace / name
        _git(self.root, "clone", "-q", str(bare), str(checkout))
        return checkout

    def push_upstream(self, name: str, path: str = "README.md", text: str = "two\n"):
        """Somebody else pushes one commit."""
        seed = self.root / "seed" / name
        (seed / path).write_text(text)
        _git(seed, "add", "-A")
        _git(seed, "commit", "-q", "-m", f"change {path}")
        _git(seed, "push", "-q")


@pytest.fixture
def world(tmp_path, git_env):
    return World(tmp_path)


# ── Updating one checkout ─────────────────────────────────────────────


def test_a_checkout_behind_its_upstream_is_fast_forwarded(world):
    repo = world.repo("splent_feature_notes")
    world.push_upstream("splent_feature_notes")

    result = ws.update_repo(repo, ws.KIND_FEATURE)

    assert (result.outcome, result.commits) == (ws.UPDATED, 1)
    assert result.old != result.new
    assert (repo / "README.md").read_text() == "two\n"
    assert result.changed == ("README.md",)


def test_an_up_to_date_checkout_is_current(world):
    repo = world.repo("splent_feature_notes")

    assert ws.update_repo(repo, ws.KIND_FEATURE).outcome == ws.CURRENT


def test_a_dry_run_fetches_but_leaves_the_files_alone(world):
    repo = world.repo("splent_feature_notes")
    world.push_upstream("splent_feature_notes")

    result = ws.update_repo(repo, ws.KIND_FEATURE, dry_run=True)

    assert (result.outcome, result.commits) == (ws.WOULD_UPDATE, 1)
    assert (repo / "README.md").read_text() == "one\n"


def test_uncommitted_changes_keep_the_checkout_as_it_was(world):
    repo = world.repo("splent_feature_notes")
    world.push_upstream("splent_feature_notes", "other.txt", "x\n")
    (repo / "README.md").write_text("mine\n")
    head = _git(repo, "rev-parse", "HEAD")

    result = ws.update_repo(repo, ws.KIND_FEATURE)

    assert result.outcome == ws.DIRTY
    assert _git(repo, "rev-parse", "HEAD") == head
    assert (repo / "README.md").read_text() == "mine\n"


def test_untracked_files_do_not_block_the_update(world):
    repo = world.repo("splent_feature_notes")
    world.push_upstream("splent_feature_notes")
    (repo / "scratch.txt").write_text("notes\n")

    assert ws.update_repo(repo, ws.KIND_FEATURE).outcome == ws.UPDATED


def test_local_commits_on_both_sides_are_reported_as_diverged(world):
    repo = world.repo("splent_feature_notes")
    world.push_upstream("splent_feature_notes")
    (repo / "local.txt").write_text("mine\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "local")
    head = _git(repo, "rev-parse", "HEAD")

    result = ws.update_repo(repo, ws.KIND_FEATURE)

    assert result.outcome == ws.DIVERGED
    assert _git(repo, "rev-parse", "HEAD") == head


def test_unpushed_commits_alone_are_ahead(world):
    repo = world.repo("splent_feature_notes")
    (repo / "local.txt").write_text("mine\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "local")

    result = ws.update_repo(repo, ws.KIND_FEATURE)

    assert (result.outcome, result.commits) == (ws.AHEAD, 1)


def test_a_detached_head_is_left_alone(world):
    repo = world.repo("splent_feature_notes")
    _git(repo, "checkout", "-q", "--detach")

    assert ws.update_repo(repo, ws.KIND_FEATURE).outcome == ws.DETACHED


def test_a_branch_without_upstream_is_left_alone(world):
    repo = world.repo("splent_feature_notes")
    _git(repo, "checkout", "-q", "-b", "experiment")

    assert ws.update_repo(repo, ws.KIND_FEATURE).outcome == ws.NO_UPSTREAM


def test_an_unreachable_upstream_fails_without_touching_anything(world):
    repo = world.repo("splent_feature_notes")
    _git(repo, "remote", "set-url", "origin", str(world.root / "gone.git"))

    result = ws.update_repo(repo, ws.KIND_FEATURE)

    assert result.outcome == ws.FAILED
    assert "fetch failed" in result.detail


class ForgeAnswer:
    """What the checkout's forge says about its repository."""

    source = "git.splent.io/splent-io/splent_feature_notes"
    account = type("Account", (), {"token_var": "SPLENT_FORGE_TOKEN"})()

    def __init__(self, info=None, credential="a-token", down=False):
        self._info, self.credential, self.down = info, credential, down
        self.asked = 0

    def info(self):
        self.asked += 1
        if self.down:
            raise remote.RemoteError("Network error: unreachable")
        return self._info


@pytest.fixture
def forge_says(monkeypatch):
    """Answer remote.from_url with *answer*, recording the URLs it was given."""
    urls: list[str] = []

    def install(answer):
        monkeypatch.setattr(remote, "from_url", lambda url: urls.append(url) or answer)
        return urls

    return install


def _cut_off(world, repo):
    """The upstream disappears: the fetch fails as a deleted repository's does."""
    _git(repo, "remote", "set-url", "origin", str(world.root / "deleted.git"))


def test_a_repository_the_forge_no_longer_has_is_gone_not_failed(world, forge_says):
    repo = world.repo("splent_feature_notes")
    _cut_off(world, repo)
    urls = forge_says(ForgeAnswer(info=None))

    result = ws.update_repo(repo, ws.KIND_FEATURE)

    assert result.outcome == ws.GONE
    assert "the forge has no git.splent.io/splent-io/splent_feature_notes" in (
        result.detail
    )
    assert urls == [str(world.root / "deleted.git")]
    assert result.outcome not in ws.SKIPPED and result.outcome != ws.FAILED


def test_the_forge_is_asked_about_the_remote_the_branch_fetches_from(world, forge_says):
    repo = world.repo("splent_feature_notes")
    _git(repo, "remote", "rename", "origin", "forge")
    _git(repo, "remote", "set-url", "forge", str(world.root / "deleted.git"))
    urls = forge_says(ForgeAnswer(info=None))

    ws.update_repo(repo, ws.KIND_FEATURE)

    assert urls == [str(world.root / "deleted.git")]


def test_an_anonymous_404_is_still_a_failure_that_says_how_to_tell(world, forge_says):
    repo = world.repo("splent_feature_notes")
    _cut_off(world, repo)
    forge_says(ForgeAnswer(info=None, credential=None))

    result = ws.update_repo(repo, ws.KIND_FEATURE)

    assert result.outcome == ws.FAILED
    assert "fetch failed" in result.detail
    assert "deleted, or private; set SPLENT_FORGE_TOKEN" in result.detail


def test_a_repository_the_forge_still_has_leaves_the_failure_as_it_was(
    world, forge_says
):
    repo = world.repo("splent_feature_notes")
    _cut_off(world, repo)
    forge_says(ForgeAnswer(info={"name": "splent_feature_notes"}))

    result = ws.update_repo(repo, ws.KIND_FEATURE)

    assert result.outcome == ws.FAILED
    assert "fetch failed" in result.detail
    assert "SPLENT_FORGE_TOKEN" not in result.detail


def test_a_forge_that_cannot_be_asked_leaves_the_failure_as_it_was(world, forge_says):
    repo = world.repo("splent_feature_notes")
    _cut_off(world, repo)
    answer = ForgeAnswer(down=True)
    forge_says(answer)

    result = ws.update_repo(repo, ws.KIND_FEATURE)

    assert answer.asked == 1
    assert result.outcome == ws.FAILED


def test_a_reachable_checkout_never_asks_the_forge(world, forge_says):
    repo = world.repo("splent_feature_notes")
    urls = forge_says(ForgeAnswer(info=None))

    assert ws.update_repo(repo, ws.KIND_FEATURE).outcome == ws.CURRENT
    assert urls == []


def test_a_dependency_bump_of_the_toolchain_asks_for_a_reinstall(world):
    cli = world.repo("the_cli", {"pyproject.toml": "[project]\nname = 'splent_cli'\n"})
    world.push_upstream(
        "the_cli", "pyproject.toml", "[project]\nname = 'splent_cli'\nversion = '2'\n"
    )
    docs = world.repo("splent_docs", {"pyproject.toml": "[project]\n"})
    world.push_upstream("splent_docs", "pyproject.toml", "[project]\nname = 'y'\n")

    results = [
        ws.update_repo(cli, ws.kind_of(cli)),
        ws.update_repo(docs, ws.kind_of(docs)),
    ]

    assert ws.needs_reinstall(results) == ["the_cli"]


# ── What a checkout is ────────────────────────────────────────────────


def _write(path, name, text):
    (path / name).parent.mkdir(parents=True, exist_ok=True)
    (path / name).write_text(text)


def test_kinds_come_from_what_each_folder_holds_not_its_name(tmp_path):
    _write(tmp_path / "POPEYE", "pyproject.toml", "[tool.splent]\nfeatures = []\n")
    _write(tmp_path / "OFELIA", "pyproject.toml", "[tool.splent.contract]\n")
    (tmp_path / "OFELIA" / "src" / "acme" / "ofelia").mkdir(parents=True)
    _write(tmp_path / "LINE", "metadata.toml", '[spl]\nname = "line_spl"\n')
    _write(tmp_path / "tools", "pyproject.toml", '[project]\nname = "splent_cli"\n')
    # Names that used to decide it, with nothing behind them.
    _write(tmp_path / "splent_feature_a", "pyproject.toml", "[project]\n")
    (tmp_path / "splent_spl_cms").mkdir()

    kinds = {p.name: ws.kind_of(p) for p in tmp_path.iterdir()}

    assert kinds == {
        "POPEYE": ws.KIND_PRODUCT,
        "OFELIA": ws.KIND_FEATURE,
        "LINE": ws.KIND_SPL,
        "tools": ws.KIND_TOOLCHAIN,
        "splent_feature_a": ws.KIND_OTHER,
        "splent_spl_cms": ws.KIND_OTHER,
    }


def test_local_repos_lists_git_checkouts_with_the_cli_last(tmp_path):
    for name in ("a_cli", "splent_framework", "zeta_app", ".hidden"):
        (tmp_path / name / ".git").mkdir(parents=True)
    _write(tmp_path / "a_cli", "pyproject.toml", '[project]\nname = "splent_cli"\n')
    (tmp_path / "not_a_repo").mkdir()

    names = [p.name for p in ws.local_repos(tmp_path)]

    assert names == ["splent_framework", "zeta_app", "a_cli"]


# ── What the marketplace has ──────────────────────────────────────────

INDEX = {
    "schema": 1,
    "features": [
        {"repo": "splent_feature_auth", "ref": "splent-io/splent_feature_auth"},
        {
            "repo": "splent_feature_notes",
            "ref": "github.com/acme/splent_feature_notes",
        },
    ],
    "spls": [{"name": "cms_spl"}, {"name": "labcompute"}],
}


def test_features_come_from_the_index_with_their_host():
    found = ws.features_from_index(INDEX)

    assert [(m.name, m.ref) for m in found] == [
        ("splent_feature_auth", "splent-io/splent_feature_auth"),
        ("splent_feature_notes", "github.com/acme/splent_feature_notes"),
    ]


class FakeRepository:
    def __init__(self, files):
        self.files = files

    def read_file(self, path, rev=None):
        return self.files.get(path)


class FakeNamespace:
    def __init__(self, repos, files):
        self.repos = repos
        self.files = files
        self.read: list[str] = []

    def repositories(self):
        return self.repos

    def repository(self, name):
        self.read.append(name)
        return FakeRepository(self.files.get(name, {}))


def test_org_repos_reads_what_each_repository_holds(monkeypatch):
    product = '[tool.splent]\nfeatures = ["splent_io/splent_feature_auth@v1"]\n'
    namespace = FakeNamespace(
        [
            {"name": "cms_line"},  # a line the index lists, by its metadata
            {"name": "planner_line"},  # a line the index does not list
            {"name": "splent_feature_auth"},  # in the index: never read
            {"name": "OFELIA"},  # a feature the index does not list
            {"name": "POPEYE"},
            {"name": "website"},
            {"name": "old_app", "archived": True},
        ],
        {
            "cms_line": {"metadata.toml": '[spl]\nname = "cms_spl"\n'},
            "planner_line": {"metadata.toml": '[spl]\nname = "planner_spl"\n'},
            "OFELIA": {"pyproject.toml": "[tool.splent.contract]\n"},
            "POPEYE": {"pyproject.toml": product},
            "website": {"pyproject.toml": "[project]\nname = 'site'\n"},
            "old_app": {"pyproject.toml": product},
        },
    )
    monkeypatch.setattr(remote, "namespace", lambda org: namespace)
    problems: list[str] = []

    found = ws.org_repos("splent-io", INDEX, problems=problems)

    assert [(m.name, m.kind, m.ref) for m in found] == [
        ("cms_line", ws.KIND_SPL, "splent-io/cms_line"),
        ("POPEYE", ws.KIND_PRODUCT, "splent-io/POPEYE"),
    ]
    assert "splent_feature_auth" not in namespace.read
    assert "old_app" not in namespace.read
    assert problems == []


def test_an_unknown_organisation_is_a_problem_not_a_crash(monkeypatch):
    monkeypatch.setattr(remote, "namespace", lambda org: FakeNamespace(None, {}))
    problems: list[str] = []

    assert ws.org_repos("nobody", INDEX, problems=problems) == []
    assert problems == ["nobody: organisation not found"]


def test_missing_repos_skips_what_is_there_and_the_kinds_not_wanted(tmp_path):
    (tmp_path / "splent_feature_auth").mkdir()
    offered = [
        ws.Missing("splent_feature_auth", ws.KIND_FEATURE, "o/splent_feature_auth"),
        ws.Missing("splent_feature_notes", ws.KIND_FEATURE, "o/splent_feature_notes"),
        ws.Missing("splent_feature_notes", ws.KIND_FEATURE, "o/splent_feature_notes"),
        ws.Missing("diversolab_app", ws.KIND_PRODUCT, "o/diversolab_app"),
    ]

    everything = ws.missing_repos(tmp_path, offered, ws.KINDS)
    features = ws.missing_repos(tmp_path, offered, [ws.KIND_FEATURE])

    assert [m.name for m in everything] == ["splent_feature_notes", "diversolab_app"]
    assert [m.name for m in features] == ["splent_feature_notes"]


def test_the_published_index_is_cached_and_the_cache_is_the_fallback(
    tmp_path, monkeypatch
):
    from splent_cli.services import marketplace

    monkeypatch.setattr(marketplace, "fetch_remote_index", lambda url: INDEX)
    assert ws.load_index(tmp_path) == (INDEX, "url")

    monkeypatch.setattr(marketplace, "fetch_remote_index", lambda url: None)
    assert ws.load_index(tmp_path) == (INDEX, "cache")


# ── Cloning ───────────────────────────────────────────────────────────


def test_a_clone_takes_the_whole_history(tmp_path, monkeypatch):
    calls = []

    class Repo:
        def clone(self, dest, rev=None, depth=1):
            calls.append((dest, depth))
            return remote.CLONE_SUCCESS, "ssh://forge/o/x.git", ""

    monkeypatch.setattr(remote, "lookup", lambda ref: Repo())
    item = ws.Missing("splent_feature_x", ws.KIND_FEATURE, "o/splent_feature_x")

    result = ws.clone_repo(tmp_path, item)

    assert result.outcome == ws.CLONED
    assert calls == [(str(tmp_path / "splent_feature_x"), None)]


def test_a_failed_clone_reports_the_last_git_line(tmp_path, monkeypatch):
    class Repo:
        def clone(self, dest, rev=None, depth=1):
            return remote.CLONE_FAILED, "", "Cloning...\nfatal: repository not found"

    monkeypatch.setattr(remote, "lookup", lambda ref: Repo())
    item = ws.Missing("splent_feature_x", ws.KIND_FEATURE, "o/splent_feature_x")

    result = ws.clone_repo(tmp_path, item)

    assert result.outcome == ws.FAILED
    assert result.detail == "clone failed: fatal: repository not found"


def test_a_dry_run_clones_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(remote, "lookup", lambda ref: pytest.fail("cloned"))
    item = ws.Missing("splent_feature_x", ws.KIND_FEATURE, "o/splent_feature_x")

    assert ws.clone_repo(tmp_path, item, dry_run=True).outcome == ws.WOULD_CLONE


def test_results_keep_the_order_of_the_items():
    results = ws.in_parallel(
        lambda n: ws.Result(str(n), ws.KIND_OTHER, ws.CURRENT), [3, 1, 2], jobs=3
    )

    assert [r.name for r in results] == ["3", "1", "2"]
