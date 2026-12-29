"""The quota is enforced atomically, against a real Postgres (OQ-002).

These tests drive the real check_rate_limit -- the suite-wide stub in
conftest.py only applies to the shared `client` fixture, which nothing here
uses. Each test gets its own throwaway schema in the DATABASE_URL database,
holding just the tables the limiter touches plus migration 004 applied from
the real file, and drops it afterwards. Nothing touches the dev data.

Skipped, not failed, when no database is reachable: the rest of the suite
does not need one, and neither should a checkout without Postgres.
"""

import asyncio
import os
import uuid
from datetime import date, timedelta, datetime, timezone
from pathlib import Path

import asyncpg
import httpx
import pytest
import pytest_asyncio
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from starlette.requests import Request

from app.keys import generate_key
from app.middleware import rate_limit
from app.middleware.rate_limit import (
    ANONYMOUS_LIMIT,
    check_rate_limit,
    refund_on_server_error,
    refund_quota,
)

load_dotenv()
DATABASE_URL = os.getenv("DATABASE_URL", "")
MIGRATION_004 = (
    Path(__file__).resolve().parent.parent / "migrations" / "004_usage_daily.sql"
)

# The pre-004 shape of the two tables the limiter reads and writes, as
# migrations 001 and 002 leave them (columns the limiter does not use omitted).
BASE_SCHEMA = """
CREATE TABLE api_keys (
    id           SERIAL PRIMARY KEY,
    key_hash     VARCHAR(64) UNIQUE NOT NULL,
    key_prefix   VARCHAR(16),
    tier         VARCHAR(20) DEFAULT 'free',
    daily_limit  INTEGER DEFAULT 1000,
    active       BOOLEAN DEFAULT TRUE,
    last_used_at TIMESTAMPTZ,
    revoked_at   TIMESTAMPTZ
);
CREATE TABLE request_log (
    id           SERIAL PRIMARY KEY,
    key_hash     VARCHAR(64),
    ip_address   VARCHAR(45),
    endpoint     VARCHAR(100),
    requested_at TIMESTAMPTZ DEFAULT NOW()
);
"""


def _plain_dsn() -> str:
    return DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://", 1)


def _today() -> date:
    return datetime.now(timezone.utc).date()


class Scratch:
    """A schema of its own, plus helpers to seed and inspect it."""

    def __init__(self, conn: asyncpg.Connection, schema: str):
        self.conn = conn
        self.schema = schema

    async def add_key(self, daily_limit=1000, active=True, revoked=False, tier="free"):
        key = generate_key()
        await self.conn.execute(
            "INSERT INTO api_keys (key_hash, key_prefix, daily_limit, active, revoked_at, tier) "
            "VALUES ($1, $2, $3, $4, CASE WHEN $5 THEN NOW() END, $6)",
            key.key_hash, key.key_prefix, daily_limit, active, revoked, tier,
        )
        return key

    async def usage(self, tracker: str, day: date | None = None) -> int | None:
        return await self.conn.fetchval(
            "SELECT count FROM usage_daily WHERE tracker = $1 AND day = $2",
            tracker, day or _today(),
        )

    async def logged(self) -> int:
        return await self.conn.fetchval("SELECT COUNT(*) FROM request_log")


async def _open_scratch(apply_004: bool):
    if not DATABASE_URL:
        pytest.skip("DATABASE_URL not set")
    try:
        conn = await asyncpg.connect(_plain_dsn(), timeout=3)
    except Exception as exc:  # noqa: BLE001 -- any failure means "no database here"
        pytest.skip(f"no database reachable: {exc}")
    schema = f"test_quota_{uuid.uuid4().hex[:12]}"
    await conn.execute(f"CREATE SCHEMA {schema}")
    await conn.execute(f"SET search_path TO {schema}")
    await conn.execute(BASE_SCHEMA)
    if apply_004:
        await conn.execute(MIGRATION_004.read_text(encoding="utf-8"))
    return conn, schema


async def _close_scratch(conn, schema):
    await conn.execute(f"DROP SCHEMA {schema} CASCADE")
    await conn.close()


