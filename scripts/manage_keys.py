#!/usr/bin/env python3
"""Issue, list, revoke and re-limit API keys, and erase a person's data.

Run it inside the api container so it picks up DATABASE_URL:

    docker compose exec api python scripts/manage_keys.py issue \
        --email someone@example.com --label "Early access" --tier free

    docker compose exec api python scripts/manage_keys.py list
    docker compose exec api python scripts/manage_keys.py revoke --prefix lxr_kJ8mN2pQ
    docker compose exec api python scripts/manage_keys.py set-limit \
        --prefix lxr_kJ8mN2pQ --limit 5000
    docker compose exec api python scripts/manage_keys.py delete \
        --email someone@example.com          # dry run; add --yes to delete

`delete` refuses while the person has a live subscription. If they have cancelled
but have paid time left, it says how much; --forfeit-paid-time goes ahead anyway.

Manual issuance is deliberate for now. It is a real signup path, it takes an
hour rather than a week, and it puts you in direct contact with the first
people using the API -- which is worth more at this stage than automation.
Self-serve can follow once there is demand to justify it.

The key is printed ONCE. It is not recoverable afterwards, by design.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from datetime import datetime, timezone

import asyncpg

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.keys import generate_key, hash_key  # noqa: E402


def dsn() -> str:
    """asyncpg wants a plain postgres:// URL, not SQLAlchemy's dialect form."""
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise SystemExit("DATABASE_URL is not set")
    return url.replace("postgresql+asyncpg://", "postgresql://")


async def connect() -> asyncpg.Connection:
    return await asyncpg.connect(dsn())


async def issue(args) -> None:
    key = generate_key()
    conn = await connect()
    try:
        await conn.execute(
            """
            INSERT INTO api_keys (key_hash, key_prefix, email, label, tier, daily_limit)
            VALUES ($1, $2, $3, $4, $5, $6)
            """,
            key.key_hash, key.key_prefix, args.email, args.label,
            args.tier, args.daily_limit,
        )
    finally:
        await conn.close()

    print()
    print("  API key issued -- this is the ONLY time it will be shown")
    print()
    print(f"    {key.secret}")
    print()
    print(f"    prefix : {key.key_prefix}")
    print(f"    email  : {args.email}")
    print(f"    tier   : {args.tier}   limit: {args.daily_limit}/day")
    print()
    print("  Send it over a channel the recipient controls, and do not paste it")
    print("  into a ticket or a chat log you do not own.")
    print()


async def list_keys(args) -> None:
    conn = await connect()
    try:
        rows = await conn.fetch(
            """
            SELECT key_prefix, email, label, tier, daily_limit, active,
                   created_at, last_used_at, revoked_at
              FROM api_keys
             ORDER BY created_at DESC
            """
        )
    finally:
        await conn.close()

    if not rows:
        print("no keys issued")
        return

    print(f"{'prefix':<14}{'tier':<8}{'limit':>7}  {'state':<9}"
          f"{'last used':<12}{'email'}")
    print("-" * 78)
    for r in rows:
        if r["revoked_at"]:
            state = "revoked"
        elif not r["active"]:
            state = "inactive"
        else:
            state = "active"
        last = r["last_used_at"].date().isoformat() if r["last_used_at"] else "never"
        print(f"{r['key_prefix']:<14}{r['tier']:<8}{r['daily_limit']:>7}  "
              f"{state:<9}{last:<12}{r['email'] or ''}")


async def revoke(args) -> None:
    conn = await connect()
    try:
        # Revoke by prefix: the full key is unrecoverable, which is the point.
        result = await conn.execute(
            """
            UPDATE api_keys
               SET active = FALSE, revoked_at = NOW()
             WHERE key_prefix = $1 AND revoked_at IS NULL
            """,
            args.prefix,
        )
        live = await conn.fetch(
            "SELECT s.stripe_subscription_id FROM subscriptions s "
            "JOIN api_keys k ON k.id = s.api_key_id "
            "WHERE k.key_prefix = $1 AND s.status IN ('active', 'past_due')",
            args.prefix,
        )
        warnings = await _close_payment_pages(conn, args.prefix)
    finally:
        await conn.close()
    n = int(result.split()[-1])
    print(f"revoked {n} key(s) with prefix {args.prefix}"
          if n else f"no active key with prefix {args.prefix}")
    for row in live:
        print(f"WARNING: subscription {row['stripe_subscription_id']} is still live, so the "
              "customer is still being charged. Cancel it in Stripe.")
    for warning in warnings:
        print(f"WARNING: {warning}")


