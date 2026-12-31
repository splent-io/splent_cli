"""The product's [tool.splent.config] against its features' schemas (01 §5.2 P2).

A key the product misspelt went to the environment where nobody read it,
and a value of the wrong type reached a feature that kept its default.
check_product reads every selected feature's [tool.splent.config_schema]
and checks what the product decides for those keys, without building the
app. A feature without a schema is never a reason to fail.
"""

import textwrap

import pytest

from splent_cli.utils import feature_params
from splent_cli.utils.feature_params import check_product, product_params

APP = "demo_app"

MEDIA = """
[tool.splent.config]
MEDIA_PUBLIC_GALLERY = true
MEDIA_MAX_UPLOAD_SIZE = "100M"
MEDIA_NAV_LABEL = ""

[tool.splent.config_schema]
MEDIA_PUBLIC_GALLERY = { type = "bool", bind = "runtime" }
MEDIA_MAX_UPLOAD_SIZE = { type = "size", bind = "deploy", max = "1G" }
MEDIA_NAV_LABEL = { type = "text" }
"""

PLAIN = """
[tool.splent.config]
AUTH_PASSWORD_CONFIRM = false

[tool.splent.contract.requires]
env_vars = ["AUTH_LANDING_ENDPOINT"]
"""


def feature(ws, name, body, *, templates=()):
    root = ws / f"splent_feature_{name}"
    root.mkdir()
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "splent_feature_{name}"\n' + textwrap.dedent(body)
    )
    for path in templates:
        target = root / "src" / "splent_io" / f"splent_feature_{name}" / "templates"
        (target / path).parent.mkdir(parents=True, exist_ok=True)
        (target / path).write_text("x")
    return root


def product(ws, features, config=""):
    root = ws / APP
    root.mkdir(exist_ok=True)
    listed = ", ".join(f'"splent-io/splent_feature_{f}"' for f in features)
    text = f'[project]\nname = "{APP}"\n\n[tool.splent]\nfeatures = [{listed}]\n'
    if config:
        text += "\n[tool.splent.config]\n" + textwrap.dedent(config)
    (root / "pyproject.toml").write_text(text)
    import tomllib

    return root, tomllib.loads(text)


def run(ws, features, config=""):
    root, data = product(ws, features, config)
    return check_product(str(ws), str(root), data)


class TestValues:
    def test_values_a_schema_accepts(self, workspace):
        feature(workspace, "media", MEDIA)
        check = run(
            workspace,
            ["media"],
            'MEDIA_PUBLIC_GALLERY = false\nMEDIA_MAX_UPLOAD_SIZE = "20M"\n',
        )
        assert check.ok
        assert check.checked == 2
        assert check.findings == []

    def test_a_value_of_the_wrong_type(self, workspace):
        feature(workspace, "media", MEDIA)
        check = run(workspace, ["media"], 'MEDIA_MAX_UPLOAD_SIZE = "20Q"\n')
        assert check.errors == [
            "MEDIA_MAX_UPLOAD_SIZE (media): expected a size (100M, 1G or a number "
            "of bytes) of at most 1G, got '20Q'"
        ]

    def test_a_value_out_of_range(self, workspace):
        feature(workspace, "media", MEDIA)
        check = run(workspace, ["media"], 'MEDIA_MAX_UPLOAD_SIZE = "2G"\n')
        assert "of at most 1G, got '2G'" in check.errors[0]

    def test_a_list_item_out_of_the_choices(self, workspace):
        feature(
            workspace,
            "captcha",
            """
            [tool.splent.config]
            CAPTCHA_PROTECTED_FORMS = ["signup"]

            [tool.splent.config_schema]
            CAPTCHA_PROTECTED_FORMS = { type = "list", choices = ["signup", "login"] }
            """,
        )
        check = run(workspace, ["captcha"], 'CAPTCHA_PROTECTED_FORMS = ["sigup"]\n')
        assert check.errors == [
            "CAPTCHA_PROTECTED_FORMS (captcha): expected a list of strings among "
            "signup, login, got 'sigup' (not among the choices)"
        ]

    def test_a_template_that_exists(self, workspace):
        feature(
            workspace,
            "auth",
            '[tool.splent.config_schema]\nAUTH_LOGIN_LAYOUT = { type = "template" }\n',
            templates=["auth/layout.html"],
        )
        assert run(workspace, ["auth"], 'AUTH_LOGIN_LAYOUT = "auth/layout.html"\n').ok

    def test_a_template_the_product_ships(self, workspace):
        feature(
            workspace,
            "auth",
            '[tool.splent.config_schema]\nAUTH_LOGIN_LAYOUT = { type = "template" }\n',
        )
        templates = workspace / APP / "src" / APP / "templates"
        templates.mkdir(parents=True)
        (templates / "base_template.html").write_text("x")
        assert run(workspace, ["auth"], 'AUTH_LOGIN_LAYOUT = "base_template.html"\n').ok

    def test_a_template_nobody_ships(self, workspace):
        feature(
            workspace,
            "auth",
            '[tool.splent.config_schema]\nAUTH_LOGIN_LAYOUT = { type = "template" }\n',
        )
        check = run(workspace, ["auth"], 'AUTH_LOGIN_LAYOUT = "nowhere.html"\n')
        assert "names the template nowhere.html" in check.errors[0]

    def test_a_secret_in_the_product_pyproject(self, workspace):
        feature(
            workspace,
            "zenodo",
            '[tool.splent.config_schema]\nZENODO_TOKEN = { type = "secret" }\n',
        )
        check = run(workspace, ["zenodo"], 'ZENODO_TOKEN = "hunter2"\n')
        assert "ZENODO_TOKEN (zenodo) is a secret" in check.errors[0]
        assert "hunter2" not in check.errors[0]


