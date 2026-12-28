"""What product:ui-audit decides without a browser. What it measures in one is
tests/integration/test_ui_audit_browser.py."""

import time

import pytest
from click.testing import CliRunner

from splent_cli.commands.product import product_ui_audit as command
from splent_cli.services import ui_audit


def _product(tmp_path, table=""):
    (tmp_path / "pyproject.toml").write_text(f'[project]\nname = "p"\n{table}\n')
    return tmp_path


def _page(path, links=(), *, status=200, overflow=0, found=None, type_="text/html"):
    return {
        "title": path,
        "type": type_,
        "path": path,
        "status": status,
        "overflow": overflow,
        "links": [f"http://app{link}" for link in links],
        "found": found or {},
    }


class FakeGrid:
    """The site as a dict of pages. Remembers what happened in the browser."""

    def __init__(self, site, *, logged_in=True):
        self.site = site
        self.logged_in = logged_in
        self.open_sessions = []
        self.visited = []
        self.storage = {}
        self.at = {}
        self.shots = []

    def open(self, width, height):
        session = f"s{len(self.visited)}-{width}-{len(self.open_sessions)}"
        self.open_sessions.append(session)
        return session

    def close(self, session):
        self.open_sessions.remove(session)

    def go(self, session, url):
        self.visited.append(url)
        self.at[session] = url

    def run(self, session, script, *args):
        if script.startswith("return performance.getEntriesByType"):
            return 3
        if script == "return location.pathname":
            return "/home" if self.logged_in else "/login"
        if "localStorage" in script:
            self.storage[args[0]] = args[1]
            return None
        if "HTMLFormElement" in script:
            self.credentials = args
            return None
        if "data-bs-theme" in script:
            return None
        path = self.at[session].removeprefix("http://app")
        page = self.site.get(path)
        if page is None:
            raise OSError(f"no such page {path}")
        return page

    def screenshot(self, session, path):
        self.shots.append(path.name)
        path.write_bytes(b"png")

    def capacity(self, browser="chrome"):
        return getattr(self, "slots", 1)


def _audit(tmp_path, site, config=None, **kwargs):
    grid = FakeGrid(site)
    audit = ui_audit.Audit(
        grid,
        "http://app",
        config or ui_audit.AuditConfig(),
        out=tmp_path / "out",
        **kwargs,
    )
    return audit, grid


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(ui_audit.time, "sleep", lambda _: None)


class TestConfig:
    def test_a_product_without_the_table_has_the_defaults(self, tmp_path):
        product = _product(tmp_path)
        assert not ui_audit.declared(product)
        config = ui_audit.read_config(product)
        assert config.start == ["/"]
        assert config.logins == []

    def test_the_table_is_read(self, tmp_path):
        product = _product(
            tmp_path,
            '[tool.splent.ui_audit]\nstart = ["/a"]\ntheme_key = "t"\nmin_contrast = 3.0',
        )
        assert ui_audit.declared(product)
        config = ui_audit.read_config(product)
        assert (config.start, config.theme_key, config.min_contrast) == (
            ["/a"],
            "t",
            3.0,
        )

    def test_a_key_it_does_not_know_is_refused(self, tmp_path):
        product = _product(tmp_path, '[tool.splent.ui_audit]\nstarts = ["/a"]')
        with pytest.raises(ui_audit.AuditError, match="starts"):
            ui_audit.read_config(product)

    def test_a_login_without_a_password_is_refused(self, tmp_path):
        product = _product(tmp_path, '[tool.splent.ui_audit]\nlogins = ["a@b.c"]')
        with pytest.raises(ui_audit.AuditError, match="email:password"):
            ui_audit.read_config(product)

    def test_a_skip_that_is_not_a_regular_expression_is_refused(self, tmp_path):
        product = _product(tmp_path, '[tool.splent.ui_audit]\nskip = ["("]')
        with pytest.raises(ui_audit.AuditError, match="skip"):
            ui_audit.read_config(product)


