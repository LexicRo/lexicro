-- 005_billing.sql
--
-- The paid plan: emailed links for managing a key, and the Stripe subscription
-- behind a key's plan. Only new tables; nothing existing changes.
--
-- api_keys stays the only table the limiter reads for a key's plan. These tables
-- explain why a key is on the plan it is on, and what to restore afterwards.
--
-- No BEGIN/COMMIT here: scripts/migrate.py runs each file in its own transaction.

-- One emailed link, and the page session it opens. Tokens are stored hashed,
-- like key_requests. An address without a key gets a row with no token, so the
-- sending limits count it too.
CREATE TABLE IF NOT EXISTS manage_links (
    id                 SERIAL PRIMARY KEY,
    email              VARCHAR(255) NOT NULL,
    source_ip          VARCHAR(64),
    token_hash         VARCHAR(64) UNIQUE,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at         TIMESTAMPTZ NOT NULL DEFAULT (now() + interval '1 hour'),
    used_at            TIMESTAMPTZ,
    session_hash       VARCHAR(64) UNIQUE,
    session_expires_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS manage_links_email_idx ON manage_links (email, created_at);
CREATE INDEX IF NOT EXISTS manage_links_ip_idx ON manage_links (source_ip, created_at);

-- One Stripe Checkout page opened for a key, with the consent given for it.
CREATE TABLE IF NOT EXISTS checkouts (
    stripe_session_id VARCHAR(255) PRIMARY KEY,
    api_key_id        INTEGER NOT NULL REFERENCES api_keys (id),
    state             VARCHAR(20) NOT NULL DEFAULT 'open'
                      CHECK (state IN ('open', 'complete', 'expired')),
    start_now_at      TIMESTAMPTZ NOT NULL,
    start_now_version VARCHAR(20) NOT NULL,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS checkouts_key_idx ON checkouts (api_key_id, created_at);

-- No ON DELETE CASCADE, on purpose: a key cannot be deleted from under a
-- subscription by accident.
CREATE TABLE IF NOT EXISTS subscriptions (
    stripe_subscription_id VARCHAR(255) PRIMARY KEY,
    stripe_customer_id     VARCHAR(255),
    api_key_id             INTEGER NOT NULL REFERENCES api_keys (id),
    status                 VARCHAR(30) NOT NULL,
    paid_until             TIMESTAMPTZ,
    cancel_at_period_end   BOOLEAN NOT NULL DEFAULT FALSE,
    restore_tier           VARCHAR(20) NOT NULL DEFAULT 'free',
    restore_limit          INTEGER NOT NULL DEFAULT 1000,
    start_now_at           TIMESTAMPTZ,
    start_now_version      VARCHAR(20),
    created_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at             TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS subscriptions_key_idx ON subscriptions (api_key_id);
CREATE UNIQUE INDEX IF NOT EXISTS subscriptions_one_live_per_key
    ON subscriptions (api_key_id) WHERE status IN ('active', 'past_due');

-- Stripe messages already handled, so a repeat is skipped.
CREATE TABLE IF NOT EXISTS stripe_events (
    event_id   VARCHAR(255) PRIMARY KEY,
    handled_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
