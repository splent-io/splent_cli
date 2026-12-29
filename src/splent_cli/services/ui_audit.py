"""Auditing a running product's pages in a real browser.

Tests check what a feature does. None of them looks at the page: a table one
pixel too wide for a phone, a column squeezed to one word per line or grey text
on a dark card all pass every test. This crawls the product from its first page
through the Selenium grid its stack already runs and measures, in Chrome, at
every width and in both themes, what leaves the viewport, what is cut off or
covered, what is unreadable and which pictures are lost. What it measures is
templates/ui_audit/measure.js, which runs in the page.

It talks to the grid over WebDriver's plain HTTP, because the only place the
grid can be reached from is the product's web container, and that image does
not carry the selenium package.

It uses every Chrome session the grid offers (Grid.capacity). Each visitor
discovers its pages at the same time as the others, and as soon as it has,
its views (a width and a theme each) go to whichever session is free. The
discovery measures every page already, in the first view, so that view is
kept and not measured again. The report keeps the order of a run one view
after another, whatever order the sessions finish in.
"""

import base64
import concurrent.futures
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from splent_cli.utils import project_toml

CONFIG_TABLE = "ui_audit"
LOGIN_PATH = "/login"
WIDTHS = ((1440, 900), (1024, 768), (768, 1024), (390, 844), (320, 640))
# Layout does not depend on the theme, so dark only needs a wide page and a phone.
DARK_WIDTHS = (1440, 390)
PHONE_BELOW = 1024
MIN_CONTRAST = 4.5  # WCAG AA for normal text
MIN_IMAGE_CONTRAST = 1.6
MAX_PAGES = 70
# Pages of one shape (one route) look alike: one speaks for the rest.
PER_SHAPE = 1
# Never opened: what a GET changes, downloads, and what is not a page.
# "/<provider>/login" and "/<provider>/authorize" hand the browser to an
# identity provider, whatever its name. The product's own "/login" is a page.
SKIP = re.compile(
    r"/(files|static|api|hubfiles|media/file|lang|logout|flasgger_static|splent/ui)(/|$)"
    r"|/download|/delete|/withdraw"
    r"|^/[\w-]+/(login|authorize)(/|$|\?)"
    r"|\.(zip|csv|json|xml|uvl|png|svg|pdf|jpg|jpeg|gif|webp)($|\?)"
)
USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120 Mobile Safari/537.36"
)
MEASURE = Path(__file__).parent.parent / "templates" / "ui_audit" / "measure.js"
# After the page loads, for what its scripts fetch and draw: until it stops
# fetching, within this many looks.
SETTLE_SECONDS = 0.4
SETTLE_LOOKS = 8
# Browser sessions an audit asks the grid for, at most, and the memory one
# headless Chrome with one page open takes.
MAX_SESSIONS = 8
SESSION_MEMORY = 512 * 1024 * 1024
# The variable the product's development compose gives its Chrome node's
# SE_NODE_MAX_SESSIONS from (product:env writes it).
SESSIONS_VARIABLE = "SPLENT_BROWSER_SESSIONS"
# A development server restarts when its code changes, so a refused connection
# is worth another try.
GO_ATTEMPTS = 3
GO_RETRY_SECONDS = 4

KINDS = {
    "broken": "Pages that answer with an error",
    "overflow": "Pages wider than the screen",
    "beyond": "Leaves the screen",
    "clipped": "Cut off by its container",
    "spill": "Overflows the box that holds it",
    "crushed": "Squeezed to one word per line",
    "covered": "A control under something else",
    "contrast": "Text too faint to read",
    "unthemed": "A light box on a dark page",
    "image": "Pictures that fail or fade away",
}


class AuditError(Exception):
    """The audit could not run, which says nothing about the pages."""


class GridError(OSError):
    """What the browser answered when it could not do what it was asked."""


class NothingAnswers(AuditError):
    """The app is not up, or not at that address."""


