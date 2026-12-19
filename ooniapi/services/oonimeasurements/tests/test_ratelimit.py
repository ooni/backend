import itertools
import secrets
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient
from clickhouse_driver import Client as ClickhouseClient
from fastapi.testclient import TestClient
from limits.aio.storage import RedisStorage

from oonimeasurements.common import rate_limit_quotas
from oonimeasurements.common.clickhouse_utils import query_click
from oonimeasurements.common.apiauth.tokens import TOKEN_PREFIX, hash_token
from oonimeasurements.common.config import Settings
from oonimeasurements.common.rate_limit_quotas import RateLimiterMiddleware
from oonimeasurements.main import setup_rate_limiter

from .utils import get_postgresql_url


@pytest.mark.asyncio
async def test_endpoint_limit(valkey_server, app):
    storage = RedisStorage(valkey_server)
    await storage.reset()
    app.add_middleware(
        RateLimiterMiddleware,
        valkey_url=valkey_server,
        rate_limits="10000/day;13000/7day",
        unmetered_pages=[r"/version"],
    )

    mock_current_time = [0]

    def mock_monotonic():
        mock_current_time[0] += 10
        return mock_current_time[0]

    @app.get("/quotatest")
    async def quotatest():
        return {"quota": "test"}

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        with patch("time.perf_counter", side_effect=mock_monotonic):
            resp = await client.get(
                "/quotatest", headers={"X-Forwarded-For": "127.0.0.1"}
            )
            assert resp.status_code == 200
            assert resp.json() == {"quota": "test"}
            initial_quota = int(resp.headers["X-RateLimit-Remaining"])
            assert initial_quota > 0

            for i in range(int(initial_quota / 1000)):
                resp = await client.get(
                    "/quotatest", headers={"X-Forwarded-For": "127.0.0.1"}
                )
                assert int(resp.headers["X-RateLimit-Remaining"]) < initial_quota
                assert resp.status_code == 200

            resp = await client.get(
                "/quotatest", headers={"X-Forwarded-For": "127.0.0.1"}
            )
            assert resp.status_code == 429

            resp = await client.get(
                "/version", headers={"X-Forwarded-For": "127.0.0.1"}
            )
            assert resp.status_code == 200


@pytest.mark.asyncio
async def test_10_per_minute(valkey_server, app):
    storage = RedisStorage(valkey_server)
    await storage.reset()
    app.add_middleware(
        RateLimiterMiddleware,
        valkey_url=valkey_server,
        rate_limits="10/minute;10000/day;13000/7day",
        whitelisted_ipaddrs=["123.45.6.7"],
    )

    @app.get("/slow_response")
    async def slow_response():
        return {"quota": "test"}

    # The middleware charges 1 unit per 10 ms of request time, so with the
    # real clock a slow CI runner could charge 4 or 5 units per request and
    # use up the 10/minute quota in three. Its clock here advances 25 ms
    # between a request's start and its response: every request costs 2.
    clock = itertools.count(step=0.025)
    fake_time = SimpleNamespace(perf_counter=lambda: next(clock))

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        with patch.object(rate_limit_quotas, "time", fake_time):
            for expected in (8, 6, 4):
                resp = await client.get(
                    "/slow_response", headers={"X-Forwarded-For": "127.0.0.1"}
                )
                assert resp.status_code == 200
                assert int(resp.headers["X-RateLimit-Remaining"]) == expected

        for _ in range(5):
            resp = await client.get(
                "/version", headers={"X-Forwarded-For": "123.45.6.7"}
            )
            # no rate limit, no header
            assert "x-ratelimit-remaining" not in resp.headers.keys()
            assert resp.status_code == 200


def _client_ipaddr(xff=None, client=("10.0.0.1", 1234), **kwargs):
    middleware = RateLimiterMiddleware(app=None, valkey_url="memory", **kwargs)
    headers = [(b"x-forwarded-for", v.encode()) for v in (xff or [])]
    scope = {"type": "http", "method": "GET", "path": "/", "headers": headers, "client": client}
    return middleware.get_client_ipaddr(scope, None)