class TestKeys:
    def test_a_key_of_a_feature_without_a_schema_is_only_said(self, workspace):
        feature(workspace, "media", MEDIA)
        feature(workspace, "auth", PLAIN)
        check = run(
            workspace,
            ["media", "auth"],
            "AUTH_PASSWORD_CONFIRM = true\nAUTH_LANDING_ENDPOINT = 'x.y'\n",
        )
        assert check.ok
        assert check.warnings == []
        assert check.infos == [
            "2 values not checked, its feature has no [tool.splent.config_schema]: auth"
        ]

    def test_an_unknown_key_warns_while_a_feature_has_no_schema(self, workspace):
        feature(workspace, "media", MEDIA)
        feature(workspace, "auth", PLAIN)
        check = run(workspace, ["media", "auth"], "MEDIA_PUBLIC_GALERY = false\n")
        assert check.ok
        assert check.warnings == [
            "MEDIA_PUBLIC_GALERY is declared by no feature of this product: a "
            "misspelt key, or one a feature without a schema reads without "
            "declaring it"
        ]

    def test_an_unknown_key_fails_when_every_feature_has_a_schema(self, workspace):
        feature(workspace, "media", MEDIA)
        check = run(workspace, ["media"], "MEDIA_PUBLIC_GALERY = false\n")
        assert check.errors[0].startswith(
            "MEDIA_PUBLIC_GALERY is declared by no feature"
        )

    def test_a_framework_variable_is_known(self, workspace):
        feature(workspace, "media", MEDIA)
        check = run(
            workspace, ["media"], 'TIMEZONE = "UTC"\nMAX_CONTENT_LENGTH = "1M"\n'
        )
        assert check.ok
        assert check.warnings == []

    def test_a_key_the_product_reads_itself_is_known(self, workspace):
        feature(workspace, "media", MEDIA)
        src = workspace / APP / "src" / APP
        src.mkdir(parents=True)
        (src / "config.py").write_text('import os\nX = os.getenv("ACME_BANNER")\n')
        assert run(workspace, ["media"], 'ACME_BANNER = "hi"\n').findings == []

    def test_a_feature_without_a_local_copy(self, workspace):
        feature(workspace, "media", MEDIA)
        check = run(workspace, ["media", "ghost"])
        assert check.infos == [
            "ghost has no local copy, so what the product sets for it is not checked"
        ]


