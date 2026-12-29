"""manage_keys.py delete and revoke, for people with a paid plan."""

import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import asyncpg
import pytest
from sqlalchemy import text

from app.billing import sync
from tests.billing_fixtures import (  # noqa: F401
    DATABASE_URL, billing_db, billing_on, outbox, stripe,
)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import manage_keys  # noqa: E402

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("billing_on", "outbox")]
ANA = "ana@example.com"


@pytest.fixture
def cli(billing_db, monkeypatch, capsys):  # noqa: F811
    """Run a manage_keys command against the scratch schema; (exit text, output)."""

    async def connect():
        return await asyncpg.connect(
            DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://", 1),
            server_settings={"search_path": billing_db.schema},
        )

    monkeypatch.setattr(manage_keys, "connect", connect)

    async def run(*argv):
        args = manage_keys.build_parser().parse_args(list(argv))
        try:
            await args.fn(args)
            refused = ""
        except SystemExit as exc:
            refused = str(exc)
        return refused, capsys.readouterr().out

    return run


async def subscriber(db, stripe, **kw):  # noqa: F811
    key = await db.add_key(ANA)
    stripe.subscription("sub_1", await db.key_id(key), **kw)
    await sync.sync_subscription("sub_1")
    stripe.calls.clear()
    return key


async def keys_left(db) -> int:
    return await db.conn.fetchval("SELECT count(*) FROM api_keys")


@pytest.mark.parametrize("extra", [[], ["--yes"], ["--yes", "--forfeit-paid-time"]])
async def test_delete_refused_while_subscribed(cli, billing_db, stripe, extra):
    await subscriber(billing_db, stripe)
    refused, _ = await cli("delete", "--email", ANA, *extra)
    assert "cancel first" in refused and "sub_1" in refused
    assert await keys_left(billing_db) == 1
    assert stripe.count("cancel_subscription") == 0


@pytest.mark.parametrize("extra", [[], ["--yes"]])
async def test_delete_with_paid_time_left(cli, billing_db, stripe, extra):
    await subscriber(billing_db, stripe, cancel_at_period_end=True, days=12)
    refused, _ = await cli("delete", "--email", ANA, *extra)
    end = datetime.now(timezone.utc) + timedelta(days=12)
    assert f"{end:%Y-%m-%d}" in refused and "12 days" in refused
    assert "--forfeit-paid-time" in refused
    assert await keys_left(billing_db) == 1


async def test_delete_with_forfeit(cli, billing_db, stripe):
    await subscriber(billing_db, stripe, cancel_at_period_end=True)
    refused, out = await cli("delete", "--email", ANA, "--forfeit-paid-time")
    assert refused == "" and "Nothing deleted" in out
    assert stripe.count("cancel_subscription") == 0 and await keys_left(billing_db) == 1

    refused, out = await cli("delete", "--email", ANA, "--forfeit-paid-time", "--yes")
    assert refused == "" and "deleted for" in out
    assert stripe.subs["sub_1"]["status"] == "canceled"
    assert await keys_left(billing_db) == 0


async def test_nothing_is_deleted_if_stripe_will_not_cancel(cli, billing_db, stripe):
    await subscriber(billing_db, stripe, cancel_at_period_end=True)
    stripe.failing.add("cancel_subscription")
    refused, _ = await cli("delete", "--email", ANA, "--forfeit-paid-time", "--yes")
    assert "Stripe" in refused and await keys_left(billing_db) == 1


async def test_delete_after_the_subscription_ended(cli, billing_db, stripe):
    key = await subscriber(billing_db, stripe)
    stripe.subs["sub_1"]["status"] = "canceled"
    c = billing_db.conn
    await c.execute(
        "INSERT INTO checkouts (stripe_session_id, api_key_id, state, start_now_at, "
        "start_now_version) VALUES ('cs_9', $1, 'complete', now(), 'v')",
        await billing_db.key_id(key))
    await c.execute("INSERT INTO manage_links (email) VALUES ('ana@example.com'), ('bob@b.co')")
    await billing_db.add_key("bob@b.co")
    refused, out = await cli("delete", "--email", "Ana@Example.com", "--yes")
    assert refused == ""
    assert "subscriptions: 1, checkouts: 1, manage_links: 1" in out
    assert await c.fetchval("SELECT count(*) FROM subscriptions") == 0
    assert await c.fetchval("SELECT count(*) FROM checkouts") == 0
    assert await c.fetchval("SELECT string_agg(email, ',') FROM manage_links") == "bob@b.co"
    assert await keys_left(billing_db) == 1


async def test_delete_checks_stripe_first(cli, billing_db, stripe):
    await subscriber(billing_db, stripe)
    stripe.subs["sub_1"]["status"] = "canceled"
    await sync.sync_subscription("sub_1")
    stripe.subs["sub_1"]["status"] = "active"
    refused, _ = await cli("delete", "--email", ANA, "--yes")
    assert "cancel first" in refused and await keys_left(billing_db) == 1


async def test_delete_refused_if_stripe_cannot_be_asked(cli, billing_db, stripe):
    await subscriber(billing_db, stripe)
    stripe.failing.add("get_subscription")
    refused, _ = await cli("delete", "--email", ANA, "--yes")
    assert "Stripe" in refused and await keys_left(billing_db) == 1