class TestWhatToOpen:
    @pytest.mark.parametrize(
        ("url", "route"),
        [
            ("http://app/datasets/12/edit", "/datasets/*/edit"),
            ("http://app/doi/10.5281/zenodo.1/", "/doi/*"),
            ("http://app/team?page=2", "/team"),
        ],
    )
    def test_the_route_of_an_address(self, url, route):
        assert ui_audit.shape(url) == route

    @pytest.mark.parametrize(
        "url",
        [
            "http://app/logout",
            "http://app/lang/es",
            "http://app/datasets/1/download",
            "http://app/account/delete",
            "http://app/file.zip",
            "http://app/static/a.css",
            "http://app/orcid/login",
            "http://app/orcid/authorize?code=x",
            "http://app/some-provider/login?next=/team",
        ],
    )
    def test_never_opened(self, url):
        assert ui_audit.skipped(url)

    @pytest.mark.parametrize(
        "url", ["http://app/team", "http://app/login", "http://app/team/login-help"]
    )
    def test_a_page_is_opened(self, url):
        assert not ui_audit.skipped(url)

    def test_the_product_can_add_to_what_is_not_opened(self):
        assert ui_audit.skipped("http://app/flamapy/check", ["/flamapy"])


class TestPlan:
    def test_light_takes_every_width_and_dark_two(self):
        runs = ui_audit.plan()
        assert [w for w, _, t in runs if t == "light"] == [1440, 1024, 768, 390, 320]
        assert [w for w, _, t in runs if t == "dark"] == [1440, 390]

    def test_a_width_asked_for_goes_to_both_themes(self):
        assert [(w, t) for w, _, t in ui_audit.plan([390])] == [
            (390, "light"),
            (390, "dark"),
        ]

    def test_a_width_it_does_not_know_is_still_measured(self):
        assert [w for w, _, _ in ui_audit.plan([500], ("light",))] == [500]

    def test_one_theme(self):
        assert {t for _, _, t in ui_audit.plan(themes=("dark",))} == {"dark"}


class TestDiscover:
    def test_it_walks_the_links_and_takes_one_page_per_route(self, tmp_path):
        site = {
            "/": _page("/", ["/a", "/items/1", "/items/2", "/logout"]),
            "/a": _page("/a", ["/"]),
            "/items/1": _page("/items/1"),
            "/items/2": _page("/items/2"),
        }
        audit, grid = _audit(tmp_path, site)
        pages = audit.discover("s")
        assert pages == ["http://app/", "http://app/a", "http://app/items/1"]
        assert "http://app/logout" not in grid.visited

    def test_it_stops_at_the_limit(self, tmp_path):
        site = {"/": _page("/", ["/a", "/b"]), "/a": _page("/a"), "/b": _page("/b")}
        audit, _ = _audit(tmp_path, site, max_pages=2)
        assert len(audit.discover("s")) == 2

    def test_what_is_not_html_is_not_a_page(self, tmp_path):
        site = {"/": _page("/", ["/feed"]), "/feed": _page("/feed", type_="text/plain")}
        audit, _ = _audit(tmp_path, site)
        assert audit.discover("s") == ["http://app/"]

    def test_an_address_that_redirects_to_a_page_already_taken_is_left_out(
        self, tmp_path
    ):
        site = {"/": _page("/", ["/old"]), "/old": _page("/")}
        audit, _ = _audit(tmp_path, site)
        assert audit.discover("s") == ["http://app/"]

    def test_a_page_that_cannot_be_opened_does_not_stop_it(self, tmp_path):
        site = {"/": _page("/", ["/gone", "/a"]), "/a": _page("/a")}
        audit, _ = _audit(tmp_path, site)
        assert audit.discover("s") == ["http://app/", "http://app/a"]