@dataclass
class AuditConfig:
    """``[tool.splent.ui_audit]`` of the product's pyproject.toml."""

    start: list[str] = field(default_factory=lambda: ["/"])
    # "email:password" of accounts its seeders create, to see the pages behind
    # a login. Only ever used on the product's own development app.
    logins: list[str] = field(default_factory=list)
    # The localStorage key the product keeps its theme under. Without it the
    # dark theme is data-bs-theme set on a page already drawn.
    theme_key: str | None = None
    # CSS selectors nobody needs to measure.
    ignore: list[str] = field(default_factory=list)
    # Regular expressions of more addresses not to open.
    skip: list[str] = field(default_factory=list)
    min_contrast: float = MIN_CONTRAST


def declared(product_path) -> bool:
    """Whether the product's pyproject.toml has a ``[tool.splent.ui_audit]``."""
    return CONFIG_TABLE in _splent_table(product_path)


def _splent_table(product_path) -> dict:
    try:
        with open(Path(product_path) / "pyproject.toml", "rb") as f:
            return project_toml.load(f).get("tool", {}).get("splent", {})
    except FileNotFoundError:
        return {}


def read_config(product_path) -> AuditConfig:
    """The product's audit settings. Raises AuditError for what makes no sense,
    so a typo is not a page quietly left out."""
    table = _splent_table(product_path).get(CONFIG_TABLE, {})
    known = AuditConfig.__dataclass_fields__
    unknown = sorted(set(table) - set(known))
    if unknown:
        raise AuditError(
            f"[tool.splent.{CONFIG_TABLE}] has {', '.join(unknown)}, which it does "
            f"not know. It knows {', '.join(known)}."
        )
    config = AuditConfig(**table)
    for login in config.logins:
        if ":" not in login:
            raise AuditError(
                f'[tool.splent.{CONFIG_TABLE}] logins names "{login}", which is not '
                '"email:password"'
            )
    for pattern in config.skip:
        try:
            re.compile(pattern)
        except re.error as error:
            raise AuditError(
                f'[tool.splent.{CONFIG_TABLE}] skip has "{pattern}": {error}'
            ) from error
    return config


def shape(url: str) -> str:
    """The route behind URL: pages that share one look alike."""
    path = urllib.parse.urlsplit(url).path
    path = re.sub(r"/doi/.*", "/doi/*", path)
    return re.sub(r"/\d+", "/*", path)


def skipped(url: str, extra=()) -> bool:
    """Whether URL is one the audit never opens."""
    parts = urllib.parse.urlsplit(url)
    address = parts.path + (f"?{parts.query}" if parts.query else "")
    return bool(SKIP.search(address)) or any(re.search(p, address) for p in extra)


def plan(widths=None, themes=("light", "dark")) -> list[tuple[int, int, str]]:
    """Every (width, height, theme) to measure.

    With WIDTHS asked for by the caller both themes use those. By default
    light takes them all and dark the ones DARK_WIDTHS names.
    """
    chosen = [w for w in WIDTHS if not widths or w[0] in widths]
    chosen += [(w, 900) for w in widths or () if w not in {c[0] for c in chosen}]
    runs = []
    for theme in themes:
        for width, height in chosen:
            if theme == "dark" and not widths and width not in DARK_WIDTHS:
                continue
            runs.append((width, height, theme))
    return runs


def default_sessions() -> int:
    """How many browser sessions this machine runs at once without strain.

    One per two CPUs, as many as the free memory holds, never more than
    MAX_SESSIONS. A session mostly waits for pages, so two share a CPU.
    """
    cpus = os.cpu_count() or 2
    by_cpu = cpus // 2
    available = _available_memory()
    by_memory = available // SESSION_MEMORY if available else MAX_SESSIONS
    return max(1, min(MAX_SESSIONS, by_cpu, by_memory))


