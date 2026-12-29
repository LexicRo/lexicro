"""Settings for the paid plan. Off unless BILLING_ENABLED says otherwise.

Read from the environment when asked, not at import, so nothing depends on
import order.
"""

from __future__ import annotations

import os

from fastapi import HTTPException

STARTER_TIER = "starter"
STARTER_LIMIT = 10_000
STARTER_LOOKUP_KEY = "starter_monthly"

# past_due is a failed renewal that Stripe is still retrying: the customer
# keeps the plan until the retries run out and Stripe cancels.
LIVE_STATUSES = ("active", "past_due")

# Recorded with each checkout. Change the text and the version together.
START_NOW_VERSION = "2026-12-29"
START_NOW_TEXT = (
    "Start my subscription now. If I change my mind within 14 days, "
    "I can get a refund for the days I haven't used."
)

# Shown wherever someone might wonder whether to type a key in.
KEY_SAFETY = (
    "Your API key belongs only in the X-API-Key header of your requests. We will never "
    "ask you for it anywhere else: not by email, not on a web page, not in support."
)

_REQUIRED = ("STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET")


def billing_enabled() -> bool:
    return os.environ.get("BILLING_ENABLED", "").strip().lower() in ("1", "true", "yes")


def admin_email() -> str:
    return os.environ.get("ADMIN_EMAIL") or "contact@lexicro.com"


def public_base_url() -> str:
    return os.environ.get("PUBLIC_BASE_URL") or "https://api.lexicro.com"


def check() -> None:
    """Refuse to start half-configured: better than failing at the first payment."""
    if not billing_enabled():
        return
    missing = [name for name in _REQUIRED if not os.environ.get(name)]
    if missing:
        raise RuntimeError(f"BILLING_ENABLED is on but {', '.join(missing)} is not set")


def require_billing() -> None:
    """Route dependency: while billing is off, its pages do not exist."""
    if not billing_enabled():
        raise HTTPException(status_code=404, detail="Not Found")
