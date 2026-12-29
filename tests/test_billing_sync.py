"""A key's plan follows its Stripe subscription, whatever order the news arrives in."""

import asyncio
from datetime import datetime, timezone

import httpx
import pytest

from app import email as email_module
from app.billing import stripe_api, sync
from tests.billing_fixtures import (  # noqa: F401
    billing_db, billing_on, event, outbox, stripe,
)

pytestmark = pytest.mark.asyncio


async def plan(db, key):
    row = await db.key_row(key.key_prefix)
    return row["tier"], row["daily_limit"]


async def held(db, sub_id="sub_1"):
    return await db.conn.fetchrow(
        "SELECT * FROM subscriptions WHERE stripe_subscription_id = $1", sub_id)


async def test_active_subscription_upgrades_the_key(billing_db, stripe, outbox):
    key = await billing_db.add_key()
    key_id = await billing_db.key_id(key)
    ticked = datetime(2026, 12, 30, 9, 0, tzinfo=timezone.utc)
    await billing_db.conn.execute(
        "INSERT INTO checkouts (stripe_session_id, api_key_id, start_now_at, start_now_version) "
        "VALUES ('cs_1', $1, $2, '2026-12-29')", key_id, ticked)
    sub = stripe.subscription(key_id=key_id)

    result = await sync.sync_subscription("sub_1")

    assert (result.outcome, result.key_id) == ("applied", key_id)
    assert await plan(billing_db, key) == ("starter", 10000)
    row = await held(billing_db)
    assert (row["restore_tier"], row["restore_limit"]) == ("free", 1000)
    assert row["paid_until"].timestamp() == sub["items"]["data"][0]["current_period_end"]
    assert (row["start_now_at"], row["start_now_version"]) == (ticked, "2026-12-29")
    assert row["stripe_customer_id"] == "cus_1"
    assert outbox == []


async def test_past_due_keeps_starter(billing_db, stripe):
    key = await billing_db.add_key()
    stripe.subscription(key_id=await billing_db.key_id(key))
    await sync.sync_subscription("sub_1")
    stripe.subs["sub_1"]["status"] = "past_due"
    await sync.sync_subscription("sub_1")
    assert await plan(billing_db, key) == ("starter", 10000)
    assert (await held(billing_db))["status"] == "past_due"


async def test_cancel_at_period_end_keeps_starter(billing_db, stripe):
    key = await billing_db.add_key()
    stripe.subscription(key_id=await billing_db.key_id(key))
    await sync.sync_subscription("sub_1")
    stripe.subs["sub_1"]["cancel_at_period_end"] = True
    assert (await sync.sync_subscription("sub_1")).outcome == "applied"
    assert await plan(billing_db, key) == ("starter", 10000)
    assert (await held(billing_db))["cancel_at_period_end"] is True


@pytest.mark.parametrize("status", ["canceled", "unpaid", "incomplete_expired", "paused"])
async def test_ended_subscription_returns_the_key_to_free(billing_db, stripe, status):
    key = await billing_db.add_key()
    stripe.subscription(key_id=await billing_db.key_id(key))
    await sync.sync_subscription("sub_1")
    stripe.subs["sub_1"]["status"] = status
    await sync.sync_subscription("sub_1")
    assert await plan(billing_db, key) == ("free", 1000)
    row = await billing_db.key_row(key.key_prefix)
    assert row["active"] and row["revoked_at"] is None


async def test_a_special_limit_is_restored(billing_db, stripe):
    key = await billing_db.add_key(tier="partner", daily_limit=5000)
    stripe.subscription(key_id=await billing_db.key_id(key))
    await sync.sync_subscription("sub_1")
    assert await plan(billing_db, key) == ("starter", 10000)
    stripe.subs["sub_1"]["status"] = "canceled"
    await sync.sync_subscription("sub_1")
    assert await plan(billing_db, key) == ("partner", 5000)


async def test_upgrading_never_lowers_a_limit(billing_db, stripe):
    key = await billing_db.add_key(daily_limit=20000)
    stripe.subscription(key_id=await billing_db.key_id(key))
    await sync.sync_subscription("sub_1")
    assert (await plan(billing_db, key))[1] == 20000


async def test_applying_twice_changes_nothing(billing_db, stripe):
    key = await billing_db.add_key()
    stripe.subscription(key_id=await billing_db.key_id(key))
    await sync.sync_subscription("sub_1")
    assert (await sync.sync_subscription("sub_1")).outcome == "unchanged"
    assert (await held(billing_db))["restore_limit"] == 1000


async def test_a_restarted_subscription_upgrades_again(billing_db, stripe):
    key = await billing_db.add_key()
    stripe.subscription(key_id=await billing_db.key_id(key))
    for status, expected in (("active", "starter"), ("paused", "free"), ("active", "starter")):
        stripe.subs["sub_1"]["status"] = status
        await sync.sync_subscription("sub_1")
        assert (await plan(billing_db, key))[0] == expected
    assert (await held(billing_db))["restore_limit"] == 1000


