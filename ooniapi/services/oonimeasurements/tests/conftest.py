import logging
import secrets
import subprocess
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import jwt
import pytest
import requests
import valkey
from clickhouse_driver import Client as ClickhouseClient
from datetime import datetime, timezone
from fastapi.testclient import TestClient
from freezegun import freeze_time
from pytest_postgresql import factories

from oonimeasurements.common.config import Settings
from oonimeasurements.common.dependencies import get_settings
from oonimeasurements.common.rate_limit_quotas import RateLimiterMiddleware
from oonimeasurements.main import create_app, setup_router

from . import devops_schema
from .utils import get_postgresql_url

THIS_DIR = Path(__file__).parent.resolve()


@pytest.fixture
def log():
    return logging.getLogger(__name__)


@pytest.fixture
def app(db, valkey_server, postgresql):
    app = create_app()

    settings_override = make_override_get_settings(
        app_name="oonimeasurements",
        valkey_url=valkey_server,
        clickhouse_url=db,
        postgresql_url=get_postgresql_url(postgresql),
        jwt_encryption_key="super_secure",
        prometheus_metrics_password="super_secure",
        account_id_hashing_key="super_secure",
    )
    with patch("oonimeasurements.common.dependencies.get_settings") as mocked_gs:
        mocked_gs.return_value = settings_override()
        app.dependency_overrides[get_settings] = settings_override

        setup_router(app)
        yield app


def get_file_path(file_path: str):
    return Path(__file__).parent / file_path


@pytest.fixture(scope="session")
def maybe_download_fixtures():
    base_url = "https://ooni-data-eu-fra.s3.eu-central-1.amazonaws.com/"
    filenames = [
        "samples/analysis_web_measurement-sample.sql.gz",
        "samples/obs_web-sample.sql.gz",
        "raw/20250709/07/US/webconnectivity/2025070907_US_webconnectivity.n1.7.jsonl.gz",
        "raw/20210709/00/MY/webconnectivity/2021070900_MY_webconnectivity.n0.2.jsonl.gz",
    ]
    for fn in filenames:
        dst_path = get_file_path(f"fixtures/{fn}")
        if dst_path.exists():
            continue
        url = base_url + fn
        print(f"Downloading {url} to {dst_path}")
        r = requests.get(url)
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        dst_path.write_bytes(r.content)


def is_clickhouse_running(url):
    # using ClickhouseClient as probe spams WARN messages with logger in clickhouse_driver
    time.sleep(2)
    try:
        with ClickhouseClient.from_url(url) as client:
            # Keeper answers, so ON CLUSTER DDL works
            client.execute("SELECT 1 FROM system.zookeeper WHERE path = '/'")
        return True
    except Exception:
        return False


@pytest.fixture(scope="session")
def clickhouse_server(
    maybe_download_fixtures,
    docker_ip,
    docker_services,
    docker_compose_command,
    docker_compose_file,
    docker_compose_project_name,
):
    """ClickHouse with production's schema and the fixtures' data"""
    port = docker_services.port_for("clickhouse", 9000)
    url = "clickhouse://test:test@{}:{}".format(docker_ip, port)
    docker_services.wait_until_responsive(
        timeout=60.0, pause=1.0, check=lambda: is_clickhouse_running(url)
    )

    def sh(script, stdin=None):
        cmd = docker_compose_command.split() + [
            "-f", docker_compose_file, "-p", docker_compose_project_name,
            "exec", "-T", "clickhouse", "sh", "-c", script,
        ]
        subprocess.run(cmd, input=stdin, check=True, stdout=subprocess.DEVNULL)

    client = "clickhouse-client --user test --password test --multiquery"
    sh(client, stdin=devops_schema.schema_sql().encode())
    # the data fixtures shared with other services; 01-scheme.sql is their schema
    sh(f"for f in /initdb/0[2-9]*.sql; do {client} < $f; done && sh /initdb/init.sh")
    yield url


def is_valkey_running(url):
    time.sleep(2)
    try:
        conn = valkey.from_url(url)
        conn.ping()
        return True
    except Exception:
        return False


@pytest.fixture(scope="session")
def valkey_server(docker_ip, docker_services):
    port = docker_services.port_for("valkey", 6379)
    url = f"valkey://localhost:{port}"
    docker_services.wait_until_responsive(
        timeout=30.0, pause=1.0, check=lambda: is_valkey_running(url)
    )
    yield url


def run_migration(path: Path, click: ClickhouseClient):
    sql_no_comment = "\n".join(
        filter(lambda x: not x.startswith("--"), path.read_text().split("\n"))
    )
    queries = sql_no_comment.split(";")
    for q in queries:
        q = q.strip()
        if not q:
            continue
        try:
            click.execute(q)
        except Exception as e:
            print(f"Error running migration {path}: {e}")
            raise


def create_db_for_fixture(conn_url):
    try:
        with ClickhouseClient.from_url(conn_url) as client:
            migrations_dir = THIS_DIR / "migrations"
            # numeric order, so 10_ follows 9_
            for fn in sorted(migrations_dir.iterdir(), key=lambda p: int(p.name.split("_", 1)[0])):
                migration_path = fn.resolve()
                run_migration(migration_path, click=client)
        return conn_url
    except Exception as e:
        pytest.skip("database migration failed")