class TestWording:
    def _run(self, ws, wording, *features):
        root, data = product(ws, features)
        data["tool"]["splent"]["wording"] = wording
        return check_product(str(ws), str(root), data)

    def _speaks(self, ws, name, *sentences):
        root = feature(ws, name, MEDIA)
        folder = root / "src" / "splent_io" / f"splent_feature_{name}" / "translations"
        folder.mkdir(parents=True)
        (folder / "messages.pot").write_text(
            "".join(f'msgid "{s}"\nmsgstr ""\n\n' for s in sentences)
        )

    def test_a_sentence_some_feature_says(self, workspace):
        self._speaks(workspace, "media", "My files")
        words = {"My files": {"es": "Mis fotos"}, "Yes": "Aye"}
        assert self._run(workspace, words, "media").findings == []

    def test_a_sentence_nobody_says(self, workspace):
        self._speaks(workspace, "media", "My files")
        check = self._run(workspace, {"My file": "x"}, "media")
        assert check.ok and "'My file'" in check.warnings[0]

    def test_the_roles_of_the_product_are_known(self, workspace):
        self._speaks(workspace, "media", "My files")
        root, data = product(workspace, ["media"])
        splent = data["tool"]["splent"]
        splent["config"] = {"X_ROLES": ["member", "head_of_area"]}
        splent["wording"] = {"Head of area": "x", "head_of_area": "x"}
        check = check_product(str(workspace), str(root), data)
        said = [w for w in check.warnings if "wording" in w]
        assert len(said) == 1 and "'Head of area'" not in said[0]

    def test_a_feature_without_translations_is_only_said(self, workspace):
        self._speaks(workspace, "media", "My files")
        feature(workspace, "auth", PLAIN)
        check = self._run(workspace, {"My file": "x"}, "media", "auth")
        assert not check.warnings
        assert any("auth ship none" in info for info in check.infos)

    def test_one_that_cannot_be_used(self, workspace):
        assert "a text" in self._run(workspace, {"Yes": 3}).errors[0]


class TestRequired:
    REMOTE = """
    [tool.splent.config]
    REMOTE_MODE = "<SET>"

    [tool.splent.config_schema]
    REMOTE_MODE = { type = "enum", choices = ["a", "b"], required = true }
    REMOTE_URL = { type = "url", required = true, bind = "deploy" }
    """

    def test_required_keys_left_unset(self, workspace):
        feature(workspace, "remote", self.REMOTE)
        check = run(workspace, ["remote"])
        assert check.errors == [
            "REMOTE_MODE (remote) is required and decided when the product is "
            "derived: set it in the product's [tool.splent.config]"
        ]
        assert check.warnings == [
            "REMOTE_URL (remote) is required and comes from the deployment: set "
            "it in its .env, or the app does not start"
        ]

    def test_required_keys_set(self, workspace):
        feature(workspace, "remote", self.REMOTE)
        docker = workspace / APP / "docker"
        docker.mkdir(parents=True)
        (docker / ".env.prod.example").write_text("REMOTE_URL=https://x.test\n")
        check = run(workspace, ["remote"], 'REMOTE_MODE = "a"\n')
        assert check.findings == []


class TestDeclarations:
    def test_a_schema_that_cannot_be_used(self, workspace):
        feature(
            workspace,
            "media",
            '[tool.splent.config_schema]\nMEDIA_X = { type = "bytes" }\n',
        )
        check = run(workspace, ["media"])
        assert check.errors[0].startswith(
            "media: [tool.splent.config_schema] MEDIA_X: type is 'bytes'"
        )

    def test_a_config_key_the_schema_leaves_out(self, workspace):
        feature(
            workspace,
            "media",
            MEDIA.replace('MEDIA_NAV_LABEL = { type = "text" }\n', ""),
        )
        check = run(workspace, ["media"])
        assert check.warnings == [
            "media declares MEDIA_NAV_LABEL in [tool.splent.config] but not in "
            "[tool.splent.config_schema], so no value of it is checked"
        ]

    def test_product_params_by_key(self, workspace):
        feature(workspace, "media", MEDIA)
        _, data = product(workspace, ["media"])
        params = product_params(str(workspace), data)
        assert set(params) == {
            "MEDIA_PUBLIC_GALLERY",
            "MEDIA_MAX_UPLOAD_SIZE",
            "MEDIA_NAV_LABEL",
        }


