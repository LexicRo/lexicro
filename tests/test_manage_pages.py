"""/upgrade and /manage: an emailed link in place of ever asking for a key."""

import html
import sys
from pathlib import Path

import pytest

from app.billing.config import KEY_SAFETY
from tests.billing_fixtures import (  # noqa: F401
    billing_db, billing_on, link_in, outbox, sign_in, stripe, web,
)

pytestmark = pytest.mark.asyncio
FORM = "https://tally.so/r/GxBBbz"


def words(response) -> str:
    """What the page says, without its markup."""
    import re

    return html.unescape(re.sub(r"<[^>]+>", "", response.text))


async def ask(web, email, ip="203.0.113.7"):
    return await web.post("/upgrade", data={"email": email}, headers={"X-Real-IP": ip})


@pytest.mark.parametrize("method,path", [
    ("GET", "/upgrade"), ("POST", "/upgrade"), ("GET", "/manage"), ("POST", "/manage"),
    ("GET", "/manage/keys"),
])
async def test_pages_do_not_exist_while_billing_is_off(web, monkeypatch, method, path):
    monkeypatch.setenv("BILLING_ENABLED", "")
    response = await web.request(method, path)
    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"}


# ----------------------------------------------------------- asking for a link


async def test_same_page_whether_or_not_the_address_has_a_key(web, billing_db, outbox):
    await billing_db.add_key("ana@example.com")
    known = await ask(web, "ana@example.com")
    assert known.status_code == 200
    for _ in range(3):
        over_the_limit = await ask(web, "ana@example.com")
    others = [
        await ask(web, "nobody@example.com", ip="203.0.113.8"),
        await ask(web, "not an address", ip="203.0.113.9"),
        await ask(web, "a\x00b@example.com", ip="203.0.113.9"),
        await ask(web, "a" * 300 + "@example.com", ip="203.0.113.9"),
        await web.post("/upgrade", data={}),
        over_the_limit,
    ]
    for other in others:
        assert (other.status_code, other.text) == (known.status_code, known.text)


async def test_known_address_gets_a_link(web, billing_db, outbox):
    key = await billing_db.add_key("ana@example.com")
    await ask(web, "ana@example.com")
    [message] = outbox
    assert message.to == "ana@example.com"
    token = link_in(message)
    assert f"/manage?token={token}" in message.html
    assert KEY_SAFETY in message.text
    assert key.secret not in message.text
    stored = await billing_db.conn.fetchval("SELECT token_hash FROM manage_links")
    assert stored and stored != token


@pytest.mark.parametrize("revoked", [False, True], ids=["no-key", "only-a-revoked-key"])
async def test_unknown_address_gets_the_no_key_email(web, billing_db, outbox, revoked):
    if revoked:
        await billing_db.add_key("bob@example.com", revoked=True)
    await ask(web, "bob@example.com")
    [message] = outbox
    assert message.to == "bob@example.com"
    for part in (message.text, message.html):
        assert FORM in part
        assert "/manage" not in part
    assert "there isn't a key for it" in message.text


async def test_address_is_matched_loosely(web, billing_db, outbox):
    await billing_db.add_key("ana@example.com")
    await ask(web, " Ana@Example.COM ")
    assert outbox[0].to == "ana@example.com"
    assert link_in(outbox[0])


async def test_link_limits(web, billing_db, outbox):
    await billing_db.add_key("ana@example.com")
    for n in range(4):
        await ask(web, "ana@example.com", ip=f"198.51.100.{n}")
    assert len(outbox) == 3
    outbox.clear()
    for n in range(6):
        await ask(web, f"nobody{n}@example.com", ip="203.0.113.50")
    assert len(outbox) == 5


@pytest.mark.parametrize("trick", [
    "a<victim@example.com>", "a,victim@example.com", "a@b@example.com", "a;victim@example.com",
    '"x"victim@example.com', "victim@example.com>",
])
async def test_the_email_limit_cannot_be_dodged(web, outbox, trick):
    """A mail service reads `name <address>` as the address inside."""
    assert (await ask(web, trick)).status_code == 200
    assert outbox == []


