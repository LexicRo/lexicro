"""Paying for Starter: the confirm page, Stripe, the way back, and the webhook."""

import asyncio
import html
import re

import pytest

from app.billing import stripe_api
from app.billing.config import START_NOW_TEXT
from tests.billing_fixtures import (  # noqa: F401
    billing_db, billing_on, csrf_in, dumps, event, outbox, sign, sign_in, stripe, web,
)
from tests.test_key_replace import call

pytestmark = pytest.mark.asyncio


def words(response) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", response.text))


@pytest.fixture
def buyer(web, billing_db, stripe, outbox):  # noqa: F811
    """A signed-in customer with one free key."""

    class Buyer:
        async def start(self, **key):
            self.key = await billing_db.add_key(**key)
            self.key_id = await billing_db.key_id(self.key)
            await sign_in(web, outbox)
            outbox.clear()
            listing = await web.get("/manage/replace", params={"key": self.key_id})
            self.csrf = csrf_in(listing)
            return self

        async def pay_button(self, **change):
            data = {"key": self.key_id, "csrf": self.csrf, "start_now": "yes", **change}
            return await web.post("/manage/upgrade", data=data)

        async def plan(self):
            row = await billing_db.conn.fetchrow(
                "SELECT tier, daily_limit FROM api_keys WHERE id = $1", self.key_id)
            return tuple(row)

    return Buyer()


async def send(web, message, header=None):
    body = dumps(message)
    return await web.post("/billing/stripe", content=body,
                          headers={"Stripe-Signature": header or sign(body)})


# ----------------------------------------------------------------- starting


async def test_confirm_page(web, buyer):
    await buyer.start()
    page = await web.get("/manage/upgrade", params={"key": buyer.key_id})
    assert page.status_code == 200
    assert START_NOW_TEXT in words(page)
    assert buyer.key.key_prefix in page.text and "€9" in words(page)
    assert "checked" not in page.text  # consent is never ticked for them


async def test_checkout_starts(web, buyer, billing_db, stripe):
    await buyer.start()
    response = await buyer.pay_button()
    assert response.status_code == 303
    assert response.headers["location"] == "https://checkout.stripe.test/cs_1"
    row = await billing_db.conn.fetchrow("SELECT * FROM checkouts")
    assert (row["stripe_session_id"], row["api_key_id"], row["state"]) == (
        "cs_1", buyer.key_id, "open")
    assert row["start_now_at"] is not None and row["start_now_version"] == "2026-12-29"
    [made] = [c for c in stripe.calls if c[0] == "create_checkout"]
    assert made[1:] == (
        buyer.key_id, "price_starter",
        "https://api.lexicro.com/upgrade/done?session_id={CHECKOUT_SESSION_ID}",
        "https://api.lexicro.com/manage/keys",
    )
    assert await buyer.plan() == ("free", 1000)  # nothing paid yet


async def test_box_must_be_ticked(buyer, stripe):
    await buyer.start()
    response = await buyer.pay_button(start_now="")
    assert response.status_code == 400
    assert START_NOW_TEXT in words(response) and csrf_in(response) == buyer.csrf
    assert stripe.calls == []


@pytest.mark.parametrize("other,status", [
    ({"email": "bob@example.com"}, 404),
    ({"revoked": True}, 404),
    ({"tier": "starter", "daily_limit": 10000}, 409),
    ({"tier": "partner", "daily_limit": 10000}, 409),
    ({"tier": "partner", "daily_limit": 50000}, 409),
], ids=["someone-elses", "revoked", "starter", "at-10000", "above"])
async def test_checkout_refused(web, buyer, billing_db, stripe, other, status):
    await buyer.start()
    key_id = await billing_db.key_id(await billing_db.add_key(**other))
    assert (await web.get("/manage/upgrade", params={"key": key_id})).status_code == status
    assert (await buyer.pay_button(key=key_id)).status_code == status
    assert stripe.calls == []


async def test_checkout_needs_the_form_token(buyer, stripe):
    await buyer.start()
    assert (await buyer.pay_button(csrf="0" * 64)).status_code == 403
    assert stripe.calls == []


async def test_new_checkout_closes_the_old_one(buyer, billing_db, stripe):
    await buyer.start()
    await buyer.pay_button()
    assert (await buyer.pay_button()).headers["location"].endswith("cs_2")
    assert stripe.sessions["cs_1"]["status"] == "expired"
    names = [c[0] for c in stripe.calls]
    assert names.index("expire_checkout") < len(names) - 1 - names[::-1].index("create_checkout")
    states = dict(await billing_db.conn.fetch("SELECT stripe_session_id, state FROM checkouts"))
    assert states == {"cs_1": "expired", "cs_2": "open"}


