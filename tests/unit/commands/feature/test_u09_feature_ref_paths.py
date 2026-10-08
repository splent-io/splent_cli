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


@pytest.fixture
def ws(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "splent_feature_notes").mkdir()
    (tmp_path / "outside_repo").mkdir()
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
