"""The instances of the product (splent_framework.instances): each has a
database and files of its own, so what is done to them is done to all."""

import contextlib
import os
from dataclasses import dataclass, field

import click


def in_each_instance(app, *command: str) -> None:
    """Run the command in every instance. Nothing for a product without
    them, or on a framework from before there were any."""
    try:
        from splent_framework.instances import in_each
    except ImportError:
        return
    failed = in_each(app, *command)
    for name, said in failed.items():
        click.secho(f"  ❌ Instance {name}", fg="red")
        click.echo(said)
    if failed:
        raise click.ClickException(
            f"{command[0]} failed in these instances: {', '.join(failed)}"
        )


def database_name() -> str | None:
    """The database a command is for, for those that do not build the app:
    MARIADB_DATABASE, and that of the instance SPLENT_INSTANCE names."""
    database = os.getenv("MARIADB_DATABASE")
    name = (os.getenv("SPLENT_INSTANCE") or "").strip()
    if not database or not name:
        return database
    try:
        from splent_framework.instances import InstanceError
        from splent_framework.instances.catalog import check_name

        check_name(name)
    except ImportError:
        raise click.ClickException("This framework has no instances.") from None
    except InstanceError as error:
        raise click.ClickException(str(error)) from None
    return f"{database}_{name.replace('-', '_')}"


def is_front(app) -> bool:
    """The app of the product when it has instances: it only keeps the list."""
    try:
        from splent_framework.instances import instances_on
    except ImportError:
        return False
    return instances_on(app) and not app.config.get("SPLENT_INSTANCE")


@dataclass
class Place:
    """Where a product, or one of its instances, keeps what it has."""

    name: str
    uri: str
    storage: str
    about: dict = field(default_factory=dict)

    def begin(self):
        """Nobody writes in it from now on."""

    def upgrade(self):
        """The copy may be from before the last migrations."""
        from splent_cli.commands.database.db_upgrade import _apply, _plan
        from flask import current_app

        plan = _plan(None)
        if plan:
            _apply(current_app, *plan)

    def failed(self, why: str):
        pass

    def done(self):
        pass


class InstancePlace(Place):
    def of(self, known, name: str, wanted: dict | None = None):
        self.known, self.instance, self.wanted = known, name, wanted or {}
        return self

    def begin(self):
        self.known.again(self.instance)

    def upgrade(self):
        from splent_framework.instances.create import upgrade

        upgrade(self.instance)

    def failed(self, why: str):
        self.known.failed(self.instance, why)

    def done(self):
        self.known.ready(self.instance)
        if self.known.current() is None and self.wanted.get("current"):
            self.known.make_current(self.instance)
        here = self.known.get(self.instance)
        if self.wanted.get("closed_at") and not here.current:
            self.known.close(self.instance)


def _place(app, product: str, name: str, about: dict):
    from splent_framework.instances import catalog
    from splent_framework.instances.settings import database_of
    from splent_framework.storage import storage_root

    known = catalog(app)
    uri = database_of(app.extensions["splent_instances"]["uri"], name)
    storage = os.path.join(storage_root(app), "instances", name)
    about = {"product": product, "instance": name, **about}
    return InstancePlace(f"{product}_{name}", uri, storage, about).of(known, name)


def _said(one) -> dict:
    closed = one.closed_at.isoformat() if one.closed_at else None
    return {"title": one.title, "current": one.current, "closed_at": closed}


def instance_places(app, product: str) -> list[Place]:
    """What there is to copy: the product, or each instance people use."""
    from splent_framework.storage import storage_root

    if is_front(app):
        from splent_framework.instances import catalog

        return [
            _place(app, product, one.name, _said(one))
            for one in catalog(app).all()
            if one.serves
        ]
    name = app.config.get("SPLENT_INSTANCE")
    uri, storage = app.config["SQLALCHEMY_DATABASE_URI"], storage_root(app)
    if not name:
        return [Place(product, uri, storage, {"product": product, "instance": None})]
    from splent_framework.instances import catalog

    one = catalog(app).get(name)
    if one is None or not one.serves:
        raise click.ClickException(f"There is no {name} to copy.")
    about = {"product": product, "instance": name, **_said(one)}
    return [Place(f"{product}_{name}", uri, storage, about)]


@contextlib.contextmanager
def restoring(app, product: str, about: dict, name: str | None = None):
    """Where a copy goes. An instance that is not there is made, and leaves
    the list again when nothing was put in it."""
    was = about.get("instance")
    if app.config.get("SPLENT_INSTANCE"):
        raise click.ClickException("Say the instance with --as, not SPLENT_INSTANCE.")
    if not is_front(app):
        if was or name:
            raise click.ClickException(
                "The copy is of an instance, and this product has none "
                "(SPLENT_INSTANCES)."
            )
        [place] = instance_places(app, product)
        yield place
        return
    name = name or was
    if not name:
        raise click.ClickException(
            "The copy is of a product without instances. Say in which one it "
            "goes with --as."
        )
    from splent_framework.instances import InstanceError, catalog
    from splent_framework.instances.create import make_database

    known = catalog(app)
    one = known.get(name)
    try:
        if one is None:
            one = known.add(name, about.get("title") or name)
            try:
                make_database(app, name)
            except BaseException as error:
                known.failed(name, str(error))
                known.forget(name)
                raise
        else:
            # On the list and perhaps lost: it has to be there, full or not.
            with contextlib.suppress(InstanceError):
                make_database(app, name)
    except InstanceError as error:
        raise click.ClickException(str(error)) from None
    place = _place(app, product, name, _said(one))
    place.wanted = about
    yield place