async def _open_checkout(db, stripe, key):  # noqa: F811
    session = await stripe.create_checkout(await db.key_id(key), "price_starter", "", "")
    await db.conn.execute(
        "INSERT INTO checkouts (stripe_session_id, api_key_id, start_now_at, start_now_version) "
        "VALUES ($1, $2, now(), 'v')", session["id"], await db.key_id(key))
    return session["id"]


async def test_delete_closes_an_open_payment_page(cli, billing_db, stripe):
    """Or they could pay, a minute later, for a key that is gone."""
    session = await _open_checkout(billing_db, stripe, await billing_db.add_key(ANA))
    refused, _ = await cli("delete", "--email", ANA)
    assert refused == "" and stripe.sessions[session]["status"] == "open"  # a dry run
    refused, _ = await cli("delete", "--email", ANA, "--yes")
    assert refused == "" and stripe.sessions[session]["status"] == "expired"
    assert await keys_left(billing_db) == 0


async def test_delete_notices_a_payment_made_just_now(cli, billing_db, stripe):
    session = await _open_checkout(billing_db, stripe, await billing_db.add_key(ANA))
    stripe.pay(session)
    refused, _ = await cli("delete", "--email", ANA, "--yes")
    assert "cancel first" in refused and await keys_left(billing_db) == 1


async def test_billing_off_still_refuses_a_live_subscription(cli, billing_db, stripe, monkeypatch):
    await subscriber(billing_db, stripe)
    monkeypatch.setenv("BILLING_ENABLED", "")
    refused, _ = await cli("delete", "--email", ANA, "--yes")
    assert "cancel first" in refused and stripe.calls == []


async def test_revoke_warns_about_a_live_subscription(cli, billing_db, stripe):
    key = await subscriber(billing_db, stripe)
    other = await billing_db.add_key("bob@example.com")
    _, out = await cli("revoke", "--prefix", key.key_prefix)
    assert "revoked 1 key(s)" in out and "WARNING" in out and "sub_1" in out
    assert (await billing_db.key_row(key.key_prefix))["revoked_at"] is not None
    _, out = await cli("revoke", "--prefix", other.key_prefix)
    assert "WARNING" not in out


async def test_delete_notices_a_second_subscription(cli, billing_db, stripe):
    """A duplicate is never stored here, but it is still being charged for."""
    key = await subscriber(billing_db, stripe, cancel_at_period_end=True)
    stripe.subscription("sub_2", await billing_db.key_id(key))
    refused, _ = await cli("delete", "--email", ANA, "--forfeit-paid-time", "--yes")
    assert "sub_2" in refused and await keys_left(billing_db) == 1
    assert stripe.count("cancel_subscription") == 0


# ------------------------------------------------ revoking with a page open


async def test_revoke_closes_an_open_payment_page(cli, billing_db, stripe):
    key = await billing_db.add_key(ANA)
    session = await _open_checkout(billing_db, stripe, key)
    other = await _open_checkout(billing_db, stripe, await billing_db.add_key("bob@b.co"))
    _, out = await cli("revoke", "--prefix", key.key_prefix)
    assert stripe.sessions[session]["status"] == "expired"
    assert stripe.sessions[other]["status"] == "open"
    assert "revoked 1 key(s)" in out and "WARNING" not in out


async def test_revoke_waits_for_a_payment_page_being_opened(cli, billing_db, stripe):
    """Started before the key was revoked, recorded after."""
    key = await billing_db.add_key(ANA)
    async with billing_db.sessionmaker() as db, db.begin():
        await db.execute(text("SELECT pg_advisory_xact_lock(:n, :k)"),
                         {"n": sync.CHECKOUT_LOCK, "k": await billing_db.key_id(key)})
        revoking = asyncio.create_task(cli("revoke", "--prefix", key.key_prefix))
        await asyncio.sleep(0.5)
        assert (await billing_db.key_row(key.key_prefix))["revoked_at"] is not None
        assert not revoking.done()
        session = await _open_checkout(billing_db, stripe, key)
    await asyncio.wait_for(revoking, timeout=5)
    assert stripe.sessions[session]["status"] == "expired"


async def test_revoke_reports_a_payment_already_made(cli, billing_db, stripe):
    key = await billing_db.add_key(ANA)
    stripe.pay(await _open_checkout(billing_db, stripe, key))
    _, out = await cli("revoke", "--prefix", key.key_prefix)
    assert "WARNING" in out and "sub_1" in out and "refund" in out


async def test_revoke_works_when_stripe_does_not(cli, billing_db, stripe):
    key = await billing_db.add_key(ANA)
    session = await _open_checkout(billing_db, stripe, key)
    stripe.failing |= {"expire_checkout", "get_checkout"}
    refused, out = await cli("revoke", "--prefix", key.key_prefix)
    assert refused == "" and (await billing_db.key_row(key.key_prefix))["revoked_at"] is not None
    assert "WARNING" in out and session in out


async def test_revoke_without_a_payment_page_never_asks_stripe(cli, billing_db, stripe):
    key = await billing_db.add_key(ANA)
    await cli("revoke", "--prefix", key.key_prefix)
    assert stripe.calls == []