async def test_two_clicks_at_once_leave_one_open(buyer, stripe):
    await buyer.start()
    await asyncio.gather(buyer.pay_button(), buyer.pay_button())
    assert [s["status"] for s in stripe.sessions.values()].count("open") == 1


async def test_a_checkout_stripe_already_closed_is_no_obstacle(buyer, stripe):
    await buyer.start()
    await buyer.pay_button()
    stripe.sessions["cs_1"]["status"] = "expired"
    assert (await buyer.pay_button()).status_code == 303
    del stripe.sessions["cs_2"]
    stripe.failing.add("expire_checkout")
    assert (await buyer.pay_button()).status_code == 303


async def test_back_button_after_paying_does_not_sell_twice(buyer, stripe):
    await buyer.start()
    await buyer.pay_button()
    stripe.pay("cs_1")
    response = await buyer.pay_button()
    assert response.status_code == 409 and "already" in words(response)
    assert stripe.count("create_checkout") == 1
    assert await buyer.plan() == ("starter", 10000)


async def test_back_button_while_the_payment_is_pending(buyer, stripe):
    await buyer.start()
    await buyer.pay_button()
    stripe.pay("cs_1", status="incomplete")
    stripe.sessions["cs_1"]["payment_status"] = "unpaid"
    response = await buyer.pay_button()
    assert response.status_code == 409 and "being confirmed" in words(response)
    assert stripe.count("create_checkout") == 1


async def test_can_buy_again_after_an_ended_subscription(web, buyer, stripe):
    await buyer.start()
    await buyer.pay_button()
    stripe.pay("cs_1")
    await web.get("/upgrade/done", params={"session_id": "cs_1"})
    stripe.subs["sub_1"]["status"] = "canceled"
    await send(web, event("customer.subscription.deleted", {"id": "sub_1"}))
    assert (await buyer.pay_button()).status_code == 303


async def test_stripe_down_shows_a_plain_page(buyer, billing_db, stripe):
    await buyer.start()
    stripe.failing.add("create_checkout")
    response = await buyer.pay_button()
    assert response.status_code == 503
    assert "contact@lexicro.com" in response.text and "StripeError" not in response.text
    assert await billing_db.conn.fetchval("SELECT count(*) FROM checkouts") == 0


async def test_slow_stripe_does_not_stall_the_api(buyer, stripe, monkeypatch):
    await buyer.start()
    waiting = asyncio.Event()
    create = stripe.create_checkout

    async def slow(*args):
        waiting.set()
        await asyncio.sleep(2)
        return await create(*args)

    monkeypatch.setattr(stripe_api, "create_checkout", slow)
    click = asyncio.create_task(buyer.pay_button())
    await asyncio.wait_for(waiting.wait(), timeout=5)
    assert await asyncio.wait_for(call(buyer.key.secret), timeout=1) == 200
    assert (await click).status_code == 303


# ----------------------------------------------------------------- the way back


async def test_done_page_applies_a_payment_the_webhook_has_not(web, buyer, stripe):
    await buyer.start()
    await buyer.pay_button()
    stripe.pay("cs_1")
    web.cookies.clear()  # the page session may well have run out meanwhile
    done = await web.get("/upgrade/done", params={"session_id": "cs_1"})
    assert done.status_code == 200
    assert buyer.key.key_prefix in done.text and "10,000 requests a day" in words(done)
    assert await buyer.plan() == ("starter", 10000)


async def test_done_page_before_the_payment_clears(web, buyer, stripe):
    await buyer.start()
    await buyer.pay_button()
    page = await web.get("/upgrade/done", params={"session_id": "cs_1"})
    assert "still being confirmed" in words(page)
    assert await buyer.plan() == ("free", 1000)


async def test_done_page_when_stripe_is_down_shows_what_we_know(web, buyer, stripe):
    await buyer.start()
    await buyer.pay_button()
    stripe.pay("cs_1")
    await send(web, event("customer.subscription.created", {"id": "sub_1"}))
    stripe.failing.add("get_checkout")
    page = await web.get("/upgrade/done", params={"session_id": "cs_1"})
    assert page.status_code == 200 and "10,000 requests a day" in words(page)


