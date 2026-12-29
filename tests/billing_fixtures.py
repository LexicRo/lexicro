"""A scratch database and a stand-in for Stripe, shared by the billing tests.

The schema is throwaway, in the DATABASE_URL database, and the search_path is
that schema ALONE: a table missing from it fails loudly instead of falling
through to the developer's own data.
"""

import asyncio
import hashlib
import hmac
import json
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import asyncpg
import httpx
import pytest
import pytest_asyncio
from dotenv import load_dotenv
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from app import database
from app.billing import stripe_api, sync
from app.keys import generate_key
from app.middleware import rate_limit

load_dotenv()
DATABASE_URL = os.getenv("DATABASE_URL", "")
MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"
WEBHOOK_SECRET = "whsec_test"
PRICE = "price_starter"

# As migrations 001 and 002 leave these two tables.
BASE_SCHEMA = """
CREATE TABLE api_keys (
    id           SERIAL PRIMARY KEY,
    email        VARCHAR(255),
    tier         VARCHAR(20) DEFAULT 'free',
    daily_limit  INTEGER DEFAULT 1000,
    active       BOOLEAN DEFAULT TRUE,
    created_at   TIMESTAMPTZ DEFAULT NOW(),
    key_hash     VARCHAR(64) UNIQUE NOT NULL,
    key_prefix   VARCHAR(16),
    label        VARCHAR(100),
    last_used_at TIMESTAMPTZ,
    revoked_at   TIMESTAMPTZ
);
CREATE TABLE request_log (
    id           SERIAL PRIMARY KEY,
    ip_address   VARCHAR(45),
    endpoint     VARCHAR(100),
    requested_at TIMESTAMPTZ DEFAULT NOW(),
    key_hash     VARCHAR(64)
);
"""


class BillingDb:
    def __init__(self, conn, maker, schema):
        self.conn = conn
        self.schema = schema
        self.sessionmaker = maker

    async def add_key(self, email="ana@example.com", tier="free", daily_limit=1000,
                      revoked=False):
        key = generate_key()
        await self.conn.execute(
            "INSERT INTO api_keys (key_hash, key_prefix, email, tier, daily_limit, active, "
            "revoked_at) VALUES ($1, $2, $3, $4, $5, NOT $6, CASE WHEN $6 THEN NOW() END)",
            key.key_hash, key.key_prefix, email, tier, daily_limit, revoked,
        )
        return key

    async def key_row(self, prefix):
        return await self.conn.fetchrow("SELECT * FROM api_keys WHERE key_prefix = $1", prefix)

    async def key_id(self, key) -> int:
        return (await self.key_row(key.key_prefix))["id"]


@pytest_asyncio.fixture
async def billing_db(monkeypatch):
    if not DATABASE_URL:
        pytest.skip("DATABASE_URL not set")
    try:
        conn = await asyncpg.connect(
            DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://", 1), timeout=3
        )
    except Exception as exc:  # noqa: BLE001 -- any failure means "no database here"
        pytest.skip(f"no database reachable: {exc}")
    schema = f"test_billing_{uuid.uuid4().hex[:12]}"
    await conn.execute(f"CREATE SCHEMA {schema}")
    engine = billing_engine = None
    try:
        await conn.execute(f"SET search_path TO {schema}")
        await conn.execute(BASE_SCHEMA)
        for name in ("003_key_requests.sql", "004_usage_daily.sql", "005_billing.sql"):
            await conn.execute((MIGRATIONS / name).read_text(encoding="utf-8"))
        engine = create_async_engine(
            DATABASE_URL, connect_args={"server_settings": {"search_path": schema}}
        )
        # Two pools, as in production: what matters is that one cannot starve the other.
        billing_engine = create_async_engine(
            DATABASE_URL, connect_args={"server_settings": {"search_path": schema}},
            **database.BILLING_POOL,
        )
        maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        monkeypatch.setattr(database, "BillingSessionLocal", sessionmaker(
            billing_engine, class_=AsyncSession, expire_on_commit=False))
        # A semaphore belongs to the event loop that first waited on it; each test has its own.
        monkeypatch.setattr(sync, "CHECKOUTS", asyncio.Semaphore(sync.CHECKOUTS._value))
        monkeypatch.setattr(sync, "SYNCS", asyncio.Semaphore(sync.SYNCS._value))
        monkeypatch.setattr(rate_limit, "AsyncSessionLocal", maker)
        yield BillingDb(conn, maker, schema)
    finally:
        for e in (engine, billing_engine):
            if e is not None:
                await e.dispose()
        await conn.execute(f"DROP SCHEMA {schema} CASCADE")
        await conn.close()


@pytest.fixture
def billing_on(monkeypatch):
    monkeypatch.setenv("BILLING_ENABLED", "true")
    monkeypatch.setenv("STRIPE_SECRET_KEY", "rk_test_dummy")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", WEBHOOK_SECRET)


