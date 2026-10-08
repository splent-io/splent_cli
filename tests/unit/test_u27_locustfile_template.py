"""The locustfile feature:create scaffolds.

It used to request /splent_feature_<x>, a route no scaffolded feature
registers (the blueprint serves /<short name>), and to set min_wait and
max_wait, which Locust 2.x ignores, so every simulated user fired requests
back to back.
"""

import ast
import sys
import types

import pytest

from splent_cli.utils.template_drift import feature_ctx, render_template


@pytest.fixture
def source():
    return render_template(
        "feature/feature_tests_locustfile.py.j2",
        feature_ctx("splent_io", "splent_feature_notes"),
    )


class _Response:
    def __init__(self, status_code):
        self.status_code = status_code
        self.outcome = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def success(self):
        self.outcome = "success"

    def failure(self, message):
        self.outcome = "failure"


class _Client:
    def __init__(self, status_code):
        self.status_code = status_code
        self.requests = []
        self.responses = []

    def get(self, path, **kwargs):
        self.requests.append((path, kwargs))
        response = _Response(self.status_code)
        self.responses.append(response)
        return response


@pytest.fixture
def module(source, monkeypatch):
    """Execute the rendered locustfile against a stand-in locust package."""
    locust = types.ModuleType("locust")

    class TaskSet:
        pass

    class HttpUser:
        pass

    locust.TaskSet = TaskSet
    locust.HttpUser = HttpUser
    locust.task = lambda fn: fn
    locust.between = lambda low, high: ("between", low, high)

    host = types.ModuleType("splent_framework.environment.host")
    host.get_host_for_locust_testing = lambda: "http://localhost:5000"

    monkeypatch.setitem(sys.modules, "locust", locust)
    monkeypatch.setitem(sys.modules, "splent_framework.environment.host", host)
    namespace = {}
    exec(compile(source, "locustfile.py", "exec"), namespace)
    return namespace


def test_template_is_valid_python(source):
    ast.parse(source)


def test_locustfile_targets_scaffolded_route(module):
    behavior = module["SplentFeatureNotesBehavior"]()
    behavior.client = _Client(200)
    behavior.index()

    assert behavior.client.requests[0][0] == "/notes"


@pytest.mark.parametrize("status", [200, 302])
def test_public_and_login_redirect_count_as_success(module, status):
    behavior = module["SplentFeatureNotesBehavior"]()
    behavior.client = _Client(status)
    behavior.index()

    path, kwargs = behavior.client.requests[0]
    assert kwargs.get("allow_redirects") is False
    assert behavior.client.responses[0].outcome == "success"


def test_other_status_is_a_failure(module):
    behavior = module["SplentFeatureNotesBehavior"]()
    behavior.client = _Client(404)
    behavior.index()

    assert behavior.client.responses[0].outcome == "failure"


def test_wait_time_uses_between(source, module):
    assert "wait_time = between(5, 9)" in source
    assert "min_wait" not in source
    assert "max_wait" not in source
    assert module["SplentFeatureNotesUser"].wait_time == ("between", 5, 9)
