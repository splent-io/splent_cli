"""The model's parameter nodes are values to set, never features (P7, P8).

CLI 1.40 gave the model nodes without a package that stand for a parameter
or one of its values (splent_cli.utils.uvl_params), and product:validate
selects them from the product's values. product:missing, product:auto-require
and product:configure still read every node as a feature: a constraint that
asked for one offered it as a feature to add (auto-require then stopped on
"UVL metadata missing 'package'"), the configurator asked "Include
captcha_on_signup?" and wrote nothing for the answer, and what a selected
value implies (a home ordered by rating needs rating) went unseen.
"""

import textwrap

import pytest
from click.testing import CliRunner

from splent_cli.commands.product import product_configure as pc
from splent_cli.commands.product.product_auto_require import product_complete
from splent_cli.commands.product.product_missing import product_missing

APP = "test_app"

MODEL = """
features
	app
		mandatory
			auth {org 'splent-io', package 'splent_feature_auth'}
		optional
			signup {org 'splent-io', package 'splent_feature_signup'}
			rating {org 'splent-io', package 'splent_feature_rating'}
			captcha {org 'splent-io', package 'splent_feature_captcha'}
				or
					captcha_on_signup {param 'CAPTCHA_PROTECTED_FORMS', value 'signup'}
					captcha_on_login {param 'CAPTCHA_PROTECTED_FORMS', value 'login'}
			hub {org 'splent-io', package 'splent_feature_hub'}
				mandatory
					hub_home_order {param 'HUB_HOME_ORDER'}
						alternative
							home_newest {value 'newest'}
							home_rated {value 'rated'}
constraints
	captcha_on_signup => signup
	home_rated => rating
	signup => captcha_on_login
"""

SCHEMAS = {
    "captcha": """
[tool.splent.config]
CAPTCHA_PROTECTED_FORMS = ["signup"]

[tool.splent.config_schema]
CAPTCHA_PROTECTED_FORMS = { type = "list", choices = ["signup", "login"], uvl = true }
""",
    "hub": """
[tool.splent.config]
HUB_HOME_ORDER = "newest"

[tool.splent.config_schema]
HUB_HOME_ORDER = { type = "enum", choices = ["newest", "rated"], uvl = true }
""",
}


@pytest.fixture
def ws(tmp_path, monkeypatch):
    pytest.importorskip("flamapy")
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", APP)
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    (tmp_path / ".env").write_text(f"SPLENT_APP={APP}\n")
    for name in ("auth", "signup", "rating", "captcha", "hub"):
        root = tmp_path / f"splent_feature_{name}"
        root.mkdir()
        (root / "pyproject.toml").write_text(
            f'[project]\nname = "splent_feature_{name}"\n' + SCHEMAS.get(name, "")
        )
    return tmp_path


def product(ws, features, config=""):
    root = ws / APP
    (root / "uvl").mkdir(parents=True, exist_ok=True)
    (root / "uvl" / "app.uvl").write_text(textwrap.dedent(MODEL).lstrip())
    listed = ", ".join(f'"splent-io/splent_feature_{f}"' for f in ["auth", *features])
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{APP}"\n\n'
        f"[tool.splent]\nfeatures = [{listed}]\n\n"
        '[tool.splent.uvl]\nfile = "app.uvl"\n\n'
        f"[tool.splent.config]\n{config}"
    )
    return root / "pyproject.toml"


def run(command, *args):
    result = CliRunner(mix_stderr=False).invoke(command, list(args))
    return result, result.output + (result.stderr or "")