def _available_memory() -> int | None:
    """The memory programs can still take: MemAvailable, which counts the
    page cache the kernel gives back, unlike the free memory alone."""
    try:
        with open("/proc/meminfo", encoding="ascii") as meminfo:
            for line in meminfo:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    try:
        return os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    except (ValueError, OSError, AttributeError):
        return None


def _webdriver_message(error: urllib.error.HTTPError) -> str:
    """The first line of what WebDriver says went wrong, in place of "HTTP 500"."""
    try:
        message = json.loads(error.read())["value"]["message"]
    except (ValueError, KeyError, TypeError, OSError):
        return str(error)
    return message.splitlines()[0][:160]


class Grid:
    """One browser at a time on the Selenium grid, over WebDriver's HTTP."""

    def __init__(self, url: str):
        self.url = url.rstrip("/")

    def _call(self, method, path, body=None, timeout=120):
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(
            self.url + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read() or b"{}").get("value")
        except urllib.error.HTTPError as error:
            raise GridError(_webdriver_message(error)) from error

    def ready(self) -> bool:
        try:
            return bool(self._call("GET", "/status", timeout=10).get("ready"))
        except (OSError, ValueError, AttributeError):
            return False

    def capacity(self, browser: str = "chrome") -> int:
        """How many sessions of *browser* the grid runs at once. 1 when unsure."""
        try:
            status = self._call("GET", "/status", timeout=10) or {}
        except (OSError, ValueError):
            return 1
        slots = 0
        for node in status.get("nodes") or []:
            for slot in node.get("slots") or []:
                stereotype = (slot or {}).get("stereotype") or {}
                if stereotype.get("browserName") == browser:
                    slots += 1
        return max(1, slots)

    def open(self, width: int, height: int) -> str:
        args = [
            "--headless=new",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--hide-scrollbars",
            f"--window-size={width},{height}",
        ]
        chrome = {"args": args}
        if width < PHONE_BELOW:
            chrome["mobileEmulation"] = {
                "deviceMetrics": {
                    "width": width,
                    "height": height,
                    "pixelRatio": 1,
                    "touch": True,
                    "mobile": True,
                },
                "userAgent": USER_AGENT,
            }
        capabilities = {"browserName": "chrome", "goog:chromeOptions": chrome}
        session = self._call(
            "POST", "/session", {"capabilities": {"alwaysMatch": capabilities}}, 180
        )["sessionId"]
        self._call(
            "POST",
            f"/session/{session}/timeouts",
            {"pageLoad": 60000, "script": 30000},
        )
        return session

    def close(self, session: str) -> None:
        self._call("DELETE", f"/session/{session}", timeout=60)

    def go(self, session: str, url: str) -> None:
        for attempt in range(GO_ATTEMPTS):
            try:
                self._call("POST", f"/session/{session}/url", {"url": url}, 90)
                return
            except OSError:
                if attempt == GO_ATTEMPTS - 1:
                    raise
                time.sleep(GO_RETRY_SECONDS)

    def run(self, session: str, script: str, *args):
        return self._call(
            "POST",
            f"/session/{session}/execute/sync",
            {"script": script, "args": list(args)},
            60,
        )

    def screenshot(self, session: str, path: Path) -> None:
        png = self._call("GET", f"/session/{session}/screenshot", timeout=60)
        path.write_bytes(base64.b64decode(png))


