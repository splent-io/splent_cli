"""GitLab says the same things as the others with other words.

Nothing could be released there: the permissions of the owner were read as
"cannot push", and the account had no name.
"""

import io
import json

import pytest

from splent_cli.services import registry, remote
from splent_cli.utils import forge

GITLAB = forge.make("gitlab.lab.example")
PROJECT = {
    "name": "Shop, the site",
    "path": "shop",
    "path_with_namespace": "my-team/web/shop",
    "namespace": {"full_path": "my-team/web"},
    "visibility": "internal",
    "web_url": "https://gitlab.lab.example/my-team/web/shop",
}


@pytest.mark.parametrize(
    ("project", "group", "push"),
    [
        (None, 50, True),
        (30, None, True),
        (20, 40, True),
        (20, None, False),
        (None, None, False),
    ],
)
def test_who_can_push(project, group, push):
    level = lambda n: {"access_level": n} if n else None  # noqa: E731
    item = {
        **PROJECT,
        "permissions": {"project_access": level(project), "group_access": level(group)},
    }

    assert GITLAB.normalize_repo(item)["permissions"]["push"] is push


def test_nothing_is_said_of_a_token_it_did_not_ask_about():
    assert "permissions" not in GITLAB.normalize_repo(PROJECT)


def test_the_repository():
    said = GITLAB.normalize_repo(PROJECT)

    assert said["name"] == "shop"
    assert said["private"] is True
    assert said["owner"]["login"] == "my-team/web"


def test_a_fork_says_whose():
    item = {**PROJECT, "forked_from_project": {"path_with_namespace": "lab/web/shop"}}

    assert GITLAB.normalize_repo(item)["parent"] == {"full_name": "lab/web/shop"}


def test_the_account_has_its_name(monkeypatch):
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda *a, **k: io.BytesIO(json.dumps({"username": "alice"}).encode()),
    )

    assert registry.github_user("tok", f=GITLAB)["login"] == "alice"


def test_can_push_reads_it(monkeypatch):
    monkeypatch.setenv("SPLENT_TOKEN_gitlab_lab_example", "tok")
    answer = {
        **PROJECT,
        "permissions": {"project_access": None, "group_access": {"access_level": 50}},
    }
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda *a, **k: io.BytesIO(json.dumps(answer).encode()),
    )

    assert remote.at("gitlab.lab.example", "my-team", "shop").can_push() is True


def test_the_tags_of_the_original_are_asked_of_its_host(monkeypatch):
    # The original may have a namesake on the default host.
    asked = []

    def answer(req, *args, **kwargs):
        asked.append(req.full_url)
        found = {**PROJECT, "forked_from_project": {"path_with_namespace": "lab/shop"}}
        if "/tags/" in req.full_url:
            found = {"name": "v1.0.0"}
        return io.BytesIO(json.dumps(found).encode())

    monkeypatch.setattr("urllib.request.urlopen", answer)
    fork = remote.at("gitlab.lab.example", "my-team", "shop")

    assert fork.forked_from().has_tag("v1.0.0") is True
    assert all(url.startswith("https://gitlab.lab.example/") for url in asked)
