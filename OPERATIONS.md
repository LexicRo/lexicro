# Unattended-operation checklist

Everything needed for the deployment to survive a fortnight without anyone
watching it. Ordered by what breaks worst if skipped.

---

## 1. Restart policies — the one that actually matters

Neither container currently has a `restart:` policy. **If the host reboots for
any reason — kernel update, Hetzner maintenance, an OOM — nothing comes back
up.** The API stays down until someone logs in.

In `docker-compose.yml`, add one line to **each** service:

```yaml
services:
  db:
    image: postgres:18
    restart: unless-stopped          # <-- add
    environment:
      ...

  api:
    build: .
    restart: unless-stopped          # <-- add
    ports:
      ...
```

`unless-stopped` rather than `always`: if you deliberately stop a container to
work on something, it stays stopped across a reboot instead of surprising you by
coming back.

Verify it survives a real reboot rather than trusting the config:

```bash
cd /opt/lexicro && docker compose up -d
sudo reboot
# wait ~60s, then from your machine:
curl.exe -s -o NUL -w "%{http_code}`n" https://api.lexicro.com/health
```

---

## 2. Log rotation — unbounded by default

Docker's `json-file` driver keeps container logs forever. Slow, but it only ends
one way: a full disk, which takes the database down with it.

Add to **each** service in `docker-compose.yml`:

```yaml
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "3"
```

Caps each container at 30 MB. Applies to newly created containers, so it takes
effect on the next `docker compose up -d --build`.

Check what has already accumulated:

```bash
du -sh /var/lib/docker/containers/*/*-json.log | sort -h | tail
```

---

## 3. Database backups

```bash
sudo mkdir -p /var/backups/lexicro

# run once by hand -- catches wrong paths or service names immediately
sudo bash /opt/lexicro/scripts/backup.sh
ls -lh /var/backups/lexicro/
```

Then schedule it. **`scripts/crontab` in the repo is the single source of truth**
for this host's schedule — install it rather than hand-editing:

```bash
sudo crontab -l                              # check nothing else is scheduled first
sudo crontab /opt/lexicro/scripts/crontab
sudo crontab -l                              # confirm both jobs are in
```

`crontab <file>` replaces the whole crontab, which is the point — the host's
schedule then matches the repo exactly, and a rebuild reproduces it. It also
means anything added by hand and never committed is discarded, so read the
first `crontab -l` before running the second command.

The backup runs at 03:17. An odd minute, deliberately: everything on a default
Linux box runs at exactly 03:00.

Until 2026-08-20 this schedule existed **only** in root's crontab on the live
host, and three different versions of the backup line appeared across this file
and `backup.sh`'s header — none matching what was actually running. Rebuilding
the box from the repo produced a server with no backups and no purge, and
nothing in the repo revealed the omission.

**Prove a restore works.** An untested backup is a hope, not a backup:

```bash
gunzip -c /var/backups/lexicro/lexicro-*.sql.gz | head -40
gunzip -c /var/backups/lexicro/lexicro-*.sql.gz | grep -c "INSERT\|COPY"
```

You want to see the schema and your `api_keys` rows.

### Hetzner automated backups

Worth enabling alongside, at **20% of the server price** (~€1.20–1.60/month for
a box this size, up to 7 retained). Console → your server → Backups.

They cover different failures. The Hetzner image restores the whole machine
after disk loss or a botched upgrade. The `pg_dump` is a readable SQL file you
can inspect, partially restore, or move to another host — which is what you
actually reach for when the problem is "I deleted the wrong rows".

Both, given the price.

---

## 4. Monitoring — otherwise "down" means "down until I check"

The script cannot monitor the host it runs on. Use something external.

**Two checks, watching two different things.** This distinction is the whole
point and was got wrong until 2026-08-26, when a single check named *"LexicRo
Health"* turned out to report only whether the backup had finished — it would
have stayed green through a total API outage, and it went red for a backup
problem while the API was serving normally.

| check | pinged by | goes red when |
|---|---|---|
| **LexicRo nightly backup** | `scripts/backup.sh`, 03:17 daily | no verified dump was written last night |
| **LexicRo API** | `scripts/probe_api.sh`, every 10 min | `https://api.lexicro.com/health` stops returning 200, **or** the host stops running cron |

Neither can speak for the other. Do not merge them, and do not name either one
something that sounds like both.

**Set them up.** Create two checks at healthchecks.io (free), then put their
ping URLs in `/opt/lexicro/.env` — **not** in the crontab lines:

```bash
echo 'BACKUP_HEALTHCHECK_URL=https://hc-ping.com/your-backup-uuid' >> /opt/lexicro/.env
echo 'API_HEALTHCHECK_URL=https://hc-ping.com/your-api-uuid'       >> /opt/lexicro/.env
sudo bash /opt/lexicro/scripts/backup.sh     # confirm: "pinged backup healthcheck"
sudo bash /opt/lexicro/scripts/probe_api.sh  # confirm: "probe ok, pinged api healthcheck"
sudo crontab -l                              # diff before installing -- see below
sudo crontab /opt/lexicro/scripts/crontab
```

Suggested check settings: the backup check on a 1-day period with a 2-hour
grace; the API check on a 10-minute period with a **25-minute** grace, so one
missed run does not page but two in a row do.

`BACKUP_HEALTHCHECK_URL` was called `HEALTHCHECK_URL` before 2026-08-26. The old
name still works and logs a note asking you to rename it — an unqualified name
stopped being safe once a second check existed.

**What the API check still cannot see.** `probe_api.sh` runs *on this host*, so
it cannot tell "the API is down" from "this host's outbound network is broken",
and it will not notice the API being unreachable from the wider internet while
reachable from Nuremberg. A third-party poller (UptimeRobot, Better Stack,
Hetzner's own) pointed at the same URL is the only real fix, and it is five
minutes of setup if you want the belt as well as the braces.

**And what a green API check does not prove.** `/health` is unauthenticated. As
of 0.6.2 it makes a bounded `SELECT 1` and returns **503** with
`{"status": "degraded", "database": "unreachable"}` when that fails, so a green
tick now means the process is up, nginx is routing, the certificate is valid
**and** the connection pool can reach Postgres (ADR-0028, closing OQ-022).

It still does not prove the API can serve a **keyed** request. Authentication
and the daily quota read `api_keys` through the rate limiter, and nothing in
this probe exercises that path — deliberately, because doing so would cost
quota, put a working key in another place, and pollute `request_log` with
synthetic traffic. Read a green tick as "serving, and the database answers",
not as "everything works".

**A red API check can now mean the database rather than the API.** Curl the
endpoint before assuming the container is down — a 503 carrying
`"database": "unreachable"` is a database problem with a healthy process, and
`docker compose ps` will show `api` as `unhealthy` for the same reason.

`backup.sh` reads that one key out of `.env` at run time, so the scheduled line
in `scripts/crontab` carries no secret and stays safe to paste anywhere. The URL
is a capability — anyone holding it can mark the check healthy and mask a backup
that has silently stopped — and it leaked twice while it lived inline on the
cron line. An env var set by the caller still takes precedence, so an older
inline crontab line keeps working if you have one.

The script pings on success. If backups stop — cron broken, disk full, host
gone — the silence is what triggers the alert. Failure modes that produce no
output are exactly the ones you otherwise discover far too late.

---

## 5. Certificate renewal

If TLS is Let's Encrypt via certbot, renewal is usually automatic — but confirm
it, because an expired certificate two weeks into a holiday breaks everything
including your own ability to check on it:

```bash
systemctl list-timers | grep -i certbot
sudo certbot certificates          # look at the expiry date
```

If the expiry falls inside your time away and no timer is active, renew now:

```bash
sudo certbot renew --dry-run
```

---

## 6. Disk headroom

```bash
df -h /
docker system df
```

You had 68 GB free, so this is comfortable. If images have accumulated from
repeated rebuilds:

```bash
docker image prune -f
```

---

## Before you go — five commands

Run from `/opt/lexicro`: `docker compose` finds `docker-compose.yml` in the
current directory, and anywhere else it reports no project.

```bash
cd /opt/lexicro
docker compose ps                                    # both Up, db healthy
sudo bash /opt/lexicro/scripts/backup.sh             # backup works
sudo crontab -l                                      # cron installed
df -h / && free -m                                   # disk and memory headroom
curl -s -o /dev/null -w "%{http_code}\n" https://api.lexicro.com/health
```

And one from your own machine, to confirm it works from outside:

```powershell
curl.exe -s -o NUL -w "%{http_code}`n" https://api.lexicro.com/guide
```

---
## Recreating the db container

Everything here uses Compose v2, the `docker compose` plugin (with a space),
per ADR-0004.
The v1 `docker-compose` 1.29.2 binary failed with `KeyError: 'ContainerConfig'`
when recreating a container, and this section used to carry a
`rm -sf db api` workaround for it. v2 does not have the bug, so a change to the
`db` service is an ordinary `up -d`. Take a dump first anyway:

    cd /opt/lexicro
    docker compose exec -T db pg_dump -U postgres lexicro | gzip > /root/pre-change.sql.gz
    docker compose up -d

Data lives in the named volume `postgres_data`, which recreating the container
does not touch. The API rides out the database restart: its connection pool
checks each connection before use (`pool_pre_ping`, API 0.6.12), so requests
reconnect instead of failing with 500s on stale connections.


## Deliberately not doing before leave

**The relative-rules lemma retrain.** It is the right fix and it is ready, but
deploying a new model the day before two weeks away is how you return to a
subtle regression nobody was watching. The current model is measured, deployed
and behaving. It keeps.

## Database migrations

Schema changes ship as numbered files in `migrations/`, applied in filename
order and recorded in a `schema_migrations` table. `deploy.sh` applies pending
migrations before the API starts, and **the API refuses to serve a database
behind the migrations in its own image** — a crash-loop, deliberately, so the
`/health` monitor turns it into an alert.

Check state at any time, read-only and safe on a live service:

```bash
docker compose run --rm api python scripts/migrate.py --status
```

`docker compose run` overrides the image's command, so this does not start the
API and does not trigger the startup gate.

**Migrations are append-only.** Never edit one that has been applied anywhere —
the ledger stores a checksum, and an edit becomes a fatal startup error. To
correct a mistake, add a new migration.

**A migration file must not contain its own `BEGIN`/`COMMIT`/`ROLLBACK`.** The
runner wraps every file in exactly one transaction (`--apply` opens it, runs
the whole file, then records the ledger row, all inside that same
transaction). A file that opens its own transaction breaks that silently: run
inside the runner's transaction, the file's `BEGIN` is a no-op warning and its
`COMMIT` ends the runner's transaction early, so the ledger `INSERT` that
follows lands in a separate implicit transaction instead of the migration's
own. `--apply` strips a file's own top-level `BEGIN`/`COMMIT`/`ROLLBACK`/
`START TRANSACTION` line only when that line consists of the bare keyword
alone (optionally followed by `;`) and nothing else — for example a line
that is just `BEGIN;` (a `DO $$ BEGIN ... END $$;` block is left alone —
that `BEGIN` is PL/pgSQL, not transaction control). Anything more elaborate
is **not** stripped — `BEGIN TRANSACTION;`, `COMMIT WORK;`, `START
TRANSACTION ISOLATION LEVEL SERIALIZABLE;`, the bare `END;` COMMIT synonym,
and multiple transaction-control statements packed onto one line (`BEGIN;
SELECT 1; COMMIT;`) all survive stripping untouched. Rather than proceed
with one of those still in the file, `--apply` re-scans the stripped text
and **refuses to apply that migration** — reporting the file, the offending
line, and this rule — so don't rely on the stripping at all: write new
migrations without their own transaction control in the first place.

### Adopting an existing database (once per database)

A database that predates this mechanism has the schema but no ledger. Stamp it
without re-running anything:

```bash
git pull
docker compose build api                                             # 1. the script lives in the NEW image
docker compose exec -T db pg_dump -U postgres lexicro     | gzip > /root/pre-adoption.sql.gz                               # 2. BEFORE any compose command touches db
docker compose run --rm api python scripts/migrate.py --status       # 3. confirm: empty ledger, 3 pending
docker compose exec db psql -U postgres -d lexicro                   # 4. inspect the actual schema
docker compose run --rm api python scripts/migrate.py --baseline 003 # 5. stamp -- use the number the inspection gave you
./deploy.sh                                                          # 6. only now
```

**Take the dump at step 2, not later.** Dropping the `initdb.d` mount changed
the `db` service's compose config hash, so the **first** command that brings
`db` up under the new config recreates the container — and that is step 3's
`docker compose run`, which starts `db` as a dependency, not `./deploy.sh` at
the end. Verified on production 2026-08-20: `db` had been recreated by the
time the schema inspection ran. The data is safe regardless — it lives in the
named `postgres_data` volume and the removed mount was read-only and consumed
only at initdb — but a dump taken after the recreation protects nothing.

**The build in step 1 is not optional** — the currently-running image does not
contain `scripts/migrate.py`. And the order matters: deploying the gated image
before stamping leaves an empty ledger, so the API sees three missing
migrations and crash-loops until someone stamps it.

**Step 3 tells you the ledger is empty. It does not tell you what to baseline
to.** `--status` diffs the ledger table against the `migrations/` directory —
filenames and checksums only. It never looks at a table or a column, so
"empty ledger, 3 pending" is what it prints for *any* unbaselined database,
regardless of what schema that database actually has. The command that can be
wrong here is `--baseline`, and nothing about `--status` can catch it.

**Step 4 is the check that actually matters.** Look at what the database has
and match it against the table below — derived from what each migration file
creates, not from an assumption:

| Observed schema | Baseline | Why |
|---|---|---|
| `api_keys` has `key_hash`/`key_prefix`/`revoked_at` (no plaintext `key` column) **and** `key_requests` exists | `--baseline 003` | All three migrations' changes are present |
| `api_keys` has `key_hash`/`key_prefix`/`revoked_at` (no plaintext `key` column), but `key_requests` does **not** exist | `--baseline 002` | 001 and 002 are present; `deploy.sh`'s `--apply` will then run 003 |
| `api_keys` still has a plaintext `key` column | `--baseline 001` | Only the initial schema is present; `--apply` will then run 002 and 003 |

In `psql`:

```sql
\d api_keys
\dt key_requests
```

Baselining too high silently skips a migration that will then never run —
that is exactly what step 4 exists to prevent. `--status` cannot see it;
only looking at the schema itself can.

**The `db` container is recreated once, at step 3 — which is why the dump is
step 2.** This branch drops the `./init.sql:/docker-entrypoint-initdb.d/init.sql`
bind mount from the `db` service (migrations replaced it, see ADR-0023).
Compose keys recreation off the service config hash, so the **first** command
that brings `db` up under the new config recreates it. That is step 3's
`docker compose run --rm api …`, which starts `db` as a dependency — **not**
`./deploy.sh` at the end, which is where an earlier draft of this runbook put
it. Corrected 2026-08-20 after observing the real sequence on production: by
the time the schema inspection ran, `db` had already been recreated.

The data itself is safe: it lives in the named `postgres_data` volume, and the
mount that was removed was a read-only bind consumed only at `initdb`. That was
confirmed in production on 2026-08-20 — every table and row was intact when
queried immediately after the recreation. A dump is still worth taking, but it
has to be taken *before* step 3 to be worth anything.

Expect a short API blip when the container bounces: `app/database.py` builds
its SQLAlchemy engine without `pool_pre_ping`, so the previously-running API's
pooled connections go stale until it is itself recreated at step 6.

### When something goes wrong

**A failed `--apply` during deploy does not take the API down.** In
`deploy.sh`, `set -euo pipefail` halts the script the moment
`migrate.py --apply` exits non-zero — before `docker compose rm -f api` and
`up -d`. The previously running API container was never touched and keeps
serving on the old (still schema-consistent) image. A failed deploy leaves
you exactly where you started, not mid-air; fix the migration and re-run
`./deploy.sh` when ready.

**If the startup gate fires in production**, the API container will
crash-loop (`restart: unless-stopped` keeps retrying it), and that crash loop
*is* the alert — the `/health` monitor will fire because the container never
comes up healthy. Diagnose without touching the crash-looping container:

```bash
docker compose run --rm api python scripts/migrate.py --status
```

This runs in a fresh one-off container and overrides the image's command, so
it never triggers the gate itself. Read what it reports:

- **`PENDING`** — the image shipped a migration the database doesn't have
  yet. Run `docker compose run --rm api python scripts/migrate.py --apply`.
  This is the ordinary case: `deploy.sh` should have done this already, so
  seeing it here means the apply step itself failed or was skipped — check
  the deploy log.
- **`MISMATCH`** — an applied migration's file no longer matches what was
  recorded when it ran. Migrations are append-only; find out what changed
  (`git log -p -- migrations/<file>`) and either revert the edit, or, if the
  edit was deliberate, restamp past it:
  `docker compose run --rm api python scripts/migrate.py --restamp N` — never
  just re-run it. **Use `--restamp`, not `--baseline`, for this.**
  `--baseline` inserts `ON CONFLICT DO NOTHING`, so it leaves a row that
  already exists with its old, mismatched checksum untouched and reports
  success anyway — it cannot repair a `MISMATCH`. `--restamp` overwrites the
  recorded checksum with what's on disk now, which is the actual repair, and
  it says plainly at the confirmation prompt which files' checksums are
  about to be overwritten. **`N` is the number of the mismatched file
  itself** — e.g. if `--status` reports `002` as `MISMATCH`, run `--restamp
  002`, not the highest migration number in the tree. `--restamp` (like
  `--baseline`) stamps every migration with prefix `<= N` as applied,
  inserting fresh ledger rows for any of them that are genuinely still
  `PENDING`. Passing a higher `N` than the mismatched file — for example
  reusing `003` from the adoption example above — silently marks a pending
  `003` as applied without ever running it.
- **`up to date` with no `PENDING`/`MISMATCH`** but the gate still fired —
  the schema changed underneath the ledger (a manual `psql` change, a restore
  from an out-of-band backup). Compare the live schema against the migration
  files by hand.

**The startup gate runs a real database query before the app will start.**
Since `lifespan` opens a session and reads `schema_migrations` before
`yield`-ing, a transient database outage doesn't degrade the API — it
prevents it from starting at all, so `/health` is unreachable rather than
returning `{"status": "ok"}`. With `depends_on: service_healthy` and
`restart: unless-stopped` the API comes back on its own once `db` is healthy
again, but an uptime monitor watching `/health` will see a hard outage where
it used to see a healthy response, not a degraded one — keep that in mind
when reading an alert.

**Rollback.** `app/schema_state.py` treats migrations that are in the
database but not in the image (`ahead`) as a warning, not a refusal —
deliberately, per `SchemaState.ok`, "refusing would make rolling the
application back impossible." That means rolling the app back to an older
image is safe with respect to the gate: an older image will log a warning
about migrations it doesn't recognise and serve anyway, rather than
crash-loop. What it will *not* do is undo those migrations' schema changes
or make the older code aware of them — this mechanism has no `down`
migrations. If a migration is destructive (a dropped or renamed column an
older code path still reads), rolling the image back does not undo the
danger; you need a new forward migration or a restore from backup, not a
downgrade.

## lexicro.com

The landing page is `site/index.html` plus `site/fonts/`, served by nginx straight from the
checkout at `/opt/lexicro/site` ([`ops/nginx/lexicro.com.conf`](ops/nginx/lexicro.com.conf)).
`deploy.sh`'s `git pull` publishes any change; there is no separate upload. `tests/test_site.py`
checks that every font the page references is in `site/fonts/`.

**Mail does not move with the website.** `mail.lexicro.com`, MX, SPF/TXT, `send.lexicro.com` and
the `_domainkey` records stay at the DNS host and point where they point today. Only the
`lexicro.com` and `www` A records change.

### Cutover (one-off)

1. On the host, after a deploy that includes `site/`:
   ```bash
   sudo cp /opt/lexicro/ops/nginx/lexicro.com.conf /etc/nginx/sites-available/lexicro.com
   sudo ln -s /etc/nginx/sites-available/lexicro.com /etc/nginx/sites-enabled/lexicro.com
   sudo nginx -t && sudo systemctl reload nginx
   curl -sI -H "Host: lexicro.com" http://127.0.0.1/ | head -1                  # 200
   curl -sI -H "Host: lexicro.com" http://127.0.0.1/fonts/OFL.txt | head -1     # 200
   curl -sI -H "Host: www.lexicro.com" http://127.0.0.1/ | grep -i location     # https://lexicro.com/
   ```
2. At the DNS host, set the **A records for `lexicro.com` and `www.lexicro.com`** to the API
   host's address (the one `api.lexicro.com` resolves to). Change nothing else.
3. When `nslookup lexicro.com` returns the new address:
   ```bash
   sudo certbot --nginx -d lexicro.com -d www.lexicro.com --redirect
   ```
4. Check from outside: `https://lexicro.com/` 200, `https://lexicro.com/fonts/OFL.txt` 200,
   `https://www.lexicro.com/` 301 to `https://lexicro.com/`, `http://lexicro.com/` 301 to https.

**Done 2026-12-14.** The DNS was changed in cPanel's Zone Editor: the `lexicro.com` A record,
with `www` a CNAME to it. The certificate expires 2027-03-14 and renews on the certbot timer.

**After certbot, the host's vhost is no longer the repo file.** certbot added the 443 server
blocks to `/etc/nginx/sites-available/lexicro.com`. Do **not** copy `ops/nginx/lexicro.com.conf`
over it again; that would remove HTTPS. To change the vhost, edit the host file, then bring the
repo copy into line with it.

**Rollback:** set the two A records back to the previous web host. Keep the old copy of the page
there for a week after cutover, then remove it. The old hosting stays, because it runs the mail.

Certificate renewal for these names is covered by the same certbot timer as `api.lexicro.com`
(section 5).

---

## Starter billing

The paid plan, on Stripe. **Everything is behind `BILLING_ENABLED` and off by default:** while it
is off, `/upgrade`, `/manage` and `/billing/stripe` answer 404 and nothing talks to Stripe. The
rate limiter never contacts Stripe either way, so a Stripe outage cannot take the API down.

A key is on Starter while Stripe says its subscription is `active` or `past_due` (a failed renewal
that is still being retried). The code is in `app/billing/`; one function, `sync_subscription`,
applies a subscription's state to its key.

### Settings, in `/opt/lexicro/.env`

| Name | What it is |
|---|---|
| `BILLING_ENABLED` | `true` to switch on |
| `STRIPE_SECRET_KEY` | A **restricted** key. Write: Checkout Sessions, Subscriptions. Read: Prices, Invoices, Charges, Events. Nothing else |
| `STRIPE_WEBHOOK_SECRET` | The signing secret of the webhook endpoint below |
| `BILLING_HEALTHCHECK_URL` | Ping URL of a daily healthchecks.io check. Create it when switching on |
| `ADMIN_EMAIL` | Where alerts go. Default: contact@lexicro.com |

The API refuses to start if billing is on and either Stripe value is missing. Sandbox and live have
different values for both. Never use sandbox values on this host. `docker compose up -d` applies a
change to `.env`; a plain `restart` does not.

### Settings, in Stripe

- **Webhook endpoint:** `https://api.lexicro.com/billing/stripe`, API version `2025-03-31.basil`,
  with these six events: `checkout.session.completed`,
  `checkout.session.async_payment_succeeded`, `customer.subscription.created`,
  `customer.subscription.updated`, `customer.subscription.deleted`, `charge.refunded`.
- **When all retries for a failed payment fail:** *cancel the subscription*.
- **Price:** lookup key `starter_monthly`.

### Switching off

Set `BILLING_ENABLED=` and run `docker compose up -d`. This stops new sales and stops following
Stripe. **It does not stop charging existing customers**, and their keys stay on Starter. Stripe
keeps resending what it could not deliver for about three days; the nightly check catches up on the
rest after switching on again.

### Every night

`scripts/reconcile_billing.py` runs at 04:30, after `sudo crontab /opt/lexicro/scripts/crontab`.
It fixes what a lost message left wrong and emails what it did. To run it now:

```bash
docker compose exec api python scripts/reconcile_billing.py
```

### When an alert arrives

| Alert | Do |
|---|---|
| No usable API key | Someone paid and got nothing. Find them in Stripe, then refund and cancel |
| Second subscription for a key | Cancel the one it names in Stripe, and refund it |
| Could not check, "No such subscription" | Almost always the wrong `STRIPE_SECRET_KEY`. Nobody has been downgraded |
| Fixed | Nothing. If it happens often, look at failed deliveries on Stripe's webhook page |

### By hand

- **Cancel within 14 days:** in Stripe, cancel the subscription immediately and refund the unused
  days: price paid x days left / days in the period. A partial refund alone does not cancel. A full
  refund of the current period does, by itself.
- **Leaked or lost key:** the customer replaces it at `/upgrade`. Plan and history move with it.
- **Lost inbox, or a key with no address:** check who is asking first, then set the address. They
  can then use `/upgrade`:

  ```bash
  docker compose exec db psql -U postgres lexicro -c "UPDATE api_keys SET email = 'new@example.com' WHERE key_prefix = 'lxr_xxxxxxxx'"
  ```
- **Deletion request:** `manage_keys.py delete` refuses while a subscription is live, and says what
  would be lost if there is paid time left.
- **Revoking a key** closes any payment page still open for it, but does not stop a subscription.
  The command warns you if there is one; cancel it in Stripe.