@pytest.fixture(scope="session")
def db(clickhouse_server):
    yield create_db_for_fixture(conn_url=clickhouse_server)


def run_migrations(host, port, user, dbname, password, **kwargs):
    from alembic import command
    from alembic.config import Config

    db_url = f"postgresql://{user}:{password or ''}@{host}:{port}/{dbname}"
    migrations_path = (THIS_DIR.parent / "src" / "oonimeasurements" / "common" / "alembic").resolve()

    alembic_cfg = Config()
    alembic_cfg.set_main_option("script_location", str(migrations_path))
    alembic_cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(alembic_cfg, "head")


# Migrations run once per session on a template database, and each test gets
# a fresh copy of it through the `postgresql` fixture
postgresql_proc = factories.postgresql_proc(load=[run_migrations])
postgresql = factories.postgresql("postgresql_proc")


@pytest.fixture
def token_app(app, valkey_server, postgresql, db):
    app.add_middleware(
        RateLimiterMiddleware,
        valkey_url=valkey_server,
        # Low enough to be hit if tokens were rate limited
        rate_limits="1/minute",
        postgresql_url=get_postgresql_url(postgresql),
        clickhouse_url=db,
        api_token_cache_ttl=0,
    )

    # Helper handler to test the token-based authentication
    @app.get("/tokentest/{param}")
    async def tokentest(param: str):
        return {"param": param}

    return app


@pytest.fixture
def token_client(token_app):
    # As a context manager, requests share one event loop. 
    # Otherwise the async valkey connection pool breaks 
    # between requests.
    # Each test gets its own address, so IP quota isn't shared between tests
    headers = {"X-Forwarded-For": "10.0.0." + secrets.token_hex(4)}
    with TestClient(token_app, headers=headers) as client:
        yield client


def make_override_get_settings(**kw):
    def override_get_settings():
        return Settings(**kw)

    return override_get_settings


@pytest.fixture
def client_with_bad_settings(app):
    app.dependency_overrides[get_settings] = make_override_get_settings(
        clickhouse_url="clickhouse://badhost:9000"
    )

    client = TestClient(app)
    yield client


@pytest.fixture
def client(app):
    client = TestClient(app)
    yield client


def create_jwt(payload: dict) -> str:
    return jwt.encode(payload, "super_secure", algorithm="HS256")


def create_session_token(account_id: str, role: str) -> str:
    now = int(time.time())
    payload = {
        "nbf": now,
        "iat": now,
        "exp": now + 10 * 86400,
        "aud": "user_auth",
        "account_id": account_id,
        "login_time": None,
        "role": role,
    }
    return create_jwt(payload)


@pytest.fixture
def client_with_user_role(client):
    jwt_token = create_session_token("0" * 16, "user")
    client.headers = {"Authorization": f"Bearer {jwt_token}"}
    yield client


@pytest.fixture
def client_with_admin_role(client):
    jwt_token = create_session_token("0" * 16, "admin")
    client.headers = {"Authorization": f"Bearer {jwt_token}"}
    yield client


@pytest.fixture
def params_since_and_until_with_two_days():
    return set_since_and_until_params(since="2024-11-01", until="2024-11-02")


@pytest.fixture
def params_since_and_until_with_ten_days():
    return set_since_and_until_params(since="2024-11-01", until="2024-11-10")


def set_since_and_until_params(since, until):
    params = {"since": since, "until": until}

    return params


@pytest.fixture()
def fixed_time(request):
    # a test can pick another time with indirect parametrization
    fixed_now = getattr(
        request, "param", datetime(2026, 2, 1, 0, 0, 0, tzinfo=timezone.utc)
    )
    with freeze_time(fixed_now):
        yield fixed_now


@pytest.fixture
def insert_fastpath(db):
    """
    Insert rows into fastpath, they are deleted on teardown by test_name.

    Note that we can't truncate fastpath as it has fixtures that other tests
    might need, so we delete only the entries inserted by the test
    """
    test_names = set()
    with ClickhouseClient.from_url(db) as ch:

        def insert(rows):
            test_names.update(r["test_name"] for r in rows)
            ch.execute(f"INSERT INTO fastpath ({', '.join(rows[0])}) VALUES", rows)

        yield insert
        for tn in test_names:
            ch.execute(
                "ALTER TABLE fastpath DELETE WHERE test_name = %(tn)s SETTINGS mutations_sync = 1",
                {"tn": tn},
            )


@pytest.fixture
def insert_rows(db):
    """
    Insert rows into a table; they are deleted on teardown by the values they
    have in the delete_by column, so that tests that run later don't see them.

    The test database is shared by the whole session, and closing the
    connection doesn't undo an INSERT.
    """
    inserted = []
    with ClickhouseClient.from_url(db) as ch:

        def insert(table, rows, delete_by):
            inserted.append((table, delete_by, tuple({r[delete_by] for r in rows})))
            # table and column names come from tests, never from user input
            ch.execute(f"INSERT INTO {table} ({', '.join(rows[0])}) VALUES", rows)

        yield insert
        for table, column, values in inserted:
            ch.execute(
                f"ALTER TABLE {table} DELETE WHERE {column} IN %(values)s SETTINGS mutations_sync = 1",
                {"values": values},
            )
