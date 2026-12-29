import logging
import os
from datetime import date, datetime, timezone

from fastapi import Request, HTTPException
from sqlalchemy import text

from app.billing import config as billing
from app.database import AsyncSessionLocal
from app.keys import hash_key, looks_like_key

ANONYMOUS_LIMIT = 10

logger = logging.getLogger("lexicro.quota")

# Trust proxy headers only when the app is actually behind a reverse proxy.
# If this is on and the app is ever exposed directly, a caller can forge
# X-Forwarded-For and get a fresh anonymous quota per request.
TRUST_PROXY = os.environ.get("TRUST_PROXY", "true").lower() in ("1", "true", "yes")


def client_ip(request: Request) -> str:
    """The caller's address, not the proxy's.

    Behind nginx, request.client.host is the Docker gateway -- the same value
    for every caller -- so anonymous quota tracked on it puts the entire
    internet in one 10/day bucket. Prefer the headers nginx sets.

    Requires nginx to be passing them, e.g.:

        proxy_set_header X-Real-IP       $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;

    X-Real-IP is preferred: nginx sets it to the immediate peer, so a client
    cannot forge it. X-Forwarded-For is a caller-supplied chain and only its
    rightmost entry is trustworthy -- the leftmost is whatever the client felt
    like sending.
    """
    if TRUST_PROXY:
        real_ip = request.headers.get("X-Real-IP")
        if real_ip:
            return real_ip.strip()
        forwarded = request.headers.get("X-Forwarded-For")
        if forwarded:
            # rightmost entry was appended by our own proxy
            return forwarded.split(",")[-1].strip()
    return request.client.host


async def consume_quota(db, tracker: str, daily_limit: int, day: date | None = None) -> bool:
    """Take one request from `tracker`'s quota for today (UTC). False if none is left.

    One statement, so it is atomic (OQ-002, migration 004): concurrent requests
    for the same tracker queue on the row lock, and each re-evaluates the WHERE
    against the committed count, so the limit cannot be crossed. The row lock is
    held until the caller commits, which serialises one caller's requests for
    the length of that transaction -- a few milliseconds, never across callers.

    A refused request leaves the count unchanged: the WHERE blocks the update,
    and RETURNING then yields no row.
    """
    if daily_limit <= 0:
        # The INSERT branch would otherwise admit the first request of the day.
        return False
    if day is None:
        day = datetime.now(timezone.utc).date()
    result = await db.execute(
        text(
            "INSERT INTO usage_daily (tracker, day, count) VALUES (:tracker, :day, 1) "
            "ON CONFLICT (tracker, day) DO UPDATE SET count = usage_daily.count + 1 "
            "WHERE usage_daily.count < :limit "
            "RETURNING count"
        ),
        {
            "tracker": tracker,
            "day": day,
            "limit": daily_limit,
        },
    )
    return result.first() is not None


async def refund_quota(tracker: str, day: date) -> None:
    """Give one request back to `tracker`'s quota for `day`. Never below zero.

    `day` is the day the request was charged to, not today: a request that
    started at 23:59:59 UTC and failed after midnight refunds yesterday's
    counter, which is the one it used.
    """
    async with AsyncSessionLocal() as db:
        await db.execute(
            text(
                "UPDATE usage_daily SET count = count - 1 "
                "WHERE tracker = :tracker AND day = :day AND count > 0"
            ),
            {"tracker": tracker, "day": day},
        )
        await db.commit()


async def refund_on_server_error(request: Request, call_next):
    """HTTP middleware: a request the SERVER failed does not use up quota.

    check_rate_limit records what it charged in request.state.quota; when the
    response is a 5xx, or the endpoint raised, that charge is given back.
    Client errors (4xx, including 422 validation) still count: otherwise a
    caller could hammer the API with malformed requests for free.

    The request stays in request_log either way -- that is a record of what
    was asked, not of what was billed.
    """
    try:
        response = await call_next(request)
    except Exception:
        await _refund_charge(request)
        raise
    if response.status_code >= 500:
        await _refund_charge(request)
    return response