async def _close_payment_pages(conn, prefix: str) -> list[str]:
    """A revoked key can't start a checkout, but one opened earlier could still be
    paid. Close it. Returns what needs a person."""
    from app import database
    from app.billing import stripe_api, sync

    warnings = []
    ids = [r["id"] for r in await conn.fetch(
        "SELECT id FROM api_keys WHERE key_prefix = $1", prefix)]
    try:
        for key_id in ids:
            async with conn.transaction():
                # Wait for a page that is being opened at this moment, to see it too.
                await conn.execute(
                    "SELECT pg_advisory_xact_lock($1::int, $2::int)", sync.CHECKOUT_LOCK, key_id
                )
                # A Checkout page lives for 24 hours at most.
                pages = await conn.fetch(
                    "SELECT stripe_session_id FROM checkouts WHERE api_key_id = $1 "
                    "AND state = 'open' AND created_at > now() - interval '25 hours'", key_id,
                )
            for page in pages:
                session_id = page["stripe_session_id"]
                try:
                    paid = await sync.close_checkout(session_id)
                except stripe_api.StripeError as exc:
                    warnings.append(
                        f"payment page {session_id} could not be closed, and can still be "
                        f"paid. Expire it in Stripe, or run this again. ({exc})"
                    )
                    continue
                if paid is not None:
                    warnings.append(
                        f"the customer had just paid: subscription {paid.get('subscription')}. "
                        "Cancel and refund it in Stripe."
                    )
    finally:
        await database.billing_engine.dispose()
    return warnings


async def erase_subject(conn, email: str, apply: bool) -> dict[str, int]:
    """Count -- and if `apply`, delete -- everything held about one person.

    That is: their keys (matched on email, case-insensitively), every request
    and daily count recorded against those keys, the subscriptions and checkouts
    behind them, and their key-request and emailed-link rows.
    One transaction, so a failure part-way deletes nothing.

    What this cannot reach: requests they made WITHOUT a key, which are
    recorded against an IP address and not linked to any email (deleted at
    90 days regardless), and the nightly backups, which age out in 14 days.
    The privacy policy says both.
    """
    async with conn.transaction():
        keys = await conn.fetch(
            "SELECT id, key_hash FROM api_keys WHERE lower(email) = lower($1)", email
        )
        hashes = [r["key_hash"] for r in keys]
        ids = [r["id"] for r in keys]
        trackers = [f"key:{h}" for h in hashes]
        counts = {
            "api_keys": len(hashes),
            "request_log": await conn.fetchval(
                "SELECT COUNT(*) FROM request_log WHERE key_hash = ANY($1::varchar[])",
                hashes,
            ),
            "usage_daily": await conn.fetchval(
                "SELECT COUNT(*) FROM usage_daily WHERE tracker = ANY($1::varchar[])",
                trackers,
            ),
            "key_requests": await conn.fetchval(
                "SELECT COUNT(*) FROM key_requests WHERE lower(email) = lower($1)", email
            ),
            "subscriptions": await conn.fetchval(
                "SELECT COUNT(*) FROM subscriptions WHERE api_key_id = ANY($1::int[])", ids
            ),
            "checkouts": await conn.fetchval(
                "SELECT COUNT(*) FROM checkouts WHERE api_key_id = ANY($1::int[])", ids
            ),
            "manage_links": await conn.fetchval(
                "SELECT COUNT(*) FROM manage_links WHERE lower(email) = lower($1)", email
            ),
        }
        if apply:
            await conn.execute(
                "DELETE FROM usage_daily WHERE tracker = ANY($1::varchar[])", trackers
            )
            await conn.execute(
                "DELETE FROM request_log WHERE key_hash = ANY($1::varchar[])", hashes
            )
            await conn.execute(
                "DELETE FROM subscriptions WHERE api_key_id = ANY($1::int[])", ids
            )
            await conn.execute(
                "DELETE FROM checkouts WHERE api_key_id = ANY($1::int[])", ids
            )
            await conn.execute(
                "DELETE FROM manage_links WHERE lower(email) = lower($1)", email
            )
            await conn.execute(
                "DELETE FROM api_keys WHERE lower(email) = lower($1)", email
            )
            await conn.execute(
                "DELETE FROM key_requests WHERE lower(email) = lower($1)", email
            )
    return counts