class TestMeasure:
    RUNS = [(1440, 900, "light")]

    def test_a_clean_page_finds_nothing_and_keeps_no_screenshot(self, tmp_path):
        audit, grid = _audit(tmp_path, {"/": _page("/")})
        audit.measure_as("public", None, self.RUNS)
        assert ui_audit.summarize(audit.results) == {}
        assert grid.shots == []

    def test_a_problem_keeps_its_screenshot(self, tmp_path):
        found = {"contrast": [{"key": "a #777 on #666", "detail": '"x"'}]}
        audit, grid = _audit(tmp_path, {"/": _page("/", found=found)})
        audit.measure_as("public", None, self.RUNS)
        assert list(ui_audit.summarize(audit.results)) == ["contrast"]
        assert grid.shots == ["public_light_1440_home.png"]

    def test_every_screenshot_when_asked(self, tmp_path):
        audit, grid = _audit(tmp_path, {"/": _page("/")})
        audit.every_screenshot = True
        audit.measure_as("public", None, self.RUNS)
        assert grid.shots == ["public_light_1440_home.png"]

    @pytest.mark.parametrize("status", [404, 500, 502])
    def test_a_page_in_error_is_a_problem(self, tmp_path, status):
        audit, _ = _audit(tmp_path, {"/": _page("/", status=status)})
        audit.measure_as("public", None, self.RUNS)
        assert f"answers {status}" in ui_audit.summarize(audit.results)["broken"]

    @pytest.mark.parametrize("status", [401, 403])
    def test_a_page_this_visitor_may_not_see_is_not(self, tmp_path, status):
        audit, _ = _audit(tmp_path, {"/": _page("/", status=status)})
        audit.measure_as("public", None, self.RUNS)
        assert "broken" not in ui_audit.summarize(audit.results)

    def test_a_page_wider_than_the_screen_is_a_problem(self, tmp_path):
        audit, _ = _audit(tmp_path, {"/": _page("/", overflow=40)})
        audit.measure_as("public", None, self.RUNS)
        assert "overflow" in ui_audit.summarize(audit.results)

    def test_the_browser_is_closed_even_when_the_audit_fails(self, tmp_path):
        audit, grid = _audit(tmp_path, {"/": _page("/")})
        grid.logged_in = False
        with pytest.raises(ui_audit.AuditError, match="a@b.c"):
            audit.measure_as("a", "a@b.c:pw", self.RUNS)
        assert grid.open_sessions == []

    def test_the_theme_goes_where_the_product_keeps_it(self, tmp_path):
        config = ui_audit.AuditConfig(theme_key="hub-theme")
        audit, grid = _audit(tmp_path, {"/": _page("/")}, config)
        audit.measure_as("public", None, [(390, 844, "dark")])
        assert grid.storage == {"hub-theme": "dark"}

    def test_a_page_that_stops_answering_is_reported(self, tmp_path):
        site = {"/": _page("/")}
        audit, grid = _audit(tmp_path, site)
        pages = audit.discover("s")
        del site["/"]
        audit._measure_page("s", "public", "light", 1440, pages[0])
        assert ui_audit.errors_of(audit.results)


class TestWhenTheBrowserFails:
    RUNS = [(1440, 900, "light"), (390, 844, "light")]

    def test_a_lost_view_is_reported_and_the_others_are_measured(self, tmp_path):
        config = ui_audit.AuditConfig(theme_key="k")
        audit, grid = _audit(tmp_path, {"/": _page("/")}, config)
        real = grid.run

        def fail_once_at_390(session, script, *args):
            if "localStorage" in script and "-390-" in session:
                raise ui_audit.GridError("session deleted")
            return real(session, script, *args)

        grid.run = fail_once_at_390
        audit.measure_as("public", None, self.RUNS)

        assert [r["width"] for r in audit.results if "error" not in r] == [1440]
        assert [r["error"] for r in ui_audit.errors_of(audit.results)] == [
            "session deleted"
        ]
        assert grid.open_sessions == []

    def test_a_browser_that_will_not_close_does_not_stop_the_audit(self, tmp_path):
        audit, grid = _audit(tmp_path, {"/": _page("/")})
        real = grid.close

        def close_and_complain(session):
            real(session)
            raise ui_audit.GridError("gone")

        grid.close = close_and_complain
        audit.measure_as("public", None, self.RUNS)

        assert len(audit.results) == 2

    def test_failing_to_discover_is_an_audit_error(self, tmp_path):
        config = ui_audit.AuditConfig(theme_key="k")
        audit, grid = _audit(tmp_path, {"/": _page("/")}, config)

        def fail(session, url):
            raise ui_audit.GridError("no browser")

        grid.go = fail
        with pytest.raises(ui_audit.AuditError, match="no browser"):
            audit.measure_as("public", None, self.RUNS)

    def test_a_refused_connection_is_tried_again(self, monkeypatch):
        grid = ui_audit.Grid("http://grid")
        calls = []

        def call(method, path, body=None, timeout=120):
            calls.append(path)
            if len(calls) < ui_audit.GO_ATTEMPTS:
                raise ui_audit.GridError("net::ERR_CONNECTION_REFUSED")

        monkeypatch.setattr(grid, "_call", call)
        grid.go("s", "http://app/")
        assert len(calls) == ui_audit.GO_ATTEMPTS

    def test_it_gives_up_in_the_end(self, monkeypatch):
        grid = ui_audit.Grid("http://grid")

        def call(method, path, body=None, timeout=120):
            raise ui_audit.GridError("net::ERR_CONNECTION_REFUSED")

        monkeypatch.setattr(grid, "_call", call)
        with pytest.raises(ui_audit.GridError):
            grid.go("s", "http://app/")