def test_client_ipaddr_is_the_address_appended_by_the_proxy():
    # the ALB (xff_header_processing.mode = append) and the gateway append
    # the address they saw to whatever X-Forwarded-For the client sent
    assert _client_ipaddr(["198.51.100.7"]) == "198.51.100.7"
    assert _client_ipaddr(["203.0.113.9, 198.51.100.7"]) == "198.51.100.7"
    # several X-Forwarded-For headers count as one list, in order
    assert _client_ipaddr(["203.0.113.9", "198.51.100.7"]) == "198.51.100.7"
    # without the header, the peer address
    assert _client_ipaddr() == "10.0.0.1"


def test_client_ipaddr_skips_trusted_proxies():
    # a request forwarded by another proxy (e.g. the legacy API host) before
    # the ALB: skip the proxies we trust, from the right
    xff = ["203.0.113.9, 192.0.2.10"]
    assert _client_ipaddr(xff) == "192.0.2.10"
    assert _client_ipaddr(xff, trusted_proxies=["192.0.2.10"]) == "203.0.113.9"
    assert _client_ipaddr(xff, trusted_proxies=["192.0.2.0/24"]) == "203.0.113.9"


def test_whitelist_applies_to_the_appended_address_only():
    middleware = RateLimiterMiddleware(app=None, valkey_url="memory", whitelisted_ipaddrs=["5.9.112.244"])
    scope = {"type": "http", "method": "GET", "path": "/", "client": ("10.0.0.1", 1234),
             "headers": [(b"x-forwarded-for", b"5.9.112.244, 198.51.100.7")]}
    assert middleware.get_client_ipaddr(scope, None) == "198.51.100.7"
    assert not middleware.is_ip_whitelisted("198.51.100.7")


def test_client_ipaddr_fails_on_an_entry_our_proxy_should_not_write():
    from oonimeasurements.common.utils import InvalidForwardedFor
    # e.g. the ALB's xff_client_port setting turned on
    with pytest.raises(InvalidForwardedFor):
        _client_ipaddr(["203.0.113.9, 198.51.100.7:51234"])
    # a chain of only trusted proxies doesn't say who the client is
    with pytest.raises(InvalidForwardedFor):
        _client_ipaddr(["192.0.2.10"], trusted_proxies=["192.0.2.0/24"])


def add_token(postgresql, user_id: str, expires_at=None) -> str:
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    postgresql.execute(
        "INSERT INTO apitoken (token_hash, user_id, expires_at) VALUES (%s, %s, %s)",
        (hash_token(token), user_id, expires_at),
    )
    postgresql.commit()
    return token


def get_token_usage(clickhouse_url: str, user_id: str):
    with ClickhouseClient.from_url(clickhouse_url) as click:
        click.execute("SYSTEM FLUSH ASYNC INSERT QUEUE")
        return query_click(
            click,
            "SELECT method, route, status_code, token_hash_prefix FROM api_token_usage WHERE user_id = %(user_id)s",
            {"user_id": user_id},
        )


def test_api_token_unlimited_and_recorded(token_client, postgresql, db):
    user_id = "user-" + secrets.token_hex(4)
    token = add_token(postgresql, user_id)
    headers = {"Authorization": f"Bearer {token}"}

    for i in range(5):
        resp = token_client.get(f"/tokentest/{i}", headers=headers)
        assert resp.status_code == 200
        assert "x-ratelimit-remaining" not in resp.headers

    rows = get_token_usage(db, user_id)
    assert len(rows) == 5
    for row in rows:
        assert row == {
            "method": "GET",
            "route": "/tokentest/{param}",
            "status_code": 200,
            "token_hash_prefix": hash_token(token)[:8],
        }


