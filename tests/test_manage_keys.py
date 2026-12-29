"""scripts/manage_keys.py's set-limit subcommand.

scripts/manage_keys.py is a standalone script, not a package under app/, so it
is loaded here the same way `python scripts/manage_keys.py` would load it: by
putting scripts/ on sys.path and importing it as a top-level module.
"""

import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import pytest  # noqa: E402

import manage_keys  # noqa: E402


def test_set_limit_subcommand_dispatches_to_set_limit():
    parser = manage_keys.build_parser()
    args = parser.parse_args(["set-limit", "--prefix", "lxr_kJ8mN2pQ", "--limit", "5000"])
    assert args.fn is manage_keys.set_limit
    assert args.prefix == "lxr_kJ8mN2pQ"
    assert args.limit == 5000


def test_set_limit_requires_both_arguments():
    parser = manage_keys.build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["set-limit", "--prefix", "lxr_kJ8mN2pQ"])


def test_validate_limit_rejects_zero_and_negative():
    # A zero limit silently bricks a key rather than revoking it, which is a
    # different operation with its own subcommand. Refuse it loudly instead.
    for bad in (0, -1, -1000):
        with pytest.raises(SystemExit):
            manage_keys._validate_limit(bad)


def test_validate_limit_accepts_positive():
    assert manage_keys._validate_limit(5000) == 5000


def test_existing_subcommands_still_dispatch():
    # build_parser() is an extraction from main(); prove it did not drop anything.
    parser = manage_keys.build_parser()
    assert parser.parse_args(["list"]).fn is manage_keys.list_keys
    assert parser.parse_args(["revoke", "--prefix", "lxr_x"]).fn is manage_keys.revoke
    issued = parser.parse_args(["issue", "--email", "a@b.c"])
    assert issued.fn is manage_keys.issue
    assert issued.daily_limit == 1000


# ------------------------------------------------------------------- delete
#
# `delete` erases one person's data on request (GDPR Art. 17; privacy policy
# §6): their keys, the requests and daily counts recorded against those keys,
# and their key-request rows. Run against a throwaway schema in the
# DATABASE_URL database; skipped when no database is reachable.

import os  # noqa: E402
import uuid  # noqa: E402
from datetime import datetime, timezone  # noqa: E402

import asyncpg  # noqa: E402
import pytest_asyncio  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

from app.keys import generate_key  # noqa: E402

load_dotenv()
_DATABASE_URL = os.getenv("DATABASE_URL", "")
_MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"

_KEYS_AND_LOG = """
CREATE TABLE api_keys (
    id           SERIAL PRIMARY KEY,
    key_hash     VARCHAR(64) UNIQUE NOT NULL,
    key_prefix   VARCHAR(16),
    email        VARCHAR(255),
    daily_limit  INTEGER DEFAULT 1000,
    active       BOOLEAN DEFAULT TRUE,
    revoked_at   TIMESTAMPTZ
);
CREATE TABLE request_log (
    id           SERIAL PRIMARY KEY,
    key_hash     VARCHAR(64),
    ip_address   VARCHAR(45),
    endpoint     VARCHAR(100),
    requested_at TIMESTAMPTZ DEFAULT NOW()
);
"""


@pytest_asyncio.fixture
async def conn():
    if not _DATABASE_URL:
        pytest.skip("DATABASE_URL not set")
    try:
        c = await asyncpg.connect(
            _DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://", 1), timeout=3
        )
    except Exception as exc:  # noqa: BLE001 -- any failure means "no database here"
        pytest.skip(f"no database reachable: {exc}")
    schema = f"test_erase_{uuid.uuid4().hex[:12]}"
    await c.execute(f"CREATE SCHEMA {schema}")
    await c.execute(f"SET search_path TO {schema}")
    await c.execute(_KEYS_AND_LOG)
    for name in ("003_key_requests.sql", "004_usage_daily.sql", "005_billing.sql"):
        await c.execute((_MIGRATIONS / name).read_text(encoding="utf-8"))
    try:
        yield c
    finally:
        await c.execute(f"DROP SCHEMA {schema} CASCADE")
        await c.close()


async def _person(c, email: str, keys: int = 1) -> list:
    """Seed a person with `keys` keys, each used once, plus a key request."""
    issued = []
    for _ in range(keys):
        k = generate_key()
        await c.execute(
            "INSERT INTO api_keys (key_hash, key_prefix, email) VALUES ($1, $2, $3)",
            k.key_hash, k.key_prefix, email,
        )
        await c.execute(
            "INSERT INTO request_log (key_hash, ip_address, endpoint) "
            "VALUES ($1, '198.51.100.1', '/analyze')",
            k.key_hash,
        )
        await c.execute(
            "INSERT INTO usage_daily (tracker, day, count) VALUES ($1, $2, 1)",
            f"key:{k.key_hash}", datetime.now(timezone.utc).date(),
        )
        issued.append(k)
    await c.execute(
        "INSERT INTO key_requests (email, token_hash) VALUES ($1, $2)",
        email, uuid.uuid4().hex,
    )
    return issued


async def _rows(c) -> dict[str, int]:
    return {
        t: await c.fetchval(f"SELECT COUNT(*) FROM {t}")
        for t in ("api_keys", "request_log", "usage_daily", "key_requests")
    }


def test_delete_subcommand_dispatches_and_defaults_to_a_dry_run():
    parser = manage_keys.build_parser()
    args = parser.parse_args(["delete", "--email", "a@b.c"])
    assert args.fn is manage_keys.delete
    assert args.yes is False
    with pytest.raises(SystemExit):
        parser.parse_args(["delete"])  # --email is required


@pytest.mark.asyncio
async def test_a_dry_run_counts_but_deletes_nothing(conn):
    await _person(conn, "ana@example.com", keys=2)
    before = await _rows(conn)

    counts = await manage_keys.erase_subject(conn, "ana@example.com", apply=False)

    assert counts == {
        "api_keys": 2, "request_log": 2, "usage_daily": 2, "key_requests": 1,
        "subscriptions": 0, "checkouts": 0, "manage_links": 0,
    }
    assert await _rows(conn) == before


@pytest.mark.asyncio
async def test_delete_erases_one_person_and_nobody_else(conn):
    await _person(conn, "ana@example.com", keys=2)
    await _person(conn, "bob@example.com")
    await conn.execute(  # anonymous traffic: not linked to anyone, not touched
        "INSERT INTO request_log (key_hash, ip_address, endpoint) "
        "VALUES (NULL, '203.0.113.5', '/analyze')"
    )

    counts = await manage_keys.erase_subject(conn, "Ana@Example.COM", apply=True)

    assert counts == {
        "api_keys": 2, "request_log": 2, "usage_daily": 2, "key_requests": 1,
        "subscriptions": 0, "checkouts": 0, "manage_links": 0,
    }
    assert await _rows(conn) == {
        "api_keys": 1, "request_log": 2, "usage_daily": 1, "key_requests": 1,
    }
    assert await conn.fetchval(
        "SELECT COUNT(*) FROM api_keys WHERE email = 'bob@example.com'"
    ) == 1


@pytest.mark.asyncio
async def test_an_unknown_email_deletes_nothing(conn):
    await _person(conn, "ana@example.com")
    before = await _rows(conn)

    counts = await manage_keys.erase_subject(conn, "nobody@example.com", apply=True)

    assert counts == {
        "api_keys": 0, "request_log": 0, "usage_daily": 0, "key_requests": 0,
        "subscriptions": 0, "checkouts": 0, "manage_links": 0,
    }
    assert await _rows(conn) == before
