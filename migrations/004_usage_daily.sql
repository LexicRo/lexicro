-- 004_usage_daily.sql
--
-- One counter row per caller per UTC day, so the daily quota can be enforced by
-- a single atomic statement instead of counting request_log rows (OQ-002).
--
-- The limiter increments with:
--
--   INSERT INTO usage_daily (tracker, day, count) VALUES (:t, :d, 1)
--   ON CONFLICT (tracker, day) DO UPDATE SET count = usage_daily.count + 1
--     WHERE usage_daily.count < :limit
--   RETURNING count;            -- no row back means the limit is reached: 429
--
-- Concurrent requests for the same caller queue on the row lock, and each
-- re-checks the WHERE against the committed count, so the limit cannot be
-- crossed. The old count-then-insert could let every in-flight request through.
--
-- `tracker` is namespaced so a key and an address can never collide:
--   'key:' || api_keys.key_hash   (64 hex characters)
--   'ip:'  || caller IP address   (up to 45 characters for IPv6)
--
-- Retention: rows naming an IP address are personal data, like request_log's,
-- and are pruned on the same 90-day schedule by scripts/backup.sh.
--
-- No BEGIN/COMMIT here: scripts/migrate.py runs each file in its own transaction.

CREATE TABLE IF NOT EXISTS usage_daily (
    tracker  VARCHAR(80) NOT NULL,
    day      DATE        NOT NULL,
    count    INTEGER     NOT NULL CHECK (count >= 0),
    PRIMARY KEY (tracker, day)
);

-- Deploying mid-day must not hand every caller a fresh quota: carry today's
-- usage over from request_log. Earlier days are history, not quota.
INSERT INTO usage_daily (tracker, day, count)
SELECT CASE WHEN key_hash IS NOT NULL THEN 'key:' || key_hash
            ELSE 'ip:' || ip_address
       END,
       (NOW() AT TIME ZONE 'UTC')::date,
       COUNT(*)
  FROM request_log
 WHERE requested_at >= ((NOW() AT TIME ZONE 'UTC')::date)::timestamp AT TIME ZONE 'UTC'
   AND (key_hash IS NOT NULL OR ip_address IS NOT NULL)
 GROUP BY 1
ON CONFLICT (tracker, day) DO NOTHING;