async def test_done_page_for_an_unknown_checkout(web, stripe):
    for query in ({}, {"session_id": "cs_nope"}, {"session_id": "a\x00b"}):
        assert (await web.get("/upgrade/done", params=query)).status_code == 404
    assert stripe.calls == []


# ----------------------------------------------------------------- webhook


async def test_webhook_applies_a_payment(web, buyer, stripe):
    await buyer.start()
    await buyer.pay_button()
    stripe.pay("cs_1")
    response = await send(web, event("checkout.session.completed", stripe.sessions["cs_1"]))
    assert response.status_code == 200
    assert await buyer.plan() == ("starter", 10000)


async def test_webhook_refuses_a_forged_message(web, stripe):
    message = event("customer.subscription.created", {"id": "sub_1"})
    assert (await send(web, message, header="t=1,v1=00")).status_code == 400
    assert (await web.post("/billing/stripe", content=dumps(message))).status_code == 400
    assert stripe.calls == []


async def test_webhook_asks_for_a_retry_when_stripe_fails(web, buyer, stripe):
    await buyer.start()
    await buyer.pay_button()
    stripe.pay("cs_1")
    message = event("checkout.session.completed", stripe.sessions["cs_1"])
    stripe.failing.add("get_subscription")
    assert (await send(web, message)).status_code == 500
    stripe.failing.clear()
    assert (await send(web, message)).status_code == 200
    assert await buyer.plan() == ("starter", 10000)


async def test_webhook_needs_no_api_key_and_uses_no_quota(web, billing_db, stripe):
    assert (await send(web, event("invoice.created", {"id": "in_1"}))).status_code == 200
    assert await billing_db.conn.fetchval("SELECT count(*) FROM usage_daily") == 0
    assert await billing_db.conn.fetchval("SELECT count(*) FROM request_log") == 0


@pytest.mark.parametrize("method,path", [
    ("GET", "/manage/upgrade"), ("POST", "/manage/upgrade"), ("GET", "/upgrade/done"),
    ("POST", "/billing/stripe"), ("GET", "/manage/replace"), ("POST", "/manage/replace"),
])
async def test_nothing_here_exists_while_billing_is_off(web, monkeypatch, method, path):
    monkeypatch.setenv("BILLING_ENABLED", "")
    response = await web.request(method, path)
    assert (response.status_code, response.json()) == (404, {"detail": "Not Found"})


# ------------------------------------------------------------------ under load


async def _others_are_served(billing_db, busy: list) -> None:
    """Someone else's API requests keep being answered until `busy` is done."""
    other = await billing_db.add_key("bob@example.com")
    everything = asyncio.gather(*busy)
    while not everything.done():
        assert await asyncio.wait_for(call(other.secret), timeout=1) == 200
        await asyncio.sleep(0.1)


def slowed(monkeypatch, stripe, name, seconds):
    real = getattr(stripe, name)

    async def slow(*args):
        await asyncio.sleep(seconds)
        return await real(*args)

    monkeypatch.setattr(stripe_api, name, slow)


async def test_many_checkouts_at_once_do_not_stall_the_api(
    buyer, billing_db, stripe, monkeypatch
):
    await buyer.start()
    slowed(monkeypatch, stripe, "create_checkout", 0.25)
    clicks = [asyncio.create_task(buyer.pay_button()) for _ in range(30)]
    await _others_are_served(billing_db, clicks)
    assert {r.status_code for r in await asyncio.gather(*clicks)} == {303}
    assert [s["status"] for s in stripe.sessions.values()].count("open") == 1


async def test_many_clicks_after_paying_do_not_stall_the_api(
    buyer, billing_db, stripe, monkeypatch
):
    await buyer.start()
    await buyer.pay_button()
    stripe.pay("cs_1")
    slowed(monkeypatch, stripe, "expire_checkout", 1)
    clicks = [asyncio.create_task(buyer.pay_button()) for _ in range(30)]
    await _others_are_served(billing_db, clicks)
    assert {r.status_code for r in await asyncio.gather(*clicks)} == {409}


async def test_many_done_pages_do_not_stall_the_api(web, buyer, billing_db, stripe, monkeypatch):
    await buyer.start()
    await buyer.pay_button()
    stripe.pay("cs_1")
    slowed(monkeypatch, stripe, "get_subscription", 0.25)
    pages = [asyncio.create_task(web.get("/upgrade/done", params={"session_id": "cs_1"}))
             for _ in range(30)]
    await _others_are_served(billing_db, pages)
    assert {r.status_code for r in await asyncio.gather(*pages)} == {200}
