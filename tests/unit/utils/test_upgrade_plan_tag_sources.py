"""Reading a release from the forge: its pyproject.toml and its tag checkout.

The forge answers through a stand-in for ``remote.lookup`` that records what
was asked, so a test sees which repository, file and revision the planner
wanted, and what it made of each answer.
"""

import os
import tempfile
from pathlib import Path

import pytest

from splent_cli.services import remote
from splent_cli.utils import upgrade_plan as up

NAME = "splent_feature_auth"
FEATURE = up.DeclaredFeature(
    name=NAME,
    ns_fs="splent_io",
    version="v1.2.0",
    dist=NAME,
    entries=(("features", f"splent_io/{NAME}@v1.2.0"),),
)
PYPROJECT = '[project]\nname = "splent_feature_auth"\ndescription = "Accès"\n'

ONE = '''"""Create user."""
revision = "a1"
down_revision = None
'''


class Hosted:
    """A repository on the forge, with the answers a test gives it."""

    def __init__(self, text=None, error=None, clone=None):
        self.text, self.error, self.clone_with = text, error, clone
        self.reads, self.clones = [], []

    def read_file(self, path, rev=None):
        self.reads.append((path, rev))
        if self.error:
            raise self.error
        return self.text

    def clone(self, dest, rev=None, depth=1):
        self.clones.append((dest, rev))
        return self.clone_with(dest)


@pytest.fixture
def forge(monkeypatch):
    asked = []

    def install(hosted):
        def lookup(*args):
            asked.append(args)
            return hosted

        monkeypatch.setattr(remote, "lookup", lookup)
        return asked

    return install


def _no_forge(*args):
    raise AssertionError("the forge was asked")


class TestEditablePyproject:
    def test_reads_the_editable_copy(self, tmp_path, monkeypatch):
        copy = tmp_path / "auth_here"
        copy.mkdir()
        (copy / "pyproject.toml").write_text(PYPROJECT, encoding="utf-8")
        asked = []

        def found(*args):
            asked.append(args)
            return str(copy)

        monkeypatch.setattr(up, "editable_feature_dir", found)
        monkeypatch.setattr(remote, "lookup", _no_forge)
        monkeypatch.chdir(tmp_path)

        text = up.feature_pyproject(
            FEATURE, None, workspace=tmp_path / "ws", cache_root=tmp_path / "cache"
        )

        assert text == PYPROJECT
        assert asked == [(tmp_path / "ws", NAME, "splent_io")]

    def test_finds_it_in_a_real_workspace(self, tmp_path, monkeypatch):
        ws = tmp_path / "ws"
        copy = ws / "auth_checkout"
        (copy / "src" / "splent_io" / NAME).mkdir(parents=True)
        (copy / "src" / "splent_io" / "other_feature").mkdir(parents=True)
        body = PYPROJECT + "\n[tool.splent.contract]\n"
        (copy / "pyproject.toml").write_text(body, encoding="utf-8")
        monkeypatch.chdir(tmp_path)

        assert (
            up.feature_pyproject(
                FEATURE, None, workspace=ws, cache_root=tmp_path / "cache"
            )
            == body
        )

    def test_no_editable_copy_says_so(self, tmp_path, monkeypatch):
        monkeypatch.setattr(up, "editable_feature_dir", lambda *a: None)
        monkeypatch.setattr(remote, "lookup", _no_forge)

        with pytest.raises(up.LookupFailed) as caught:
            up.feature_pyproject(
                FEATURE, None, workspace=tmp_path, cache_root=tmp_path / "cache"
            )

        assert str(caught.value) == (
            "the editable copy of splent_feature_auth is not in the workspace"
        )


