"""Products put together and tested in containers of their own, then deleted.

spl:test tests configurations nobody derived yet, and
feature:impact --products tests products that are not in the workspace. Both
need a product with its features installed, a database and the servers its
features talk to, many times over, and none of it may touch the workspace or
the products running next to it.

So each :class:`Trial` gets a Docker network with a database, the servers
its features declare and a container that builds the product in an empty
workspace and tests it (testing/lab_job.py). Its steps are the ones of the
workflow a product's CI runs. The features come from their releases, except
the working copies the caller names, which are copied in.

The containers run the CLI and the framework that are running here, sources
included, so what is tested is what the developer has. Nothing is mounted
from the workspace, because the CLI usually runs in a container itself and
does not share paths with Docker's host. Everything carries a label, and is
removed by it when the run ends, however it ends.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.metadata as md
import io
import json
import os
import shlex
import subprocess
import tarfile
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import click

from splent_cli.utils.dependency_overrides import CLI_OVERRIDES
from splent_cli.utils.cache_utils import cache_dir

LABEL = "io.splent.lab"
IMAGE = "splent_test_lab"
VOLUME = "splent_test_lab_cache"
PYTHON_IMAGE = "python:3.13-trixie"
DATABASE_IMAGE = (
    "mariadb:11.4.13@sha256:"
    "d1891ede5a559f1086f55053bb8cc1569b0298338c4d72d71725a7f74f6ba620"
)
#: Memory a trial takes, its servers and its test runs included.
TRIAL_MEMORY = 3 * 1024**3
#: The most its own container may take. Past it that trial fails, and the
#: machine goes on.
BOX_MEMORY = "3g"
#: Seconds a phase of a trial may take.
PREPARE_TIMEOUT = 1800
TEST_TIMEOUT = 3 * 3600
#: Seconds a server may take to be ready.
SERVER_TIMEOUT = 180
#: Seconds a container outlives a CLI that was killed.
LIFETIME = 4 * 3600

_LEFT_OUT = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
}
#: Files with the developer's own settings and secrets.
_PRIVATE = {".env", ".pypirc", ".netrc"}


@dataclass
class Trial:
    """One product to put together and test."""

    label: str
    #: What lab_job reads: how to make the product and which tests to run.
    spec: dict
    #: Working copies to test instead of releases, by package name.
    copies: dict[str, Path] = field(default_factory=dict)
    #: The product's folder in the workspace, None when lab_job creates or
    #: clones it.
    product: Path | None = None


@dataclass
class Result:
    trial: Trial
    steps: list[dict] = field(default_factory=list)
    tests: list[dict] = field(default_factory=list)
    #: Servers its features need and the lab cannot run.
    missing: list[str] = field(default_factory=list)
    #: The framework or the CLI a feature changed (utils/core_moves.py).
    moved: list[dict] = field(default_factory=list)
    #: Why the lab itself could not finish, which says nothing of the product.
    error: str = ""
    seconds: float = 0.0
    log: Path | None = None

    @property
    def failed_step(self) -> dict | None:
        """The step that stopped it. Tests that fail are not one."""
        for step in self.steps:
            if not step["ok"] and not (step["name"] == "tests" and self.failures):
                return step
        return None

    @property
    def failures(self) -> list[dict]:
        return [t for t in self.tests if t["outcome"] == "failed"]

    @property
    def tested(self) -> bool:
        return any(s["name"] == "tests" for s in self.steps)

    @property
    def ok(self) -> bool:
        return bool(
            self.tested
            and not self.error
            and not self.failures
            and self.failed_step is None
        )

    def level(self, name: str) -> str:
        """``pass``, ``FAIL`` or ``-`` when no test of the level ran."""
        outcomes = [t["outcome"] for t in self.tests if t["level"] == name]
        if "failed" in outcomes:
            return "FAIL"
        return "pass" if "passed" in outcomes else "-"


class LabError(click.ClickException):
    pass


def _docker(*args, timeout: float | None = 120, **kwargs):
    try:
        return subprocess.run(
            ["docker", *args],
            capture_output=True,
            timeout=timeout,
            check=False,
            **kwargs,
        )
    except subprocess.TimeoutExpired:
        raise LabError(f"docker {args[0]} did not finish within {timeout} seconds.")
    except FileNotFoundError:
        raise LabError("docker is not installed or not on PATH.")


def _must(result, what: str) -> str:
    if result.returncode:
        said = result.stderr.decode(errors="replace").strip().splitlines()
        raise LabError(f"{what}: {said[-1] if said else 'docker failed'}")
    return result.stdout.decode(errors="replace").strip()


# -- the image -----------------------------------------------------------------


def _requirements(dist: str, extras: Sequence[str]) -> list[str]:
    """What DIST needs, with EXTRAS, less the packages the lab brings."""
    from packaging.requirements import Requirement

    found = []
    for text in md.requires(dist) or []:
        requirement = Requirement(text)
        if requirement.name.replace("-", "_").startswith("splent_"):
            continue
        marker = requirement.marker
        if marker and not any(marker.evaluate({"extra": e}) for e in ("", *extras)):
            continue
        requirement.marker = None
        found.append(str(requirement))
    return found


def _add(tar: tarfile.TarFile, name: str, data: bytes, mode: int = 0o644) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mode = mode
    tar.addfile(info, io.BytesIO(data))


def _add_tree(tar: tarfile.TarFile, root: Path, prefix: str, skip=()) -> None:
    """ROOT under PREFIX, without the folders in SKIP at its top nor what a
    build or a checkout leaves. Times and owners are dropped, so the same
    files give the same bytes."""
    for folder, folders, files in os.walk(root):
        folders[:] = sorted(
            f
            for f in folders
            if f not in _LEFT_OUT
            and not f.endswith(".egg-info")
            and not (f in skip and Path(folder) == Path(root))
        )
        for file in sorted(files):
            path = Path(folder) / file
            if file.endswith(".pyc") or file in _PRIVATE or not path.is_file():
                continue
            name = f"{prefix}/{path.relative_to(root).as_posix()}"
            _add(tar, name, path.read_bytes(), path.stat().st_mode & 0o777 | 0o444)


def build_context() -> bytes:
    """The Docker context of the lab's image, as a tar: the CLI and the
    framework that are running, and what they need."""
    distributions = {"splent_framework": ("dev",), "splent_cli": ("uvl",)}
    needs = sorted(
        {
            r
            for dist, extras in distributions.items()
            for r in _requirements(dist, extras)
        }
    )
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        _add(tar, "requirements.txt", "\n".join(needs).encode())
        _add(tar, "overrides.txt", "\n".join(CLI_OVERRIDES).encode())
        for dist in distributions:
            package = Path(importlib.import_module(dist).__file__).parent
            _add_tree(tar, package, f"{dist}/{dist}")
            scripts = (
                '[project.scripts]\nsplent = "splent_cli.__main__:main"\n'
                if dist == "splent_cli"
                else ""
            )
            _add(
                tar,
                f"{dist}/pyproject.toml",
                (
                    '[build-system]\nrequires = ["setuptools>=80.3.1"]\n'
                    'build-backend = "setuptools.build_meta"\n'
                    f'[project]\nname = "{dist}"\nversion = "{md.version(dist)}"\n'
                    f"{scripts}"
                    f'[tool.setuptools.packages.find]\ninclude = ["{dist}*"]\n'
                    f'[tool.setuptools.package-data]\n"*" = ["**/*", "**/.*"]\n'
                ).encode(),
            )
        testing = Path(importlib.import_module("splent_cli.testing").__file__).parent
        for module, source in (
            ("splent_lab_job.py", "lab_job.py"),
            ("splent_lab_outcomes.py", "outcome_plugin.py"),
        ):
            _add(tar, f"lab/{module}", (testing / source).read_bytes())
        _add(
            tar,
            "Dockerfile",
            (
                f"FROM {PYTHON_IMAGE}\n"
                "ENV PIP_ROOT_USER_ACTION=ignore PIP_DISABLE_PIP_VERSION_CHECK=1 "
                "UV_LINK_MODE=copy\n"
                "RUN pip install --quiet uv\n"
                "COPY requirements.txt overrides.txt /build/\n"
                "RUN uv pip install --system --quiet --no-cache "
                "--overrides /build/overrides.txt -r /build/requirements.txt\n"
                "COPY splent_framework /build/splent_framework\n"
                "COPY splent_cli /build/splent_cli\n"
                "RUN uv pip install --system --quiet --no-cache --no-deps "
                "/build/splent_framework /build/splent_cli && rm -rf /build\n"
                "COPY lab/ /usr/local/lib/python3.13/site-packages/\n"
                "ENV UV_CACHE_DIR=/cache/uv PIP_CACHE_DIR=/cache/pip\n"
                "RUN git config --global advice.detachedHead false\n"
                "WORKDIR /workspace\n"
            ).encode(),
        )
    return out.getvalue()


def build_image() -> str:
    """The lab's image, named after what it is built from: the same sources
    find it built, and two runs at once never take each other's name."""
    context = build_context()
    tag = hashlib.sha256(context).hexdigest()[:16]
    image = f"{IMAGE}:{tag}"
    if _docker("image", "inspect", image).returncode == 0:
        return image
    built = _docker("build", "--quiet", "-t", image, "-", input=context, timeout=1800)
    # Another run may have built the same one meanwhile, and Docker then
    # refuses the name although the image is there.
    if built.returncode and _docker("image", "inspect", image).returncode:
        _must(built, "The lab's image could not be built")
    for old in _docker("images", IMAGE, "--format", "{{.Tag}}").stdout.decode().split():
        if old != tag:
            # Docker keeps one a container still uses.
            _docker("image", "rm", f"{IMAGE}:{old}")
    return image