@pytest_asyncio.fixture
async def db(monkeypatch):
    conn, schema = await _open_scratch(apply_004=True)
    # The limiter opens its own sessions through rate_limit.AsyncSessionLocal;
    # point that at an engine pinned to the scratch schema, and created on
    # this test's event loop.
    engine = create_async_engine(
        DATABASE_URL,
        connect_args={"server_settings": {"search_path": schema}},
    )
    monkeypatch.setattr(
        rate_limit,
        "AsyncSessionLocal",
        sessionmaker(engine, class_=AsyncSession, expire_on_commit=False),
    )
    try:
        yield Scratch(conn, schema)
    finally:
        await engine.dispose()
        await _close_scratch(conn, schema)


def _request(api_key: str | None = None, ip: str = "203.0.113.7") -> Request:
    headers = [(b"x-real-ip", ip.encode())]
    if api_key is not None:
        headers.append((b"x-api-key", api_key.encode()))
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/analyze",
            "query_string": b"",
            "headers": headers,
            "client": ("172.18.0.1", 40000),
        }
    )


async def _status(request: Request) -> int:
    try:
        await check_rate_limit(request)
    except HTTPException as exc:
        return exc.status_code
    return 200


# ------------------------------------------------------------------ quotas


@pytest.mark.asyncio
async def test_anonymous_quota_allows_the_limit_then_refuses(db):
    results = [await _status(_request()) for _ in range(ANONYMOUS_LIMIT + 2)]

    assert results == [200] * ANONYMOUS_LIMIT + [429, 429]
    assert await db.usage("ip:203.0.113.7") == ANONYMOUS_LIMIT
    assert await db.logged() == ANONYMOUS_LIMIT  # refused requests are not logged


@pytest.mark.asyncio
async def test_keyed_quota_refuses_with_a_429_naming_the_key_prefix(db):
    key = await db.add_key(daily_limit=3)
    for _ in range(3):
        await check_rate_limit(_request(key.secret))

    with pytest.raises(HTTPException) as exc:
        await check_rate_limit(_request(key.secret))

    assert exc.value.status_code == 429
    assert key.key_prefix in exc.value.detail
    assert "3 requests/day" in exc.value.detail
    assert await db.usage(f"key:{key.key_hash}") == 3  # refusals don't count


@pytest.mark.asyncio
async def test_concurrent_requests_at_the_limit_never_exceed_it(db):
    """The defect OQ-002 found: count-then-insert let concurrent requests
    that all read `limit - 1` pass together. 20 at once against a limit of 5
    must admit exactly 5."""
    key = await db.add_key(daily_limit=5)

    results = await asyncio.gather(
        *(_status(_request(key.secret)) for _ in range(20))
    )

    assert sorted(results) == [200] * 5 + [429] * 15
    assert await db.usage(f"key:{key.key_hash}") == 5
    assert await db.logged() == 5


@pytest.mark.asyncio
async def test_a_zero_limit_refuses_the_first_request(db):
    key = await db.add_key(daily_limit=0)

    assert await _status(_request(key.secret)) == 429
    assert await db.usage(f"key:{key.key_hash}") is None


@pytest.mark.asyncio
async def test_key_and_ip_quotas_are_separate(db):
    key = await db.add_key(daily_limit=2)
    for _ in range(ANONYMOUS_LIMIT):
        await check_rate_limit(_request())  # same IP, no key: uses up the IP quota

    assert await _status(_request()) == 429
    assert await _status(_request(key.secret)) == 200


@pytest.mark.asyncio
async def test_yesterdays_usage_does_not_count_today(db):
    key = await db.add_key(daily_limit=2)
    await db.conn.execute(
        "INSERT INTO usage_daily (tracker, day, count) VALUES ($1, $2, 2)",
        f"key:{key.key_hash}", _today() - timedelta(days=1),
    )

    assert await _status(_request(key.secret)) == 200
    assert await db.usage(f"key:{key.key_hash}") == 1


