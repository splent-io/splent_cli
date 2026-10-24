"""product:validate with parameter nodes in the model (01 §5.2 P7).

A parameter with uvl = true in a feature's [tool.splent.config_schema] is
reflected in the SPL's model by nodes without a package, tagged with the
parameter (param) and the value (value) they stand for. Phase 1 selects
them from the product's values before the solver runs, so a value that
needs another feature makes the selection unsatisfiable without it. Phase 6
says where the model and the schemas disagree.

The selection also stops inferring a parent that has a package: one the
product does not declare used to be added for it, and the solver passed a
product that could not load.
"""

import textwrap
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.product.product_validate import product_validate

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
				optional
					hub_public_api {param 'HUB_PUBLIC_API'}
			identities {org 'splent-io', package 'splent_feature_identities'}
				or
					orcid {org 'splent-io', package 'splent_feature_orcid'}
constraints
	captcha_on_signup => signup
	home_rated => rating
	hub_public_api => signup
	orcid => identities
"""

SCHEMAS = {
    "captcha": """
[tool.splent.config]
CAPTCHA_PROTECTED_FORMS = ["signup"]

[tool.splent.config_schema]
CAPTCHA_PROTECTED_FORMS = { type = "list", choices = ["signup", "login", "contact"], uvl = true }
""",
    "hub": """
[tool.splent.config]
HUB_HOME_ORDER = "newest"
HUB_PUBLIC_API = false

[tool.splent.config_schema]
HUB_HOME_ORDER = { type = "enum", choices = ["newest", "rated"], uvl = true }
HUB_PUBLIC_API = { type = "bool", uvl = true }
""",
}


@pytest.fixture
def ws(tmp_path, monkeypatch):
    pytest.importorskip("flamapy")
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", APP)
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    (tmp_path / ".env").write_text(f"SPLENT_APP={APP}\n")
    for name in ("auth", "signup", "rating", "captcha", "hub", "identities", "orcid"):
        root = tmp_path / f"splent_feature_{name}"
        root.mkdir()
        (root / "pyproject.toml").write_text(
            f'[project]\nname = "splent_feature_{name}"\n' + SCHEMAS.get(name, "")
        )
    return tmp_path


def product(ws, features, config="", model=MODEL):
    root = ws / APP
    (root / "uvl").mkdir(parents=True, exist_ok=True)
    (root / "uvl" / "app.uvl").write_text(textwrap.dedent(model).lstrip())
    listed = ", ".join(f'"splent-io/splent_feature_{f}"' for f in ["auth", *features])
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{APP}"\n\n'
        f"[tool.splent]\nfeatures = [{listed}]\n\n"
        '[tool.splent.uvl]\nfile = "app.uvl"\n\n'
        f"[tool.splent.config]\n{config}"
    )


def validate(*args):
    result = CliRunner(mix_stderr=False).invoke(product_validate, list(args))
    return result, result.output + (result.stderr or "")


def config(*args):
    return validate("--only", "config", "--print-config", *args)


# -- phase 1: the values select their nodes ---------------------------------


def test_the_default_forms_select_their_node(ws):
    product(ws, ["signup", "captcha"])

    result, out = config()

    assert result.exit_code == 0, out
    assert "captcha_on_signup=1" in out
    assert "captcha_on_login=0" in out


def test_a_protected_form_needs_the_feature_that_has_it(ws):
    product(ws, ["captcha"], 'CAPTCHA_PROTECTED_FORMS = ["signup"]\n')

    result, out = config()

    assert result.exit_code == 2, out
    assert "Configuration is NOT satisfiable" in out


def test_a_form_the_line_always_has_needs_nothing_else(ws):
    product(ws, ["captcha"], 'CAPTCHA_PROTECTED_FORMS = ["login"]\n')

    result, out = config()

    assert result.exit_code == 0, out
    assert "captcha_on_login=1" in out
    assert "captcha_on_signup=0" in out


def test_every_form_a_list_holds_selects_its_node(ws):
    product(
        ws, ["signup", "captcha"], 'CAPTCHA_PROTECTED_FORMS = ["login", "signup"]\n'
    )

    result, out = config()

    assert result.exit_code == 0, out
    assert "captcha_on_login=1" in out
    assert "captcha_on_signup=1" in out


def test_a_choice_without_a_node_selects_nothing(ws):
    """contact is among the choices and has no node, so captcha's or group
    gets none of its children: the line has no contact form to protect."""
    product(ws, ["captcha"], 'CAPTCHA_PROTECTED_FORMS = ["contact"]\n')

    result, out = config()

    assert result.exit_code == 2, out


def test_an_enum_selects_its_choice_and_the_node_that_holds_them(ws):
    product(ws, ["rating", "hub"], 'HUB_HOME_ORDER = "rated"\n')

    result, out = config()

    assert result.exit_code == 0, out
    assert "home_rated=1" in out
    assert "home_newest=0" in out
    assert "hub_home_order=1" in out


def test_an_enum_choice_that_needs_another_feature_fails_without_it(ws):
    product(ws, ["hub"], 'HUB_HOME_ORDER = "rated"\n')

    result, out = config()

    assert result.exit_code == 2, out


def test_the_enum_default_is_selected_when_the_product_says_nothing(ws):
    product(ws, ["hub"])

    result, out = config()

    assert result.exit_code == 0, out
    assert "home_newest=1" in out


def test_a_bool_selects_its_node_when_it_is_true(ws):
    product(ws, ["hub"], "HUB_PUBLIC_API = true\n")

    result, out = config()

    assert result.exit_code == 2, out

    product(ws, ["signup", "hub"], "HUB_PUBLIC_API = true\n")

    result, out = config()

    assert result.exit_code == 0, out
    assert "hub_public_api=1" in out


def test_a_bool_that_is_false_selects_nothing(ws):
    product(ws, ["hub"], "HUB_PUBLIC_API = false\n")

    result, out = config()

    assert result.exit_code == 0, out
    assert "hub_public_api=0" in out


def test_a_feature_the_product_does_not_select_selects_none_of_its_nodes(ws):
    product(ws, [], 'CAPTCHA_PROTECTED_FORMS = ["login"]\n')

    result, out = config()

    assert result.exit_code == 0, out
    assert "captcha_on_login=0" in out


def test_a_value_the_schema_refuses_selects_nothing(ws):
    """Phase 6 says what is wrong with it; the solver gets no node for it."""
    product(ws, ["hub"], 'HUB_HOME_ORDER = "oldest"\n')

    result, out = validate("--only", "config")

    assert result.exit_code == 2, out
    assert "Configuration is NOT satisfiable" in out


def test_without_the_selection_the_model_is_unsatisfiable(ws):
    """Why the CLI that reads parameter nodes is released before any model
    that has them: selecting packages alone leaves captcha's or group
    empty."""
    product(ws, ["signup", "captcha"])
    validate_mod = "splent_cli.commands.product.product_validate"

    with patch(f"{validate_mod}._parameter_selection", return_value={}):
        result, out = config()

    assert result.exit_code == 2, out


def test_the_features_option_selects_the_parameters_of_the_features_listed(ws):
    product(ws, ["signup", "captcha"], 'CAPTCHA_PROTECTED_FORMS = ["signup"]\n')

    result, out = config("--features", "auth,captcha")

    assert result.exit_code == 2, out

    result, out = config("--features", "auth,signup,captcha")

    assert result.exit_code == 0, out


# -- phase 1: parents ----------------------------------------------------------


def test_a_parent_with_a_package_is_not_added_for_its_child(ws):
    """orcid without identities used to pass: identities was inferred as
    orcid's parent, and the product could not load."""
    product(ws, ["orcid"])

    result, out = config()

    assert result.exit_code == 2, out
    assert "Configuration is NOT satisfiable" in out


