"""The few Stripe calls the paid plan needs, over plain HTTP.

Callers use these through the module (`stripe_api.get_subscription(...)`), which
is what lets the tests replace them.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import time
import uuid

import httpx

from app.billing.config import STARTER_LOOKUP_KEY

API = "https://api.stripe.com/v1"
VERSION = "2025-03-31.basil"
SIGNATURE_TOLERANCE = 300  # seconds

_transport: httpx.AsyncBaseTransport | None = None  # replaced in tests
_ID = re.compile(r"[A-Za-z0-9_]+")


class StripeError(Exception):
    """Stripe refused, failed, or could not be reached (`status` is then None)."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def verify_signature(payload: bytes, header: str, secret: str, now: int | None = None) -> bool:
    """Is this webhook body really from Stripe, and recent?

    The signature covers the exact bytes sent, so this must see the raw body.
    """
    if not secret:
        return False
    parts = [p.partition("=") for p in header.split(",")]
    stamps = [v for k, _, v in parts if k.strip() == "t"]
    signatures = [v for k, _, v in parts if k.strip() == "v1"]
    if len(stamps) != 1 or not stamps[0].isdecimal():
        return False
    expected = hmac.new(
        secret.encode(), stamps[0].encode() + b"." + payload, hashlib.sha256
    ).hexdigest().encode()
    if not any(hmac.compare_digest(expected, s.encode()) for s in signatures):
        return False
    now = int(time.time()) if now is None else now
    return abs(now - int(stamps[0])) <= SIGNATURE_TOLERANCE


async def _request(method: str, path: str, *, params=None, data=None, headers=None) -> dict:
    try:
        async with httpx.AsyncClient(timeout=10.0, transport=_transport) as client:
            response = await client.request(
                method, f"{API}/{path}", params=params, data=data,
                headers={
                    "Authorization": f"Bearer {os.environ.get('STRIPE_SECRET_KEY', '')}",
                    "Stripe-Version": VERSION,
                    **(headers or {}),
                },
            )
            body = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise StripeError(f"{method} {path}: {type(exc).__name__}") from exc
    if not response.is_success:
        message = (body.get("error") or {}).get("message", "") if isinstance(body, dict) else ""
        raise StripeError(f"{method} {path}: {response.status_code} {message}",
                          response.status_code)
    return body


async def _get(resource: str, object_id: str) -> dict:
    return await _request("GET", f"{resource}/{_checked(object_id)}")


def _checked(object_id: str) -> str:
    """Some ids arrive in a web address: never let one name a different path."""
    if not _ID.fullmatch(object_id or ""):
        raise StripeError("not a Stripe id", 404)
    return object_id


async def _list(path: str, params: dict) -> list[dict]:
    items: list[dict] = []
    params = {**params, "limit": 100}
    while True:
        page = await _request("GET", path, params=params)
        items += page["data"]
        if not page.get("has_more") or not page["data"]:
            return items
        params["starting_after"] = page["data"][-1]["id"]


async def get_subscription(subscription_id: str) -> dict:
    return await _get("subscriptions", subscription_id)


async def list_subscriptions(price_id: str) -> list[dict]:
    """Every subscription to the price, ended ones included."""
    return await _list("subscriptions", {"price": price_id, "status": "all"})


async def cancel_subscription(subscription_id: str) -> dict:
    """End it now, not at the end of the period."""
    return await _request("DELETE", f"subscriptions/{_checked(subscription_id)}")


async def starter_price_id() -> str:
    page = await _request(
        "GET", "prices", params={"lookup_keys[]": STARTER_LOOKUP_KEY, "active": "true"}
    )
    if not page["data"]:
        raise StripeError(f"no active price with lookup key {STARTER_LOOKUP_KEY}")
    return page["data"][0]["id"]


async def create_checkout(key_id: int, price_id: str, success_url: str, cancel_url: str) -> dict:
    """A Checkout page for one key. Our internal key id is all Stripe is told."""
    return await _request(
        "POST", "checkout/sessions",
        data={
            "mode": "subscription",
            "line_items[0][price]": price_id,
            "line_items[0][quantity]": "1",
            "managed_payments[enabled]": "true",
            "metadata[lexicro_key_id]": str(key_id),
            "subscription_data[metadata][lexicro_key_id]": str(key_id),
            "success_url": success_url,
            "cancel_url": cancel_url,
        },
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )


async def get_checkout(session_id: str) -> dict:
    return await _get("checkout/sessions", session_id)


async def expire_checkout(session_id: str) -> dict:
    return await _request("POST", f"checkout/sessions/{_checked(session_id)}/expire")


async def get_charge(charge_id: str) -> dict:
    return await _get("charges", charge_id)


async def subscription_for_charge(charge: dict) -> tuple[str, str] | None:
    """(subscription id, invoice id) that a charge paid for, if it paid for one."""
    intent = charge.get("payment_intent")
    if not intent:
        return None
    payments = await _request("GET", "invoice_payments", params={
        "payment[type]": "payment_intent", "payment[payment_intent]": intent,
    })
    if not payments["data"]:
        return None
    invoice = await _get("invoices", payments["data"][0]["invoice"])
    details = (invoice.get("parent") or {}).get("subscription_details") or {}
    subscription = details.get("subscription")
    return (subscription, invoice["id"]) if subscription else None


async def recent_events(types: list[str], since: int) -> list[dict]:
    return await _list("events", {"types[]": types, "created[gte]": since})
