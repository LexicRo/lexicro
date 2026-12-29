"""The Stripe client, its settings, and the billing tables."""

from urllib.parse import parse_qs

import asyncpg
import httpx
import pytest

from app.billing import config, stripe_api
from tests.billing_fixtures import billing_db, sign  # noqa: F401

SECRET = "whsec_test"
BODY = b'{"id":"evt_1"}'
NOW = 1_800_000_000


# ---------------------------------------------------------------- signature


def test_signature_accepts_a_genuine_message():
    header = sign(BODY, SECRET, NOW)
    assert stripe_api.verify_signature(BODY, header, SECRET, now=NOW)
    # During a secret rotation Stripe sends one signature per secret.
    t, good = header.split(",")
    assert stripe_api.verify_signature(BODY, f"{t},v1={'0' * 64},{good}", SECRET, now=NOW)


@pytest.mark.parametrize("payload,header,secret", [
    (b'{"id":"evt_2"}', sign(BODY, SECRET, NOW), SECRET),
    (BODY, sign(BODY, SECRET, NOW), "whsec_other"),
    (BODY, sign(BODY, SECRET, NOW - 301), SECRET),
    (BODY, "", SECRET),
    (BODY, f"t={NOW}", SECRET),
    (BODY, f"t=soon,v1={'0' * 64}", SECRET),
    (BODY, f"t={NOW},v1=\u00e9", SECRET),
    (BODY, sign(BODY, "", NOW), ""),
], ids=["changed", "wrong-secret", "old", "empty", "no-v1", "bad-time", "non-ascii", "no-secret"])
def test_signature_rejects(payload, header, secret):
    assert not stripe_api.verify_signature(payload, header, secret, now=NOW)


# ----------------------------------------------------------------- requests


@pytest.fixture
def http(monkeypatch):
    """Answer Stripe's HTTP API from a function; records every request."""
    monkeypatch.setenv("STRIPE_SECRET_KEY", "rk_test_dummy")
    seen = []

    def install(answer):
        def handle(request):
            seen.append(request)
            status, body = answer(request)
            return httpx.Response(status, json=body)

        monkeypatch.setattr(stripe_api, "_transport", httpx.MockTransport(handle))
        return seen

    return install


@pytest.mark.asyncio
async def test_checkout_request_carries_only_the_key_id(http):
    seen = http(lambda r: (200, {"id": "cs_1", "url": "https://x"}))
    await stripe_api.create_checkout(42, "price_1", "https://ok/{CHECKOUT_SESSION_ID}", "https://no")

    request = seen[0]
    form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
    assert form == {
        "mode": "subscription",
        "line_items[0][price]": "price_1",
        "line_items[0][quantity]": "1",
        "managed_payments[enabled]": "true",
        "metadata[lexicro_key_id]": "42",
        "subscription_data[metadata][lexicro_key_id]": "42",
        "success_url": "https://ok/{CHECKOUT_SESSION_ID}",
        "cancel_url": "https://no",
    }
    assert request.headers["Stripe-Version"] == "2025-03-31.basil"
    assert request.headers["Authorization"] == "Bearer rk_test_dummy"
    assert request.headers["Idempotency-Key"]


@pytest.mark.asyncio
async def test_refunded_charge_finds_its_subscription(http):
    def answer(request):
        if request.url.path == "/v1/invoice_payments":
            assert request.url.params["payment[type]"] == "payment_intent"
            found = request.url.params["payment[payment_intent]"] == "pi_1"
            return 200, {"data": [{"invoice": "in_1"}] if found else [], "has_more": False}
        assert request.url.path == "/v1/invoices/in_1"
        return 200, {"id": "in_1", "parent": {"subscription_details": {"subscription": "sub_1"}}}

    http(answer)
    assert await stripe_api.subscription_for_charge(
        {"id": "ch_1", "payment_intent": "pi_1"}) == ("sub_1", "in_1")
    assert await stripe_api.subscription_for_charge({"id": "ch_2", "payment_intent": "pi_2"}) is None
    assert await stripe_api.subscription_for_charge({"id": "ch_3", "payment_intent": None}) is None