class TestSummary:
    def test_a_problem_counts_once_with_every_page_and_view_it_is_on(self):
        item = {"key": "a #777 on #666", "detail": '"x"'}
        results = [
            {
                "who": "p",
                "theme": t,
                "width": w,
                "url": f"u{p}",
                "path": p,
                "found": {"contrast": [item]},
            }
            for t, w, p in [
                ("light", 1440, "/a"),
                ("dark", 390, "/a"),
                ("dark", 390, "/b"),
            ]
        ]
        entry = ui_audit.summarize(results)["contrast"][item["key"]]
        assert entry["paths"] == ["/a", "/b"]
        assert ui_audit.where_label(entry["where"]) == "light 1440 dark 390"

    def test_a_visit_that_failed_is_not_a_finding(self):
        results = [
            {"who": "p", "theme": "light", "width": 1440, "url": "u", "error": "x"}
        ]
        assert ui_audit.summarize(results) == {}
        assert ui_audit.errors_of(results) == results


class TestCommand:
    def _run(self, monkeypatch, tmp_path, *args, grid=None, container=True):
        (tmp_path / "p").mkdir(exist_ok=True)
        _product(tmp_path / "p", '[tool.splent.ui_audit]\nlogins = ["a@b.c:pw"]')
        monkeypatch.setattr(command.context, "require_app", lambda: "p")
        monkeypatch.setattr(command.context, "workspace", lambda: tmp_path)
        monkeypatch.setattr(
            command.web_container, "is_product_container", lambda: container
        )
        monkeypatch.setenv("SELENIUM_GRID_URL", "http://grid")
        monkeypatch.setenv("SELENIUM_TARGET_URL", "http://app")
        if grid is not None:
            grid.ready = lambda: True
            monkeypatch.setattr(command.ui_audit, "Grid", lambda url: grid)
        return CliRunner().invoke(command.product_ui_audit, list(args))

    def test_from_the_cli_it_runs_in_the_web_container(self, monkeypatch, tmp_path):
        calls = []
        monkeypatch.setattr(command.web_container, "running", lambda c: True)
        monkeypatch.setattr(
            command.web_container,
            "delegate",
            lambda p, argv: calls.append((p, argv)) or 3,
        )
        result = self._run(
            monkeypatch, tmp_path, "--width", "390", "--theme", "dark", container=False
        )
        assert calls == [
            ("p", ["product:ui-audit", "--width", "390", "--theme", "dark"])
        ]
        assert result.exit_code == 3

    def test_a_stopped_product_is_said_so(self, monkeypatch, tmp_path):
        monkeypatch.setattr(command.web_container, "running", lambda c: False)
        result = self._run(monkeypatch, tmp_path, container=False)
        assert result.exit_code == 1
        assert "not running" in result.output

    def test_without_a_grid_it_says_where_to_get_one(self, monkeypatch, tmp_path):
        monkeypatch.setattr(ui_audit.Grid, "ready", lambda self: False)
        result = self._run(monkeypatch, tmp_path)
        assert result.exit_code == 1
        assert "product:up" in result.output

    def test_it_uses_every_session_of_the_grid(self, monkeypatch, tmp_path):
        grid = ThreadSafeGrid({"/": _page("/")})
        grid.slots = 5
        seen = {}
        real = ui_audit.Audit.measure_visitors

        def spy(audit, visitors, runs):
            seen["sessions"] = audit.sessions
            seen["visitors"] = [who for who, _ in visitors]
            return real(audit, visitors, runs)

        monkeypatch.setattr(ui_audit.Audit, "measure_visitors", spy)
        result = self._run(monkeypatch, tmp_path, grid=grid)
        assert result.exit_code == 0, result.output
        assert seen == {"sessions": 5, "visitors": ["public", "a"]}
        assert "5 browser session(s) at once" in result.output

    def test_fewer_sessions_when_asked_never_more(self, monkeypatch, tmp_path):
        for asked, used in (("2", 2), ("9", 5)):
            grid = ThreadSafeGrid({"/": _page("/")})
            grid.slots = 5
            result = self._run(monkeypatch, tmp_path, "--sessions", asked, grid=grid)
            assert f"{used} browser session(s) at once" in result.output

    def test_nothing_wrong_passes(self, monkeypatch, tmp_path):
        grid = FakeGrid({"/": _page("/")})
        result = self._run(monkeypatch, tmp_path, "--width", "390", grid=grid)
        assert result.exit_code == 0, result.output
        assert "Nothing wrong" in result.output

    def test_a_problem_fails(self, monkeypatch, tmp_path):
        found = {"clipped": [{"key": "div.a", "detail": "9px cut"}]}
        grid = FakeGrid({"/": _page("/", found=found)})
        result = self._run(monkeypatch, tmp_path, "--width", "390", grid=grid)
        assert result.exit_code == 1
        assert "div.a" in result.output

    def test_it_logs_in_on_the_development_app(self, monkeypatch, tmp_path):
        grid = FakeGrid({"/": _page("/")})
        self._run(monkeypatch, tmp_path, "--width", "390", grid=grid)
        assert grid.credentials == ("a@b.c", "pw")

    def test_it_never_logs_in_somewhere_else(self, monkeypatch, tmp_path):
        grid = FakeGrid({})
        grid.go = lambda session, url: grid.at.__setitem__(session, url)
        grid.run = lambda session, script, *args: (
            pytest.fail("logged in") if "HTMLFormElement" in script else _page("/")
        )
        result = self._run(
            monkeypatch,
            tmp_path,
            "--url",
            "https://prod.example",
            "--width",
            "390",
            grid=grid,
        )
        assert result.exit_code == 0, result.output

    def test_public_only_skips_the_logins(self, monkeypatch, tmp_path):
        grid = FakeGrid({"/": _page("/")})
        self._run(monkeypatch, tmp_path, "--public-only", "--width", "390", grid=grid)
        assert not hasattr(grid, "credentials")