def test_a_parent_the_product_declares_is_selected(ws):
    product(ws, ["identities", "orcid"])

    result, out = config()

    assert result.exit_code == 0, out
    assert "identities=1" in out


# -- phase 6: the model and the schemas ------------------------------------------


def params():
    return validate("--only", "params")


def test_the_nodes_the_values_select_are_said(ws):
    product(ws, ["signup", "captcha"])

    result, out = params()

    assert result.exit_code == 0, out
    assert (
        "The parameters select captcha_on_signup (CAPTCHA_PROTECTED_FORMS = signup) "
        "in the model"
    ) in out


def test_a_list_choice_without_a_node_is_said_not_warned(ws):
    product(ws, ["signup", "captcha"])

    result, out = params()

    assert result.exit_code == 0, out
    assert (
        "The model has no node for contact of CAPTCHA_PROTECTED_FORMS, so a "
        "product naming them is not constrained by it"
    ) in out
    assert "⚠️" not in out


def test_a_uvl_parameter_without_nodes_is_a_warning(ws):
    model = MODEL.replace(
        "\t\t\t\toptional\n\t\t\t\t\thub_public_api {param 'HUB_PUBLIC_API'}\n", ""
    ).replace("\thub_public_api => signup\n", "")
    product(ws, ["hub"], model=model)

    result, out = params()

    assert result.exit_code == 0, out
    assert "HUB_PUBLIC_API (hub) has uvl = true and the model has no node for it" in out


def test_an_enum_choice_without_a_node_is_a_warning(ws):
    model = MODEL.replace("\t\t\t\t\t\t\thome_rated {value 'rated'}\n", "").replace(
        "\thome_rated => rating\n", ""
    )
    product(ws, ["hub"], model=model)

    result, out = params()

    assert result.exit_code == 0, out
    assert (
        "HUB_HOME_ORDER (hub) has uvl = true and the model has no node for rated, "
        "so a product that chooses it selects nothing in its alternative"
    ) in out


def test_a_node_for_a_parameter_the_schema_does_not_declare_is_a_warning(ws):
    model = MODEL.replace(
        "value 'login'}\n",
        "value 'login'}\n\t\t\t\t\tcaptcha_on_reset {param 'CAPTCHA_FORMS', value 'reset'}\n",
    )
    product(ws, ["signup", "captcha"], model=model)

    result, out = params()

    assert result.exit_code == 0, out
    assert (
        "The model's node captcha_on_reset stands for CAPTCHA_FORMS, which captcha "
        "does not declare in [tool.splent.config_schema]"
    ) in out


def test_a_node_for_a_value_the_schema_does_not_accept_is_a_warning(ws):
    model = MODEL.replace("value 'login'}", "value 'logon'}")
    product(ws, ["signup", "captcha"], model=model)

    result, out = params()

    assert (
        "The model's node captcha_on_login stands for CAPTCHA_PROTECTED_FORMS = "
        "logon, which captcha does not accept"
    ) in out


def test_without_a_model_the_comparison_is_said_to_be_skipped(ws):
    product(ws, ["signup", "captcha"])
    (ws / APP / "uvl" / "app.uvl").unlink()

    result, out = params()

    assert result.exit_code == 0, out
    assert (
        "The parameters with uvl = true were not compared with the model, it is "
        "not available"
    ) in out