@pytest.mark.asyncio
async def test_list_subscriptions_follows_pages(http):
    def answer(request):
        assert request.url.params["status"] == "all"
        assert request.url.params["price"] == "price_1"
        if "starting_after" not in request.url.params:
            return 200, {"data": [{"id": "sub_1"}, {"id": "sub_2"}], "has_more": True}
        assert request.url.params["starting_after"] == "sub_2"
        return 200, {"data": [{"id": "sub_3"}], "has_more": False}

    http(answer)
    assert [s["id"] for s in await stripe_api.list_subscriptions("price_1")] == [
        "sub_1", "sub_2", "sub_3"]


@pytest.mark.asyncio
async def test_recent_events_asks_for_types_and_time(http):
    seen = http(lambda r: (200, {"data": [], "has_more": False}))
    await stripe_api.recent_events(["charge.refunded"], 123)
    assert seen[0].url.params.get_list("types[]") == ["charge.refunded"]
    assert seen[0].url.params["created[gte]"] == "123"


@pytest.mark.asyncio
async def test_starter_price_is_found_by_lookup_key(http):
    seen = http(lambda r: (200, {"data": [{"id": "price_9"}], "has_more": False}))
    assert await stripe_api.starter_price_id() == "price_9"
    assert seen[0].url.params["lookup_keys[]"] == "starter_monthly"


@pytest.mark.asyncio
async def test_failures_raise_stripe_error(http, monkeypatch):
    http(lambda r: (404, {"error": {"message": "No such subscription"}}))
    with pytest.raises(stripe_api.StripeError) as exc:
        await stripe_api.get_subscription("sub_1")
    assert exc.value.status == 404

    def unreachable(request):
        raise httpx.ConnectError("no route")

    monkeypatch.setattr(stripe_api, "_transport", httpx.MockTransport(unreachable))
    with pytest.raises(stripe_api.StripeError) as exc:
        await stripe_api.get_subscription("sub_1")
    assert exc.value.status is None


@pytest.mark.asyncio
async def test_an_id_from_a_web_address_cannot_reach_another_path(http):
    seen = http(lambda r: (200, {}))
    with pytest.raises(stripe_api.StripeError) as exc:
        await stripe_api.get_checkout("../../subscriptions/sub_1")
    assert exc.value.status == 404
    assert seen == []


# ----------------------------------------------------------------- settings


@pytest.mark.parametrize("missing", ["STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET"])
def test_enabled_without_secrets_refuses_to_start(monkeypatch, missing):
    monkeypatch.setenv("BILLING_ENABLED", "true")
    monkeypatch.setenv("STRIPE_SECRET_KEY", "x")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "x")
    config.check()
    monkeypatch.setenv(missing, "")
    with pytest.raises(RuntimeError, match=missing):
        config.check()


def test_billing_is_off_by_default(monkeypatch):
    for value in (None, "", "false"):
        if value is None:
            monkeypatch.delenv("BILLING_ENABLED", raising=False)
        else:
            monkeypatch.setenv("BILLING_ENABLED", value)
        monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
        assert config.billing_enabled() is False
        config.check()


# ------------------------------------------------------------------- tables


@pytest.mark.asyncio
async def test_one_live_subscription_per_key(billing_db):  # noqa: F811
    key_id = await billing_db.key_id(await billing_db.add_key())
    add = ("INSERT INTO subscriptions (stripe_subscription_id, api_key_id, status) "
           "VALUES ($1, $2, $3)")
    await billing_db.conn.execute(add, "sub_1", key_id, "active")
    await billing_db.conn.execute(add, "sub_0", key_id, "canceled")
    with pytest.raises(asyncpg.UniqueViolationError):
        await billing_db.conn.execute(add, "sub_2", key_id, "past_due")


@pytest.mark.asyncio
async def test_a_key_with_a_subscription_cannot_be_deleted(billing_db):  # noqa: F811
    key_id = await billing_db.key_id(await billing_db.add_key())
    await billing_db.conn.execute(
        "INSERT INTO subscriptions (stripe_subscription_id, api_key_id, status) "
        "VALUES ('sub_1', $1, 'active')", key_id)
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await billing_db.conn.execute("DELETE FROM api_keys WHERE id = $1", key_id)
