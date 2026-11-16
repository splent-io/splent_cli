"""A feature reference names a feature, never a path.

parse_feature_ref used to let the name carry '/', so 'splent-io/../repo' or
'splent-io//abs/path' resolved outside the workspace, and the snapshot path
built from it could leave the cache. release:resume resolves features with the
same function, so it is covered by the same check.
"""

import pytest

from splent_cli.commands.feature.feature_release import (
    parse_feature_ref,
    resolve_feature_path,
)


def _feature(folder, name, namespace="splent_io"):
    """A working copy: a contract in its pyproject and its package under src/."""
    (folder / "src" / namespace / name).mkdir(parents=True)
    (folder / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\nversion = "1.0.0"\n\n[tool.splent.contract]\n'
    )


@pytest.fixture
def ws(tmp_path, monkeypatch):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setenv("WORKING_DIR", str(workspace))
    for var in ("SPLENT_APP", "SPLENT_APP_DIR"):
        monkeypatch.delenv(var, raising=False)
    _feature(workspace / "splent_feature_notes", "splent_feature_notes")
    _feature(tmp_path / "outside_repo", "splent_feature_link")
    return workspace


class TestParse:
    @pytest.mark.parametrize(
        "ref",
        [
            "splent-io/../outside_repo",
            "splent-io/a/b",
            "splent-io//etc",
            "/etc/passwd",
            "splent-io/..",
            "splent-io/.",
            "..",
            "../outside_repo",
            "splent-io/name with space",
            "",
        ],
    )
    def test_path_like_references_are_refused(self, ref):
        with pytest.raises(ValueError):
            parse_feature_ref(ref)

    @pytest.mark.parametrize(
        "ref, expected",
        [
            (
                "splent-io/splent_feature_auth",
                ("splent-io", "splent_feature_auth", None),
            ),
            (
                "splent_feature_auth@v1.2.3",
                ("splent_io", "splent_feature_auth", "v1.2.3"),
            ),
            ("my.org/feat-1", ("my.org", "feat-1", None)),
        ],
    )
    def test_ordinary_references_still_parse(self, ref, expected):
        assert parse_feature_ref(ref, default_ns="splent_io") == expected


class TestResolve:
    def test_resolve_feature_path_rejects_traversal(self, ws):
        with pytest.raises(SystemExit) as exc:
            resolve_feature_path("splent-io/../outside_repo", str(ws))
        assert "not a valid feature reference" in str(exc.value)

    def test_absolute_name_is_refused(self, ws, tmp_path):
        with pytest.raises(SystemExit):
            resolve_feature_path(f"splent-io/{tmp_path / 'outside_repo'}", str(ws))

    def test_a_symlink_out_of_the_workspace_is_refused(self, ws, tmp_path):
        (ws / "splent_feature_link").symlink_to(tmp_path / "outside_repo")
        with pytest.raises(SystemExit) as exc:
            resolve_feature_path("splent_feature_link", str(ws))
        assert "outside the workspace" in str(exc.value)

    def test_an_editable_feature_resolves(self, ws):
        path, ns, name = resolve_feature_path("splent-io/splent_feature_notes", str(ws))
        assert path == str(ws / "splent_feature_notes")
        assert (ns, name) == ("splent-io", "splent_feature_notes")

    def test_the_working_copy_is_found_by_what_it_holds(self, ws):
        """The folder of a working copy may be called anything."""
        _feature(ws / "ORCID", "splent_feature_orcid")

        path, ns, name = resolve_feature_path("orcid", str(ws))

        assert path == str(ws / "ORCID")
        assert (ns, name) == ("splent_io", "splent_feature_orcid")

    def test_a_feature_called_like_its_short_name_is_that_one(self, ws):
        _feature(ws / "OFELIA", "ofelia", namespace="acme")

        path, ns, name = resolve_feature_path("ofelia", str(ws))

        assert path == str(ws / "OFELIA")
        assert (ns, name) == ("acme", "ofelia")

    def test_a_folder_named_like_the_feature_is_not_enough(self, ws):
        (ws / "splent_feature_ghost").mkdir()

        with pytest.raises(SystemExit) as exc:
            resolve_feature_path("ghost", str(ws))
        assert "no working copy of splent_io/splent_feature_ghost" in str(exc.value)

    def test_the_namespace_given_must_be_the_working_copys(self, ws):
        with pytest.raises(SystemExit):
            resolve_feature_path("acme/splent_feature_notes", str(ws))

    def test_of_two_working_copies_the_one_the_product_links(self, ws, monkeypatch):
        _feature(ws / "notes_old", "splent_feature_notes")
        (ws / "app").mkdir()
        (ws / "app" / "pyproject.toml").write_text(
            '[project]\nname = "app"\n\n[tool.splent]\n'
            'features = ["splent_io/splent_feature_notes"]\n'
        )
        (ws / "app" / "features" / "splent_io").mkdir(parents=True)
        (ws / "app" / "features" / "splent_io" / "splent_feature_notes").symlink_to(
            ws / "notes_old"
        )
        monkeypatch.setenv("SPLENT_APP", "app")

        path, _, _ = resolve_feature_path("notes", str(ws))

        assert path == str(ws / "notes_old")

    def test_two_working_copies_and_no_link_are_refused(self, ws):
        _feature(ws / "notes_old", "splent_feature_notes")

        with pytest.raises(SystemExit) as exc:
            resolve_feature_path("notes", str(ws))
        assert "2 working copies of splent_feature_notes" in str(exc.value)
        assert str(ws / "notes_old") in str(exc.value)