@pytest.mark.asyncio
async def test_a_used_key_records_last_used(db):
    key = await db.add_key()
    await check_rate_limit(_request(key.secret))

    assert await db.conn.fetchval(
        "SELECT last_used_at IS NOT NULL FROM api_keys WHERE key_hash = $1",
        key.key_hash,
    )


# ----------------------------------------------------------------- refunds
#
# A request the server fails (5xx, or an unhandled exception) gives its quota
# back: the caller did nothing wrong. A client error (4xx) still counts, or a
# caller could probe or hammer the API with malformed requests for free.


def _refund_app() -> FastAPI:
    """The real limiter and the real refund middleware, around stub routes."""
    app = FastAPI()
    app.middleware("http")(refund_on_server_error)
    deps = [Depends(check_rate_limit)]

    @app.post("/ok", dependencies=deps)
    async def ok():
        return {"ok": True}

    @app.post("/crash", dependencies=deps)
    async def crash():
        raise RuntimeError("engine fell over")

    @app.post("/unavailable", dependencies=deps)
    async def unavailable():
        return JSONResponse(status_code=503, content={"detail": "down"})

    @app.post("/bad", dependencies=deps)
    async def bad():
        raise HTTPException(status_code=400, detail="bad input")

    return app


async def _post(app: FastAPI, path: str, api_key: str | None = None) -> int:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    headers = {"X-Real-IP": "203.0.113.7"}
    if api_key is not None:
        headers["X-API-Key"] = api_key
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return (await client.post(path, headers=headers)).status_code


@pytest.mark.asyncio
async def test_an_unhandled_exception_gives_the_request_back(db):
    key = await db.add_key()
    assert await _post(_refund_app(), "/crash", key.secret) == 500
    assert await db.usage(f"key:{key.key_hash}") == 0


@pytest.mark.asyncio
async def test_a_5xx_response_gives_the_request_back(db):
    key = await db.add_key()
    assert await _post(_refund_app(), "/unavailable", key.secret) == 503
    assert await db.usage(f"key:{key.key_hash}") == 0


@pytest.mark.asyncio
async def test_successes_and_client_errors_still_count(db):
    key = await db.add_key()
    app = _refund_app()
    assert await _post(app, "/ok", key.secret) == 200
    assert await _post(app, "/bad", key.secret) == 400
    assert await db.usage(f"key:{key.key_hash}") == 2


@pytest.mark.asyncio
async def test_a_refund_frees_the_last_request_of_the_day(db):
    key = await db.add_key(daily_limit=1)
    app = _refund_app()
    assert await _post(app, "/crash", key.secret) == 500
    assert await _post(app, "/ok", key.secret) == 200
    assert await _post(app, "/ok", key.secret) == 429


@pytest.mark.asyncio
async def test_anonymous_requests_are_refunded_too(db):
    assert await _post(_refund_app(), "/crash") == 500
    assert await db.usage("ip:203.0.113.7") == 0


@pytest.mark.asyncio
async def test_a_refund_never_takes_a_counter_below_zero(db):
    await refund_quota("key:nobody", _today())  # no row at all
    await db.conn.execute(
        "INSERT INTO usage_daily (tracker, day, count) VALUES ('ip:198.51.100.9', $1, 0)",
        _today(),
    )
    await refund_quota("ip:198.51.100.9", _today())
    assert await db.usage("ip:198.51.100.9") == 0
    assert await db.usage("key:nobody") is None


# ---------------------------------------------------------- authentication


@pytest.mark.asyncio
async def test_an_unknown_key_is_401_and_consumes_nothing(db):
    unknown = generate_key()

    with pytest.raises(HTTPException) as exc:
        await check_rate_limit(_request(unknown.secret))

    assert exc.value.status_code == 401
    assert unknown.key_prefix not in exc.value.detail  # never echo an unrecognised key
    assert await db.conn.fetchval("SELECT COUNT(*) FROM usage_daily") == 0


@pytest.mark.asyncio
async def test_a_malformed_key_is_401(db):
    assert await _status(_request("not-a-key")) == 401