class TestIfUp:
    """product:test passes --if-up: its own tests need neither a grid nor the app."""

    def test_no_grid_is_said_and_passes(self, monkeypatch, tmp_path):
        monkeypatch.setattr(ui_audit.Grid, "ready", lambda self: False)
        result = TestCommand()._run(monkeypatch, tmp_path, "--if-up")
        assert result.exit_code == 0
        assert "did not run" in result.output

    def test_a_stopped_product_is_said_and_passes(self, monkeypatch, tmp_path):
        monkeypatch.setattr(command.web_container, "running", lambda c: False)
        result = TestCommand()._run(monkeypatch, tmp_path, "--if-up", container=False)
        assert result.exit_code == 0
        assert "did not run" in result.output

    def test_an_app_that_is_down_is_said_and_passes(self, monkeypatch, tmp_path):
        result = TestCommand()._run(
            monkeypatch, tmp_path, "--if-up", "--width", "390", grid=FakeGrid({})
        )
        assert result.exit_code == 0, result.output
        assert "Nothing answers" in result.output

    def test_without_it_an_app_that_is_down_fails(self, monkeypatch, tmp_path):
        result = TestCommand()._run(
            monkeypatch, tmp_path, "--width", "390", grid=FakeGrid({})
        )
        assert result.exit_code == 1
        assert "Nothing answers" in result.output

    def test_a_problem_still_fails(self, monkeypatch, tmp_path):
        found = {"clipped": [{"key": "div.a", "detail": "9px cut"}]}
        grid = FakeGrid({"/": _page("/", found=found)})
        result = TestCommand()._run(
            monkeypatch, tmp_path, "--if-up", "--width", "390", grid=grid
        )
        assert result.exit_code == 1