class TestPinnedPyproject:
    def _snapshot(self, cache_root, tag="v1.2.0"):
        snap = cache_root / "splent_io" / f"{NAME}@{tag}"
        snap.mkdir(parents=True)
        return snap

    def test_a_cached_snapshot_is_read_without_the_forge(self, tmp_path, monkeypatch):
        snap = self._snapshot(tmp_path / "cache")
        (snap / "pyproject.toml").write_text(PYPROJECT, encoding="utf-8")
        monkeypatch.setattr(remote, "lookup", _no_forge)

        text = up.feature_pyproject(
            FEATURE, "v1.2.0", workspace=tmp_path, cache_root=tmp_path / "cache"
        )

        assert text == PYPROJECT

    def test_a_snapshot_without_pyproject_asks_the_forge(self, tmp_path, forge):
        self._snapshot(tmp_path / "cache")
        hosted = Hosted(text=PYPROJECT)
        asked = forge(hosted)

        text = up.feature_pyproject(
            FEATURE, "v1.2.0", workspace=tmp_path, cache_root=tmp_path / "cache"
        )

        assert text == PYPROJECT
        assert asked == [("splent-io", NAME)]
        assert hosted.reads == [("pyproject.toml", "v1.2.0")]

    def test_another_tag_in_the_cache_is_not_this_one(self, tmp_path, forge):
        snap = self._snapshot(tmp_path / "cache", tag="v1.1.0")
        (snap / "pyproject.toml").write_text("old\n", encoding="utf-8")
        hosted = Hosted(text=PYPROJECT)
        forge(hosted)

        assert (
            up.feature_pyproject(
                FEATURE, "v1.2.0", workspace=tmp_path, cache_root=tmp_path / "cache"
            )
            == PYPROJECT
        )

    def test_the_forge_failing_says_why(self, tmp_path, forge):
        error = remote.RemoteError("HTTP 503")
        forge(Hosted(error=error))

        with pytest.raises(up.LookupFailed) as caught:
            up.feature_pyproject(
                FEATURE, "v1.2.0", workspace=tmp_path, cache_root=tmp_path / "cache"
            )

        assert str(caught.value) == (
            f"splent_feature_auth v1.2.0 could not be read ({error})"
        )
        assert caught.value.__cause__ is error

    def test_a_tag_without_pyproject_says_so(self, tmp_path, forge):
        forge(Hosted(text=None))

        with pytest.raises(up.LookupFailed) as caught:
            up.feature_pyproject(
                FEATURE, "v1.2.0", workspace=tmp_path, cache_root=tmp_path / "cache"
            )

        assert str(caught.value) == (
            "splent_feature_auth has no pyproject.toml at v1.2.0"
        )

    def test_an_empty_pyproject_is_still_an_answer(self, tmp_path, forge):
        forge(Hosted(text=""))

        assert (
            up.feature_pyproject(
                FEATURE, "v1.2.0", workspace=tmp_path, cache_root=tmp_path / "cache"
            )
            == ""
        )


def _checkout_into(dest):
    versions = Path(dest) / "src" / "splent_io" / NAME / "migrations" / "versions"
    versions.mkdir(parents=True)
    (versions / "a1_user.py").write_text(ONE, encoding="utf-8")
    return remote.CLONE_SUCCESS, "ssh", ""


class TestMigrationsFromTag:
    def test_reads_the_migrations_of_the_cloned_tag(self, forge):
        hosted = Hosted(clone=_checkout_into)
        asked = forge(hosted)

        found = up._migrations_from_tag(FEATURE, "v1.2.0")

        assert found == {"a1": up.Migration("a1", (), "Create user.", "a1_user.py")}
        assert asked == [("splent-io", NAME)]
        [(dest, rev)] = hosted.clones
        assert rev == "v1.2.0"

    def test_clones_into_a_private_folder_it_removes(self, forge):
        hosted = Hosted(clone=_checkout_into)
        forge(hosted)

        up._migrations_from_tag(FEATURE, "v1.2.0")

        [(dest, _)] = hosted.clones
        dest = Path(dest)
        assert dest.name == "checkout"
        assert dest.parent.name.startswith("splent-upgrade-")
        assert os.path.samefile(dest.parent.parent, tempfile.gettempdir())
        assert not dest.parent.exists()

    def test_a_failed_clone_names_the_last_line_of_git(self, forge):
        def refused(dest):
            return remote.CLONE_FAILED, "", "Cloning\nwarning: slow\nfatal: no tag\n"

        forge(Hosted(clone=refused))

        with pytest.raises(up.LookupFailed) as caught:
            up._migrations_from_tag(FEATURE, "v1.2.0")

        assert str(caught.value) == (
            "v1.2.0 is not cached, not on PyPI, and its tag could not be cloned"
            " (fatal: no tag)"
        )

    @pytest.mark.parametrize("err", [None, "", "  \n"], ids=["none", "empty", "blank"])
    def test_a_silent_failure_adds_no_detail(self, forge, err):
        forge(Hosted(clone=lambda dest: (remote.CLONE_FAILED, "", err)))

        with pytest.raises(up.LookupFailed) as caught:
            up._migrations_from_tag(FEATURE, "v1.2.0")

        assert str(caught.value) == (
            "v1.2.0 is not cached, not on PyPI, and its tag could not be cloned"
        )

    def test_a_missing_tag_is_a_failure_too(self, forge):
        def missing(dest):
            _checkout_into(dest)
            return remote.CLONE_REF_NOT_FOUND, "ssh", "fatal: v1.2.0 not found\n"

        forge(Hosted(clone=missing))

        with pytest.raises(up.LookupFailed, match=r"\(fatal: v1\.2\.0 not found\)$"):
            up._migrations_from_tag(FEATURE, "v1.2.0")


class TestFeatureMigrationsFallsBackToTheTag:
    def test_pypi_is_asked_without_the_v_then_the_tag_is_cloned(
        self, tmp_path, monkeypatch, forge
    ):
        asked_pypi = []

        def pypi(dist, version):
            asked_pypi.append((dist, version))
            return None

        monkeypatch.setattr(up, "pypi_file_url", pypi)
        hosted = Hosted(clone=_checkout_into)
        forge(hosted)

        found = up.feature_migrations(
            FEATURE, "v1.2.0", workspace=tmp_path, cache_root=tmp_path / "cache"
        )

        assert asked_pypi == [(NAME, "1.2.0")]
        assert [rev for _, rev in hosted.clones] == ["v1.2.0"]
        assert set(found) == {"a1"}
