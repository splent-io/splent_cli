"""Where feature:upgrade reads a release from: PyPI, its files, a checkout.

PyPI answers through a stand-in for urlopen, archives are built in memory and
checkouts are real git repositories, so a test reads what the planner made of
what it was given.
"""

import io
import json
import subprocess
import tarfile
import urllib.error
import zipfile

import pytest

from splent_cli.utils import upgrade_plan as up

NAME = "splent_feature_auth"

ONE = '''"""Create user."""
revision = "a1"
down_revision = None
'''
TWO = '''"""Add role."""
revision = "a2"
down_revision = "a1"
'''


class Answer:
    def __init__(self, body: bytes):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def pypi(monkeypatch):
    """Point urlopen at ``pypi.answer``: bytes, a dict to send as JSON, or an
    exception to raise. ``pypi.asked`` keeps (url, headers, timeout)."""

    class Stub:
        answer = b""
        asked = []

    def urlopen(request, timeout=None):
        Stub.asked.append((request.full_url, dict(request.header_items()), timeout))
        if isinstance(Stub.answer, BaseException):
            raise Stub.answer
        body = Stub.answer
        if isinstance(body, dict):
            body = json.dumps(body).encode()
        return Answer(body)

    Stub.asked = []
    monkeypatch.setattr(up.urllib.request, "urlopen", urlopen)
    return Stub


def _http(code):
    return urllib.error.HTTPError("u", code, "x", {}, None)


def _file(kind, url, **extra):
    return {"packagetype": kind, "url": url, **extra}


class TestPyPIFileUrl:
    def test_asks_for_that_version_as_the_cli(self, pypi):
        pypi.answer = {"urls": []}
        up.pypi_file_url("splent-feature-auth", "1.6.2")

        [(url, headers, timeout)] = pypi.asked
        assert url == "https://pypi.org/pypi/splent-feature-auth/1.6.2/json"
        assert headers == {"User-agent": up.USER_AGENT}
        assert timeout == up.DOWNLOAD_TIMEOUT

    def test_the_wheel_is_preferred_over_the_sdist(self, pypi):
        pypi.answer = {
            "urls": [
                _file("sdist", "https://f/a.tar.gz"),
                _file("bdist_wheel", "https://f/a.whl"),
            ]
        }
        assert up.pypi_file_url("d", "1") == "https://f/a.whl"

    def test_the_sdist_when_there_is_no_wheel(self, pypi):
        pypi.answer = {
            "urls": [
                _file("bdist_egg", "https://f/a.egg"),
                _file("sdist", "https://f/a.tar.gz"),
            ]
        }
        assert up.pypi_file_url("d", "1") == "https://f/a.tar.gz"

    def test_a_yanked_file_is_skipped(self, pypi):
        pypi.answer = {
            "urls": [
                _file("bdist_wheel", "https://f/yanked.whl", yanked=True),
                _file("sdist", "https://f/a.tar.gz", yanked=False),
            ]
        }
        assert up.pypi_file_url("d", "1") == "https://f/a.tar.gz"

    def test_a_file_without_a_url_is_skipped(self, pypi):
        pypi.answer = {
            "urls": [
                _file("bdist_wheel", ""),
                {"packagetype": "bdist_wheel"},
                _file("bdist_wheel", "https://f/b.whl"),
            ]
        }
        assert up.pypi_file_url("d", "1") == "https://f/b.whl"

    @pytest.mark.parametrize("data", [{}, {"urls": None}, {"urls": []}])
    def test_no_files_is_none(self, pypi, data):
        pypi.answer = data
        assert up.pypi_file_url("d", "1") is None

    def test_a_version_pypi_does_not_have_is_none(self, pypi):
        pypi.answer = _http(404)
        assert up.pypi_file_url("d", "1") is None

    @pytest.mark.parametrize("code", [403, 429, 500])
    def test_another_http_answer_is_a_lookup_failure(self, pypi, code):
        pypi.answer = _http(code)
        with pytest.raises(up.LookupFailed) as caught:
            up.pypi_file_url("splent-feature-auth", "1.6.2")
        assert str(caught.value) == (
            f"PyPI answered HTTP {code} for splent-feature-auth 1.6.2"
        )

    @pytest.mark.parametrize(
        "error, why",
        [
            (urllib.error.URLError("no route"), "no route"),
            (TimeoutError("timed out"), "timed out"),
            (OSError("reset"), "reset"),
        ],
    )
    def test_no_answer_is_a_lookup_failure_that_says_why(self, pypi, error, why):
        pypi.answer = error
        with pytest.raises(up.LookupFailed) as caught:
            up.pypi_file_url("d", "1")
        assert str(caught.value) == f"PyPI could not be read ({why})"

    def test_an_answer_that_is_not_json_is_a_lookup_failure(self, pypi):
        pypi.answer = b"<html>maintenance</html>"
        with pytest.raises(up.LookupFailed, match="PyPI could not be read"):
            up.pypi_file_url("d", "1")