class TestMissing:
    def test_what_a_selected_value_implies_is_missing(self, ws):
        product(ws, ["captcha"])

        result, out = run(product_missing, "--fail")

        assert result.exit_code == 2, out
        assert (
            "captcha_on_signup (CAPTCHA_PROTECTED_FORMS = signup) requires signup"
            in out
        )
        assert "Missing features to add: signup" in out

    def test_a_value_a_feature_needs_is_a_value_to_set(self, ws):
        product(ws, ["signup", "captcha"])

        result, out = run(product_missing)

        assert "signup requires captcha_on_login" in out
        assert "Missing features to add" not in out
        assert (
            "Values to set in [tool.splent.config]: "
            "CAPTCHA_PROTECTED_FORMS includes login" in out
        )

    def test_values_that_meet_the_constraints_are_ok(self, ws):
        product(
            ws,
            ["signup", "captcha", "hub"],
            'CAPTCHA_PROTECTED_FORMS = ["signup", "login"]\n',
        )

        result, out = run(product_missing, "--fail")

        assert result.exit_code == 0, out
        assert "home_newest (HUB_HOME_ORDER = newest)" in out


class TestAutoRequire:
    def test_a_value_to_set_is_never_added_as_a_feature(self, ws):
        pyproject = product(
            ws, ["signup", "captcha", "hub"], 'HUB_HOME_ORDER = "rated"\n'
        )
        before = pyproject.read_text()

        result, out = run(product_complete, "--dry-run")

        assert result.exit_code == 0, out
        assert "- splent-io/splent_feature_rating" in out
        assert "captcha_on_login" not in out.split("Will add")[-1]
        assert (
            "values to set in [tool.splent.config]: "
            "CAPTCHA_PROTECTED_FORMS includes login" in out
        )
        assert pyproject.read_text() == before

    def test_only_values_missing_adds_nothing(self, ws):
        product(ws, ["signup", "captcha"])

        result, out = run(product_complete, "--dry-run")

        assert result.exit_code == 0, out
        assert "OK: nothing to add" in out
        assert "CAPTCHA_PROTECTED_FORMS includes login" in out


class TestConfigure:
    @pytest.fixture
    def model(self, ws):
        root = product(ws, [])
        uvl = root.parent / "uvl" / "app.uvl"
        return pc._load_spl_model(str(uvl), "app")

    def test_the_nodes_of_parameters_are_marked(self, model):
        assert model.is_parameter("captcha_on_signup")
        assert model.is_parameter("home_rated")
        assert model.is_parameter("hub_home_order")
        assert not model.is_parameter("captcha")
        tree = model.tree()
        assert tree.attributes["home_rated"] == {"value": "rated"}
        assert tree.parents["home_rated"] == "hub_home_order"

    def test_the_walk_never_offers_one(self, model, monkeypatch):
        asked = []
        monkeypatch.setattr(
            pc.click, "confirm", lambda text, **k: asked.append(text) or True
        )
        monkeypatch.setattr(
            pc.click, "prompt", lambda text, **k: asked.append(text) or 1
        )
        mandatory = model.all_mandatory_recursive()
        selected, excluded = set(), set()

        pc._configure_subtree(model.root_name, selected, excluded, model, mandatory)

        offered = " ".join(asked)
        for node in ("captcha_on_signup", "captcha_on_login", "home_newest"):
            assert node not in offered
        assert "captcha" in offered and "hub" in offered
        # Only the node that holds the order's choices, hub's mandatory child.
        assert {n for n in selected if model.is_parameter(n)} == {"hub_home_order"}

    def test_a_feature_never_selects_a_value(self, model):
        selected, _ = pc.propagate({"signup"}, model, {"app", "auth"})

        assert "captcha_on_login" not in selected

    def test_the_values_select_their_nodes_and_what_those_imply(self, ws, model):
        data = {"tool": {"splent": {"config": {"HUB_HOME_ORDER": "rated"}}}}

        chosen = pc._parameter_selection(
            str(ws), data, model, {"app", "auth", "hub", "captcha"}
        )

        assert chosen == {
            "home_rated": "HUB_HOME_ORDER = rated",
            "captcha_on_signup": "CAPTCHA_PROTECTED_FORMS = signup",
        }
        selected, _ = pc.propagate(
            {"app", "auth", "hub", "captcha", *chosen},
            model,
            model.all_mandatory_recursive(),
        )
        assert {"rating", "signup", "hub_home_order"} <= selected