class Audit:
    """One audit of one site, as one visitor after another."""

    def __init__(self, grid, base, config, *, out, max_pages=MAX_PAGES, log=None):
        self.grid = grid
        self.base = base.rstrip("/")
        self.config = config
        self.out = Path(out)
        self.max_pages = max_pages
        self.log = log or (lambda _: None)
        self.measure = MEASURE.read_text()
        self.results: list[dict] = []
        self.every_screenshot = False
        #: Browser sessions used at once (product:ui-audit sets it from the grid).
        self.sessions = 1

    def _options(self, theme: str) -> dict:
        return {
            "dark": theme == "dark",
            "ignore": self.config.ignore,
            "minContrast": self.config.min_contrast,
            "minImageContrast": MIN_IMAGE_CONTRAST,
        }

    def _log_in(self, session: str, login: str) -> None:
        email, password = login.split(":", 1)
        self.grid.go(session, self.base + LOGIN_PATH)
        self.grid.run(
            session,
            # The form's own submit: a field named "submit" hides form.submit.
            """const box = document.querySelector('form input[type=password]');
            const form = box.form;
            form.querySelector('input[type=email], input[name=email], input[type=text]').value = arguments[0];
            box.value = arguments[1];
            HTMLFormElement.prototype.submit.call(form);""",
            email,
            password,
        )
        time.sleep(2)
        at = self.grid.run(session, "return location.pathname")
        if at.rstrip("/") == LOGIN_PATH:
            raise AuditError(f"Could not log in as {email}. Is the database seeded?")

    def _use_theme(self, session: str, theme: str) -> None:
        if not self.config.theme_key:
            return
        self.grid.go(session, self.base + self.config.start[0])
        self.grid.run(
            session,
            "localStorage.setItem(arguments[0], arguments[1])",
            self.config.theme_key,
            theme,
        )

    def _settle(self, session: str) -> None:
        fetched = -1
        for _ in range(SETTLE_LOOKS):
            time.sleep(SETTLE_SECONDS)
            now = self.grid.run(
                session, "return performance.getEntriesByType('resource').length"
            )
            if now == fetched:
                return
            fetched = now

    def _visit(self, session: str, url: str, theme: str) -> dict:
        self.grid.go(session, url)
        self._settle(session)
        if theme == "dark" and not self.config.theme_key:
            self.grid.run(
                session,
                "document.documentElement.setAttribute('data-bs-theme', 'dark')",
            )
        return self.grid.run(session, self.measure, self._options(theme))

    def discover(self, session: str, record=None, stop=None) -> list[str]:
        """The pages to measure, one per route, walking the links from the start.

        Every page is measured on the way, in light: ``record(url, page)``
        hears of each page kept, so the view discovery ran in need not be
        measured again.
        """
        queue = [self.base + start for start in self.config.start]
        seen: set[str] = set()
        shapes: dict[str, int] = {}
        pages: list[str] = []
        while queue and len(pages) < self.max_pages:
            if stop is not None and stop.is_set():
                break
            url = queue.pop(0)
            if url in seen:
                continue
            seen.add(url)
            if shapes.get(shape(url), 0) >= PER_SHAPE:
                continue
            try:
                page = self._visit(session, url, "light")
            except (OSError, ValueError) as error:
                self.log(f"     could not open {url}: {error}")
                continue
            if "html" not in (page.get("type") or ""):
                continue
            # Where it redirects to may be a route already counted.
            landed = shape(self.base + page["path"])
            if landed != shape(url) and shapes.get(landed, 0) >= PER_SHAPE:
                continue
            shapes[shape(url)] = shapes.get(shape(url), 0) + 1
            pages.append(url)
            if record is not None:
                record(url, page)
            for link in page["links"]:
                link = link.split("#")[0]
                if link not in seen and not skipped(link, self.config.skip):
                    queue.append(link)
        return pages

    def _screenshot(self, session, who, theme, width, url) -> None:
        slug = re.sub(r"[^a-z0-9]+", "_", url[len(self.base) :].lower()).strip("_")
        name = f"{who}_{theme}_{width}_{slug[:50] or 'home'}.png"
        try:
            self.grid.screenshot(session, self.out / name)
        except (OSError, ValueError) as error:
            self.log(f"     no screenshot of {url}: {error}")

    def measure_as(self, who: str, login: str | None, runs) -> None:
        """Discover what WHO sees, then measure it in every one of RUNS."""
        self.measure_visitors([(who, login)], runs)

    def measure_visitors(self, visitors, runs) -> None:
        """Every visitor, every view, on up to ``self.sessions`` browsers at once.

        *visitors* are ``(who, login)``. Each one's pages are discovered while
        the others' are, and its views are measured as soon as its pages are
        known. The results land in the order a run one view after another
        gives: visitor by visitor, view by view.

        The first error stops the audit, as it did one view after another:
        nothing more is queued or started, every session at work ends its
        page and is closed, and the error is raised. Ctrl-C does the same.
        """
        self.out.mkdir(parents=True, exist_ok=True)
        buckets: dict[tuple[int, int], list[dict]] = {}
        stop = threading.Event()
        lock = threading.Lock()
        futures: list[concurrent.futures.Future] = []
        failure: list[BaseException] = []
        workers = max(1, int(self.sessions))

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:

            def halt() -> None:
                stop.set()
                with lock:
                    for future in futures:
                        future.cancel()
                pool.shutdown(wait=False, cancel_futures=True)

            def halting(fn):
                """FN, stopping the audit the moment it fails, in its own
                thread: waiting for the main thread to notice left a gap in
                which this worker took the next task from the queue."""

                def run(*args):
                    try:
                        return fn(*args)
                    except BaseException:
                        halt()
                        raise

                return run

            @halting
            def discover_then_queue(index, who, login):
                if stop.is_set():
                    return
                pages = self._discover_as(index, who, login, runs, buckets, stop)
                with lock:
                    if stop.is_set():
                        return
                    for number, run in enumerate(runs):
                        if (index, number) in buckets:
                            continue  # measured while discovering
                        futures.append(
                            pool.submit(
                                halting(self._measure_view),
                                index,
                                number,
                                who,
                                login,
                                run,
                                pages,
                                buckets,
                                stop,
                            )
                        )

            try:
                with lock:
                    for index, (who, login) in enumerate(visitors):
                        futures.append(
                            pool.submit(discover_then_queue, index, who, login)
                        )
                while True:
                    with lock:
                        known = list(futures)
                    # What ended is looked at first: a discovery may have
                    # failed before anything was waited for.
                    for future in known:
                        if future.done() and not future.cancelled():
                            error = future.exception()
                            if error is not None and not failure:
                                failure.append(error)
                                halt()
                    pending = [f for f in known if not f.done()]
                    if not pending:
                        with lock:
                            if len(futures) == len(known):
                                break  # nothing pending, nothing new queued
                        continue
                    concurrent.futures.wait(
                        pending, return_when=concurrent.futures.FIRST_COMPLETED
                    )
            except BaseException:  # Ctrl-C: stop everything, then say so
                halt()
                raise
            finally:
                for key in sorted(buckets):
                    self.results.extend(buckets[key])
        if failure:
            raise failure[0]

    def _discover_as(self, index, who, login, runs, buckets, stop=None) -> list[str]:
        """Log in as WHO, discover its pages, and keep the first view if light."""
        width, height, theme = runs[0]
        first: list[dict] = []
        session = self.grid.open(width, height)
        try:
            if login:
                self._log_in(session, login)
            self._use_theme(session, "light")
            record = None
            if theme == "light":

                def record(url, page):
                    self._record(session, who, theme, width, url, page, first)

            pages = self.discover(session, record, stop)
        except OSError as error:
            raise AuditError(f"The browser failed as {who}: {error}") from error
        finally:
            self._close(session)
        if stop is not None and stop.is_set():
            return pages
        if not pages:
            raise NothingAnswers(
                f"Nothing answers at {self.base}. Start the app with "
                "splent product:run --dev"
            )
        self.log(f"     {who}: {len(pages)} pages")
        if theme == "light":
            buckets[(index, 0)] = first
            self.log(f"     {who}: {theme} at {width} done")
        return pages

    def _measure_view(
        self, index, number, who, login, run, pages, buckets, stop=None
    ) -> None:
        width, height, theme = run
        if stop is not None and stop.is_set():
            return
        bucket: list[dict] = []
        session = None
        try:
            session = self.grid.open(width, height)
            if login:
                self._log_in(session, login)
            self._use_theme(session, theme)
            for url in pages:
                if stop is not None and stop.is_set():
                    break
                self._measure_page(session, who, theme, width, url, bucket)
        except OSError as error:
            # One view lost is reported, and the others still get measured.
            bucket.append(
                {
                    "who": who,
                    "theme": theme,
                    "width": width,
                    "url": f"{self.base} ({theme} at {width})",
                    "error": str(error),
                }
            )
        finally:
            if session is not None:
                self._close(session)
            buckets[(index, number)] = bucket
        self.log(f"     {who}: {theme} at {width} done")

    def _close(self, session: str) -> None:
        try:
            self.grid.close(session)
        except OSError as error:
            self.log(f"     could not close the browser: {error}")

    #: Visits of one page before it is reported as not measured. A browser
    #: that timed out once (a busy machine, one that slept) usually answers
    #: the next time, and a page not measured says nothing about the page.
    VISITS = 2

    def _measure_page(self, session, who, theme, width, url, bucket=None) -> None:
        bucket = self.results if bucket is None else bucket
        for visit in range(1, self.VISITS + 1):
            try:
                page = self._visit(session, url, theme)
                break
            except (OSError, ValueError) as error:
                if visit < self.VISITS:
                    time.sleep(1)
                    continue
                bucket.append(
                    {
                        "who": who,
                        "theme": theme,
                        "width": width,
                        "url": url,
                        "error": str(error)[:160],
                    }
                )
                return
        self._record(session, who, theme, width, url, page, bucket)

    def _record(self, session, who, theme, width, url, page, bucket) -> None:
        """What one page measured, with its screenshot when it found something."""
        record = {"who": who, "theme": theme, "width": width, "url": url}
        found = page["found"]
        # 401 and 403 are a start page this visitor may not see, not a fault.
        if page["status"] == 404 or page["status"] >= 500:
            found["broken"] = [{"key": f"answers {page['status']}", "detail": ""}]
        if page["overflow"] > 1:
            found["overflow"] = [
                {"key": "the page", "detail": f"{page['overflow']}px too wide"}
            ]
        record.update(path=url[len(self.base) :], title=page["title"], found=found)
        bucket.append(record)
        if any(found.values()) or self.every_screenshot:
            self._screenshot(session, who, theme, width, url)

    def write_report(self) -> Path:
        self.out.mkdir(parents=True, exist_ok=True)
        path = self.out / "report.json"
        path.write_text(json.dumps(self.results, indent=1))
        return path


def summarize(results: list[dict]) -> dict:
    """``{kind: {key: {"where": {(theme, width)}, "paths": [...], "detail": str}}}``
    of RESULTS: a problem counts once, however many pages share it."""
    summary: dict = {}
    for record in results:
        for kind, items in record.get("found", {}).items():
            for item in items:
                entry = summary.setdefault(kind, {}).setdefault(
                    item["key"], {"where": set(), "paths": [], "detail": item["detail"]}
                )
                entry["where"].add((record["theme"], record["width"]))
                if record["path"] not in entry["paths"]:
                    entry["paths"].append(record["path"])
    return summary


def errors_of(results: list[dict]) -> list[dict]:
    """The visits that never reached a measurement."""
    return [record for record in results if "error" in record]


def where_label(where) -> str:
    """``light 1440,390 dark 390`` for a set of (theme, width)."""
    parts = []
    for theme in ("light", "dark"):
        widths = sorted((w for t, w in where if t == theme), reverse=True)
        if widths:
            parts.append(f"{theme} {','.join(str(w) for w in widths)}")
    return " ".join(parts)
