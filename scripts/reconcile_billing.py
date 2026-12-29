#!/usr/bin/env python3
"""Nightly: compare every Starter subscription at Stripe with what we hold.

Stripe's messages normally keep the two in step. This catches what a lost one
left wrong, applies it, and emails the operator about anything it had to fix or
could not check. It pings its own healthchecks.io check only after a clean run,
so silence is noticed.

Run from cron inside the api container. Idempotent. Does nothing while billing
is off.

Env: DATABASE_URL, the STRIPE_* settings, BILLING_HEALTHCHECK_URL (optional).
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from dataclasses import dataclass, field

import httpx
from sqlalchemy import text

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import database, email  # noqa: E402
from app.billing import stripe_api, sync  # noqa: E402
from app.billing.config import LIVE_STATUSES, billing_enabled  # noqa: E402

REFUND_WINDOW = 72 * 3600  # Stripe itself stops retrying a message after three days


@dataclass
class Report:
    checked: int = 0
    fixed: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


async def _held() -> dict[str, tuple]:
    async with database.BillingSessionLocal() as db:
        rows = await db.execute(text(
            "SELECT stripe_subscription_id, status, paid_until, cancel_at_period_end "
            "FROM subscriptions"
        ))
        return {r[0]: tuple(r[1:]) for r in rows}


async def reconcile() -> Report:
    report = Report()
    before = await _held()

    async def attempt(what: str, work):
        try:
            return await work
        except Exception as exc:  # noqa: BLE001 -- one failure must not stop the rest
            report.problems.append(f"{what}: {exc}")

    # Refunds first: one can end a subscription, which the pass below then sees.
    since = int(time.time()) - REFUND_WINDOW
    for event in await attempt(
        "listing recent refunds", stripe_api.recent_events([sync.REFUND_EVENT], since)
    ) or []:
        await attempt(f"refund {event['id']}", sync.handle_event(event))

    async def listed() -> list[dict]:
        return await stripe_api.list_subscriptions(await stripe_api.starter_price_id())

    def live_here(sub_id: str) -> bool:
        return sub_id in before and before[sub_id][0] in LIVE_STATUSES

    # What Stripe calls live, and what we do. Anything ended on both sides is history.
    to_check = {
        s["id"] for s in await attempt("listing subscriptions", listed()) or []
        if s["status"] in LIVE_STATUSES
    } | {sub_id for sub_id in before if live_here(sub_id)}
    for sub_id in sorted(to_check):
        report.checked += 1
        await attempt(f"subscription {sub_id}", sync.sync_subscription(sub_id))

    after = await _held()
    report.fixed = [
        f"{sub_id}: {before[sub_id][0] if sub_id in before else 'unknown to us'} -> {state[0]}"
        + (f", paid until {state[1]:%Y-%m-%d}" if state[1] else "")
        for sub_id, state in sorted(after.items()) if before.get(sub_id) != state
    ]
    if report.fixed or report.problems:
        await email.alert_admin("Nightly billing check", "\n".join(
            ["Fixed (a message from Stripe was missed):", *report.fixed] * bool(report.fixed)
            + ["Could not check:", *report.problems] * bool(report.problems)
        ))
    return report


async def ping() -> None:
    url = os.environ.get("BILLING_HEALTHCHECK_URL")
    if not url:
        print("clean, but BILLING_HEALTHCHECK_URL is not set -- nothing to ping")
        return
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            (await client.get(url)).raise_for_status()
    except httpx.HTTPError as exc:
        # The type only: the message can carry the URL, which is a secret.
        print(f"WARNING: healthcheck ping failed ({type(exc).__name__})")


async def run() -> int:
    if not billing_enabled():
        print("billing is off")
        return 0
    report = await reconcile()
    print(f"checked: {report.checked}, fixed: {len(report.fixed)}, "
          f"problems: {len(report.problems)}")
    for problem in report.problems:
        print(f"  {problem}")
    if report.problems:
        return 1
    await ping()
    return 0


async def main() -> int:
    try:
        return await run()
    finally:
        await database.billing_engine.dispose()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
