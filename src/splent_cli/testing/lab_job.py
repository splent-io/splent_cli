"""What the test lab runs inside its container (services/test_lab.py).

    python -m splent_lab_job prepare   < spec.json
    python -m splent_lab_job test

The image has it, and the pytest plugin, as modules of their own: a product
runs on the CLI it pins, which takes the place of the lab's and may be one
without them. So nothing here imports splent_cli once that is installed.

``prepare`` puts one product together in an empty workspace: a new product
with the features the spec names, or a published product with one feature
moved to another version. It takes the steps the product's own CI takes,
with the same commands, so what passes here passes there. ``test`` applies
the migrations to an empty database and runs the tests. Between the two the
lab starts the servers the features need, which ``prepare`` found out.

Each writes what happened to /lab/result.json. A step that fails ends the
run, and the ones after it are not in the result.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from splent_cli.utils import project_toml

LAB = Path("/lab")
SPEC = LAB / "spec.json"
RESULT = LAB / "result.json"
OUTCOMES = LAB / "outcomes"
WORKSPACE = Path("/workspace")
#: Releases already cloned, shared by every container of the lab.
SHARED = Path("/cache/features")

_TAIL = 400
_FEATURE_TEST = re.compile(r"/src/[^/]+/splent_feature_([^/]+)/tests/([^/]+)/(.+)$")
_SAYS_WHY = re.compile(
    r"\berror\b|\bfail|\brequires\b|\bmissing\b|\bnot found\b|\brefus|"
    r"unsatisfiable|exception",
    re.IGNORECASE,
)
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


class Failed(Exception):
    pass


def why(lines: list[str]) -> str:
    """The line of a failed command's output that says why it failed.

    The CLI marks each problem with a cross and closes with a summary
    marked too, so the first cross is the answer, with how many more there
    are. Other tools say it last.
    """
    said = [x for x in (_ANSI.sub("", line).strip() for line in lines) if x]
    crosses = [x.lstrip("❌✘✗ ") for x in said if x[0] in "❌✘✗"]
    if crosses:
        more = len(crosses) - 2
        return crosses[0][:300] + (f" (and {more} more)" if more > 0 else "")
    telling = [x for x in said if _SAYS_WHY.search(x)]
    return (telling or said or ["it printed nothing"])[-1][:300]


class Job:
    def __init__(self, spec: dict):
        self.spec = spec
        self.name = spec["product"]
        self.product = WORKSPACE / self.name
        self.steps: list[dict] = []
        self.extra: dict = {}

    def _called(self, name: str) -> None:
        """NAME is the product's, for this phase and the next."""
        self.name = name
        self.product = WORKSPACE / name
        self.extra["product"] = name
        os.environ["SPLENT_APP"] = name

    def save(self) -> None:
        RESULT.write_text(json.dumps({"steps": self.steps, **self.extra}))

    def note(self, name: str, ok: bool, reason: str = "", started: float = 0) -> None:
        seconds = round(time.monotonic() - started, 1) if started else 0
        self.steps.append({"name": name, "ok": ok, "why": reason, "seconds": seconds})
        self.save()

    def run(self, cmd: list[str], *, env: dict | None = None, cwd=None):
        """Run CMD, showing its output; its code and its last lines."""
        print(f"$ {' '.join(cmd)}", flush=True)
        tail: list[str] = []
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            errors="replace",
            env={**os.environ, **(env or {})},
            cwd=cwd or WORKSPACE,
        )
        for line in process.stdout:
            print(line, end="", flush=True)
            tail = [*tail, line][-_TAIL:]
        return process.wait(), tail

    def step(self, name: str, *commands, env: dict | None = None) -> None:
        started = time.monotonic()
        for cmd in commands:
            code, tail = self.run(cmd, env=env)
            if code:
                self.note(name, False, why(tail), started)
                raise Failed(name)
        self.note(name, True, "", started)

    # -- prepare ---------------------------------------------------------

    def _new_product(self) -> None:
        """product:create with the features of the spec."""
        from splent_cli.services import spl_store
        from splent_cli.utils.feature_utils import write_features_to_data
        from splent_cli.utils.toml_edit import write_toml

        line = self.spec["line"]
        pin = spl_store.SplPin(**line["pin"])
        folder = WORKSPACE / spl_store.working_copy_dirname(pin.name)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / spl_store.uvl_filename(pin.name)).write_text(line["uvl"])
        spl_store.write_metadata(folder, pin)
        code, tail = self.run(
            ["splent", "product:create", self.name, "--spl", pin.name],
            env={"SPLENT_APP": ""},
        )
        if code:
            raise Failed(why(tail))
        path = self.product / "pyproject.toml"
        data = project_toml.loads(path.read_text(), self.product)
        for key in ("features", "features_dev", "features_prod"):
            write_features_to_data(data, self.spec["features"].get(key, []), key=key)
        write_toml(str(path), data)

    def _published_product(self) -> None:
        """The product as released, or as the workspace has it, with the pins
        the spec changes."""
        from splent_cli.utils.upgrade_plan import replace_feature_pins

        source = self.spec.get("clone")
        if source:
            cmd = ["git", "clone", "--quiet", "--depth", "1"]
            if source.get("ref"):
                cmd += ["--branch", source["ref"]]
            code, tail = self.run([*cmd, "--", source["url"], str(self.product)])
            if code:
                raise Failed(why(tail))
        text = (self.product / "pyproject.toml").read_text()
        # The marketplace may list a product under another name than its
        # package's, which is the one its folder has everywhere else.
        own = tomllib.loads(text).get("project", {}).get("name")
        if own and own != self.name:
            self.product.rename(WORKSPACE / own)
            self._called(own)
        path = self.product / "pyproject.toml"
        splent = (
            project_toml.loads(text, self.product).get("tool", {}).get("splent", {})
        )
        moved = {}
        for package, entry in self.spec.get("replace", {}).items():
            for key in ("features", "features_dev", "features_prod"):
                for declared in splent.get(key, []) or []:
                    if declared.rsplit("/", 1)[-1].split("@", 1)[0] == package:
                        moved[declared] = entry
            if package not in {d.rsplit("/", 1)[-1].split("@", 1)[0] for d in moved}:
                raise Failed(f"{self.name} does not declare {package}")
        path.write_text(replace_feature_pins(text, moved))

    def _pins(self) -> set[str]:
        """The releases the product declares, as the cache names them."""
        data = project_toml.loads(
            (self.product / "pyproject.toml").read_text(), self.product
        )
        splent = data["tool"]["splent"]
        return {
            entry.rsplit("/", 1)[-1]
            for key in ("features", "features_dev", "features_prod")
            for entry in splent.get(key, []) or []
        }

    def _constraints(self) -> dict:
        lock = self.product / "docker" / "requirements.lock"
        if not lock.is_file():
            return {}
        return {"PIP_CONSTRAINT": str(lock), "UV_CONSTRAINT": str(lock)}

    def _runtime(self) -> list[list[str]]:
        """The framework and the CLI a published product pins, which are what
        its CI and its image run on. A new product runs on the lab's."""
        if self.spec.get("line"):
            return []
        data = project_toml.loads(
            (self.product / "pyproject.toml").read_text(), self.product
        )
        runtime = data.get("tool", {}).get("splent", {}).get("runtime") or {}
        wanted = []
        for name, extra in (("splent_framework", "[dev]"), ("splent_cli", "")):
            spec = str(runtime.get(name) or "")
            if spec:
                spec = f"=={spec}" if spec[:1].isdigit() else spec
                wanted.append(f"{name}{extra}{spec}")
        return [["uv", "pip", "install", "--system", *wanted]] if wanted else []

    def _install(self) -> None:
        """The features, as the image installs them, then the working copies,
        which feature:pip-install would look for on PyPI."""
        from splent_cli.utils import core_moves

        started = time.monotonic()
        env = self._constraints()
        path = self.product / "pyproject.toml"
        declared = path.read_text()
        copies = self.spec.get("working", [])
        try:
            if copies:
                from splent_cli.utils.toml_edit import write_toml

                data = project_toml.loads(declared, self.product)
                splent = data["tool"]["splent"]
                for key in ("features", "features_dev", "features_prod"):
                    if key in splent:
                        splent[key] = [
                            e
                            for e in splent[key]
                            if e.rsplit("/", 1)[-1].split("@", 1)[0] not in copies
                        ]
                write_toml(str(path), data)
            runtime = self._runtime()
            commands = [*runtime, ["splent", "feature:pip-install"]]
            for package in copies:
                commands.append(
                    ["uv", "pip", "install", "--system", "-e", str(WORKSPACE / package)]
                )
            core: dict = {}
            for number, cmd in enumerate(commands):
                if runtime and number == len(runtime):
                    core = core_moves.installed()
                code, tail = self.run(cmd, env=env)
                if code:
                    self.note("install", False, why(tail), started)
                    raise Failed("install")
            self.extra["moved"] = [m.as_dict() for m in core_moves.moves(core)]
        finally:
            path.write_text(declared)
        self.note("install", True, "", started)

    def _servers(self) -> None:
        """The servers the features need, for the lab to start."""
        from splent_cli.utils.ci_services import plan_ci_services

        data = project_toml.loads(
            (self.product / "pyproject.toml").read_text(), self.product
        )
        plan = plan_ci_services(WORKSPACE, self.name, data)
        forced = data["tool"]["splent"].get("ci", {}).get("tests") is True
        self.extra["servers"] = [
            {"name": s.name, "image": s.image, "env": s.env, "options": s.options}
            for s in plan.services
        ]
        self.extra["env"] = plan.env
        self.extra["missing"] = (
            []
            if forced
            else [f"{m.feature} {m.service} {m.why}".strip() for m in plan.missing]
        )
        self.save()

    def prepare(self) -> None:
        started = time.monotonic()
        try:
            if self.spec.get("line"):
                self._new_product()
            else:
                self._published_product()
        except Exception as e:  # noqa: BLE001 - whatever it is, it is the result
            self.note("derive", False, str(e)[:300] or type(e).__name__, started)
            raise Failed("derive")
        self.note("derive", True, "", started)
        _share_in(self._pins())
        try:
            self.step("resolve", ["splent", "product:resolve", "--dev", "--strict"])
        finally:
            _share_out()
        self.step("validate", ["splent", "product:validate"])
        # Before the product's own CLI is installed: this uses the lab's.
        self._servers()
        self._install()

    # -- test ------------------------------------------------------------

    def _database(self) -> None:
        """An empty database next to the tests', and the rights to make the
        ones parallel runs use."""
        import pymysql

        last = None
        for _ in range(90):
            try:
                connection = pymysql.connect(
                    host=os.environ["MARIADB_HOSTNAME"],
                    user="root",
                    password=os.environ["MARIADB_ROOT_PASSWORD"],
                )
                break
            except pymysql.MySQLError as e:
                last = e
                time.sleep(1)
        else:
            raise Failed(f"the database did not start ({last})")
        with connection, connection.cursor() as cursor:
            cursor.execute(
                f"CREATE DATABASE IF NOT EXISTS `{os.environ['MARIADB_DATABASE']}` "
                "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
            cursor.execute(
                "GRANT ALL PRIVILEGES ON *.* TO %s@'%%'", (os.environ["MARIADB_USER"],)
            )

    def _known(self, jobs: list[str]) -> list[str]:
        """The options the CLI the product pins has: an old one runs without."""
        _, text = self.run(["splent", "product:test", "--help"])
        text = "".join(text)
        options = ["--no-ui-audit"] if "--no-ui-audit" in text else []
        return options + (jobs if "--jobs" in text else [])

    def test(self) -> None:
        started = time.monotonic()
        try:
            self._database()
        except Failed as e:
            self.note("database", False, str(e), started)
            raise
        self.step("migrate", ["splent", "db:upgrade"])

        started = time.monotonic()
        OUTCOMES.mkdir(exist_ok=True)
        env = {
            "SPLENT_TEST_OUTCOMES_DIR": str(OUTCOMES),
            "PYTEST_ADDOPTS": "-p splent_lab_outcomes",
        }
        levels = [f"--{level}" for level in self.spec.get("levels", [])]
        jobs = ["-j", str(self.spec.get("jobs") or 1)]
        only = self.spec.get("only") or []
        if only:
            commands = [
                ["splent", "feature:test", name, *levels, *jobs] for name in only
            ]
        else:
            commands = [["splent", "product:test", *levels, *self._known(jobs)]]
        code, tail = 0, []
        for cmd in commands:
            one, tail = self.run(cmd, env=env)
            code = one or code
        tests = _outcomes()
        self.extra["tests"] = tests
        if code and not any(t["outcome"] == "failed" for t in tests):
            self.note("tests", False, why(tail), started)
            raise Failed("tests")
        self.note("tests", not code, "", started)


def _outcomes() -> list[dict]:
    """How each test ended, with the feature and the level it belongs to."""
    found = {}
    for path in sorted(OUTCOMES.glob("run-*.json")):
        run = json.loads(path.read_text())
        for test in run["tests"]:
            if not test["outcome"]:
                continue
            where = test["path"] or test["nodeid"].split("::", 1)[0]
            if not os.path.isabs(where):
                where = os.path.join(run["cwd"], where)
            match = _FEATURE_TEST.search(where)
            feature, level = (match[1], match[2]) if match else ("", "product")
            file = match[3] if match else os.path.basename(where)
            _, sep, name = test["nodeid"].partition("::")
            found[(feature, level, f"{file}{sep}{name}")] = test
    return [
        {
            "feature": feature,
            "level": level,
            "test": name,
            "outcome": test["outcome"],
            "why": test["why"],
        }
        for (feature, level, name), test in sorted(found.items())
    ]


def _cache() -> Path:
    return WORKSPACE / ".splent_cache" / "features"


def _share_in(pins: set[str]) -> None:
    """The releases other containers cloned, into this workspace. Only the
    ones the product declares: an old CLI takes the newest it finds in the
    cache, and would test the versions of another product."""
    for release in SHARED.glob("*/*@*"):
        if release.name in pins:
            target = _cache() / release.parent.name / release.name
            shutil.copytree(release, target, symlinks=True, dirs_exist_ok=True)


def _share_out() -> None:
    """What this one cloned, for the others. A release never changes, so the
    first copy stands, put in place whole with a rename."""
    if not _cache().is_dir():
        return
    for release in _cache().glob("*/*@*"):
        target = SHARED / release.parent.name / release.name
        if target.exists() or release.is_symlink():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        new = target.with_name(f".new-{os.uname().nodename}-{release.name}")
        try:
            shutil.copytree(release, new, symlinks=True)
            new.rename(target)
        except OSError:
            shutil.rmtree(new, ignore_errors=True)


def main() -> int:
    phase = sys.argv[1]
    LAB.mkdir(exist_ok=True)
    if phase == "prepare":
        SPEC.write_text(sys.stdin.read())
    job = Job(json.loads(SPEC.read_text()))
    if phase == "test":
        before = json.loads(RESULT.read_text())
        job.steps = before.pop("steps")
        job.extra = before
        if before.get("product"):
            job._called(before["product"])
    try:
        getattr(job, phase)()
    except Failed:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
