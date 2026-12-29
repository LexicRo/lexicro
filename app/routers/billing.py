"""Buying Starter for a key: confirm, pay at Stripe, come back.

Nothing here decides that a key is on Starter. Every route that hears of a
payment asks app.billing.sync to look at the subscription and apply its state.
"""

from __future__ import annotations

import html
import json
import logging
import os

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import text

from app import database
from app.billing import stripe_api, sync
from app.billing.config import (
    START_NOW_TEXT, START_NOW_VERSION, public_base_url, require_billing,
)
from app.manage_session import Session, can_upgrade, check_csrf, my_keys, require_session
from app.pages import BUTTON, KeyId, no_such_key, page

logger = logging.getLogger("lexicro.billing")

router = APIRouter(
    tags=["Billing"], include_in_schema=False, dependencies=[Depends(require_billing)]
)

_CHECKOUT_LOCK = 0x4C58  # any fixed number: one checkout at a time per key
_BACK = f'<a href="/manage/keys" style="{BUTTON}">Back to your keys</a>'


def _confirm(key, session: Session, status: int = 200, missing: bool = False):
    remind = (
        '<p style="margin:0 0 10px;color:#a32d2d;">Tick the box to continue.</p>' if missing else ""
    )
    return page("Upgrade to Starter", f"""
    <p style="margin:0 0 14px;">Upgrade <code>{html.escape(key.key_prefix or "")}…</code> to
    <strong>Starter</strong>: 10,000 requests a day for €9 a month + VAT. Your key stays the
    same. Cancel at any time.</p>
    <form method="post" action="/manage/upgrade" style="margin:0;">
      <input type="hidden" name="key" value="{key.id}">
      <input type="hidden" name="csrf" value="{session.csrf}">
      {remind}<p style="margin:0 0 18px;"><label>
      <input type="checkbox" name="start_now" value="yes" required>
      {html.escape(START_NOW_TEXT, quote=False)}</label></p>
      <button type="submit" style="{BUTTON}">Continue to payment</button>
    </form>
    <p style="margin:16px 0 0;font-size:13px;"><a href="/terms">Terms</a> &middot;
    <a href="/refunds">Refunds</a> &middot; <a href="/privacy">Privacy</a></p>""",
                status, private=True)


def _not_needed():
    return page("Nothing to upgrade", f"""
    <p style="margin:0 0 18px;">This key is already on Starter, or has a limit at least as
    high.</p>{_BACK}""", 409, private=True)


def _pending(status: int = 200):
    return page("Payment being confirmed", f"""
    <p style="margin:0 0 18px;">Your payment is still being confirmed. Your key will be upgraded
    as soon as it is, and you don't need to pay again. If nothing has changed in an hour, write
    to <a href="mailto:contact@lexicro.com">contact@lexicro.com</a>.</p>{_BACK}""",
                status, private=True)


@router.get("/manage/upgrade")
async def confirm_upgrade(key: KeyId = 0, session: Session = Depends(require_session)):
    async with database.AsyncSessionLocal() as db:
        found = await my_keys(db, session.email, key)
    if not found:
        return no_such_key()
    return _confirm(found[0], session) if can_upgrade(found[0]) else _not_needed()


@router.post("/manage/upgrade")
async def start_checkout(
    key: KeyId = Form(0), csrf: str = Form(""), start_now: str = Form(""),
    session: Session = Depends(require_session),
):
    check_csrf(session, csrf)
    try:
        return await _start_checkout(key, start_now == "yes", session)
    except stripe_api.StripeError:
        logger.exception("could not start a checkout")
        return page("Try again shortly", f"""
        <p style="margin:0 0 18px;">We couldn't reach our payment provider, and nothing has been
        charged. Try again in a few minutes, or write to
        <a href="mailto:contact@lexicro.com">contact@lexicro.com</a>.</p>{_BACK}""",
                    503, private=True)


