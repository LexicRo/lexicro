"""Swap a key's secret, keeping everything else about it."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import text

from app.keys import NewKey, generate_key


async def replace_key(db, key_id: int, email: str) -> NewKey | None:
    """Give `email`'s key a new secret. The caller commits. None if it is not
    their working key.

    The api_keys row stays, so the plan, limit and subscription stay with it.
    What is recorded against the old hash (the request history and the daily
    counts, today's included) moves to the new one, so replacing a key does not
    reset the day's allowance.
    """
    find = (
        "SELECT key_hash FROM api_keys WHERE id = :id AND lower(email) = :e "
        "AND active AND revoked_at IS NULL"
    )
    who = {"id": key_id, "e": email}
    old_hash = (await db.execute(text(find), who)).scalar()
    if old_hash is None:
        return None

    # Lock today's counter first and the key second, the order in which the
    # limiter takes them: the other way round can deadlock with a request that
    # is using this key right now.
    await db.execute(
        text("INSERT INTO usage_daily (tracker, day, count) VALUES (:t, :d, 0) "
             "ON CONFLICT (tracker, day) DO UPDATE SET count = usage_daily.count"),
        {"t": f"key:{old_hash}", "d": datetime.now(timezone.utc).date()},
    )
    if (await db.execute(text(find + " FOR UPDATE"), who)).scalar() != old_hash:
        # Replaced or revoked in between. The stray counter goes with it.
        await db.execute(
            text("DELETE FROM usage_daily WHERE tracker = :t"), {"t": f"key:{old_hash}"}
        )
        return None

    new = generate_key()
    await db.execute(
        text("UPDATE api_keys SET key_hash = :h, key_prefix = :p WHERE id = :id"),
        {"h": new.key_hash, "p": new.key_prefix, "id": key_id},
    )
    await db.execute(
        text("UPDATE usage_daily SET tracker = :new WHERE tracker = :old"),
        {"new": f"key:{new.key_hash}", "old": f"key:{old_hash}"},
    )
    await db.execute(
        text("UPDATE request_log SET key_hash = :new WHERE key_hash = :old"),
        {"new": new.key_hash, "old": old_hash},
    )
    return new