# ── Several browsers at once ─────────────────────────────────────────


class ThreadSafeGrid(FakeGrid):
    """FakeGrid for several sessions at once: unique ids, and it counts the
    sessions open together."""

    def __init__(self, site, **kwargs):
        import itertools
        import threading

        super().__init__(site, **kwargs)
        self._ids = itertools.count()
        self._lock = threading.Lock()
        self.most_at_once = 0
        self.together = threading.Event()  # set once two sessions are open
        self.together.set()

    def open(self, width, height):
        with self._lock:
            session = f"t{next(self._ids)}-{width}"
            self.open_sessions.append(session)
            self.most_at_once = max(self.most_at_once, len(self.open_sessions))
            if self.most_at_once > 1:
                self.together.set()
        return session

    def close(self, session):
        with self._lock:
            self.open_sessions.remove(session)

    def go(self, session, url):
        import time as real_time

        with self._lock:
            self.visited.append(url)
            self.at[session] = url
        real_time.sleep(0.002)
        self.together.wait(10)  # for the second session, however slow the machine


SITE = {
    "/": _page("/", ["/a", "/b"]),
    "/a": _page("/a", found={"contrast": [{"key": "p.dim", "detail": ""}]}),
    "/b": _page("/b"),
}
VISITORS = [("public", None), ("ana", "ana@x.org:pw"), ("admin", "admin@x.org:pw")]


def _run(tmp_path, grid, sessions, runs=None):
    audit = ui_audit.Audit(
        grid, "http://app", ui_audit.AuditConfig(), out=tmp_path / str(sessions)
    )
    audit.sessions = sessions
    audit.measure_visitors(VISITORS, runs or ui_audit.plan())
    return audit


def _key(record):
    return (record["who"], record["theme"], record["width"], record.get("path"))


def test_several_sessions_give_the_report_one_session_gives(tmp_path):
    one = _run(tmp_path, ThreadSafeGrid(SITE), 1)
    grid = ThreadSafeGrid(SITE)
    grid.together.clear()
    many = _run(tmp_path, grid, 6)

    assert [_key(r) for r in many.results] == [_key(r) for r in one.results]
    assert ui_audit.summarize(many.results) == ui_audit.summarize(one.results)
    assert grid.most_at_once > 1
    assert grid.open_sessions == []


def test_the_report_keeps_visitor_then_view_order(tmp_path):
    audit = _run(tmp_path, ThreadSafeGrid(SITE), 6)
    runs = ui_audit.plan()

    seen = []
    for record in audit.results:
        step = (record["who"], record["theme"], record["width"])
        if not seen or seen[-1] != step:
            seen.append(step)
    expected = [(who, theme, width) for who, _ in VISITORS for width, _, theme in runs]
    assert seen == expected


def test_the_view_discovery_ran_in_is_not_measured_again(tmp_path):
    grid = ThreadSafeGrid(SITE)
    runs = [(1440, 900, "light"), (390, 844, "light")]
    audit = ui_audit.Audit(
        grid, "http://app", ui_audit.AuditConfig(), out=tmp_path / "o"
    )
    audit.measure_as("public", None, runs)

    page_visits = [u for u in grid.visited if u != "http://app/login"]
    # three pages discovered (and measured at 1440), then measured at 390
    assert len(page_visits) == 3 + 3
    assert sorted({r["width"] for r in audit.results}) == [390, 1440]
    assert len(audit.results) == 6


def test_a_first_view_in_dark_is_measured_after_discovery(tmp_path):
    grid = ThreadSafeGrid(SITE)
    audit = ui_audit.Audit(
        grid, "http://app", ui_audit.AuditConfig(), out=tmp_path / "o"
    )
    audit.measure_as("public", None, [(390, 844, "dark")])

    assert [r["theme"] for r in audit.results] == ["dark"] * 3


