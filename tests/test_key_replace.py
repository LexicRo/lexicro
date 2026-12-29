"""Replacing a lost or leaked key: everything moves, and the old one stops."""

import asyncio
import html
import re
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.billing import sync
from app.key_replace import replace_key
from app.keys import hash_key
from app.middleware.rate_limit import check_rate_limit
from tests.billing_fixtures import (  # noqa: F401
    billing_db, billing_on, csrf_in, outbox, sign_in, stripe, web,
)

pytestmark = pytest.mark.asyncio


async def call(secret: str) -> int:
    request = Request({
        "type": "http", "method": "POST", "path": "/analyze", "query_string": b"",
        "headers": [(b"x-api-key", secret.encode()), (b"x-real-ip", b"203.0.113.7")],
        "client": ("172.18.0.1", 40000),
    })
    try:
        await check_rate_limit(request)
    except HTTPException as exc:
        return exc.status_code
    return 200


async def replace(db, key, email="ana@example.com"):
    async with db.sessionmaker() as s, s.begin():
        return await replace_key(s, await db.key_id(key), email)


async def left_under(db, key_hash):
    return (
        await db.conn.fetchval("SELECT count(*) FROM request_log WHERE key_hash = $1", key_hash),
        await db.conn.fetchval(
            "SELECT count(*) FROM usage_daily WHERE tracker = $1", f"key:{key_hash}"),
    )


async def test_replacing_moves_everything(billing_db):
    old = await billing_db.add_key(tier="partner", daily_limit=5000)
    before = await billing_db.key_row(old.key_prefix)
    for _ in range(3):
        assert await call(old.secret) == 200
    await billing_db.conn.execute(
        "INSERT INTO usage_daily VALUES ($1, '2026-12-01', 7)", f"key:{old.key_hash}")

    new = await replace(billing_db, old)

    after = await billing_db.key_row(new.key_prefix)
    assert after["id"] == before["id"] and after["key_hash"] == hash_key(new.secret)
    for column in ("email", "tier", "daily_limit", "created_at", "active"):
        assert after[column] == before[column]
    assert await left_under(billing_db, old.key_hash) == (0, 0)
    assert await left_under(billing_db, new.key_hash) == (3, 2)
    counts = dict(await billing_db.conn.fetch("SELECT day::text, count FROM usage_daily"))
    assert counts["2026-12-01"] == 7
    assert counts[datetime.now(timezone.utc).date().isoformat()] == 3


async def test_replacing_does_not_reset_todays_count(billing_db):
    old = await billing_db.add_key(daily_limit=2)
    assert [await call(old.secret) for _ in range(3)] == [200, 200, 429]
    new = await replace(billing_db, old)
    assert await call(new.secret) == 429


async def test_old_key_stops_and_new_key_works(billing_db):
    old = await billing_db.add_key()
    new = await replace(billing_db, old)
    assert await call(old.secret) == 401
    assert await call(new.secret) == 200


async def test_requests_in_flight_leave_nothing_behind(billing_db):
    """The old key is in use, hard, at the moment it is replaced."""
    old = await billing_db.add_key()
    calls = [asyncio.create_task(call(old.secret)) for _ in range(40)]
    await asyncio.sleep(0.05)
    new = await replace(billing_db, old)
    answers = await asyncio.gather(*calls)   # a deadlock would raise here, or above
    assert set(answers) <= {200, 401}
    assert await left_under(billing_db, old.key_hash) == (0, 0)
    assert (await left_under(billing_db, new.key_hash))[0] == answers.count(200)


async def test_a_request_that_loses_the_race_is_refused(billing_db, monkeypatch):
    """The key is replaced after the limiter has looked it up, before it charges."""
    from app.middleware import rate_limit

    old = await billing_db.add_key()
    charge = rate_limit.consume_quota

    async def replaced_first(*args):
        await replace(billing_db, old)
        return await charge(*args)

    monkeypatch.setattr(rate_limit, "consume_quota", replaced_first)
    assert await call(old.secret) == 401
    assert await left_under(billing_db, old.key_hash) == (0, 0)


async def test_stripe_messages_still_reach_a_replaced_key(billing_db, stripe):
    old = await billing_db.add_key()
    stripe.subscription(key_id=await billing_db.key_id(old))
    await sync.sync_subscription("sub_1")
    new = await replace(billing_db, old)
    assert (await billing_db.key_row(new.key_prefix))["tier"] == "starter"
    stripe.subs["sub_1"]["status"] = "canceled"
    await sync.sync_subscription("sub_1")
    row = await billing_db.key_row(new.key_prefix)
    assert (row["tier"], row["daily_limit"]) == ("free", 1000)


# --------------------------------------------------------------- the pages


async def confirm(web, key_id):
    return await web.get("/manage/replace", params={"key": key_id})


async def test_replace_through_the_pages(web, billing_db, outbox):
    old = await billing_db.add_key()
    key_id = await billing_db.key_id(old)
    await sign_in(web, outbox)
    outbox.clear()
    asked = await confirm(web, key_id)
    assert old.key_prefix in asked.text
    assert "The old key stops working immediately." in asked.text
    assert (await billing_db.key_row(old.key_prefix)) is not None  # nothing changed yet

    done = await web.post("/manage/replace", data={"key": key_id, "csrf": csrf_in(asked)})

    assert done.status_code == 200 and done.headers["cache-control"] == "no-store"
    secret = re.search(r"lxr_[\w-]{43}", done.text).group(0)
    assert await call(secret) == 200 and await call(old.secret) == 401
    listing = html.unescape((await web.get("/manage/keys")).text)
    assert secret[:12] in listing and secret not in listing
    # The owner is told, without a working key in the message.
    [message] = outbox
    assert message.to == "ana@example.com"
    assert old.key_prefix in message.text and secret[:12] in message.text
    assert secret not in message.text + message.html


@pytest.mark.parametrize("email,revoked", [("bob@example.com", False), ("ana@example.com", True)],
                         ids=["someone-elses", "revoked"])
async def test_cannot_replace(web, billing_db, outbox, email, revoked):
    mine = await billing_db.add_key()
    target = await billing_db.add_key(email, revoked=revoked)
    await sign_in(web, outbox)
    csrf = csrf_in(await confirm(web, await billing_db.key_id(mine)))
    key_id = await billing_db.key_id(target)
    assert (await confirm(web, key_id)).status_code == 404
    response = await web.post("/manage/replace", data={"key": key_id, "csrf": csrf})
    assert response.status_code == 404
    assert (await billing_db.key_row(target.key_prefix))["key_hash"] == target.key_hash


async def test_replace_needs_the_form_token(web, billing_db, outbox):
    key = await billing_db.add_key()
    key_id = await billing_db.key_id(key)
    await sign_in(web, outbox)
    for data in ({"key": key_id}, {"key": key_id, "csrf": "0" * 64}, {"key": key_id, "csrf": "é"}):
        assert (await web.post("/manage/replace", data=data)).status_code == 403
    assert (await billing_db.key_row(key.key_prefix)) is not None


async def test_replace_needs_a_session(web, billing_db):
    key_id = await billing_db.key_id(await billing_db.add_key())
    assert (await confirm(web, key_id)).status_code == 303
    assert (await web.post("/manage/replace", data={"key": key_id})).status_code == 303


@pytest.mark.parametrize("key_id", ["", "abc", 10**12, -1])
async def test_a_nonsense_key_number_is_not_a_crash(web, billing_db, outbox, key_id):
    await billing_db.add_key()
    await sign_in(web, outbox)
    assert (await confirm(web, key_id)).status_code in (404, 422)