async def _start_checkout(key_id: int, start_now: bool, session: Session):
    async with database.AsyncSessionLocal() as db, db.begin():
        # A lock of our own, not the api_keys row: the limiter writes to that row
        # on every request, and Stripe can be slow.
        await db.execute(
            text("SELECT pg_advisory_xact_lock(:n, :k)"), {"n": _CHECKOUT_LOCK, "k": key_id}
        )
        found = await my_keys(db, session.email, key_id)
        if not found:
            return no_such_key()
        if not can_upgrade(found[0]):
            return _not_needed()
        if not start_now:
            return _confirm(found[0], session, 400, missing=True)

        # Close any earlier page, so that only one can ever be paid.
        earlier = (await db.execute(
            text("SELECT stripe_session_id FROM checkouts "
                 "WHERE api_key_id = :k AND state = 'open' ORDER BY created_at"),
            {"k": key_id},
        )).scalars().all()
        for session_id in earlier:
            paid = await _close(session_id)
            if paid is None:
                await db.execute(
                    text("UPDATE checkouts SET state = 'expired' WHERE stripe_session_id = :s"),
                    {"s": session_id},
                )
                continue
            await sync.apply_checkout(paid)
            if not can_upgrade((await my_keys(db, session.email, key_id))[0]):
                return _not_needed()
            if paid.get("payment_status") == "unpaid":
                return _pending(409)

        base = public_base_url()
        checkout = await stripe_api.create_checkout(
            key_id, await stripe_api.starter_price_id(),
            f"{base}/upgrade/done?session_id={{CHECKOUT_SESSION_ID}}", f"{base}/manage/keys",
        )
        await db.execute(
            text("INSERT INTO checkouts (stripe_session_id, api_key_id, start_now_at, "
                 "start_now_version) VALUES (:s, :k, now(), :v)"),
            {"s": checkout["id"], "k": key_id, "v": START_NOW_VERSION},
        )
    return RedirectResponse(checkout["url"], status_code=303)


async def _close(session_id: str) -> dict | None:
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


@router.get("/upgrade/done")
async def done(session_id: str = ""):
    """Where Stripe sends the customer back to. No page session needed: it may
    have run out while they paid, and the checkout id cannot be guessed."""
    key_id = await _checkout_key(session_id)
    if key_id is None:
        return page("Payment not found", f"""
        <p style="margin:0 0 18px;">We don't know this payment.</p>{_BACK}""", 404, private=True)
    try:
        await sync.apply_checkout(await stripe_api.get_checkout(session_id))
    except stripe_api.StripeError:
        logger.exception("could not check a finished checkout; showing what we have")
    async with database.AsyncSessionLocal() as db:
        key = (await db.execute(
            text("SELECT k.key_prefix, k.daily_limit FROM api_keys k JOIN subscriptions s "
                 "ON s.api_key_id = k.id AND s.status IN ('active', 'past_due') "
                 "WHERE k.id = :k"), {"k": key_id},
        )).first()
    if key is None:
        return _pending()
    return page("You're on Starter", f"""
    <p style="margin:0 0 14px;"><code>{html.escape(key.key_prefix or "")}…</code> now has
    <strong>{key.daily_limit:,} requests a day</strong>. Keep using the same key: there's
    nothing to change in your code.</p>
    <p style="margin:0 0 18px;">Your receipt comes by email from our payment provider.</p>
    {_BACK}""", private=True)


async def _checkout_key(session_id: str) -> int | None:
    if not session_id.isprintable():
        return None
    async with database.AsyncSessionLocal() as db:
        return (await db.execute(
            text("SELECT api_key_id FROM checkouts WHERE stripe_session_id = :s"),
            {"s": session_id},
        )).scalar()


@router.post("/billing/stripe")
async def stripe_webhook(request: Request):
    """Stripe's messages. Any failure answers 500, and Stripe sends it again."""
    body = await request.body()  # the signature covers these exact bytes
    if not stripe_api.verify_signature(
        body, request.headers.get("stripe-signature", ""),
        os.environ.get("STRIPE_WEBHOOK_SECRET", ""),
    ):
        return JSONResponse({"detail": "bad signature"}, status_code=400)
    message = json.loads(body)
    try:
        await sync.handle_event(message)
    except Exception:
        logger.exception("could not handle Stripe message %s", message.get("id"))
        return JSONResponse({"detail": "try again"}, status_code=500)
    return JSONResponse({"ok": True})