async def deletion_check(conn, email: str) -> list[dict]:
    """The person's live subscriptions, as we hold them."""
    rows = await conn.fetch(
        "SELECT s.stripe_subscription_id, k.key_prefix, s.cancel_at_period_end, s.paid_until "
        "FROM subscriptions s JOIN api_keys k ON k.id = s.api_key_id "
        "WHERE lower(k.email) = lower($1) AND s.status IN ('active', 'past_due') "
        "ORDER BY s.stripe_subscription_id", email,
    )
    return [dict(r) for r in rows]


async def _settle(conn, email: str, apply: bool) -> None:
    """Bring what we hold about a person's payments up to date before deciding.

    When really deleting, also close any payment page they still have open: paying
    on it afterwards would charge them for a key that is gone.
    """
    # Imported here: they need DATABASE_URL, which `--help` should not.
    from app.billing import sync
    from app.billing.config import billing_enabled

    if apply:
        # A Checkout page lives for 24 hours at most.
        for row in await conn.fetch(
            "SELECT c.stripe_session_id FROM checkouts c JOIN api_keys k ON k.id = c.api_key_id "
            "WHERE lower(k.email) = lower($1) AND c.state = 'open' "
            "AND c.created_at > now() - interval '25 hours'", email,
        ):
            paid = await sync.close_checkout(row["stripe_session_id"])
            if paid is None:
                continue
            await sync.apply_checkout(paid)
            if paid.get("payment_status") == "unpaid":
                raise SystemExit(
                    f"{email} has a payment still being confirmed. Nothing deleted; "
                    "try again once it has cleared or failed."
                )
    if billing_enabled():
        for row in await conn.fetch(
            "SELECT s.stripe_subscription_id FROM subscriptions s "
            "JOIN api_keys k ON k.id = s.api_key_id WHERE lower(k.email) = lower($1)", email,
        ):
            await sync.sync_subscription(row["stripe_subscription_id"])
        keys = await conn.fetch("SELECT id FROM api_keys WHERE lower(email) = lower($1)", email)
        held = {s["stripe_subscription_id"] for s in await deletion_check(conn, email)}
        extra = set(await sync.live_for_keys({r["id"] for r in keys})) - held if keys else set()
        if extra:
            raise SystemExit(
                f"{email} is also being charged for {', '.join(sorted(extra))}. Nothing "
                "deleted. Cancel it in Stripe first."
            )


def _refuse_if_paid_for(email: str, live: list[dict], forfeit: bool) -> None:
    """Stop unless every live subscription is cancelled AND its owner has agreed
    to lose the time they have paid for."""
    for s in live:
        if not s["cancel_at_period_end"]:
            raise SystemExit(
                f"{email} has a live subscription ({s['stripe_subscription_id']}, key "
                f"{s['key_prefix']}). Nothing deleted. They have to cancel first, or ask "
                "you to cancel it for them in Stripe."
            )
    if live and not forfeit:
        lines = []
        for s in live:
            end = s["paid_until"]
            days = round((end - datetime.now(timezone.utc)).total_seconds() / 86400) if end else 0
            lines.append(
                f"  {s['key_prefix']}: paid until {end:%Y-%m-%d}, {max(days, 0)} days left"
                if end else f"  {s['key_prefix']}: end date unknown"
            )
        raise SystemExit("\n".join([
            f"{email} has cancelled, but has paid time left. Nothing deleted.", *lines,
            "Tell them they would lose it. If they agree, add --forfeit-paid-time.",
        ]))