def copy_archive(name: str, root: Path) -> bytes:
    """The working copy at ROOT, as ``docker cp`` takes it, without the links
    to its features a product has there, which the lab resolves again."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        _add_tree(tar, root, name, skip=("features",))
    return out.getvalue()


# -- the lab -------------------------------------------------------------------


class Lab:
    """Runs trials, a few at a time. A context manager: leaving it removes
    every container and network it made."""

    def __init__(self, logs: Path, jobs: int = 1):
        self.run = uuid.uuid4().hex[:8]
        self.logs = logs
        self.jobs = jobs
        self.image = ""
        self._stopping = threading.Event()

    def __enter__(self) -> Lab:
        from splent_cli.utils.proc import require_docker

        require_docker()
        self.logs.mkdir(parents=True, exist_ok=True)
        # What a run left when the computer went off. Docker has room for some
        # thirty networks, and only takes those of nobody.
        old = ("--filter", f"label={LABEL}", "--filter", "until=24h")
        for kind in ("container", "network"):
            _docker(kind, "prune", "-f", *old)
        self.image = build_image()
        return self

    def __exit__(self, *exc) -> None:
        self._stopping.set()
        self._remove(f"{LABEL}={self.run}")

    def _remove(self, label: str) -> None:
        for kind, remove in (
            (("ps", "-aq"), ("rm", "-f", "-v")),
            (("network", "ls", "-q"), ("network", "rm")),
        ):
            found = _docker(*kind, "--filter", f"label={label}").stdout.decode().split()
            if found:
                _docker(*remove, *found)

    def run_all(
        self, trials: Sequence[Trial], on_done: Callable[[Result], None] | None = None
    ) -> list[Result]:
        """The result of each trial, in order. ON_DONE hears of each as it ends."""
        pool = ThreadPoolExecutor(max_workers=max(1, self.jobs))
        try:
            futures = [pool.submit(self._run, n, t) for n, t in enumerate(trials)]
            waiting = set(futures)
            while waiting:
                for future in [f for f in waiting if f.done()]:
                    waiting.remove(future)
                    if on_done:
                        on_done(future.result())
                time.sleep(0.2)
            return [f.result() for f in futures]
        except BaseException:
            # Its containers go first, which ends the docker commands the
            # threads are waiting for.
            self._stopping.set()
            pool.shutdown(wait=False, cancel_futures=True)
            self._remove(f"{LABEL}={self.run}")
            raise
        finally:
            pool.shutdown(wait=True, cancel_futures=True)

    def _run(self, number: int, trial: Trial) -> Result:
        result = Result(trial)
        started = time.monotonic()
        own = f"{self.run}-{uuid.uuid4().hex[:6]}"
        result.log = self.logs / f"{number + 1:02d}-{trial.spec['product']}-{own}.log"
        try:
            with open(result.log, "wb") as log:
                self._trial(own, trial, result, log)
        except (LabError, OSError, ValueError) as e:
            result.error = getattr(e, "message", "") or str(e)
        finally:
            self._remove(f"{LABEL}.trial={own}")
            result.seconds = time.monotonic() - started
        return result

    def _labels(self, own: str) -> list[str]:
        return ["--label", f"{LABEL}={self.run}", "--label", f"{LABEL}.trial={own}"]

    def _start(self, own: str, alias: str, image: str, env: dict, options=()) -> str:
        if self._stopping.is_set():
            raise LabError("The run was stopped.")
        args = ["run", "-d", "--rm", "--init", "--network", f"splent-lab-{own}"]
        args += ["--network-alias", alias, *self._labels(own)]
        for key, value in env.items():
            args += ["-e", f"{key}={value}"]
        return _must(
            _docker(*args, *options, *shlex.split(image), timeout=900),
            f"{alias} could not be started",
        )

    def _trial(self, own: str, trial: Trial, result: Result, log) -> None:
        name = trial.spec["product"]
        password = uuid.uuid4().hex
        database = {
            "MARIADB_ROOT_PASSWORD": password,
            "MARIADB_USER": "splent",
            "MARIADB_PASSWORD": password,
        }
        env = {
            **database,
            "WORKING_DIR": "/workspace",
            "SPLENT_APP": name,
            "SPLENT_ENV": "dev",
            "SPLENT_CONTAINER": "product",
            "SPLENT_CLONE_TRANSPORT": "https",
            "MARIADB_HOSTNAME": "db",
            "MARIADB_DATABASE": f"{name}_db",
            "MARIADB_TEST_DATABASE": f"{name}_db_test",
            "PYTHONUNBUFFERED": "1",
        }
        for key in ("SPLENT_FORGE_HOST", "UVLHUB_URL", "SPLENT_INDEX_URL"):
            if os.getenv(key):
                env[key] = os.environ[key]
        _must(
            _docker("network", "create", *self._labels(own), f"splent-lab-{own}"),
            "The network of a trial could not be created",
        )
        self._start(
            own,
            "db",
            DATABASE_IMAGE,
            {**database, "MARIADB_DATABASE": env["MARIADB_TEST_DATABASE"]},
            ["--tmpfs", "/var/lib/mysql"],
        )
        box = self._start(
            own,
            "web",
            f"{self.image} sleep {LIFETIME}",
            env,
            ["-v", f"{VOLUME}:/cache", "--memory", BOX_MEMORY],
        )
        sent = dict(trial.copies)
        if trial.product is not None:
            sent[name] = trial.product
        for package, root in sent.items():
            _must(
                _docker(
                    "cp", "-", f"{box}:/workspace", input=copy_archive(package, root)
                ),
                f"The working copy of {package} could not be copied",
            )
        spec = {**trial.spec, "working": sorted(trial.copies)}
        self._phase(box, "prepare", json.dumps(spec).encode(), log, PREPARE_TIMEOUT)
        found = self._read(box, result)
        if result.failed_step or result.missing:
            return
        servers = [
            self._start(
                own,
                s["name"],
                s["image"],
                s["env"],
                shlex.split(s["options"]),
            )
            for s in found.get("servers", [])
        ]
        self._wait(servers)
        self._phase(box, "test", b"", log, TEST_TIMEOUT, found.get("env", {}))
        self._read(box, result)
        if not result.tested and not result.failed_step:
            result.error = "The tests ended without a result. See the log."

    def _phase(self, box, phase, data, log, timeout, env=None) -> None:
        """Run a phase of lab_job. How it went is in what it wrote."""
        args = ["docker", "exec", "-i"]
        for key, value in (env or {}).items():
            args += ["-e", f"{key}={value}"]
        environ = dict(os.environ)
        if phase == "prepare" and os.getenv("SPLENT_FORGE_TOKEN"):
            # Named, not written, so it is on no command line, and only for
            # the phase that clones: no test sees it.
            args += ["-e", "SPLENT_FORGE_TOKEN"]
        args += [box, "python", "-m", "splent_lab_job", phase]
        try:
            subprocess.run(
                args,
                input=data,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=timeout,
                check=False,
                env=environ,
            )
        except subprocess.TimeoutExpired:
            raise LabError(f"{phase} did not finish within {timeout // 60} minutes.")

    def _read(self, box: str, result: Result) -> dict:
        answer = _docker("exec", box, "cat", "/lab/result.json")
        if answer.returncode:
            raise LabError("The trial left no result. See the log.")
        found = json.loads(answer.stdout)
        result.steps = found["steps"]
        result.tests = found.get("tests", [])
        result.missing = found.get("missing", [])
        result.moved = found.get("moved", [])
        return found

    def _wait(self, containers: Sequence[str]) -> None:
        """Until every server with a health check is healthy."""
        deadline = time.monotonic() + SERVER_TIMEOUT
        waiting = list(containers)
        while waiting:
            for container in list(waiting):
                state = _docker(
                    "inspect",
                    "-f",
                    "{{if .State.Health}}{{.State.Health.Status}}{{else}}healthy{{end}}",
                    container,
                )
                if state.returncode:
                    raise LabError("A server the features need stopped as it started.")
                if state.stdout.decode().strip() == "healthy":
                    waiting.remove(container)
            if waiting and time.monotonic() > deadline:
                raise LabError("A server the features need did not get ready in time.")
            if waiting:
                time.sleep(1)


def _free_memory() -> int | None:
    """Bytes a new process could take now, None where it cannot be known."""
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def default_jobs() -> int:
    """Trials at a time: one for every eight CPUs, up to four, and only as
    many as fit in the memory that is free. A machine that runs out of it
    stops answering, which costs more than any wait."""
    jobs = max(1, min(4, (os.cpu_count() or 1) // 8))
    free = _free_memory()
    if free is not None:
        jobs = min(jobs, max(1, free // TRIAL_MEMORY))
    return jobs


def test_jobs(trials: int) -> int:
    """Test runs at a time inside each of TRIALS trials."""
    return max(1, min(4, ((os.cpu_count() or 2) - 1) // max(1, trials)))


def log_dir(workspace: Path, command: str, name: str) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return cache_dir(workspace, command, name, stamp)
