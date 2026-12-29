"""Make a key's plan match its Stripe subscription.

Stripe's messages can arrive late, twice, or out of order, so none of them is
believed: each only says which subscription to look at. sync_subscription fetches
its current state and applies that. The webhook, the page a customer returns to
after paying, and the nightly check all go through it, and it can run any number
of times with the same result.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import text

from app import database, email
from app.billing import stripe_api
from app.billing.config import (
    LIVE_STATUSES, STARTER_LIMIT, STARTER_LOOKUP_KEY, STARTER_TIER,
)

logger = logging.getLogger("lexicro.billing")

CHECKOUT_EVENTS = ("checkout.session.completed", "checkout.session.async_payment_succeeded")
SUBSCRIPTION_EVENTS = (
    "customer.subscription.created",
    "customer.subscription.updated",
    "customer.subscription.deleted",
)
REFUND_EVENT = "charge.refunded"

# How many may wait for Stripe at once. Each holds a connection meanwhile, and a
# checkout needs a second one part-way, so the two together must stay well under
# database.BILLING_POOL. Take CHECKOUTS before SYNCS, never the other way round.
CHECKOUTS = asyncio.Semaphore(3)
SYNCS = asyncio.Semaphore(4)

CHECKOUT_LOCK = 0x4C58  # any fixed number: one checkout at a time per key

_MAX_KEY_ID = 2**31 - 1  # api_keys.id is an INTEGER


@dataclass(frozen=True)
class SyncResult:
    outcome: str  # applied | unchanged | unmatched | duplicate | ignored
    key_id: int | None = None
    ended: bool = False


def _is_starter(sub: dict) -> bool:
    return any(
        (item.get("price") or {}).get("lookup_key") == STARTER_LOOKUP_KEY
        for item in sub["items"]["data"]
    )


def _key_id(sub: dict) -> int | None:
    raw = str((sub.get("metadata") or {}).get("lexicro_key_id", ""))
    if not (raw.isascii() and raw.isdigit()) or int(raw) > _MAX_KEY_ID:
        return None
    return int(raw)


def _paid_until(sub: dict) -> datetime | None:
    if sub.get("cancel_at"):  # set to end on a date
        return datetime.fromtimestamp(sub["cancel_at"], timezone.utc)
    # The period lives on the subscription's items, not on the subscription.
    ends = [i["current_period_end"] for i in sub["items"]["data"] if i.get("current_period_end")]
    return datetime.fromtimestamp(max(ends), timezone.utc) if ends else None


async def sync_subscription(sub_id: str) -> SyncResult:
    """Fetch one subscription and apply its state to its key.

    The order matters. The lock comes BEFORE the fetch: two messages handled at
    once would otherwise let the older answer be applied last. And the api_keys
    row is locked only AFTER it: the limiter updates that row on every request,
    so a slow Stripe must never be waited for while holding it.
    """
    async with SYNCS, database.BillingSessionLocal() as db, db.begin():
        await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:s))"), {"s": sub_id})
        # Not found is an error, never "it has ended": Stripe keeps ended
        # subscriptions, so it means we are asking with the wrong Stripe key.
        sub = await stripe_api.get_subscription(sub_id)
        result, problem = await _apply(db, sub)
    if problem:
        await email.alert_admin(f"Subscription {sub_id} needs a look", problem)
    if result.ended:
        await _hand_over(result.key_id, sub_id)
    return result


async def live_for_keys(key_ids: set[int]) -> list[str]:
    """Live Starter subscriptions at Stripe for these keys, held here or not."""
    subs = await stripe_api.list_subscriptions(await stripe_api.starter_price_id())
    return [s["id"] for s in subs if s["status"] in LIVE_STATUSES and _key_id(s) in key_ids]


async def _hand_over(key_id: int, ended: str) -> None:
    """A key's subscription ended. If a second one is still being paid for, the
    key belongs on that one. Best effort: the nightly check does the same."""
    try:
        for sub_id in set(await live_for_keys({key_id})) - {ended}:
            await sync_subscription(sub_id)
    except stripe_api.StripeError:
        logger.exception("could not look for another subscription for key %s", key_id)


async def _apply(db, sub: dict) -> tuple[SyncResult, str | None]:
    sub_id = sub["id"]
    status = sub["status"]
    live = status in LIVE_STATUSES
    held = (await db.execute(
        text("SELECT * FROM subscriptions WHERE stripe_subscription_id = :s"), {"s": sub_id}
    )).first()

    if held is None and not _is_starter(sub):
        return SyncResult("ignored"), None

    key_id = held.api_key_id if held else _key_id(sub)
    key = None
    if key_id is not None:
        key = (await db.execute(
            text("SELECT id, key_prefix, tier, daily_limit, revoked_at FROM api_keys "
                 "WHERE id = :id FOR UPDATE"), {"id": key_id}
        )).first()

    if held is None:
        if not live:
            # Not paid yet, or over before we heard of it: nothing to apply.
            return SyncResult("unchanged", key.id if key else None), None
        if key is None or key.revoked_at is not None:
            return SyncResult("unmatched"), (
                f"Subscription {sub_id} is {status}, but it has no usable API key "
                f"(key id: {(sub.get('metadata') or {}).get('lexicro_key_id', 'none')}).\n"
                "Someone is paying for nothing. Find out who in Stripe, then refund and "
                "cancel it, or attach it to a key."
            )

    was_live = held is not None and held.status in LIVE_STATUSES
    if live and not was_live:
        other = (await db.execute(
            text("SELECT stripe_subscription_id FROM subscriptions WHERE api_key_id = :k "
                 "AND stripe_subscription_id <> :s AND status = ANY(:live)"),
            {"k": key.id, "s": sub_id, "live": list(LIVE_STATUSES)},
        )).scalar()
        if other:
            return SyncResult("duplicate", key.id), (
                f"Key {key.key_prefix} already has subscription {other}, and {sub_id} is a "
                f"second one ({status}).\nCancel {sub_id} in Stripe and refund it."
            )

    paid_until = _paid_until(sub)
    ending = bool(sub.get("cancel_at_period_end") or sub.get("cancel_at"))
    if held and (held.status, held.paid_until, held.cancel_at_period_end) == (
        status, paid_until, ending
    ):
        return SyncResult("unchanged", key.id), None

    values = {
        "s": sub_id, "c": sub.get("customer"), "k": key.id, "st": status,
        "pu": paid_until, "end": ending,
    }
    if held is None:
        # The newest page: only one can be open at a time, and "completed" would
        # find an earlier subscription's if this one's message is still on its way.
        consent = (await db.execute(
            text("SELECT start_now_at, start_now_version FROM checkouts WHERE api_key_id = :k "
                 "AND state <> 'expired' ORDER BY created_at DESC LIMIT 1"), {"k": key.id}
        )).first()
        await db.execute(
            text("INSERT INTO subscriptions (stripe_subscription_id, stripe_customer_id, "
                 "api_key_id, status, paid_until, cancel_at_period_end, start_now_at, "
                 "start_now_version) VALUES (:s, :c, :k, :st, :pu, :end, :at, :ver)"),
            {**values, "at": consent.start_now_at if consent else None,
             "ver": consent.start_now_version if consent else None},
        )
    else:
        await db.execute(
            text("UPDATE subscriptions SET stripe_customer_id = :c, status = :st, "
                 "paid_until = :pu, cancel_at_period_end = :end, updated_at = now() "
                 "WHERE stripe_subscription_id = :s AND api_key_id = :k"), values,
        )

    if live and not was_live:
        # Remember what to go back to only on the way up. Doing it on a repeat
        # would remember Starter itself.
        await db.execute(
            text("UPDATE subscriptions SET restore_tier = :t, restore_limit = :l "
                 "WHERE stripe_subscription_id = :s"),
            {"t": key.tier or "free", "l": key.daily_limit, "s": sub_id},
        )
        await _set_plan(db, key.id, STARTER_TIER, max(key.daily_limit, STARTER_LIMIT))
    elif was_live and not live:
        await _set_plan(db, key.id, held.restore_tier, held.restore_limit)
    return SyncResult("applied", key.id, ended=was_live and not live), None


async def _set_plan(db, key_id: int, tier: str, daily_limit: int) -> None:
    await db.execute(
        text("UPDATE api_keys SET tier = :t, daily_limit = :l WHERE id = :id"),
        {"t": tier, "l": daily_limit, "id": key_id},
    )


async def apply_checkout(session: dict) -> SyncResult | None:
    """A Checkout page's outcome. None if it has produced no subscription."""
    if session.get("status") == "complete":
        async with database.BillingSessionLocal() as db, db.begin():
            await db.execute(
                text("UPDATE checkouts SET state = 'complete' WHERE stripe_session_id = :s"),
                {"s": session["id"]},
            )
    sub_id = session.get("subscription")
    return await sync_subscription(sub_id) if sub_id else None


