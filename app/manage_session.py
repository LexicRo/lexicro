"""Proving an address is yours: a one-time emailed link, then a short session.

There are no accounts or passwords. A link works once and for an hour; using it
starts a 30-minute session, held in a cookie. Both secrets are random and stored
only as hashes.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass

from fastapi import HTTPException, Request
from sqlalchemy import text

from app import database
from app.billing.config import STARTER_LIMIT, STARTER_TIER
from app.keys import hash_key

COOKIE = "lxm"
SESSION_SECONDS = 1800
MAX_LINKS_PER_EMAIL_24H = 3
MAX_LINKS_PER_IP_24H = 5

# Any fixed number: makes counting and inserting one step for all callers.
_LINK_LOCK = 0x4C584D

# One bare address. Mail services read `name <address>` and lists as the addresses
# inside, which would let one person be mailed under any number of spellings.
_ADDRESS = re.compile(r"""[^\s@<>,;:"()\[\]\\]+@[^\s@<>,;:"()\[\]\\]+\.[^\s@<>,;:"()\[\]\\]+""")


@dataclass(frozen=True)
class LinkRequest:
    kind: str  # link | no_key | limited | invalid
    email: str
    token: str | None = None


@dataclass(frozen=True)
class Session:
    email: str
    csrf: str


def _plausible(email: str) -> bool:
    return len(email) <= 255 and email.isprintable() and _ADDRESS.fullmatch(email) is not None


async def request_link(email: str, ip: str) -> LinkRequest:
    """Record a request for a link, and mint one if the address has a key.

    An address without a key is recorded too, so that the limits stop someone
    from using the page to send mail to strangers.
    """
    email = email.strip().lower()
    if not _plausible(email):
        return LinkRequest("invalid", email)
    async with database.BillingSessionLocal() as db, db.begin():
        await db.execute(text("SELECT pg_advisory_xact_lock(:n)"), {"n": _LINK_LOCK})
        recent = (await db.execute(
            text("SELECT count(*) FILTER (WHERE email = :e) AS by_email, "
                 "count(*) FILTER (WHERE source_ip = :ip) AS by_ip FROM manage_links "
                 "WHERE (email = :e OR source_ip = :ip) "
                 "AND created_at > now() - interval '24 hours'"),
            {"e": email, "ip": ip},
        )).one()
        if recent.by_email >= MAX_LINKS_PER_EMAIL_24H or recent.by_ip >= MAX_LINKS_PER_IP_24H:
            return LinkRequest("limited", email)
        token = secrets.token_urlsafe(32) if await my_keys(db, email) else None
        await db.execute(
            text("INSERT INTO manage_links (email, source_ip, token_hash) VALUES (:e, :ip, :t)"),
            {"e": email, "ip": ip, "t": hash_key(token) if token else None},
        )
    return LinkRequest("link" if token else "no_key", email, token)


async def open_session(token: str) -> str | None:
    """Use up a link and return the session's secret. None if it can't be used.

    One statement, so two clicks at once cannot both succeed.
    """
    session = secrets.token_urlsafe(32)
    async with database.BillingSessionLocal() as db, db.begin():
        used = (await db.execute(
            text("UPDATE manage_links SET used_at = now(), session_hash = :s, "
                 "session_expires_at = now() + make_interval(secs => :ttl) "
                 "WHERE token_hash = :t AND used_at IS NULL AND expires_at > now() "
                 "RETURNING id"),
            {"s": hash_key(session), "ttl": SESSION_SECONDS, "t": hash_key(token)},
        )).first()
    return session if used else None


async def require_session(request: Request) -> Session:
    """Route dependency: whose keys this visitor may see. Without a session, it
    sends them to ask for a link."""
    cookie = request.cookies.get(COOKIE, "")
    if cookie:
        async with database.BillingSessionLocal() as db:
            email = (await db.execute(
                text("SELECT email FROM manage_links "
                     "WHERE session_hash = :s AND session_expires_at > now()"),
                {"s": hash_key(cookie)},
            )).scalar()
        if email:
            # Derived, so there is nothing more to store: another site can make
            # a browser send the cookie, but cannot read it to work this out.
            return Session(email, hash_key(f"csrf:{cookie}"))
    raise HTTPException(status_code=303, headers={"Location": "/upgrade"})


def check_csrf(session: Session, sent: str) -> None:
    if not secrets.compare_digest(session.csrf.encode(), sent.encode()):
        raise HTTPException(status_code=403, detail="This form has expired. Go back and reload.")


async def my_keys(db, email: str, key_id: int | None = None) -> list:
    """The address's working keys, with the live subscription behind each."""
    rows = await db.execute(
        text("SELECT k.id, k.key_prefix, k.tier, k.daily_limit, s.stripe_subscription_id, "
             "s.status, s.paid_until, s.cancel_at_period_end FROM api_keys k "
             "LEFT JOIN subscriptions s ON s.api_key_id = k.id "
             "AND s.status IN ('active', 'past_due') "
             "WHERE lower(k.email) = :e AND k.active AND k.revoked_at IS NULL "
             "AND (CAST(:id AS INTEGER) IS NULL OR k.id = :id) ORDER BY k.id"),
        {"e": email, "id": key_id},
    )
    return list(rows)


def can_upgrade(key) -> bool:
    return (
        key.stripe_subscription_id is None
        and key.tier != STARTER_TIER
        and key.daily_limit < STARTER_LIMIT
    )