async def test_limits_reset_after_a_day(web, billing_db, outbox):
    await billing_db.add_key("ana@example.com")
    for _ in range(3):
        await ask(web, "ana@example.com")
    await billing_db.conn.execute(
        "UPDATE manage_links SET created_at = created_at - interval '25 hours'")
    await ask(web, "ana@example.com")
    assert len(outbox) == 4


async def test_a_failed_send_does_not_show(web, billing_db, monkeypatch):
    from app import email as email_module

    async def broken(*args, **kwargs):
        raise RuntimeError("resend is down")

    monkeypatch.setattr(email_module, "send_email", broken)
    assert (await ask(web, "ana@example.com")).status_code == 200


# ------------------------------------------------------------- using the link


async def test_opening_the_link_does_not_use_it_up(web, billing_db, outbox):
    """Mail scanners open links before the reader does."""
    await billing_db.add_key()
    await ask(web, "ana@example.com")
    token = link_in(outbox[0])
    for _ in range(3):
        opened = await web.get("/manage", params={"token": token})
        assert opened.status_code == 200 and token in opened.text
    response = await web.post("/manage", data={"token": token})
    assert (response.status_code, response.headers["location"]) == (303, "/manage/keys")


async def test_link_works_once(web, billing_db, outbox):
    await billing_db.add_key()
    await ask(web, "ana@example.com")
    token = link_in(outbox[0])
    await web.post("/manage", data={"token": token})
    again = await web.post("/manage", data={"token": token})
    assert again.status_code == 410 and 'href="/upgrade"' in again.text
    assert "set-cookie" not in again.headers


async def test_link_expires(web, billing_db, outbox):
    await billing_db.add_key()
    await ask(web, "ana@example.com")
    await billing_db.conn.execute(
        "UPDATE manage_links SET expires_at = expires_at - interval '1 hour'")
    response = await web.post("/manage", data={"token": link_in(outbox[0])})
    assert response.status_code == 410 and 'href="/upgrade"' in response.text


async def test_a_made_up_or_missing_token_is_refused(web):
    assert (await web.get("/manage")).status_code == 410
    for data in ({}, {"token": "made-up"}, {"token": ""}):
        assert (await web.post("/manage", data=data)).status_code == 410


async def test_the_token_is_escaped_in_the_page(web):
    response = await web.get("/manage", params={"token": '"><script>x</script>'})
    assert "<script>" not in response.text


async def test_session_cookie(web, billing_db, outbox):
    await billing_db.add_key()
    await ask(web, "ana@example.com")
    response = await web.post("/manage", data={"token": link_in(outbox[0])})
    parts = {p.strip().lower() for p in response.headers["set-cookie"].split(";")[1:]}
    assert response.headers["set-cookie"].startswith("lxm=")
    assert parts == {"httponly", "secure", "samesite=lax", "max-age=1800", "path=/"}

    assert (await web.get("/manage/keys")).status_code == 200
    await billing_db.conn.execute(
        "UPDATE manage_links SET session_expires_at = now() - interval '1 second'")
    expired = await web.get("/manage/keys")
    assert (expired.status_code, expired.headers["location"]) == (303, "/upgrade")


async def test_no_session_goes_to_the_start(web):
    response = await web.get("/manage/keys")
    assert (response.status_code, response.headers["location"]) == (303, "/upgrade")


# ------------------------------------------------------------------ the keys


async def test_your_keys_lists_only_my_active_keys(web, billing_db, outbox):
    free = await billing_db.add_key("Ana@example.com")
    paid = await billing_db.add_key("ana@example.com", tier="starter", daily_limit=10000)
    revoked = await billing_db.add_key("ana@example.com", revoked=True)
    other = await billing_db.add_key("bob@example.com")
    await billing_db.conn.execute(
        "INSERT INTO subscriptions (stripe_subscription_id, api_key_id, status, paid_until) "
        "VALUES ('sub_1', $1, 'active', '2027-02-14T12:00:00Z')", await billing_db.key_id(paid))
    await sign_in(web, outbox)
    page = words(await web.get("/manage/keys"))
    assert free.key_prefix in page and paid.key_prefix in page
    assert revoked.key_prefix not in page and other.key_prefix not in page
    assert "Free, 1,000 requests a day" in page
    assert "Starter, 10,000 requests a day" in page
    assert "Paid until 14 February 2027" in page
    assert "To cancel, sign in at link.com" in page and "contact@lexicro.com" in page


