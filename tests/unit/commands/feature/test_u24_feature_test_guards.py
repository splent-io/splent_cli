"""feature:test refuses production, a non-test database and a TESTING-off app,
reads SPLENT_ENV the way the CLI's own .env parser does, and never prints the
database password."""

from types import SimpleNamespace

import pytest

from splent_cli.commands.feature import feature_test


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def no_container(monkeypatch):
    """No web container answers printenv, so only the .env is read."""
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr(feature_test.subprocess, "run", fake_run)
    return calls


@pytest.fixture
def host(monkeypatch):
    monkeypatch.setenv("SPLENT_CONTAINER", "cli")


def _write_env(workspace, product, text):
    docker = workspace / product / "docker"
    docker.mkdir(parents=True, exist_ok=True)
    (docker / ".env").write_text(text)


def _config(monkeypatch, **values):
    monkeypatch.setattr(feature_test, "_is_prod_active", lambda *a, **k: False)
    monkeypatch.setattr(
        feature_test, "get_current_app_config_value", lambda key: values.get(key)
    )


# ---------------------------------------------------------------------------
# P06-04: production detection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "SPLENT_ENV=prod",
        'SPLENT_ENV="prod"',
        "SPLENT_ENV='prod'",
        "export SPLENT_ENV=prod",
        "SPLENT_ENV=PROD",
        "SPLENT_ENV = prod ",
    ],
)
def test_prod_in_the_product_env_file_is_detected(
    workspace, monkeypatch, host, no_container, line
):
    monkeypatch.setenv("SPLENT_APP", "app")
    _write_env(workspace, "app", f"FOO=1\n{line}\n")

    assert feature_test._is_prod_active() is True


def test_dev_env_file_is_not_prod(workspace, monkeypatch, host, no_container):
    monkeypatch.setenv("SPLENT_APP", "app")
    _write_env(workspace, "app", 'SPLENT_ENV="dev"\n# SPLENT_ENV=prod\n')

    assert feature_test._is_prod_active() is False


def test_prod_reported_by_the_running_container_is_detected(
    workspace, monkeypatch, host
):
    monkeypatch.setenv("SPLENT_APP", "app")
    _write_env(workspace, "app", "SPLENT_ENV=dev\n")
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout=" PROD\n", stderr="")

    monkeypatch.setattr(feature_test.subprocess, "run", fake_run)

    assert feature_test._is_prod_active() is True
    assert calls == [["docker", "exec", "app_web", "printenv", "SPLENT_ENV"]]


def test_inside_the_web_container_its_own_environment_counts(
    workspace, monkeypatch, no_container
):
    monkeypatch.setenv("SPLENT_CONTAINER", "product")
    monkeypatch.setenv("SPLENT_APP", "app")
    monkeypatch.setenv("SPLENT_ENV", "prod")

    assert feature_test._is_prod_active() is True


def test_an_explicit_product_is_checked_not_the_active_one(
    workspace, monkeypatch, host, no_container
):
    monkeypatch.setenv("SPLENT_APP", "app_a")
    _write_env(workspace, "app_a", "SPLENT_ENV=prod\n")
    _write_env(workspace, "app_b", "SPLENT_ENV=dev\n")

    assert feature_test._is_prod_active("app_b") is False
    assert no_container == [["docker", "exec", "app_b_web", "printenv", "SPLENT_ENV"]]
    assert feature_test._is_prod_active("app_a") is True


def test_without_a_product_nothing_is_prod(workspace, host, no_container):
    assert feature_test._is_prod_active() is False
    assert no_container == []


def test_validation_refuses_production(monkeypatch, capsys):
    monkeypatch.setattr(feature_test, "_is_prod_active", lambda *a, **k: True)
    monkeypatch.setattr(
        feature_test,
        "get_current_app_config_value",
        lambda key: pytest.fail("the app must not be built in production"),
    )

    with pytest.raises(SystemExit) as exc:
        feature_test._validate_testing_environment()

    assert exc.value.code == 1
    assert "Cannot run tests in production" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# TESTING flag and unset URI
# ---------------------------------------------------------------------------


def test_testing_off_is_refused_without_the_password(monkeypatch, capsys):
    _config(
        monkeypatch,
        TESTING=False,
        SQLALCHEMY_DATABASE_URI="mysql+pymysql://app:S3cretPa55@app_db:3306/app_db",
    )

    with pytest.raises(SystemExit) as exc:
        feature_test._validate_testing_environment()

    out = capsys.readouterr().out
    assert exc.value.code == 1
    assert "TESTING mode is not active" in out
    assert "S3cretPa55" not in out
    assert "app_db" in out


