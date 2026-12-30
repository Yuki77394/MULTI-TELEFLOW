# TeleFlow — Existing Project Audit (Pre-Implementation)

> Audit of the uploaded `NEW-TELEFLOW-main` repository, performed **before** any SaaS
> code was written. The original upload is preserved untouched at
> `original_ref/NEW-TELEFLOW-main`; all work happens in this isolated copy
> (`teleflow-saas/`). Baseline test run of the untouched project:
> **165 passed, 2 skipped** (Python 3.12, telethon 1.46, pymongo 4.20, mongomock 4.3).

---

## 1. Existing architecture

```
bot.py                 entry point: init DB → load plugins → start both clients
config.py              env-driven settings (API_ID/API_HASH/SESSION_STRING/OWNER_ID/BOT_TOKEN)
core/client.py         ONE Telethon userbot client (shared account) + optional Assistant Bot
loader.py              dynamic plugin loader: commands/ → bot_client, modules/ → userbot client,
                       assistant/ → bot_client
modules/               THE ENGINE (event handlers on the userbot client)
  forwarder.py         NewMessage handler → route cache → filters → text pipeline → send
  sync.py              edit/delete/pin/reaction mirroring onto forwarded copies
  route_config.py      RouteConfig snapshot + 2 s TTL cache (invalidated on writes)
  scheduler.py         per-route bounded delay queues + FloodWait re-queue
  loop_guard.py        origin-chain loop prevention, duplicate-event suppression
  filters.py           keyword/sender/conditions/media-kind filters
  textproc.py          entity-preserving text pipeline (replacements, regex, links, style…)
  media_types.py       13 message kinds
  media_replace.py     per-route media replacement (files cached in Saved Messages)
  history_clone.py     resumable history-copy jobs through the same pipeline
  stats.py             in-memory counters flushed to route_stats
  auto_react.py        reactions on own posts
commands/              operator commands on the userbot / bot (.add .remove .pause …)
assistant/             Assistant Bot dashboard (menu, callbacks, x10 dashboard, wizards)
database/database.py   legacy tables, dual backend (SQLite / MongoDB)
database/extensions.py X10 tables (route_settings, custom_buttons, media_replacements,
                       history_jobs, route_stats) + settings sanitization
tests/                 167 tests with FakeClient / FakeCallbackEvent fakes
```

Two Telegram clients, one event loop: the **userbot client** (shared account, receives
channel events, sends messages) and the **Assistant Bot** (operator/customer UI).
Commands fall back to the userbot when no bot token is configured.

## 2. Database technology and schema

Dual backend chosen at startup: `MONGO_URI` set → MongoDB (Atlas), else local SQLite
(`data/userbot.db`, WAL mode). Every function has both code paths. Tables/collections:

| Table | Key | Purpose |
|---|---|---|
| `forwards` | `(source_id, target_id)` UNIQUE | routes + `is_active` |
| `super_users` | `user_id` | operator staff |
| `replacements` | `(source_id, target_id, find_text)` | plain text replacements |
| `header_footer` | `(source_id, target_id)` | header/footer + entities |
| `message_map` | `(source_id, source_msg_id, target_id)` | source→copy mapping (sync) |
| `chat_settings` | `source_id` | regex on/off per source |
| `regex_rules` | `(source_id, rule_name)` | regex rules per source |
| `media_filters` | `(source_id, target_id)` | 13 media-kind toggles |
| `route_settings` | `(source_id, target_id)` | X10 JSON settings (mode, delay, filters, sync…) |
| `custom_buttons` | `id` | destination URL buttons |
| `media_replacements` | `(source_id, target_id, media_kind)` | media replacement |
| `history_jobs` | `id` | resumable copy jobs |
| `route_stats` | `(source_id, target_id, day)` | counters |
| `schema_migrations` | `version` | SQLite migration version (v2) |

## 3. Forwarding execution flow

`NewMessage` → skip commands → `loop_guard.classify` (chain/loop/duplicate) →
`route_config.cache.routes_for_source_async(chat_id)` → for each active route:
`scheduler` (if delay>0) or direct `process_route_target` → entity check → filters →
reply mapping → `build_buttons`/`build_message_text` (textproc pipeline) →
native forward (only when no transform) or `send_copy` → `save_message_map` +
`loop_guard.mark_generated` + `stats.record`. Albums are buffered 1.5 s and sent
grouped. FloodWait re-queues one item without blocking other targets.

## 4. Modules reusable WITHOUT modification

- `core/logger.py`, `core/safe_regex.py`, `core/typography.py`, `core/utils.py`,
  `core/db_async.py`
- `modules/textproc.py`, `modules/filters.py`, `modules/media_types.py`,
  `modules/media_replace.py`, `modules/auto_react.py`, `modules/scheduler.py`,
  `modules/loop_guard.py`, `modules/stats.py` (one optional hook), `modules/sync.py`
  (route resolution already goes through the route cache)
- `core/client.py` (single client lifecycle — exactly what the shared-account model needs)
- `commands/` operator commands (semantics become "operator staff", tenant attribution added)
- The whole `tests/` fake infrastructure

