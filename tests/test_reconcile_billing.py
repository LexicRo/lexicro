"""The nightly check: whatever a lost Stripe message left wrong, it puts right."""

import sys
from pathlib import Path

import pytest

from app.billing import sync
from tests.billing_fixtures import (  # noqa: F401
    billing_db, billing_on, event, outbox, stripe,
)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import reconcile_billing  # noqa: E402

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("billing_on")]


@pytest.fixture
def pings(monkeypatch):
    seen = []

    async def ping():
        seen.append(1)

    monkeypatch.setattr(reconcile_billing, "ping", ping)
    return seen


async def tier(db, key):
    return (await db.key_row(key.key_prefix))["tier"]


async def subscriber(db, stripe, sub_id="sub_1", email="ana@example.com", **kw):  # noqa: F811
    key = await db.add_key(email)
    stripe.subscription(sub_id, await db.key_id(key), **kw)
    await sync.sync_subscription(sub_id)
    return key


async def test_missed_payment_is_fixed_and_reported(billing_db, stripe, outbox):
    key = await billing_db.add_key()
    stripe.subscription(key_id=await billing_db.key_id(key))
    report = await reconcile_billing.reconcile()
    assert await tier(billing_db, key) == "starter"
    assert report.checked == 1 and len(report.fixed) == 1 and report.problems == []
    assert len(outbox) == 1 and "sub_1" in outbox[0].text


async def test_missed_cancellation_is_fixed(billing_db, stripe, outbox):
    key = await subscriber(billing_db, stripe)
    stripe.subs["sub_1"]["status"] = "canceled"
    report = await reconcile_billing.reconcile()
    assert await tier(billing_db, key) == "free" and len(report.fixed) == 1


async def test_a_subscription_stripe_cannot_find_is_reported_not_ended(
    billing_db, stripe, outbox
):
    key = await subscriber(billing_db, stripe)
    del stripe.subs["sub_1"]
    report = await reconcile_billing.reconcile()
    assert await tier(billing_db, key) == "starter"
    assert len(report.problems) == 1 and "sub_1" in outbox[0].text


async def test_missed_refund_is_handled(billing_db, stripe, outbox):
    key = await subscriber(billing_db, stripe)
    stripe.refunds["ch_1"] = ("sub_1", "in_1")
    stripe.events.append(event("charge.refunded", {"id": "ch_1", "refunded": True}))
    report = await reconcile_billing.reconcile()
    assert await tier(billing_db, key) == "free" and len(report.fixed) == 1
    [asked] = [c for c in stripe.calls if c[0] == "recent_events"]
    import time

    assert abs(time.time() - 72 * 3600 - asked[2]) < 60


async def test_nothing_to_fix_sends_no_email(billing_db, stripe, outbox):
    await subscriber(billing_db, stripe)
    stripe.events.append(event("charge.refunded", {"id": "ch_9", "refunded": False}))
    report = await reconcile_billing.reconcile()
    assert (report.checked, report.fixed, report.problems) == (1, [], [])
    assert outbox == []


async def test_past_customers_are_not_asked_about_every_night(billing_db, stripe):
    await subscriber(billing_db, stripe)
    stripe.subs["sub_1"]["status"] = "canceled"
    await sync.sync_subscription("sub_1")
    stripe.calls.clear()
    await reconcile_billing.reconcile()
    assert stripe.count("get_subscription") == 0


async def test_one_failure_does_not_stop_the_rest(billing_db, stripe, outbox, pings):
    first = await subscriber(billing_db, stripe, "sub_1")
    second = await subscriber(billing_db, stripe, "sub_2", "bob@example.com")
    for sub in stripe.subs.values():
        sub["status"] = "canceled"
    stripe.failing.add("sub_1")
    assert await reconcile_billing.run() == 1
    assert await tier(billing_db, first) == "starter"
    assert await tier(billing_db, second) == "free"
    assert "sub_1" in outbox[0].text and pings == []


async def test_stripe_down_is_a_problem_not_a_crash(billing_db, stripe, outbox, pings):
    stripe.failing |= {"starter_price_id", "recent_events"}
    assert await reconcile_billing.run() == 1
    assert len(outbox) == 1 and pings == []


async def test_a_clean_run_pings(billing_db, stripe, pings):
    assert await reconcile_billing.run() == 0
    assert pings == [1]


async def test_billing_off_does_nothing(billing_db, stripe, pings, monkeypatch):
    monkeypatch.setenv("BILLING_ENABLED", "")
    assert await reconcile_billing.run() == 0
    assert stripe.calls == [] and pings == []
