# TeleFlow SaaS — Migration & Rollback Guide

The migration from single-tenant TeleFlow to the multi-tenant SaaS build is
**non-destructive by design**. Nothing is dropped, nothing is overwritten, and
the original live deployment is never touched — this document describes
migrating a **copy** of the data into the isolated SaaS deployment.

```
M0  Preserve the original project and database as untouched references.
M1  Create the new SaaS schema in the isolated implementation.          (automatic)
M2  Keep legacy data read-only during migration.                        (automatic)
M3  Create the initial owner tenant.                                    (automatic)
M4  Map existing owner routes to the owner tenant.                      (automatic)
M5  Preserve compatible message mappings and existing configuration.    (automatic)
M6  Integrate tenant-aware route execution.                             (built in)
M7  Run regression and isolation tests.                                 (pytest suite)
M8  Prepare a separate deployment-ready build.                          (DEPLOYMENT.md)
```

## What happens on first start (M1–M5, fully automatic)

`bot.py` → `init_db()` (engine schema, unchanged) → `saas.store.bootstrap()`:

1. **SaaS tables are created** (`saas_tenants`, `saas_users`, `saas_memberships`,
   `saas_plans`, `saas_subscriptions`, `saas_audit_logs`, `saas_onboarding`,
   `saas_channel_checks`, `saas_meta`). Additive only — no engine table is
   dropped or renamed.
2. **Engine tables gain tenant columns** where needed:
   * `forwards` → `tenant_id` (default 0), `suspended` (default 0),
     `suspend_reason` — added with `ALTER TABLE`, idempotent.
   * `chat_settings`, `regex_rules`, `replacements` → their key gains
     `tenant_id`. SQLite cannot alter a primary key, so these three tables are
     **rebuilt**: new table → copy every row (into tenant scope 0) → drop old →
     rename. The whole rebuild runs inside a transaction and is idempotent.
     On MongoDB the unique indexes are replaced instead.
   * `history_jobs` → `tenant_id` column (default 0).
   All defaults keep existing rows behaving exactly as before.
3. **The owner tenant is created** (M3) and `OWNER_ID`'s Telegram user becomes
   the platform owner. Legacy super users are mapped to the owner tenant as
   members (they keep their operator-staff access, scoped to the owner tenant).
4. **Legacy rows are mapped to the owner tenant** (M4/M5): every row in
   `forwards`, `chat_settings`, `regex_rules`, `replacements`, `history_jobs`
   with tenant 0/NULL is reassigned to the owner tenant id in one pass. Message
   mappings (`message_map`) and per-route settings need no change — they are
   keyed by the route pair, which belongs to exactly one tenant.
5. Default plans (`Starter`, plus the internal `Internal` plan for the owner)
   are created; the owner tenant receives a never-expiring subscription.

All of this is idempotent — restarting the process changes nothing after the
first run.

## Verifying the migration

```bash
python3 -m pytest tests/ -q          # 268 tests: engine regression + isolation
```

Key checks included in the suite:
* `tests/test_saas_store.py::test_bootstrap_maps_legacy_rows_to_owner_tenant`
* `tests/test_tenant_isolation.py` — the full isolation matrix
* `tests/test_saas_subscriptions.py` — expiry/recovery isolation
* `tests/test_forwarder.py`, `test_sync.py`, … — the original engine regression
  suite, unchanged and green.

## Rollback strategy

The SaaS build writes to the same schema family as the original; rollback is
therefore a **deployment rollback, not a data rollback**:

1. **Stop the SaaS deployment.** No further writes happen.
2. **Restore the original deployment** from its own environment (Heroku dyno /
   Docker container) pointing at the ORIGINAL database — it was never modified.
3. The SaaS-added columns/tables are ignored by the original code:
   * `ALTER TABLE` columns have defaults, so the original `INSERT`s work;
   * the rebuilt tables keep every original column and row (tenant 0 scope);
   * the extra `saas_*` tables are simply unused.
   The original TeleFlow thus runs unchanged against a database the SaaS build
   touched. For a bit-for-bit pristine restore, re-import the pre-migration
   backup (below) instead.
4. **Backups before first start** (belt and braces):
   ```bash
   # SQLite
   cp data/userbot.db data/userbot.pre-saas.db
   # MongoDB
   mongodump --uri "$MONGO_URI" --out ./backup.pre-saas
   ```
   The built-in backup (▣ DB Dashboard → Backup, or the daily automatic backup)
   also exports every collection — including the SaaS collections — as JSON.

## Data-preservation guarantees

| Data | Migration effect |
|---|---|
| Routes (`forwards`) | kept; owner-tenant ownership assigned |
| Route settings, buttons, media replacements, stats | kept (keyed by route pair) |
| Replacements / regex rules / chat settings | kept, moved into tenant scope |
| Message mappings | kept unchanged |
| History jobs | kept; tenant column added |
| Super users | kept; mapped to owner tenant as members |
| Connected channels (`saas_channels`) | new tenant-scoped registry filled by ⊕ Join Channel; nothing to migrate |
| Nothing is deleted at any point | ✔ |

## Switching the live deployment over (when you are ready)

The isolated SaaS project is deployed **separately** (see `DEPLOYMENT.md`).
To move the real workload:

1. Deploy the SaaS build to the new environment with a **copy** of the
   production database (or the same MongoDB database, if you accept a short
   shared window — the schema upgrade is additive and the old build keeps
   working against it).
2. Verify routes forward correctly for the owner tenant.
3. Register customers (they press /start on the Assistant Bot).
4. Only after acceptance: point the original deployment's session/environment
   away or stop it. Keep the pre-saas backup until you are confident.