## 5. Modules requiring tenant-aware integration

| Module | Change |
|---|---|
| `database/database.py` | `forwards` gains `tenant_id`, `suspended`, `suspend_reason`; `chat_settings` + `regex_rules` become tenant-scoped (key includes tenant); tenant-filtered queries; suspension primitives — both backends |
| `database/extensions.py` | `history_jobs.tenant_id`; tenant-scoped route mutations; stats by tenant |
| `modules/route_config.py` | `RouteConfig` carries `tenant_id`/suspension; tenant-scoped regex/chat-settings loads |
| `modules/forwarder.py` | none required for dispatch (tenant flows through `RouteConfig`); failure hook via `stats.record` |
| `assistant/*` (menu, callbacks, x10_dashboard, x10_conversation, regex_conversation, db_dashboard) | authentication → tenant context; every callback guarded; tenant-scoped listings |
| `commands/channel_manager.py`, `commands/routes.py` | operator tenant attribution |
| `bot.py` | SaaS bootstrap + background worker start |
| `config.py` | SaaS settings |

## 6. Modules to create (new)

```
saas/            store.py auth.py authz.py subscriptions.py channel_auth.py
                 notifier.py health.py ratelimit.py
workers/         subscription_scanner.py
assistant/       owner_dashboard.py  onboarding.py  saas_dashboard.py
tests/           test_saas_store.py test_tenant_isolation.py test_saas_subscriptions.py
                 test_channel_auth.py test_forwarder_tenant.py test_saas_dashboard.py
```

## 7. Potential security vulnerabilities found (pre-SaaS)

1. **No tenant model at all** — every authorized user (owner + super users) sees and
   can edit every route. `is_authorized` = OWNER_ID + super_users table. Any
   customer added as super user gets full access to everything.
2. **Callback data is trusted as authorization** — `x10:rt:<s>:<t>` opens any route's
   settings once `is_bot_owner` passes; no per-resource ownership check anywhere.
3. **`.env` secrets** are fine (no hardcoding found), but `INTEGRATION_REPORT.md`
   contains a screenshot URL with what appears to be live channel IDs; backup files
   (JSON of all collections) are sent to Saved Messages in plain text.
4. `restore` command rebuilds the whole DB from an uploaded JSON — powerful, owner-only,
   but no schema/tenant validation of the payload.
5. No rate limiting on bot commands/callbacks.
6. Regex rules are guarded by `safe_regex` timeouts (good); button URLs validated
   against `button_url` (good).

## 8. Database migration risks

- `chat_settings`/`regex_rules` primary keys must change (tenant joins the key) →
  SQLite cannot ALTER a PK: safe table rebuild (create new, copy, drop, rename) inside
  a transaction, idempotent, with documented rollback. MongoDB: index change only.
- `forwards` UNIQUE(source_id, target_id) is kept: a route pair belongs to exactly one
  tenant — prevents duplicate processing and cross-tenant hijack of the same pair.
- All new columns have defaults; existing rows keep their behaviour. Legacy rows
  (tenant NULL/0) are mapped to the owner tenant once at bootstrap — never deleted.
- The dual backend means every migration must exist twice (SQLite + MongoDB) — both
  implemented and both tested (mongomock).

## 9. Telegram account/session architecture compatibility

The finalized model (ONE shared userbot account for all tenants) matches the existing
design exactly: one `TelegramClient`, one StringSession, one event handler set. The
account's channel memberships are inherently shared — tenant isolation applies to
application data and operations only (as the specification states). Assistant-Bot
users are identified by their own `sender_id` (their personal Telegram account is
only their *login identity*, never a session). No customer session strings needed.

## 10. Duplicate event-handler / client-initialization issues

- `loader.py` registers each module exactly once per client; `commands/start.py`
  deliberately stands back when an Assistant Bot exists (no double /start).
- **Risk to avoid in the SaaS build**: adding a *second* CallbackQuery handler that
  also answers `x10:`/`menu:` prefixes would double-dispatch. The SaaS layer therefore
  extends the existing handlers instead of registering parallel ones, and the new
  owner/onboarding dashboards use a distinct callback prefix (`sa:`/`own:`) with the
  same single dispatcher pattern.
- `core/client.py` builds clients at import time (tests inject fakes); the SaaS layer
  must never construct another TelegramClient.
- `assistant/db_dashboard.register()` starts a daily-backup asyncio task at load time;
  the new subscription scanner follows the same pattern (idempotent, guarded).

## 11. Baseline behaviour that MUST NOT regress

Copy + native forward, albums, caption/entity/premium-emoji preservation, inline
buttons, reply mapping, text/regex replacement, header/footer, link ops, styles,
media filters/replacement, history cloning, edit/delete/pin/reaction sync, loop guard,
delay queues, FloodWait handling, statistics, backup/restore, dual backend.
The full original test suite is kept and must pass unchanged (it runs in "legacy
mode": SaaS layer not bootstrapped → identical behaviour).
