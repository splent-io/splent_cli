"""check:vendor finds Keenthemes (Metronic) code by its content.

Metronic cannot be redistributed, so neither a product nor a feature it
pins may carry it. The check reads the product's tree and the src/ of each
declared feature, at the copy the product runs, for Metronic's globals, icon
classes, data attributes and names, and leaves tests/ out. It fails when it
finds any, unless --warn, which a product moving off Metronic runs meanwhile.
"""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from splent_cli.commands.check.check_vendor import check_vendor, scan_file, scan_tree
from tests.conftest import link_pinned_feature


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


class TestScan:
    def test_a_stylesheet_with_ktutil_is_found(self, tmp_path):
        css = _write(tmp_path / "a.css", "body {}\n/* KTUtil.onDOMContentLoaded */\n")

        assert scan_file(str(css)) == {"line": 2, "patterns": ["KTUtil"], "count": 1}

    def test_a_template_with_keenicons_is_found(self, tmp_path):
        html = _write(
            tmp_path / "a.html",
            '<i class="ki-duotone ki-search"><span class="path1"></span></i>\n'
            '<div data-kt-menu-trigger="click"></div>\n',
        )

        assert scan_file(str(html)) == {
            "line": 1,
            "patterns": ["ki-duotone", "data-kt-"],
            "count": 2,
        }

    def test_a_clean_file_is_not_found(self, tmp_path):
        clean = _write(
            tmp_path / "clean.html",
            '<i data-feather="search"></i>\n<script>bootstrap.Tooltip</script>\n'
            "<p>SKTApp, data-ktx, kit-duotone</p>\n",
        )

        assert scan_file(str(clean)) is None

    def test_the_names_are_found_in_any_case(self, tmp_path):
        js = _write(tmp_path / "a.js", "// Metronic by KeenThemes\n")

        assert scan_file(str(js))["patterns"] == ["keenthemes", "Metronic"]

    def test_a_binary_file_is_not_read(self, tmp_path):
        blob = tmp_path / "font.bin"
        blob.write_bytes(b"\x00\x01KTUtil")

        assert scan_file(str(blob)) is None

    def test_tests_dependencies_and_hidden_folders_are_left_out(self, tmp_path):
        _write(tmp_path / "static" / "a.css", "KTApp.init()")
        _write(tmp_path / "tests" / "test_no_metronic.py", "PATTERNS = ['KTApp']")
        _write(tmp_path / "pkg" / "tests" / "page.html", 'data-kt-x=""')
        _write(tmp_path / "node_modules" / "x" / "index.js", "KTMenu")
        _write(tmp_path / ".git" / "objects" / "x", "KTMenu")

        assert sorted(scan_tree(str(tmp_path))) == ["static/a.css"]

    def test_duotune_icons_are_found_by_their_path(self, tmp_path):
        _write(
            tmp_path / "media" / "icons" / "duotune" / "arrows" / "arr001.svg",
            '<svg><path d="M1 1"/></svg>',
        )

        found = scan_tree(str(tmp_path))

        assert found == {
            "media/icons/duotune/arrows/arr001.svg": {
                "line": None,
                "patterns": ["duotune in its path"],
                "count": 0,
            }
        }


def _product(workspace, features=(), dev=()):
    quoted = ", ".join(f'"{f}"' for f in features)
    quoted_dev = ", ".join(f'"{f}"' for f in dev)
    (workspace / "test_app" / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\n\n'
        f"[tool.splent]\nfeatures = [{quoted}]\nfeatures_dev = [{quoted_dev}]\n"
    )


def _feature_release(workspace, name_ver):
    """A pinned feature, linked into test_app; returns its package folder."""
    link = link_pinned_feature(workspace, "test_app", name_ver)
    name = name_ver.split("@")[0]
    (link / "pyproject.toml").write_text(f'[project]\nname = "{name}"\n')
    package = link / "src" / "splent_io" / name
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    return package


def _run(*args):
    result = CliRunner(mix_stderr=False).invoke(check_vendor, list(args))
    return result, result.output + (result.stderr or "")


class TestCommand:
    def test_a_clean_product_passes(self, product_workspace):
        _product(product_workspace, ["splent-io/splent_feature_auth@v1.0.0"])
        package = _feature_release(product_workspace, "splent_feature_auth@v1.0.0")
        _write(package / "templates" / "login.html", '<i data-feather="log-in"></i>')

        result, out = _run()

        assert result.exit_code == 0, out
        assert "No Keenthemes code in test_app or its 1 feature" in out

    def test_keenthemes_code_in_the_product_fails(self, product_workspace):
        _product(product_workspace)
        static = product_workspace / "test_app" / "src" / "test_app" / "static"
        _write(static / "css" / "style.bundle.css", ".x{}\n[data-kt-menu]{}\n")

        result, out = _run()

        assert result.exit_code == 1, out
        assert "src/test_app/static/css/style.bundle.css:2  data-kt-" in out
        assert "1 file with Keenthemes code" in out

    def test_with_warn_it_reports_and_passes(self, product_workspace):
        _product(product_workspace)
        _write(product_workspace / "test_app" / "templates" / "a.html", "KTApp")

        result, out = _run("--warn")

        assert result.exit_code == 0, out
        assert "templates/a.html:1  KTApp" in out

    def test_a_feature_is_read_at_the_release_the_product_pins(self, product_workspace):
        _product(product_workspace, dev=["splent-io/splent_feature_dataset@v0.1.1"])
        package = _feature_release(product_workspace, "splent_feature_dataset@v0.1.1")
        _write(package / "assets" / "js" / "stepper.js", "new KTStepper(el)\n")
        _write(package / "tests" / "test_x.py", "assert 'KTStepper' not in html\n")
        # A newer working copy at the workspace root is not what the product runs.
        _write(
            product_workspace
            / "splent_feature_dataset"
            / "src"
            / "splent_io"
            / "splent_feature_dataset"
            / "x.js",
            "clean\n",
        )

        result, out = _run()

        assert result.exit_code == 1, out
        assert "splent_feature_dataset@v0.1.1" in out
        assert "splent_io/splent_feature_dataset/assets/js/stepper.js:1" in out
        assert "test_x.py" not in out
        assert "in 1 feature" in out

    def test_the_feature_links_are_not_read_as_the_product(self, product_workspace):
        _product(product_workspace, ["splent-io/splent_feature_theme@v1.0.0"])
        package = _feature_release(product_workspace, "splent_feature_theme@v1.0.0")
        _write(package / "templates" / "x.html", "ki-outline")

        result, out = _run("--warn")

        assert "the product's tree" not in out
        assert "splent_feature_theme@v1.0.0" in out

    def test_a_feature_without_a_local_copy_is_said(self, product_workspace):
        _product(product_workspace, ["splent-io/splent_feature_ghost@v1.0.0"])

        result, out = _run()

        assert result.exit_code == 0, out
        assert "Not searched, no local copy: splent_feature_ghost@v1.0.0" in out

    @pytest.mark.parametrize("show_all, shown", [(False, 10), (True, 12)])
    def test_long_lists_are_cut_unless_all(self, product_workspace, show_all, shown):
        _product(product_workspace)
        for n in range(12):
            _write(product_workspace / "test_app" / "js" / f"f{n:02}.js", "KTUtil")

        result, out = _run("--warn", *(["--all"] if show_all else []))

        assert out.count("KTUtil (1 match)") == shown
        assert ("and 2 more files" in out) is not show_all