class TestDownload:
    def test_returns_the_bytes(self, pypi):
        pypi.answer = b"PK\x03\x04"
        assert up.download("https://f/a.whl") == b"PK\x03\x04"
        [(url, headers, timeout)] = pypi.asked
        assert url == "https://f/a.whl"
        assert headers == {"User-agent": up.USER_AGENT}
        assert timeout == up.DOWNLOAD_TIMEOUT

    @pytest.mark.parametrize(
        "error, why",
        [
            (urllib.error.URLError("no route"), "no route"),
            (_http(503), "x"),
            (TimeoutError("timed out"), "timed out"),
        ],
    )
    def test_a_failure_names_the_url_and_why(self, pypi, error, why):
        pypi.answer = error
        with pytest.raises(up.LookupFailed) as caught:
            up.download("https://f/a.whl")
        assert str(caught.value) == f"https://f/a.whl could not be downloaded ({why})"


def _wheel(members: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, body in members.items():
            zf.writestr(name, body)
    return buf.getvalue()


def _sdist(members: dict[str, str | None]) -> bytes:
    """A tar.gz; a member whose body is None is a directory."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, body in members.items():
            info = tarfile.TarInfo(name)
            if body is None:
                info.type = tarfile.DIRTYPE
                tf.addfile(info)
                continue
            data = body.encode()
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


VERSIONS = f"splent_io/{NAME}/migrations/versions/"


class TestMigrationsInArchive:
    def test_each_revision_with_its_parents_and_file(self):
        found = up.migrations_in_archive(
            _wheel({VERSIONS + "a1_user.py": ONE, VERSIONS + "a2_role.py": TWO}), NAME
        )
        assert found == {
            "a1": up.Migration("a1", (), "Create user.", "a1_user.py"),
            "a2": up.Migration("a2", ("a1",), "Add role.", "a2_role.py"),
        }

    def test_only_scripts_of_that_feature_count(self):
        found = up.migrations_in_archive(
            _wheel(
                {
                    VERSIONS + "a1_user.py": ONE,
                    VERSIONS + "notes.txt": "revision = 'zz'\n",
                    VERSIONS + "sub/a9.py": "revision = 'deep'\n",
                    f"splent_io/{NAME}/migrations/env.py": "revision = 'env'\n",
                    "splent_io/other_auth/migrations/versions/o1.py": (
                        "revision = 'other'\n"
                    ),
                    f"splent_io/x{NAME}/migrations/versions/x1.py": "revision = 'x'\n",
                }
            ),
            NAME,
        )
        assert set(found) == {"a1"}

    def test_a_script_without_a_revision_is_left_out(self):
        found = up.migrations_in_archive(
            _wheel({VERSIONS + "a1.py": ONE, VERSIONS + "helpers.py": "X = 1\n"}),
            NAME,
        )
        assert set(found) == {"a1"}

    def test_a_package_without_migrations_has_none(self):
        assert (
            up.migrations_in_archive(
                _wheel({f"splent_io/{NAME}/__init__.py": ""}), NAME
            )
            == {}
        )

    def test_an_archive_without_the_package_is_a_lookup_failure(self):
        with pytest.raises(up.LookupFailed) as caught:
            up.migrations_in_archive(_wheel({"other/__init__.py": ""}), NAME)
        assert str(caught.value) == f"the archive holds no package {NAME}"

    def test_an_sdist_skips_what_is_not_a_file(self):
        root = f"{NAME}-1.0.0/src/"
        found = up.migrations_in_archive(
            _sdist(
                {
                    root + VERSIONS + "d1.py": None,
                    root + VERSIONS + "a1_user.py": ONE,
                }
            ),
            NAME,
        )
        assert set(found) == {"a1"}

    def test_an_sdist_without_the_package_is_a_lookup_failure(self):
        with pytest.raises(up.LookupFailed, match="holds no package"):
            up.migrations_in_archive(_sdist({"other-1.0/setup.py": ""}), NAME)

    def test_bytes_that_are_no_archive_are_a_lookup_failure(self):
        with pytest.raises(up.LookupFailed, match="not a wheel or an sdist"):
            up.migrations_in_archive(b"<html>not found</html>", NAME)

    def test_a_script_that_is_not_utf8_is_still_read(self):
        body = '"""Caf\xe9."""\nrevision = "a1"\n'.encode("latin-1")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(VERSIONS + "a1.py", body)
        assert set(up.migrations_in_archive(buf.getvalue(), NAME)) == {"a1"}


def _checkout(root, scripts, ns="splent_io", name=NAME):
    versions = root / "src" / ns / name / "migrations" / "versions"
    versions.mkdir(parents=True)
    for filename, body in scripts.items():
        (versions / filename).write_text(body)
    return root


class TestMigrationsInDir:
    def test_reads_every_script_of_the_package(self, tmp_path):
        _checkout(tmp_path, {"a1_user.py": ONE, "a2_role.py": TWO})
        assert up.migrations_in_dir(tmp_path, NAME) == {
            "a1": up.Migration("a1", (), "Create user.", "a1_user.py"),
            "a2": up.Migration("a2", ("a1",), "Add role.", "a2_role.py"),
        }

    def test_leaves_out_what_is_no_migration(self, tmp_path):
        _checkout(
            tmp_path,
            {"a1.py": ONE, "helpers.py": "X = 1\n", "notes.txt": "revision = 'n'\n"},
        )
        assert set(up.migrations_in_dir(tmp_path, NAME)) == {"a1"}

    def test_the_namespace_folder_can_be_any(self, tmp_path):
        _checkout(tmp_path, {"a1.py": ONE}, ns="acme")
        assert set(up.migrations_in_dir(tmp_path, NAME)) == {"a1"}

    def test_another_feature_in_the_checkout_is_not_read(self, tmp_path):
        _checkout(tmp_path, {"a1.py": ONE})
        _checkout(tmp_path, {"o1.py": TWO.replace("a2", "o1")}, name="other")
        assert set(up.migrations_in_dir(tmp_path, NAME)) == {"a1"}

    def test_a_file_with_the_package_name_is_no_package(self, tmp_path):
        (tmp_path / "src" / "splent_io").mkdir(parents=True)
        (tmp_path / "src" / "splent_io" / NAME).write_text("")
        with pytest.raises(up.LookupFailed) as caught:
            up.migrations_in_dir(tmp_path, NAME)
        assert str(caught.value) == f"{tmp_path} holds no package {NAME}"

    def test_an_unreadable_script_is_skipped(self, tmp_path):
        _checkout(tmp_path, {"a1.py": ONE})
        broken = tmp_path / "src" / "splent_io" / NAME / "migrations" / "versions"
        (broken / "a2.py").symlink_to(tmp_path / "gone.py")
        assert set(up.migrations_in_dir(tmp_path, NAME)) == {"a1"}


class TestParseMigration:
    def test_a_typed_revision(self):
        found = up.parse_migration(
            'revision: str = "a2"\ndown_revision: str | None = "a1"\n', "a2.py"
        )
        assert (found.revision, found.down_revisions) == ("a2", ("a1",))

    def test_the_description_is_the_first_line_of_the_docstring(self):
        found = up.parse_migration(
            '"""\n  Add role.  \n\nRevision ID: a2\n"""\nrevision = "a2"\n', "a2.py"
        )
        assert found.description == "Add role."

    def test_a_blank_docstring_falls_back_to_the_filename(self):
        found = up.parse_migration('"""   """\nrevision = "a2"\n', "a2_role.py")
        assert found.description == "a2_role.py"

    def test_a_script_that_does_not_parse_is_read_by_its_headers(self):
        source = (
            '"""Broken."""\nrevision: str = "a3"\n'
            "down_revision = ('a1', 'a2')\ndef upgrade(:\n"
        )
        found = up.parse_migration(source, "a3.py")
        assert (found.revision, found.down_revisions) == ("a3", ("a1", "a2"))
        assert found.description == "a3.py"

    def test_a_broken_script_without_a_revision_is_none(self):
        assert up.parse_migration("down_revision = 'a1'\ndef x(:\n", "x.py") is None

    @pytest.mark.parametrize(
        "source",
        [
            "revision = None\n",
            "revision = ''\n",
            "revision = 3\n",
            "revision = compute()\n",
            "x = 'a1'\n",
            "revision, other = 'a1', 'b'\n",
        ],
    )
    def test_no_usable_revision_is_none(self, source):
        assert up.parse_migration(source, "x.py") is None

    def test_a_later_assignment_wins(self):
        found = up.parse_migration('revision = "old"\nrevision = "new"\n', "x.py")
        assert found.revision == "new"

    def test_a_list_of_parents_keeps_only_ids(self):
        found = up.parse_migration(
            "revision = 'm'\ndown_revision = ['a', None, 'b']\n", "m.py"
        )
        assert found.down_revisions == ("a", "b")


def _git(root, *args):
    return subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "tag.gpgsign=false",
            *args,
        ],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _repo(root, tag="v1.0.0", annotated=False):
    _git(root, "init", "-q")
    (root / "a.txt").write_text("a\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "one")
    if annotated:
        _git(root, "tag", "-a", tag, "-m", "release")
    else:
        _git(root, "tag", tag)
    return root


def _commit(root, n):
    for i in range(n):
        (root / f"w{i}").write_text("x")
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", f"w{i}")


class TestEditableWork:
    def test_the_tag_is_found_without_its_v(self, tmp_path):
        repo = _repo(tmp_path, tag="v1.0.0")
        _commit(repo, 2)
        assert up.editable_work(repo, "1.0.0") == up.EditableWork("1.0.0", 2, False)

    def test_the_tag_is_found_with_a_v_it_lacks(self, tmp_path):
        repo = _repo(tmp_path, tag="1.0.0")
        _commit(repo, 1)
        assert up.editable_work(repo, "v1.0.0") == up.EditableWork("v1.0.0", 1, False)

    def test_an_annotated_tag_counts_from_its_commit(self, tmp_path):
        repo = _repo(tmp_path, annotated=True)
        _commit(repo, 2)
        assert up.editable_work(repo, "v1.0.0").ahead == 2

    def test_a_modified_file_is_dirty(self, tmp_path):
        repo = _repo(tmp_path)
        (repo / "a.txt").write_text("changed\n")
        assert up.editable_work(repo, "v1.0.0") == up.EditableWork("v1.0.0", 0, True)

    def test_a_folder_inside_another_checkout_is_not_one(self, tmp_path):
        repo = _repo(tmp_path)
        inner = repo / "inner"
        inner.mkdir()
        with pytest.raises(up.LookupFailed) as caught:
            up.editable_work(inner, "v1.0.0")
        assert str(caught.value) == "the editable copy is not a git checkout"

    def test_a_link_to_the_checkout_is_the_checkout(self, tmp_path):
        (tmp_path / "real").mkdir()
        repo = _repo(tmp_path / "real")
        (tmp_path / "alias").symlink_to(repo)
        assert up.editable_work(tmp_path / "alias", "v1.0.0").ahead == 0

    def test_a_branch_named_like_the_tag_is_not_the_tag(self, tmp_path):
        repo = _repo(tmp_path, tag="v1.0.0")
        _git(repo, "branch", "1.0.1")
        with pytest.raises(up.LookupFailed) as caught:
            up.editable_work(repo, "1.0.1")
        assert str(caught.value) == (
            "1.0.1 is not in the git history of the editable copy "
            "(git fetch --tags in it brings the tags of the forge)"
        )

    def test_git_that_cannot_run_is_a_lookup_failure(self, tmp_path, monkeypatch):
        def gone(*args, **kwargs):
            raise OSError("git: not found")

        monkeypatch.setattr(up, "_git", gone)
        with pytest.raises(up.LookupFailed) as caught:
            up.editable_work(tmp_path, "v1.0.0")
        assert (
            str(caught.value) == "git could not read the editable copy (git: not found)"
        )

    def test_a_count_git_refuses_says_why(self, tmp_path, monkeypatch):
        repo = _repo(tmp_path)
        real = up._git

        def refuse_count(path, *args):
            if args[0] == "rev-list":
                return subprocess.CompletedProcess(
                    args, 128, stdout="", stderr="warning\nfatal: bad object\n"
                )
            return real(path, *args)

        monkeypatch.setattr(up, "_git", refuse_count)
        with pytest.raises(up.LookupFailed) as caught:
            up.editable_work(repo, "v1.0.0")
        assert str(caught.value) == (
            "git could not compare the editable copy with v1.0.0 (fatal: bad object)"
        )

    def test_a_status_git_refuses_is_a_lookup_failure(self, tmp_path, monkeypatch):
        repo = _repo(tmp_path)
        real = up._git

        def refuse_status(path, *args):
            if args[0] == "status":
                return subprocess.CompletedProcess(args, 128, stdout="", stderr="")
            return real(path, *args)

        monkeypatch.setattr(up, "_git", refuse_status)
        with pytest.raises(up.LookupFailed) as caught:
            up.editable_work(repo, "v1.0.0")
        assert str(caught.value) == (
            "git could not compare the editable copy with v1.0.0"
        )

    def test_a_count_that_is_not_a_number(self, tmp_path, monkeypatch):
        repo = _repo(tmp_path)
        real = up._git

        def odd_count(path, *args):
            if args[0] == "rev-list":
                return subprocess.CompletedProcess(args, 0, stdout="many\n", stderr="")
            return real(path, *args)

        monkeypatch.setattr(up, "_git", odd_count)
        with pytest.raises(up.LookupFailed, match="could not count the commits after"):
            up.editable_work(repo, "v1.0.0")