async def _refund_charge(request: Request) -> None:
    charge = getattr(request.state, "quota", None)
    if charge is None:
        return  # no quota was taken: a public route, a 401, a 429
    try:
        await refund_quota(*charge)
    except Exception:
        # A failed refund costs the caller one request. Masking the original
        # failure with this one would cost far more to diagnose.
        logger.exception("quota refund failed for %s", charge[0])


def _next_step(tier: str | None, daily_limit: int) -> str:
    """What someone at their limit can do. Only ever offer what /upgrade offers."""
    if not billing.billing_enabled():
        return "Upgrade your plan for a higher limit."
    if tier != billing.STARTER_TIER and daily_limit < billing.STARTER_LIMIT:
        return f"Upgrade for a higher limit: {billing.public_base_url()}/upgrade"
    return "For a higher limit, get in touch: contact@lexicro.com"


async def check_rate_limit(request: Request):
    """
    Check API key and rate limit for each request.
    - No key: anonymous quota (10 req/day) tracked by IP
    - Valid key: key's daily_limit applies
    - Invalid key: 401

    Keys are stored as SHA-256 digests, never in plaintext, so lookup hashes the
    supplied value and matches on that. Errors quote the key's PREFIX -- the
    first 12 characters, kept in plaintext -- so a user can report a problem by
    pasting the error message, without either party handling a working
    credential. The prefix is echoed only for a key that was FOUND in the
    database; reflecting an unrecognised caller-supplied string back would put
    arbitrary input into error output and logs.
    """
    api_key = request.headers.get("X-API-Key")
    ip_address = client_ip(request)
    endpoint = request.url.path

    async with AsyncSessionLocal() as db:
        key_prefix = None

        if api_key:
            # Shape check first: rejects scanners and typos without a query.
            # Not a security control -- the hash lookup is -- just cheap triage.
            if not looks_like_key(api_key):
                raise HTTPException(status_code=401, detail="Invalid API key.")

            key_hash = hash_key(api_key)
            result = await db.execute(
                text(
                    "SELECT daily_limit, active, revoked_at, key_prefix, tier "
                    "FROM api_keys WHERE key_hash = :key_hash"
                ),
                {"key_hash": key_hash},
            )
            row = result.fetchone()

            if not row:
                raise HTTPException(status_code=401, detail="Invalid API key.")
            key_prefix = row.key_prefix
            if row.revoked_at is not None:
                raise HTTPException(
                    status_code=401,
                    detail=f"API key {key_prefix} has been revoked.",
                )
            if not row.active:
                raise HTTPException(
                    status_code=401,
                    detail=f"API key {key_prefix} is inactive.",
                )

            daily_limit = row.daily_limit
            tracker = f"key:{key_hash}"
        else:
            daily_limit = ANONYMOUS_LIMIT
            key_hash = None
            tracker = f"ip:{ip_address}"

        day = datetime.now(timezone.utc).date()
        if not await consume_quota(db, tracker, daily_limit, day):
            if api_key:
                detail = (
                    f"Daily rate limit exceeded for {key_prefix} "
                    f"({daily_limit} requests/day). {_next_step(row.tier, daily_limit)}"
                )
            else:
                detail = (
                    f"Daily rate limit exceeded ({daily_limit} requests/day). "
                    f"Provide an API key for a higher limit."
                )
            raise HTTPException(status_code=429, detail=detail)

        await db.execute(
            text(
                "INSERT INTO request_log (key_hash, ip_address, endpoint) "
                "VALUES (:key_hash, :ip, :endpoint)"
            ),
            {"key_hash": key_hash, "ip": ip_address, "endpoint": endpoint},
        )

        if key_hash is not None:
            # Cheap, and makes `manage_keys.py list` genuinely useful for
            # spotting keys that were issued and never touched.
            touched = await db.execute(
                text("UPDATE api_keys SET last_used_at = NOW() WHERE key_hash = :h"),
                {"h": key_hash},
            )
            if touched.rowcount == 0:
                # Replaced by its owner since it was looked up above. Refuse, and
                # leave uncommitted what was just recorded: it would sit under a
                # key that no longer exists.
                raise HTTPException(status_code=401, detail="Invalid API key.")

        await db.commit()
        # Set only after the charge is committed: refund_on_server_error must
        # never give back a request that was not taken.
        request.state.quota = (tracker, day)