def test_unset_uri_is_refused(monkeypatch, capsys):
    _config(monkeypatch, TESTING=True, SQLALCHEMY_DATABASE_URI=None)

    with pytest.raises(SystemExit) as exc:
        feature_test._validate_testing_environment()

    assert exc.value.code == 1
    assert "SQLALCHEMY_DATABASE_URI is unset" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# P06-02: the database name, not the whole URI
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "uri",
    [
        "mysql+pymysql://tester:pw@db:3306/innosoft",
        "mysql+pymysql://user:mytestpw@db:3306/innosoft",
        "mysql+pymysql://user:pw@latest-db.internal:3306/innosoft",
    ],
)
def test_guard_ignores_test_in_credentials_and_host(monkeypatch, capsys, uri):
    _config(monkeypatch, TESTING=True, SQLALCHEMY_DATABASE_URI=uri)
    monkeypatch.delenv("MARIADB_DATABASE", raising=False)

    with pytest.raises(SystemExit) as exc:
        feature_test._validate_testing_environment()

    assert exc.value.code == 1
    assert "Non-test database in use" in capsys.readouterr().out


def test_the_development_database_is_refused_even_with_test_in_its_name(
    monkeypatch, capsys
):
    # A product named contest_app, with its test database pointing at dev:
    # the env template puts the product name into user, password, host and
    # database, and "contest" contains "test".
    _config(
        monkeypatch,
        TESTING=True,
        SQLALCHEMY_DATABASE_URI="mysql+pymysql://contest_app_db_user:"
        "contest_app_db_password@contest_app_db:3306/contest_app_db",
    )
    monkeypatch.setenv("MARIADB_DATABASE", "contest_app_db")

    with pytest.raises(SystemExit) as exc:
        feature_test._validate_testing_environment()

    out = capsys.readouterr().out
    assert exc.value.code == 1
    assert "MARIADB_DATABASE" in out


def test_a_test_database_passes(monkeypatch, capsys):
    _config(
        monkeypatch,
        TESTING=True,
        SQLALCHEMY_DATABASE_URI="mysql+pymysql://innosoft:pw@innosoft_db:3306/innosoft_test",
    )
    monkeypatch.setenv("MARIADB_DATABASE", "innosoft")

    feature_test._validate_testing_environment()

    assert capsys.readouterr().out == ""


def test_an_unparseable_uri_is_refused(monkeypatch, capsys):
    _config(monkeypatch, TESTING=True, SQLALCHEMY_DATABASE_URI="not a url test")

    with pytest.raises(SystemExit) as exc:
        feature_test._validate_testing_environment()

    assert exc.value.code == 1
    assert "Non-test database in use" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# P06-03: no password in any message
# ---------------------------------------------------------------------------


def test_guard_error_hides_password(monkeypatch, capsys):
    _config(
        monkeypatch,
        TESTING=True,
        SQLALCHEMY_DATABASE_URI="mysql+pymysql://innosoft:S3cretPa55@innosoft_db:3306/prod",
    )
    monkeypatch.delenv("MARIADB_DATABASE", raising=False)

    with pytest.raises(SystemExit):
        feature_test._validate_testing_environment()

    out = capsys.readouterr().out
    assert "S3cret" not in out
    assert "prod" in out
    assert "innosoft_db" in out


def test_cannot_connect_hides_password(monkeypatch, capsys):
    monkeypatch.setattr(feature_test, "_is_prod_active", lambda *a, **k: False)
    monkeypatch.setenv("MARIADB_PASSWORD", "An0therSecret")

    def boom(key):
        raise RuntimeError(
            "(pymysql.err.OperationalError) Can't connect to "
            "mysql+pymysql://innosoft:S3cretPa55@innosoft_db:3306/innosoft "
            "(password An0therSecret rejected)"
        )

    monkeypatch.setattr(feature_test, "get_current_app_config_value", boom)

    with pytest.raises(SystemExit) as exc:
        feature_test._validate_testing_environment()

    out = capsys.readouterr().out
    assert exc.value.code == 1
    assert "Cannot connect to the test database" in out
    assert "S3cretPa55" not in out
    assert "An0therSecret" not in out
    assert "innosoft_db" in out
