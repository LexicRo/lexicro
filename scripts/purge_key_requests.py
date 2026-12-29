#!/usr/bin/env python3
"""Purge stale key requests, and the short-lived rows behind the paid plan.

For key_requests and manage_links alike, deletes rows that are:
  * expired AND never consumed (dead pending requests), older than a grace window, OR
  * consumed a long time ago (no longer needed — the key lives in api_keys).

Handled Stripe messages and unpaid checkouts go after 30 days.

Consumed rows are kept briefly for audit/debugging, then removed. Nothing here
touches api_keys — issued keys are permanent until revoked.

Run from cron inside the api container (it has the DB env + deps). Idempotent;
safe to run as often as you like.

Env: DATABASE_URL (or adjust to your app's connection method).
"""

from __future__ import annotations

import asyncio
import os

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

DATABASE_URL = os.environ["DATABASE_URL"]

# retention windows
EXPIRED_GRACE = "interval '2 days'"     # keep dead pending rows this long past expiry
CONSUMED_KEEP = "interval '30 days'"    # keep consumed rows this long for audit


async def purge(conn) -> dict[str, int]:
    """Delete what is past its time. Returns how many rows went, by kind."""
    statements = {
        "expired-unconsumed": f"DELETE FROM key_requests "
            f"WHERE consumed_at IS NULL AND expires_at < now() - {EXPIRED_GRACE}",
        "old-consumed": f"DELETE FROM key_requests "
            f"WHERE consumed_at IS NOT NULL AND consumed_at < now() - {CONSUMED_KEEP}",
        "unused-links": f"DELETE FROM manage_links "
            f"WHERE used_at IS NULL AND expires_at < now() - {EXPIRED_GRACE}",
        "used-links": f"DELETE FROM manage_links "
            f"WHERE used_at IS NOT NULL AND used_at < now() - {CONSUMED_KEEP}",
        "stripe-events": f"DELETE FROM stripe_events "
            f"WHERE handled_at < now() - {CONSUMED_KEEP}",
        # A completed checkout records the consent given for a subscription: kept.
        "unpaid-checkouts": f"DELETE FROM checkouts "
            f"WHERE state <> 'complete' AND created_at < now() - {CONSUMED_KEEP}",
    }
    # rowcount is best-effort across drivers; it is only for the cron log
    return {name: (await conn.execute(text(sql))).rowcount for name, sql in statements.items()}


async def main() -> None:
    engine = create_async_engine(DATABASE_URL)
    async with engine.begin() as conn:
        counts = await purge(conn)
    print("purged " + ", ".join(f"{name}: {n}" for name, n in counts.items()))
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