async def close_checkout(session_id: str) -> dict | None:
    """Close an open Checkout page. If it has been completed, return it instead."""
    try:
        await stripe_api.expire_checkout(session_id)
        return None
    except stripe_api.StripeError:
        pass  # not open any more, or a real failure: look
    try:
        checkout = await stripe_api.get_checkout(session_id)
    except stripe_api.StripeError as exc:
        if exc.status == 404:
            return None
        raise
    if checkout["status"] == "complete":
        return checkout
    if checkout["status"] == "expired":
        return None
    raise stripe_api.StripeError(f"checkout {session_id} is still open and won't close")


async def _apply_refund(charge: dict) -> None:
    """Refunding the current period in full ends the subscription now.

    `refunded` is true only once the whole charge has been given back.
    """
    if not charge.get("refunded"):
        return
    found = await stripe_api.subscription_for_charge(charge)
    if found is None:
        return
    sub_id, invoice_id = found
    sub = await stripe_api.get_subscription(sub_id)
    if not _is_starter(sub) and not await _held(sub_id):
        return
    if sub.get("latest_invoice") != invoice_id:
        return  # an earlier period: the current one is still paid for
    if sub["status"] in LIVE_STATUSES:
        await stripe_api.cancel_subscription(sub_id)
    await sync_subscription(sub_id)


async def _held(sub_id: str) -> bool:
    async with database.BillingSessionLocal() as db:
        return (await db.execute(
            text("SELECT 1 FROM subscriptions WHERE stripe_subscription_id = :s"), {"s": sub_id}
        )).first() is not None


async def handle_event(event: dict) -> None:
    """Act on one Stripe message, once. Raises if it could not be handled, and
    then does not record it, so that Stripe's retry gets another go."""
    async with database.BillingSessionLocal() as db:
        if (await db.execute(
            text("SELECT 1 FROM stripe_events WHERE event_id = :e"), {"e": event["id"]}
        )).first():
            return

    kind, obj = event["type"], event["data"]["object"]
    if kind in CHECKOUT_EVENTS:
        await apply_checkout(obj)
    elif kind in SUBSCRIPTION_EVENTS:
        await sync_subscription(obj["id"])
    elif kind == REFUND_EVENT:
        await _apply_refund(obj)

    async with database.BillingSessionLocal() as db, db.begin():
        await db.execute(
            text("INSERT INTO stripe_events (event_id) VALUES (:e) ON CONFLICT DO NOTHING"),
            {"e": event["id"]},
        )