def test_a_visitor_that_cannot_log_in_stops_the_audit(tmp_path):
    grid = ThreadSafeGrid(SITE, logged_in=False)

    with pytest.raises(ui_audit.AuditError, match="ana@x.org"):
        _run(tmp_path, grid, 4)
    assert grid.open_sessions == []


def test_the_grid_says_how_many_chrome_sessions_it_has(monkeypatch):
    grid = ui_audit.Grid("http://grid")
    status = {
        "ready": True,
        "nodes": [
            {"slots": [{"stereotype": {"browserName": "chrome"}}] * 4},
            {"slots": [{"stereotype": {"browserName": "firefox"}}]},
        ],
    }
    monkeypatch.setattr(grid, "_call", lambda *a, **k: status)

    assert grid.capacity() == 4
    assert grid.capacity("firefox") == 1


def test_a_grid_that_will_not_say_counts_as_one(monkeypatch):
    grid = ui_audit.Grid("http://grid")

    def fail(*a, **k):
        raise ui_audit.GridError("down")

    monkeypatch.setattr(grid, "_call", fail)
    assert grid.capacity() == 1


@pytest.mark.parametrize(
    ("cpus", "available", "sessions"),
    [(14, 32 << 30, 7), (2, 32 << 30, 1), (64, 32 << 30, 8), (16, 1 << 30, 2)],
)
def test_sessions_follow_the_cpus_and_the_available_memory(
    monkeypatch, cpus, available, sessions
):
    monkeypatch.setattr(ui_audit.os, "cpu_count", lambda: cpus)
    monkeypatch.setattr(ui_audit, "_available_memory", lambda: available)
    assert ui_audit.default_sessions() == sessions