def test_api_token_usage_recorded_on_error(token_app, postgresql, db):
    @token_app.get("/tokenerror")
    async def tokenerror():
        raise RuntimeError("boom")

    user_id = "user-" + secrets.token_hex(4)
    token = add_token(postgresql, user_id)
    client = TestClient(token_app, raise_server_exceptions=False)
    resp = client.get("/tokenerror", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 500

    rows = get_token_usage(db, user_id)
    assert len(rows) == 1
    assert rows[0]["route"] == "/tokenerror"
    assert rows[0]["status_code"] == 500


def test_api_token_invalid(token_client, postgresql):
    past = datetime.now(timezone.utc) - timedelta(days=1)
    future = datetime.now(timezone.utc) + timedelta(days=1)
    expired = add_token(postgresql, "expired-user", expires_at=past)
    valid = add_token(postgresql, "valid-user", expires_at=future)

    def get(token):
        # Rejected tokens use IP quota, so each request uses a fresh address
        headers = {
            "Authorization": f"Bearer {token}",
            "X-Forwarded-For": "10." + ".".join(str(secrets.randbelow(256)) for _ in range(3)),
        }
        return token_client.get("/tokentest/x", headers=headers)

    for token in (expired, TOKEN_PREFIX + "unknown"):
        assert get(token).status_code == 401

    assert get(valid).status_code == 200

    # Revoking is picked up once the cache entry expires (ttl=0 here)
    postgresql.execute(
        "UPDATE apitoken SET expires_at = %s WHERE token_hash = %s",
        (past, hash_token(valid)),
    )
    postgresql.commit()
    assert get(valid).status_code == 401


def test_api_token_invalid_uses_ip_quota(token_client):
    headers = {"Authorization": f"Bearer {TOKEN_PREFIX}unknown"}
    assert token_client.get("/tokentest/x", headers=headers).status_code == 401
    # The quota (1/minute) is used up, so bad tokens don't reach the database
    assert token_client.get("/tokentest/x", headers=headers).status_code == 429
    # And it's the same quota as requests without a token
    assert token_client.get("/tokentest/x").status_code == 429


def test_api_token_header_variants(token_client, postgresql):
    token = add_token(postgresql, "variants-user")
    for header in (f"bearer {token}", f"BEARER {token}", f"Bearer  {token} "):
        resp = token_client.get("/tokentest/x", headers={"Authorization": header})
        assert resp.status_code == 200, header
        # Unlimited token path, not IP limits
        assert "x-ratelimit-remaining" not in resp.headers


def test_non_api_token_bearer_uses_ip_limits(token_app, client):
    resp = client.get(
        "/tokentest/x",
        headers={
            "Authorization": "Bearer some.jwt.token",
            # A fresh address, so no quota is left over from other tests
            "X-Forwarded-For": "10." + ".".join(str(secrets.randbelow(256)) for _ in range(3)),
        },
    )
    assert resp.status_code == 200
    assert "x-ratelimit-remaining" in resp.headers


def test_api_token_db_down(app, valkey_server):
    """
    If unable to authenticate tokens, return a server error
    """
    app.add_middleware(
        RateLimiterMiddleware,
        valkey_url=valkey_server,
        rate_limits="1/minute",
        postgresql_url="postgresql://bad:bad@localhost:1/bad",
    )

    headers = {
        "Authorization": f"Bearer {TOKEN_PREFIX}abc",
        "X-Forwarded-For": "10." + ".".join(str(secrets.randbelow(256)) for _ in range(3)),
    }
    with TestClient(app, headers=headers) as client:
        assert client.get("/version").status_code == 503
        # The failed lookup used up the IP quota
        assert client.get("/version").status_code == 429


def test_api_token_cached(app, client, valkey_server, postgresql):
    """
    Due to our cache implementation, some requests might pass even when the
    tokens are expired or removed.

    This test documents that behavior.
    """
    app.add_middleware(
        RateLimiterMiddleware,
        valkey_url=valkey_server,
        postgresql_url=get_postgresql_url(postgresql),
        api_token_cache_ttl=60,
    )
    token = add_token(postgresql, "cached-user")
    headers = {"Authorization": f"Bearer {token}"}

    resp = client.get("/version", headers=headers)
    assert resp.status_code == 200

    # Served from memory even after the token is gone from the database
    postgresql.execute("DELETE FROM apitoken WHERE token_hash = %s", (hash_token(token),))
    postgresql.commit()
    resp = client.get("/version", headers=headers)
    assert resp.status_code == 200


@pytest.mark.parametrize("enabled,rows", [("true", 1), ("false", 0)])
def test_api_token_usage_enabled_flag(
    app, valkey_server, postgresql, db, monkeypatch, enabled, rows
):
    monkeypatch.setenv("API_TOKEN_USAGE_ENABLED", enabled)
    settings = Settings(
        valkey_url=valkey_server,
        postgresql_url=get_postgresql_url(postgresql),
        clickhouse_url=db,
    )
    setup_rate_limiter(app, settings)

    user_id = "user-" + secrets.token_hex(4)
    token = add_token(postgresql, user_id)
    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as client:
        assert client.get("/version").status_code == 200

    assert len(get_token_usage(db, user_id)) == rows