@pytest.mark.asyncio
async def test_a_revoked_key_is_401_naming_it(db):
    key = await db.add_key(revoked=True)

    with pytest.raises(HTTPException) as exc:
        await check_rate_limit(_request(key.secret))

    assert exc.value.status_code == 401
    assert "revoked" in exc.value.detail
    assert key.key_prefix in exc.value.detail


@pytest.mark.asyncio
async def test_an_inactive_key_is_401_naming_it(db):
    key = await db.add_key(active=False)

    with pytest.raises(HTTPException) as exc:
        await check_rate_limit(_request(key.secret))

    assert exc.value.status_code == 401
    assert "inactive" in exc.value.detail
    assert await db.usage(f"key:{key.key_hash}") is None


# ------------------------------------------------- what a 429 tells you to do


async def _limit_message(db, api_key=None, tracker=None, used=0) -> str:
    await db.conn.execute(
        "INSERT INTO usage_daily (tracker, day, count) VALUES ($1, $2, $3)",
        tracker, _today(), used,
    )
    with pytest.raises(HTTPException) as exc:
        await check_rate_limit(_request(api_key))
    assert exc.value.status_code == 429
    return exc.value.detail


@pytest.mark.asyncio
@pytest.mark.parametrize("tier,limit", [("free", 1000), ("starter", 10000)])
async def test_the_message_is_unchanged_while_billing_is_off(db, monkeypatch, tier, limit):
    monkeypatch.delenv("BILLING_ENABLED", raising=False)
    key = await db.add_key(limit, tier=tier)
    assert await _limit_message(db, key.secret, f"key:{key.key_hash}", limit) == (
        f"Daily rate limit exceeded for {key.key_prefix} ({limit} requests/day). "
        "Upgrade your plan for a higher limit."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("tier,limit,upgradable", [
    ("free", 1000, True), ("partner", 5000, True),
    ("starter", 10000, False), ("partner", 50000, False),
])
async def test_the_message_fits_the_plan(db, monkeypatch, tier, limit, upgradable):
    monkeypatch.setenv("BILLING_ENABLED", "true")
    key = await db.add_key(limit, tier=tier)
    message = await _limit_message(db, key.secret, f"key:{key.key_hash}", limit)
    assert message.startswith(
        f"Daily rate limit exceeded for {key.key_prefix} ({limit} requests/day). ")
    assert ("https://api.lexicro.com/upgrade" in message) is upgradable
    assert ("get in touch: contact@lexicro.com" in message) is not upgradable
    assert ("pgrade" in message) is upgradable


@pytest.mark.asyncio
async def test_the_anonymous_message_does_not_change(db, monkeypatch):
    monkeypatch.setenv("BILLING_ENABLED", "true")
    assert await _limit_message(db, None, "ip:203.0.113.7", ANONYMOUS_LIMIT) == (
        "Daily rate limit exceeded (10 requests/day). Provide an API key for a higher limit."
    )


# --------------------------------------------------------------- migration


@pytest.mark.asyncio
async def test_migration_004_carries_todays_usage_over():
    """Deploying mid-day must not hand every caller a fresh quota: 004 seeds
    today's counters from request_log. Earlier days are not carried over."""
    conn, schema = await _open_scratch(apply_004=False)
    try:
        key = generate_key()
        await conn.execute(
            "INSERT INTO request_log (key_hash, ip_address, endpoint, requested_at) VALUES "
            "($1, '198.51.100.1', '/analyze', NOW()), "
            "($1, '198.51.100.1', '/analyze', NOW()), "
            "(NULL, '198.51.100.2', '/analyze', NOW()), "
            "(NULL, '198.51.100.2', '/analyze', NOW() - INTERVAL '2 days')",
            key.key_hash,
        )
        await conn.execute(MIGRATION_004.read_text(encoding="utf-8"))

        rows = dict(
            await conn.fetch("SELECT tracker, count FROM usage_daily WHERE day = $1", _today())
        )
        assert rows == {f"key:{key.key_hash}": 2, "ip:198.51.100.2": 1}
        assert await conn.fetchval("SELECT COUNT(*) FROM usage_daily") == 2
    finally:
        await _close_scratch(conn, schema)