async def test_a_cancelled_plan_says_when_it_ends(web, billing_db, outbox):
    paid = await billing_db.add_key(tier="starter", daily_limit=10000)
    await billing_db.conn.execute(
        "INSERT INTO subscriptions (stripe_subscription_id, api_key_id, status, paid_until, "
        "cancel_at_period_end) VALUES ('sub_1', $1, 'active', '2027-02-14T12:00:00Z', true)",
        await billing_db.key_id(paid))
    await sign_in(web, outbox)
    assert "Cancelled. Ends on 14 February 2027" in words(await web.get("/manage/keys"))


@pytest.mark.parametrize("tier,limit,offered", [
    ("free", 1000, True), ("partner", 5000, True), ("partner", 9999, True),
    ("starter", 10000, False), ("partner", 10000, False), ("partner", 50000, False),
])
async def test_upgrade_button_rules(web, billing_db, outbox, tier, limit, offered):
    key = await billing_db.add_key(tier=tier, daily_limit=limit)
    await sign_in(web, outbox)
    page = await web.get("/manage/keys")
    key_id = await billing_db.key_id(key)
    assert (f'href="/manage/upgrade?key={key_id}"' in page.text) is offered
    assert f'href="/manage/replace?key={key_id}"' in page.text


async def test_private_headers_and_wording(web, billing_db, outbox):
    await billing_db.add_key()
    await sign_in(web, outbox)
    for path in ("/upgrade", "/manage/keys"):
        response = await web.get(path)
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["referrer-policy"] == "no-referrer"
        assert response.headers["x-frame-options"] == "DENY"
        assert KEY_SAFETY in words(response)


async def test_key_safety_wording_is_exact():
    assert KEY_SAFETY == (
        "Your API key belongs only in the X-API-Key header of your requests. We will never "
        "ask you for it anywhere else: not by email, not on a web page, not in support."
    )


# --------------------------------------------------------------------- purge


async def test_purge_clears_old_billing_rows_only(billing_db):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import purge_key_requests

    c = billing_db.conn
    key_id = await billing_db.key_id(await billing_db.add_key())
    await c.execute("""
        INSERT INTO manage_links (email, expires_at, used_at) VALUES
          ('old-unused', now() - interval '3 days', NULL),
          ('new-unused', now() - interval '1 day', NULL),
          ('old-used', now() - interval '31 days', now() - interval '31 days'),
          ('new-used', now() - interval '5 days', now() - interval '5 days')""")
    await c.execute("""
        INSERT INTO stripe_events (event_id, handled_at) VALUES
          ('old', now() - interval '31 days'), ('new', now() - interval '29 days')""")
    await c.executemany(
        "INSERT INTO checkouts (stripe_session_id, api_key_id, state, start_now_at, "
        "start_now_version, created_at) "
        "VALUES ($1, $2, $3, now(), 'v', now() - $4 * interval '1 day')",
        [("old-open", key_id, "open", 31), ("old-paid", key_id, "complete", 31),
         ("new-open", key_id, "open", 1)])
    async with billing_db.sessionmaker() as s, s.begin():
        await purge_key_requests.purge(await s.connection())

    async def left(column, table):
        return {r[0] for r in await c.fetch(f"SELECT {column} FROM {table}")}

    assert await left("email", "manage_links") == {"new-unused", "new-used"}
    assert await left("event_id", "stripe_events") == {"new"}
    assert await left("stripe_session_id", "checkouts") == {"old-paid", "new-open"}
