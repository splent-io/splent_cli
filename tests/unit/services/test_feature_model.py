"""The model a feature publishes has to stand by itself."""

import pytest

pytest.importorskip("flamapy.core")

from splent_cli.services.feature_model import problems  # noqa: E402

PROJECT = """[project]
name = "splent_feature_proxy"
[tool.splent.config_schema]
PROXY_BODY = { type = "size", uvl = true }
PROXY_TIMES = { type = "int" }
"""
MODEL = """features
	proxy {org 'o', package 'splent_feature_proxy'}
		mandatory
			Integer proxy_body_mb {param 'PROXY_BODY'}
"""


@pytest.fixture
def check(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    (tmp_path / "pyproject.toml").write_text(PROJECT)

    def run(model):
        if model is not None:
            (tmp_path / "feature.uvl").write_text(model)
        return " ".join(problems(tmp_path, "splent_feature_proxy"))

    return run


def test_a_model_that_stands_by_itself(check):
    assert check(MODEL) == ""


def test_a_feature_may_publish_none(check):
    assert check(None) == ""


@pytest.mark.parametrize(
    "old, new, said",
    [
        (
            "features\n",
            "imports\n\tmodels.media as media\nfeatures\n",
            "names no other",
        ),
        ("\tproxy {", "\tserver {", "has to start at proxy"),
        ("'splent_feature_proxy'", "'splent_feature_x'", "the package"),
        ("proxy_body_mb", "body_mb", "body_mb has to start with proxy_"),
        ("Integer proxy", "proxy", "is not an Integer"),
        ("PROXY_BODY", "PROXY_TIMES", "without uvl = true"),
        ("PROXY_BODY", "PROXY_OTHER", "does not declare"),
        ("mandatory", "whatever {", "could not be read"),
    ],
)
def test_what_a_line_could_not_take(check, old, new, said):
    assert said in check(MODEL.replace(old, new))
