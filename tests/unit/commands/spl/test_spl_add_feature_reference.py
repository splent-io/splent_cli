"""spl:add-feature takes a feature the way every other feature command does.

* org/splent_feature_x, splent_feature_x and the short name x all work;
* the org a reference names lands in the model, and --org may not contradict it;
* the code is found by content, so a clone under another folder name counts,
  and a cached version is scanned when there is no editable copy;
* --yes skips the prompt.
"""

from splent_cli.commands.spl.spl_add_feature import (
    _parse_reference,
    _parse_uvl_packages,
    spl_add_feature,
)
from tests.conftest import make_spl_working_copy

SPL = "sample_spl"

UVL = """\
features
\tSamplePlatform
\t\tmandatory
\t\t\tauth {org 'splent-io', package 'splent_feature_auth'}
\t\toptional
\t\t\tnotes {org 'splent-io', package 'splent_feature_notes'}
"""


def _uvl(workspace):
    return make_spl_working_copy(workspace, SPL, UVL) / f"{SPL}.uvl"


def _feature(base, package, namespace="splent_io", *, contract=True, py_src=""):
    src = base / "src" / namespace / package
    src.mkdir(parents=True, exist_ok=True)
    (src / "__init__.py").write_text(py_src, encoding="utf-8")
    if contract:
        (base / "pyproject.toml").write_text(
            f'[project]\nname = "{package}"\nversion = "1.0.0"\n\n'
            "[tool.splent.contract]\n",
            encoding="utf-8",
        )
    return base


class TestTheReference:
    def test_the_short_name_is_the_package(self):
        assert _parse_reference("tags") == (None, "splent_feature_tags", None)

    def test_the_package_alone(self):
        assert _parse_reference("splent_feature_tags") == (
            None,
            "splent_feature_tags",
            None,
        )

    def test_org_and_version(self):
        assert _parse_reference("acme/splent_feature_tags@v1.2.0") == (
            "acme",
            "splent_feature_tags",
            "v1.2.0",
        )

    def test_a_forge_host_is_left_out(self):
        assert _parse_reference("git.example.org/acme/tags") == (
            "acme",
            "splent_feature_tags",
            None,
        )


class TestAdding:
    def test_the_short_name_adds_the_package(self, workspace, runner):
        uvl = _uvl(workspace)
        _feature(workspace / "splent_feature_tags", "splent_feature_tags")

        result = runner.invoke(spl_add_feature, [SPL, "tags", "--yes"])

        assert result.exit_code == 0, result.output
        assert _parse_uvl_packages(str(uvl))["tags"] == "splent_feature_tags"

    def test_yes_never_prompts(self, workspace, runner):
        _uvl(workspace)
        _feature(workspace / "splent_feature_tags", "splent_feature_tags")

        result = runner.invoke(spl_add_feature, [SPL, "tags", "-y"], input="n\n")

        assert result.exit_code == 0, result.output
        assert "Cancelled" not in result.output
        assert "?" not in result.output

    def test_the_org_of_the_reference_lands_in_the_model(self, workspace, runner):
        uvl = _uvl(workspace)
        _feature(workspace / "tags", "splent_feature_tags", "acme")

        result = runner.invoke(
            spl_add_feature, [SPL, "acme/splent_feature_tags@v1.0.0", "-y"]
        )

        assert result.exit_code == 0, result.output
        assert "tags {org 'acme', package 'splent_feature_tags'}" in uvl.read_text()
        assert "@v1.0.0 is left out" in result.output

    def test_org_may_not_contradict_the_reference(self, workspace, runner):
        uvl = _uvl(workspace)
        before = uvl.read_bytes()

        result = runner.invoke(
            spl_add_feature, [SPL, "acme/tags", "--org", "other", "-y"]
        )

        assert result.exit_code == 2
        said = result.output + (result.stderr or "")
        assert "acme" in said and "other" in said
        assert uvl.read_bytes() == before

    def test_a_clone_under_another_folder_name_is_scanned(self, workspace, runner):
        uvl = _uvl(workspace)
        _feature(
            workspace / "tags-repo",
            "splent_feature_tags",
            py_src="from splent_io.splent_feature_notes import models\n",
        )

        result = runner.invoke(spl_add_feature, [SPL, "tags", "-y"])

        assert result.exit_code == 0, result.output
        assert "\ttags => notes" in uvl.read_text()

    def test_a_cached_version_is_scanned_without_an_editable_copy(
        self, workspace, runner
    ):
        uvl = _uvl(workspace)
        cached = workspace / ".splent_cache" / "features" / "splent_io"
        _feature(
            cached / "splent_feature_tags@v1.0.0",
            "splent_feature_tags",
            contract=False,
            py_src="from splent_io.splent_feature_auth import models\n"
            "from splent_io.splent_feature_notes import models as notes\n",
        )

        result = runner.invoke(spl_add_feature, [SPL, "tags", "-y"])

        assert result.exit_code == 0, result.output
        assert "\ttags => notes" in uvl.read_text()
        # Every product has auth, so the model needs no rule about it.
        assert "=> auth" not in uvl.read_text()
        assert "It needs auth, which every product has" in result.output