async def delete(args) -> None:
    from app import database
    from app.billing import stripe_api

    conn = await connect()
    try:
        await _settle(conn, args.email, apply=args.yes)
        live = await deletion_check(conn, args.email)
        _refuse_if_paid_for(args.email, live, args.forfeit_paid_time)
        if args.yes:
            for s in live:  # before deleting: if Stripe refuses, we still hold the record
                await stripe_api.cancel_subscription(s["stripe_subscription_id"])
        counts = await erase_subject(conn, args.email, apply=args.yes)
    except stripe_api.StripeError as exc:
        raise SystemExit(f"Stripe could not be asked, so nothing was deleted: {exc}") from exc
    finally:
        await conn.close()
        await database.billing_engine.dispose()

    summary = ", ".join(f"{table}: {n}" for table, n in counts.items())
    if not any(counts.values()):
        print(f"nothing held for {args.email}")
    elif args.yes:
        print(f"deleted for {args.email} -- {summary}")
        print("Backups still hold it until they age out (14 days).")
    else:
        print(f"would delete for {args.email} -- {summary}")
        print("Nothing deleted. Re-run with --yes to delete; it cannot be undone.")


def _validate_limit(value: int) -> int:
    """A zero or negative limit bricks a key without recording that anyone
    meant to. Revoking is a separate, auditable operation -- `revoke` sets
    revoked_at; this does not. Refuse rather than quietly disable."""
    if value < 1:
        raise SystemExit(
            f"--limit must be 1 or greater, got {value}. "
            "To disable a key, use `revoke` -- it records revoked_at."
        )
    return value


async def set_limit(args) -> None:
    limit = _validate_limit(args.limit)
    conn = await connect()
    try:
        # Only active keys. Raising a revoked key's limit is almost certainly a
        # mistyped prefix, and silently "succeeding" on one would hide it.
        row = await conn.fetchrow(
            """
            UPDATE api_keys
               SET daily_limit = $2
             WHERE key_prefix = $1 AND revoked_at IS NULL
         RETURNING key_prefix, email, daily_limit
            """,
            args.prefix, limit,
        )
    finally:
        await conn.close()

    if row is None:
        raise SystemExit(f"no active key with prefix {args.prefix}")
    print(f"{row['key_prefix']}  {row['email'] or ''}  daily_limit -> {row['daily_limit']}")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("issue", help="mint a new key")
    p.add_argument("--email", required=True)
    p.add_argument("--label", default=None, help="what this key is for")
    p.add_argument("--tier", default="free")
    p.add_argument("--daily-limit", type=int, default=1000)
    p.set_defaults(fn=issue)

    p = sub.add_parser("list", help="list issued keys (never shows secrets)")
    p.set_defaults(fn=list_keys)

    p = sub.add_parser("revoke", help="revoke a key by its prefix")
    p.add_argument("--prefix", required=True)
    p.set_defaults(fn=revoke)

    p = sub.add_parser("set-limit", help="change an existing key's daily limit")
    p.add_argument("--prefix", required=True)
    p.add_argument("--limit", type=int, required=True)
    p.set_defaults(fn=set_limit)

    p = sub.add_parser(
        "delete",
        help="erase everything held about one email (a deletion request); "
             "a dry run unless --yes",
    )
    p.add_argument("--email", required=True)
    p.add_argument(
        "--forfeit-paid-time", action="store_true",
        help="they have cancelled, and agreed to lose the time they paid for",
    )
    p.add_argument("--yes", action="store_true", help="actually delete")
    p.set_defaults(fn=delete)

    return ap


def main() -> None:
    args = build_parser().parse_args()
    asyncio.run(args.fn(args))


if __name__ == "__main__":
    main()