async def test_simultaneous_messages_end_on_the_newer_state(billing_db, stripe, monkeypatch):
    """The first look at Stripe is slow and sees the older state. Applying it
    after the second look would leave a cancelled customer on Starter."""
    key = await billing_db.add_key()
    sub = stripe.subscription(key_id=await billing_db.key_id(key))
    looks = []

    async def look(sub_id):
        looks.append(sub_id)
        if len(looks) == 1:
            await asyncio.sleep(0.4)
            return {**sub, "status": "active"}
        return {**sub, "status": "canceled"}

    monkeypatch.setattr(stripe_api, "get_subscription", look)
    await asyncio.gather(sync.sync_subscription("sub_1"), sync.sync_subscription("sub_1"))
    assert len(looks) == 2
    assert await plan(billing_db, key) == ("free", 1000)


async def test_second_live_subscription_for_a_key_alerts(billing_db, stripe, outbox):
    key = await billing_db.add_key()
    key_id = await billing_db.key_id(key)
    stripe.subscription("sub_1", key_id)
    stripe.subscription("sub_2", key_id)
    await sync.sync_subscription("sub_1")
    result = await sync.sync_subscription("sub_2")
    assert (result.outcome, result.key_id) == ("duplicate", key_id)
    assert await held(billing_db, "sub_2") is None
    assert await plan(billing_db, key) == ("starter", 10000)
    assert len(outbox) == 1
    assert outbox[0].to == "contact@lexicro.com" and "sub_2" in outbox[0].text


@pytest.mark.parametrize("key_id", [None, 999999, "junk", 10**12])
async def test_unknown_key_alerts(billing_db, stripe, outbox, key_id):
    stripe.subscription(key_id=key_id)
    assert (await sync.sync_subscription("sub_1")).outcome == "unmatched"
    assert len(outbox) == 1 and "sub_1" in outbox[0].text


async def test_payment_for_a_revoked_key_alerts(billing_db, stripe, outbox):
    key = await billing_db.add_key(revoked=True)
    stripe.subscription(key_id=await billing_db.key_id(key))
    assert (await sync.sync_subscription("sub_1")).outcome == "unmatched"
    assert len(outbox) == 1


async def test_an_ended_subscription_we_never_held_is_quiet(billing_db, stripe, outbox):
    stripe.subscription(status="canceled")
    await sync.sync_subscription("sub_1")
    assert outbox == []


async def test_another_product_is_ignored(billing_db, stripe, outbox):
    stripe.subscription(price="price_other")
    assert (await sync.sync_subscription("sub_1")).outcome == "ignored"
    assert outbox == []


async def test_not_found_at_stripe_is_an_error_not_a_cancellation(billing_db, stripe):
    """Stripe keeps cancelled subscriptions, so 'not found' means we are asking
    with the wrong key. Nobody may lose the plan they pay for over that."""
    key = await billing_db.add_key()
    stripe.subscription(key_id=await billing_db.key_id(key))
    await sync.sync_subscription("sub_1")
    del stripe.subs["sub_1"]
    with pytest.raises(stripe_api.StripeError):
        await sync.sync_subscription("sub_1")
    assert await plan(billing_db, key) == ("starter", 10000)


# ------------------------------------------------------------------- events


async def test_a_paid_checkout_upgrades_and_closes_it(billing_db, stripe):
    key = await billing_db.add_key()
    key_id = await billing_db.key_id(key)
    await billing_db.conn.execute(
        "INSERT INTO checkouts (stripe_session_id, api_key_id, start_now_at, start_now_version) "
        "VALUES ('cs_1', $1, now(), '2026-12-29')", key_id)
    stripe.subscription(key_id=key_id)
    await sync.handle_event(event("checkout.session.completed", {
        "id": "cs_1", "status": "complete", "subscription": "sub_1"}))
    assert (await plan(billing_db, key))[0] == "starter"
    assert await billing_db.conn.fetchval("SELECT state FROM checkouts") == "complete"


async def test_subscription_events_are_applied(billing_db, stripe):
    key = await billing_db.add_key()
    stripe.subscription(key_id=await billing_db.key_id(key))
    await sync.handle_event(event("customer.subscription.created", {"id": "sub_1"}))
    assert (await plan(billing_db, key))[0] == "starter"
    stripe.subs["sub_1"]["status"] = "canceled"
    await sync.handle_event(event("customer.subscription.deleted", {"id": "sub_1"}))
    assert (await plan(billing_db, key))[0] == "free"


async def _starter(db, stripe, latest="in_2"):
    key = await db.add_key()
    stripe.subscription(key_id=await db.key_id(key), latest_invoice=latest)
    await sync.sync_subscription("sub_1")
    return key


async def test_full_refund_of_current_invoice_cancels(billing_db, stripe):
    key = await _starter(billing_db, stripe)
    stripe.refunds["ch_1"] = ("sub_1", "in_2")
    await sync.handle_event(event("charge.refunded", {"id": "ch_1", "refunded": True}))
    assert stripe.count("cancel_subscription") == 1
    assert await plan(billing_db, key) == ("free", 1000)


@pytest.mark.parametrize("refunded,invoice", [(False, "in_2"), (True, "in_1")],
                         ids=["partial", "older-invoice"])