def sign(payload: bytes, secret: str = WEBHOOK_SECRET, at: int | None = None) -> str:
    t = int(datetime.now(timezone.utc).timestamp()) if at is None else at
    digest = hmac.new(secret.encode(), f"{t}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={t},v1={digest}"


def event(kind: str, obj: dict, event_id: str | None = None) -> dict:
    return {"id": event_id or f"evt_{uuid.uuid4().hex}", "type": kind, "data": {"object": obj}}


def dumps(value: dict) -> bytes:
    return json.dumps(value).encode()


class FakeStripe:
    """Stripe as the code sees it: the public functions of app.billing.stripe_api."""

    def __init__(self):
        self.subs: dict[str, dict] = {}
        self.sessions: dict[str, dict] = {}
        self.refunds: dict[str, tuple[str, str]] = {}   # charge id -> (subscription, invoice)
        self.events: list[dict] = []
        self.calls: list[tuple] = []
        self.failing: set[str] = set()                  # function names, or ids, that fail

    def count(self, name: str) -> int:
        return sum(1 for c in self.calls if c[0] == name)

    def _call(self, name, *args):
        self.calls.append((name, *args))
        if name in self.failing or any(isinstance(a, str) and a in self.failing for a in args):
            raise stripe_api.StripeError("stripe is down", None)

    def subscription(self, sub_id="sub_1", key_id=None, status="active", price=PRICE,
                     cancel_at_period_end=False, days=30, latest_invoice="in_1"):
        end = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=days)
        self.subs[sub_id] = {
            "id": sub_id, "customer": "cus_1", "status": status,
            "cancel_at_period_end": cancel_at_period_end, "latest_invoice": latest_invoice,
            "metadata": {} if key_id is None else {"lexicro_key_id": str(key_id)},
            "items": {"data": [{"current_period_end": int(end.timestamp()),
                                "price": {"id": price, "lookup_key": "starter_monthly"
                                          if price == PRICE else None}}]},
        }
        return self.subs[sub_id]

    async def get_subscription(self, sub_id):
        self._call("get_subscription", sub_id)
        if sub_id not in self.subs:
            raise stripe_api.StripeError("no such subscription", 404)
        return dict(self.subs[sub_id])

    async def list_subscriptions(self, price_id):
        self._call("list_subscriptions", price_id)
        return [dict(s) for s in self.subs.values()
                if s["items"]["data"][0]["price"]["id"] == price_id]

    async def cancel_subscription(self, sub_id):
        self._call("cancel_subscription", sub_id)
        self.subs[sub_id]["status"] = "canceled"
        return dict(self.subs[sub_id])

    async def starter_price_id(self):
        self._call("starter_price_id")
        return PRICE

    async def create_checkout(self, key_id, price_id, success_url, cancel_url):
        self._call("create_checkout", key_id, price_id, success_url, cancel_url)
        sid = f"cs_{self.count("create_checkout")}"
        self.sessions[sid] = {
            "id": sid, "url": f"https://checkout.stripe.test/{sid}", "status": "open",
            "payment_status": "unpaid", "subscription": None,
            "metadata": {"lexicro_key_id": str(key_id)},
        }
        return dict(self.sessions[sid])

    def pay(self, session_id, sub_id="sub_1", **kw):
        s = self.sessions[session_id]
        s.update(status="complete", payment_status="paid", subscription=sub_id)
        return self.subscription(sub_id, int(s["metadata"]["lexicro_key_id"]), **kw)

    async def get_checkout(self, session_id):
        self._call("get_checkout", session_id)
        if session_id not in self.sessions:
            raise stripe_api.StripeError("no such session", 404)
        return dict(self.sessions[session_id])

    async def expire_checkout(self, session_id):
        self._call("expire_checkout", session_id)
        if self.sessions[session_id]["status"] != "open":
            raise stripe_api.StripeError("not open", 400)
        self.sessions[session_id]["status"] = "expired"
        return dict(self.sessions[session_id])

    async def subscription_for_charge(self, charge):
        self._call("subscription_for_charge", charge["id"])
        return self.refunds.get(charge["id"])

    async def get_charge(self, charge_id):
        self._call("get_charge", charge_id)
        return {"id": charge_id}

    async def recent_events(self, types, since):
        self._call("recent_events", tuple(types), since)
        return [e for e in self.events if e["type"] in types]


FAKED = (
    "get_subscription", "list_subscriptions", "cancel_subscription", "starter_price_id",
    "create_checkout", "get_checkout", "expire_checkout", "subscription_for_charge",
    "get_charge", "recent_events",
)


@pytest.fixture
def stripe(monkeypatch):
    fake = FakeStripe()
    for name in FAKED:
        monkeypatch.setattr(stripe_api, name, getattr(fake, name))
    return fake


@pytest.fixture
def outbox(monkeypatch):
    """Every email the code sends, instead of sending it."""
    from app import email as email_module

    sent = []

    async def capture(to, subject, text, html=None):
        sent.append(SimpleNamespace(to=to, subject=subject, text=text, html=html or ""))

    monkeypatch.setattr(email_module, "send_email", capture)
    return sent


# ---------------------------------------------------------------- the pages


@pytest_asyncio.fixture
async def web(billing_db, billing_on):
    """A browser, near enough: keeps cookies, speaks https, follows nothing."""
    from app.main import app

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://testserver"
    ) as client:
        yield client


def link_in(message) -> str:
    """The token in an emailed link."""
    return re.search(r"/manage\?token=([\w-]+)", message.text).group(1)


async def sign_in(web, outbox, email="ana@example.com") -> None:
    await web.post("/upgrade", data={"email": email})
    response = await web.post("/manage", data={"token": link_in(outbox[-1])})
    assert response.status_code == 303, response.text


def csrf_in(response) -> str:
    return re.search(r'name="csrf" value="([0-9a-f]{64})"', response.text).group(1)
