"""What each published feature, line and product was proven with, and what is
behind.

Everything comes from the marketplace index. A line's release says which
framework and CLI, and which version of every feature, passed its tests
together, so that is what a feature is proven with, whatever floor its own
pyproject declares.
"""

from collections.abc import Iterable
from dataclasses import asdict, dataclass, field

from splent_cli.utils.refs import short_name


@dataclass(frozen=True)
class Behind:
    """Something at *has* while *newest* is published."""

    name: str
    has: str
    newest: str
    why: str = ""

    def __str__(self) -> str:
        said = f"{self.name} {self.has} -> {self.newest}"
        return f"{said}, {self.why}" if self.why else said


@dataclass(frozen=True)
class Line:
    name: str
    release: str | None
    framework: str | None = None
    cli: str | None = None
    behind: list[Behind] = field(default_factory=list)
    #: In the model and not in the newest release.
    waiting: list[str] = field(default_factory=list)

    @property
    def current(self) -> bool:
        return bool(self.release) and not self.behind and not self.waiting


@dataclass(frozen=True)
class Product:
    name: str
    version: str | None
    line: str | None
    release: str | None
    newest: str | None
    framework: str | None = None
    cli: str | None = None
    #: The features whose version is not the one of the release it follows.
    own: list[Behind] = field(default_factory=list)

    @property
    def current(self) -> bool:
        return bool(self.release) and self.release == self.newest and not self.own


@dataclass(frozen=True)
class Proof:
    """A feature in the newest release of a line."""

    line: str
    release: str
    version: str
    framework: str | None
    cli: str | None


@dataclass(frozen=True)
class Feature:
    name: str
    version: str | None
    proofs: list[Proof] = field(default_factory=list)

    @property
    def current(self) -> bool:
        return bool(self.proofs) and all(
            same(p.version, self.version) for p in self.proofs
        )


@dataclass(frozen=True)
class Status:
    framework: str | None
    cli: str | None
    lines: list[Line]
    products: list[Product]
    features: list[Feature]

    def only(self, name: str) -> "Status":
        """What is called *name*, and what it is in or made of."""
        lines = {x.name for x in self.lines if x.name == name}
        features = [
            f for f in self.features if name in (f.name, f"splent_feature_{f.name}")
        ]
        lines |= {p.line for f in features for p in f.proofs}
        products = [p for p in self.products if p.name == name or p.line == name]
        if not features and name in {x.name for x in self.lines}:
            features = [
                f for f in self.features if any(p.line == name for p in f.proofs)
            ]
        return Status(
            self.framework,
            self.cli,
            [x for x in self.lines if x.name in lines],
            products,
            features,
        )

    def as_dict(self) -> dict:
        found = asdict(self)
        for kind in ("lines", "products", "features"):
            for item, entry in zip(getattr(self, kind), found[kind], strict=True):
                entry["current"] = item.current
        return found


def same(one: str | None, other: str | None) -> bool:
    return (one or "").lstrip("v") == (other or "").lstrip("v")


def _numbers(version: str) -> tuple[int, ...] | None:
    try:
        return tuple(int(n) for n in version.lstrip("v").split("."))
    except ValueError:
        return None


def newest_of(versions: Iterable[str]) -> str | None:
    """The highest version, leaving out what is not a final release."""
    return max((v for v in versions if _numbers(v)), key=_numbers, default=None)


def older(one: str | None, other: str | None) -> bool:
    if not one or not other:
        return False
    a, b = _numbers(one), _numbers(other)
    return a < b if a and b else False


def _line(spl: dict, published: dict, framework: str | None, cli: str | None) -> Line:
    releases = spl.get("releases") or []
    if not releases:
        return Line(spl["name"], None)
    release = releases[0]
    behind = [
        Behind(name, release[key], newest)
        for name, key, newest in (
            ("framework", "framework", framework),
            ("CLI", "cli", cli),
        )
        if older(release.get(key), newest)
    ]
    held = spl.get("held") or {}
    had = set()
    for feature in release["features"]:
        had.add(feature["package"])
        newest = published.get(feature["package"])
        if older(feature["version"], newest):
            out = held.get(short_name(feature["package"])) or {}
            why = ""
            if same(out.get("version"), newest):
                why = "does not pass " + (out.get("tests") or ["with the rest"])[0]
                if out.get("waits"):
                    why = f"changes its model, splent spl:release {spl['name']}"
            behind.append(Behind(feature["short"], feature["version"], newest, why))
    model = (spl.get("model") or {}).get("features") or {}
    waiting = sorted(
        short_name(package)
        for f in model.values()
        if (package := f.get("package")) and package not in had
    )
    return Line(
        spl["name"],
        release["version"],
        release.get("framework"),
        release.get("cli"),
        behind,
        waiting,
    )


def _product(entry: dict, spls: dict) -> Product:
    pin = entry.get("spl") or {}
    releases = (spls.get(pin.get("name")) or {}).get("releases") or []
    followed = next((r for r in releases if r["version"] == pin.get("release")), None)
    own = []
    if followed:
        at = {f["package"]: f["version"] for f in followed["features"]}
        own = [
            Behind(f["short"], f["version"], at[f["package"]])
            for f in entry.get("features") or []
            if f.get("version")
            and f["package"] in at
            and not same(f["version"], at[f["package"]])
        ]
    return Product(
        entry["name"],
        entry.get("version"),
        pin.get("name"),
        pin.get("release"),
        releases[0]["version"] if releases else None,
        (followed or {}).get("framework"),
        (followed or {}).get("cli"),
        own,
    )


def read(index: dict, framework: str | None, cli: str | None) -> Status:
    """The status *index* describes. *framework* and *cli* are the newest
    published ones, ``None`` when they are not known."""
    spls = {spl["name"]: spl for spl in index.get("spls") or []}
    published = {
        f["repo"]: f["version"] for f in index.get("features") or [] if f.get("version")
    }
    proofs: dict[str, list[Proof]] = {}
    for name, spl in spls.items():
        for release in (spl.get("releases") or [])[:1]:
            for feature in release["features"]:
                proofs.setdefault(feature["package"], []).append(
                    Proof(
                        name,
                        release["version"],
                        feature["version"],
                        release.get("framework"),
                        release.get("cli"),
                    )
                )
    return Status(
        framework,
        cli,
        [_line(spl, published, framework, cli) for spl in spls.values()],
        [_product(p, spls) for p in index.get("products") or []],
        [
            Feature(f["short"], f.get("version"), proofs.get(f["repo"], []))
            for f in sorted(index.get("features") or [], key=lambda f: f["short"])
        ],
    )