async def test_other_refunds_change_nothing(billing_db, stripe, refunded, invoice):
    key = await _starter(billing_db, stripe)
    stripe.refunds["ch_1"] = ("sub_1", invoice)
    await sync.handle_event(event("charge.refunded", {"id": "ch_1", "refunded": refunded}))
    assert stripe.count("cancel_subscription") == 0
    assert (await plan(billing_db, key))[0] == "starter"


async def test_a_refund_for_another_product_cancels_nothing(billing_db, stripe):
    stripe.subscription("sub_9", price="price_other", latest_invoice="in_9")
    stripe.refunds["ch_9"] = ("sub_9", "in_9")
    await sync.handle_event(event("charge.refunded", {"id": "ch_9", "refunded": True}))
    assert stripe.count("cancel_subscription") == 0


async def test_an_event_is_handled_once(billing_db, stripe):
    await billing_db.add_key()
    stripe.subscription(status="canceled")
    message = event("customer.subscription.updated", {"id": "sub_1"})
    await sync.handle_event(message)
    await sync.handle_event(message)
    assert stripe.count("get_subscription") == 1


async def test_a_failed_event_can_be_retried(billing_db, stripe):
    key = await billing_db.add_key()
    stripe.subscription(key_id=await billing_db.key_id(key))
    message = event("customer.subscription.created", {"id": "sub_1"})
    stripe.failing.add("get_subscription")
    with pytest.raises(stripe_api.StripeError):
        await sync.handle_event(message)
    stripe.failing.clear()
    await sync.handle_event(message)
    assert (await plan(billing_db, key))[0] == "starter"


async def test_other_events_do_nothing(billing_db, stripe):
    await sync.handle_event(event("invoice.created", {"id": "in_1"}))
    assert stripe.calls == []


# -------------------------------------------------------------------- email


async def test_alert_admin_never_raises(monkeypatch):
    async def broken(*args, **kwargs):
        raise httpx.ConnectError("no route")

    monkeypatch.setattr(email_module, "send_email", broken)
    await email_module.alert_admin("subject", "text")


async def test_verification_email_still_has_both_parts(outbox):
    await email_module.send_verification_email("a@b.co", "Ana", "https://x/verify")
    assert outbox[0].to == "a@b.co"
    assert "https://x/verify" in outbox[0].text and "https://x/verify" in outbox[0].html


# ------------------------------------------------------- found by the review


async def test_a_returning_customer_has_the_new_consent_recorded(billing_db, stripe):
    key = await billing_db.add_key()
    key_id = await billing_db.key_id(key)
    old, new = (datetime(y, 1, 5, tzinfo=timezone.utc) for y in (2027, 2028))
    for session, state, at, version in (("cs_1", "complete", old, "old-text"),
                                        ("cs_2", "open", new, "new-text")):
        await billing_db.conn.execute(
            "INSERT INTO checkouts (stripe_session_id, api_key_id, state, start_now_at, "
            "start_now_version, created_at) VALUES ($1, $2, $3, $4, $5, $4)",
            session, key_id, state, at, version)
    stripe.subscription("sub_2", key_id)
    await sync.sync_subscription("sub_2")  # before checkout.session.completed arrives
    row = await held(billing_db, "sub_2")
    assert (row["start_now_at"], row["start_now_version"]) == (new, "new-text")


async def test_a_second_subscription_takes_over_when_the_first_ends(billing_db, stripe, outbox):
    """They are still paying for the second one."""
    key = await billing_db.add_key()
    key_id = await billing_db.key_id(key)
    stripe.subscription("sub_1", key_id)
    stripe.subscription("sub_2", key_id)
    for sub_id in ("sub_1", "sub_2"):
        await sync.sync_subscription(sub_id)
    stripe.subs["sub_1"]["status"] = "canceled"
    await sync.sync_subscription("sub_1")
    assert await plan(billing_db, key) == ("starter", 10000)
    row = await held(billing_db, "sub_2")
    assert (row["status"], row["restore_limit"]) == ("active", 1000)


async def test_an_ending_is_applied_even_if_the_second_look_fails(billing_db, stripe):
    key = await billing_db.add_key()
    stripe.subscription(key_id=await billing_db.key_id(key))
    await sync.sync_subscription("sub_1")
    stripe.subs["sub_1"]["status"] = "canceled"
    stripe.failing.add("list_subscriptions")
    await sync.sync_subscription("sub_1")
    assert await plan(billing_db, key) == ("free", 1000)


async def test_an_end_date_counts_as_cancelled(billing_db, stripe):
    key = await billing_db.add_key()
    sub = stripe.subscription(key_id=await billing_db.key_id(key))
    sub["cancel_at"] = int(datetime(2027, 3, 1, tzinfo=timezone.utc).timestamp())
    await sync.sync_subscription("sub_1")
    row = await held(billing_db)
    assert row["cancel_at_period_end"] is True
    assert row["paid_until"] == datetime(2027, 3, 1, tzinfo=timezone.utc)
    assert await plan(billing_db, key) == ("starter", 10000)