@pytest.fixture(autouse=True)
def _fresh_framework_scan():
    feature_params.framework_env_vars.cache_clear()
    yield


class TestReleaseCompatibility:
    """An incompatible change to the schema needs a new major version (P6)."""

    def repo(self, ws, schema, tag):
        import subprocess

        root = ws / "splent_feature_media"
        root.mkdir(exist_ok=True)
        (root / "pyproject.toml").write_text(
            '[project]\nname = "splent_feature_media"\n\n'
            "[tool.splent.config_schema]\n" + schema
        )

        def git(*args):
            subprocess.run(
                ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
                cwd=root,
                check=True,
                capture_output=True,
            )

        if not (root / ".git").exists():
            git("init", "-q")
        git("add", ".")
        git("commit", "-q", "-m", "x", "--allow-empty")
        if tag:
            git("tag", tag)
        return root

    def test_no_release_yet(self, workspace):
        root = self.repo(workspace, 'A = { type = "int" }\n', None)
        compat = feature_params.release_compatibility(str(root), "splent_feature_media")
        assert compat.previous is None
        assert compat.allows("v0.1.0")

    def test_a_removed_key_needs_a_major(self, workspace):
        root = self.repo(
            workspace, 'A = { type = "int" }\nB = { type = "bool" }\n', "v1.2.0"
        )
        (root / "pyproject.toml").write_text(
            '[project]\nname = "splent_feature_media"\n\n'
            '[tool.splent.config_schema]\nA = { type = "int" }\n'
        )
        compat = feature_params.release_compatibility(str(root), "splent_feature_media")
        assert compat.previous == "v1.2.0"
        assert compat.changes == ["B was removed"]
        assert not compat.allows("v1.3.0")
        assert compat.allows("v2.0.0")
        assert compat.required_bump() == "major"

    def test_below_one_the_minor_is_the_breaking_bump(self, workspace):
        root = self.repo(workspace, 'A = { type = "int" }\n', "v0.4.2")
        (root / "pyproject.toml").write_text(
            '[project]\nname = "splent_feature_media"\n\n'
            '[tool.splent.config_schema]\nA = { type = "str" }\n'
        )
        compat = feature_params.release_compatibility(str(root), "splent_feature_media")
        assert not compat.allows("v0.4.3")
        assert compat.allows("v0.5.0")
        assert compat.required_bump() == "minor"

    def test_a_compatible_change_allows_a_patch(self, workspace):
        root = self.repo(workspace, 'A = { type = "int", max = 5 }\n', "v1.0.0")
        (root / "pyproject.toml").write_text(
            '[project]\nname = "splent_feature_media"\n\n'
            '[tool.splent.config_schema]\nA = { type = "int", max = 9 }\n'
            'B = { type = "bool" }\n'
        )
        compat = feature_params.release_compatibility(str(root), "splent_feature_media")
        assert compat.changes == []
        assert compat.allows("v1.0.1")


def test_the_product_code_is_its_package_not_what_the_app_wrote(tmp_path):
    from splent_cli.utils.feature_params import _product_mentions

    package = tmp_path / "src" / "shop"
    (package / "templates").mkdir(parents=True)
    (package / "config.py").write_text('SHOP_TITLE = os.getenv("SHOP_TITLE")\n')
    (package / "templates" / "base.html").write_text("{{ config.SHOP_LOGO }}")
    uploaded = tmp_path / "src" / "instance" / "uploads"
    uploaded.mkdir(parents=True)
    (uploaded / "page.html").write_text("SHOP_FOOTER")

    mentions = _product_mentions(str(tmp_path))

    assert mentions("SHOP_TITLE") and mentions("SHOP_LOGO")
    assert not mentions("SHOP_FOOTER")