def test_available_memory_counts_what_the_kernel_gives_back(monkeypatch, tmp_path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 100 kB\nMemFree: 10 kB\nMemAvailable: 60 kB\n")
    real_open = open
    monkeypatch.setattr(
        "builtins.open",
        lambda path, *a, **k: real_open(
            meminfo if path == "/proc/meminfo" else path, *a, **k
        ),
    )
    assert ui_audit._available_memory() == 60 * 1024


def test_the_command_uses_the_sessions_of_the_grid_or_fewer():
    args = command._delegated_args(
        None, (), (), ("light", "dark"), False, False, 70, False, 3
    )
    assert args[-2:] == ["--sessions", "3"]
    assert "--sessions" not in command._delegated_args(
        None, (), (), ("light", "dark"), False, False, 70, False
    )


# ── Stopping: the first error, and Ctrl-C ────────────────────────────


class GatedGrid(ThreadSafeGrid):
    """Admin's discovery waits until ana's login has failed; only ana fails."""

    def __init__(self, site):
        import threading

        super().__init__(site)
        self.ana_failed = threading.Event()
        self.who = {}
        self.opened_after_failure = 0

    def open(self, width, height):
        if self.ana_failed.is_set():
            self.opened_after_failure += 1
        return super().open(width, height)

    def close(self, session):
        super().close(session)
        # ana's discovery ends with its failure, right after this
        if self.who.get(session, "").startswith("ana"):
            self.ana_failed.set()

    def run(self, session, script, *args):
        import threading

        if "HTMLFormElement" in script:
            self.who[session] = args[0]
            if args[0].startswith("admin"):
                self.ana_failed.wait(5)
                threading.Event().wait(0.05)  # for ana's failure to be raised
            return None
        if script == "return location.pathname":
            if self.who.get(session, "").startswith("ana"):
                return "/login"
            return "/home"
        return super().run(session, script, *args)


@pytest.mark.parametrize("sessions", [1, 3])
def test_after_a_failure_nothing_more_is_measured(tmp_path, sessions):
    grid = GatedGrid(SITE)

    with pytest.raises(ui_audit.AuditError, match="ana@x.org"):
        _run(tmp_path, grid, sessions)

    # No view of admin is ever started: its discovery, when it was already
    # running, ends without queueing any.
    admin = [s for s, who in grid.who.items() if who.startswith("admin")]
    assert len(admin) <= 1
    if sessions == 1:
        # One worker: it is the one that failed, and it starts nothing more,
        # neither admin's discovery nor the public views queued before.
        assert grid.opened_after_failure == 0
    assert grid.open_sessions == []


def test_ctrl_c_stops_the_audit_without_starting_more_views(tmp_path, monkeypatch):
    import threading
    import types

    # The audit's own stop flag, set the moment it halts.
    flags = []

    class RecordedEvent(threading.Event):
        def __init__(self):
            super().__init__()
            flags.append(self)

    monkeypatch.setattr(
        ui_audit,
        "threading",
        types.SimpleNamespace(Event=RecordedEvent, Lock=threading.Lock),
    )

    def halted():
        return any(flag.is_set() for flag in flags)

    taken = threading.Semaphore(0)

    class Counting(ThreadSafeGrid):
        opens = 0
        opened_after = 0

        def open(self, width, height):
            with self._lock:
                Counting.opens += 1
                discovery = Counting.opens == 1
            if halted():
                Counting.opened_after += 1
            elif not discovery:
                # A view holds its session until the audit halts, so Ctrl-C
                # always comes with views still queued, however fast the
                # machine runs the others.
                taken.release()
                deadline = time.monotonic() + 10
                while not halted() and time.monotonic() < deadline:
                    time.sleep(0.005)
            return super().open(width, height)

    grid = Counting(SITE)
    audit = ui_audit.Audit(
        grid, "http://app", ui_audit.AuditConfig(), out=tmp_path / "o"
    )
    audit.sessions = 2

    def interrupted_wait(*args, **kwargs):
        # Ctrl-C once every session has taken a view.
        for _ in range(audit.sessions):
            assert taken.acquire(timeout=10), "the views never started"
        raise KeyboardInterrupt

    monkeypatch.setattr(ui_audit.concurrent.futures, "wait", interrupted_wait)

    with pytest.raises(KeyboardInterrupt):
        audit.measure_visitors([("public", None)], ui_audit.plan())

    # The views the sessions held end their page; none of the queued ones
    # opens a browser once the audit has halted, and every browser is closed.
    assert Counting.opens == 1 + audit.sessions
    assert Counting.opened_after == 0
    assert grid.open_sessions == []


def test_a_login_that_fails_in_a_view_stops_the_audit(tmp_path):
    class FailsLater(ThreadSafeGrid):
        def __init__(self, site):
            super().__init__(site)
            self.logins = 0

        def run(self, session, script, *args):
            if script == "return location.pathname":
                with self._lock:
                    self.logins += 1
                    first = self.logins == 1
                return "/home" if first else "/login"
            return super().run(session, script, *args)

    grid = FailsLater(SITE)
    audit = ui_audit.Audit(
        grid, "http://app", ui_audit.AuditConfig(), out=tmp_path / "o"
    )
    audit.sessions = 2

    with pytest.raises(ui_audit.AuditError, match="ana@x.org"):
        audit.measure_visitors([("ana", "ana@x.org:pw")], ui_audit.plan())
    assert grid.open_sessions == []


class TestAPageThatFailsToLoad:
    """A browser that times out once says nothing about the page."""

    def test_a_visit_that_fails_once_is_made_again(self, tmp_path):
        site = {"/g": _page("/g")}
        audit, grid = _audit(tmp_path, site)
        real = grid.run
        failures = []

        def time_out_once(session, script, *args):
            if script.startswith("return performance") and not failures:
                failures.append(1)
                raise ui_audit.GridError("Timeout when executing request")
            return real(session, script, *args)

        grid.run = time_out_once
        audit._measure_page("s", "public", "light", 320, "http://app/g")

        assert ui_audit.errors_of(audit.results) == []
        assert [r["path"] for r in audit.results] == ["/g"]
        assert grid.visited.count("http://app/g") == 2

    def test_a_page_that_fails_every_visit_is_reported(self, tmp_path):
        audit, grid = _audit(tmp_path, {})

        audit._measure_page("s", "public", "light", 320, "http://app/gone")

        assert [r["url"] for r in ui_audit.errors_of(audit.results)] == [
            "http://app/gone"
        ]
        assert grid.visited.count("http://app/gone") == ui_audit.Audit.VISITS
