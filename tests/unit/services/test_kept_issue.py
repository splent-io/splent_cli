"""The one issue SPLENT keeps in a repository, on the three hosts."""

import json

import pytest

from splent_cli.services import registry
from splent_cli.utils import forge

MARKER = "<!-- mark -->"


class Host:
    """The issues of a repository, as each host answers them."""

    def __init__(self, f):
        self.f, self.issues, self.sent = f, [], []

    def __call__(self, request, timeout=None):
        url, method = request.full_url, request.get_method()
        self.sent.append((method, url))
        if method == "GET":
            assert "state=open" in url
            return Answer([i for i in self.issues if i["open"]])
        fields = json.loads(request.data)
        if method == "POST":
            number = len(self.issues) + 1
            issue = {"open": True, "iid" if self.f.is_gitlab else "number": number}
            issue["id"] = 900 + number
            issue["web_url" if self.f.is_gitlab else "html_url"] = f"page/{number}"
            self.issues.append(issue)
        else:
            issue = self.issues[int(url.rsplit("/", 1)[1]) - 1]
        if fields.get("state") == "closed" or fields.get("state_event") == "close":
            issue["open"] = False
        issue.update({k: v for k, v in fields.items() if k != "state"})
        return Answer(issue)


class Answer:
    status = 200

    def __init__(self, data):
        self.data = data

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def read(self):
        return json.dumps(self.data).encode()


@pytest.fixture(params=["git.splent.io", "github.com", "gitlab.com"])
def host(request, monkeypatch):
    host = Host(forge.for_host(request.param))
    monkeypatch.setattr("urllib.request.urlopen", host)
    return host


def _keep(host, title):
    return registry.keep_issue(
        "acme", "shop", MARKER, title=title, body="why", token="t", f=host.f
    )


def test_there_is_one_and_it_says_the_last_thing(host):
    host.issues.append({"open": True, "number": 1, "iid": 1, "body": None})
    assert _keep(host, "first") == "page/2"
    assert _keep(host, "second") == "page/2"
    assert [i.get("title") for i in host.issues] == [None, "second"]


def test_it_is_closed_and_the_next_one_is_new(host):
    _keep(host, "first")
    assert registry.close_issue("acme", "shop", MARKER, token="t", f=host.f) is True
    assert registry.close_issue("acme", "shop", MARKER, token="t", f=host.f) is False
    assert _keep(host, "again") == "page/2"
