# TeleFlow SaaS — Implementation Report

**Project:** conversion of the TeleFlow Telegram forwarding platform into a
secure multi-tenant SaaS application, developed as a completely isolated
implementation.

**Date:** 2026-12-30 · **Test result:** `270 passed, 2 skipped` (272 collected) on
Python 3.12 / telethon 1.46 / pymongo 4.20 / mongomock 4.3, on BOTH database
backends (SQLite and mocked MongoDB).

---

## 0. Isolation confirmations (required first)

* ✅ **The original GitHub repository was not modified.** No clone, push, commit,
  merge or PR was performed anywhere. The uploaded archive was extracted to
  `original_ref/NEW-TELEFLOW-main` and left untouched as the reference.
* ✅ **The existing live deployment was not modified.** No connection to any
  production system, Heroku configuration, environment, database, Telegram
  session or running process was made. Development used only a local scratch
  environment with dummy credentials, temporary SQLite databases and mongomock.
  The production Telegram session was never used — tests never touch Telegram
  (all Telegram interaction is simulated by the existing `tests/fakes.py`
  harness plus new channel-auth fakes).

## 1. Working approach

1. Full audit of the uploaded repository (structure, engine, database, UI,
   tests) — see **AUDIT_REPORT.md**.
2. Baseline run of the untouched original test suite: **165 passed, 2 skipped**.
3. Creation of the isolated working copy `teleflow-saas/` (a full copy of the
   original; the reference stayed untouched).
4. Implementation of the SaaS control layer around the existing engine
   (details below).
5. Continuous regression: the original 167 tests kept green after every change;
   105 new SaaS tests added (272 total).

## 2. Architecture delivered

```
                     ONE shared Telegram account (operator-owned)
                              │  userbot client (engine, unchanged lifecycle)
   channel events ───────────►│
                              ▼
                   modules/forwarder + sync  (PRESERVED ENGINE)
                              │  RouteConfig now carries tenant_id/suspension
                              ▼
                   database/ (SQLite | MongoDB)  — tenant-scoped queries
                              ▲
                              │ guards + tenant-scoped repos
              saas/ ─────────┘
   auth (identity) · authz (ownership guards) · subscriptions · channel_auth
   routes_service · store (tenants/users/plans/subs/audit) · health · notifier
                              ▲
   Assistant Bot ◄────────────┘
   ├ customer dashboard (menu, x10 route hub, sa: subscription/usage/help)
   └ owner console (own: customers, subscriptions, routes, users, logs, status)
```

* **Single server, one event loop, one Telegram client** — no second client, no
  duplicate event handlers (a startup smoke test asserts the exact handler
  count). Redis/microservices intentionally not added.
* **Shared-account model** implemented exactly as specified: Telegram identity
  is shared; application data (routes, settings, replacements, message
  mappings, subscriptions, usage, onboarding, logs) is isolated per tenant.
  The inherent channel visibility of the shared account is documented, not
  claimed away (AUDIT_REPORT §9).

## 3. Tenant isolation — how it is enforced (three layers)

1. **Authorization layer** (`saas/authz.py`): every dashboard callback resolves
   an `AuthContext` (user → tenant → subscription state) and every
   resource-referencing action validates ownership via `require_route` /
   `can_access_route` before a handler runs. Callback data is never trusted;
   forged `x10:rt:<B's route>` callbacks are answered with "route not found"
   and audited. Buttons are also hidden (scoped listings), but hiding is never
   the only defence.
2. **Service layer** (`saas/routes_service.py`): route create/delete/pause/resume
   re-validate the tenant and the subscription/limit state; the platform owner's
   cross-tenant accesses are audited (`owner.route_access`).
3. **Repository layer** (`database/database.py`): the route pair belongs to
   exactly one tenant (`UNIQUE(source_id, target_id)` + `tenant_id`), and every
   mutating query takes the tenant into its WHERE clause
   (`remove_forward_rule(s, t, tenant_id=…)` returns False for a foreign
   tenant). Source-scoped data (regex rules, chat settings, source-level
   replacements) is keyed by `(tenant_id, source_id[, …])` so two customers
   routing from the same channel cannot see or affect each other's rules.

Isolation is proven by `tests/test_tenant_isolation.py` — the ten mandatory
scenarios of specification §12, each executed on both backends.

## 4. Subscriptions & limits

* States: trial / active / expired / suspended / cancelled; plans with route
  limits (`saas_plans`), one effective subscription per tenant.
* Expiry is materialized in the engine's own tables: `forwards.suspended=1,
  suspend_reason='subscription'` — the hot path (`get_targets_for_source`)
  already excludes suspended routes, so enforcement costs nothing per message
  and is durable across restarts. The user's own pause flag (`is_active`) is
  never touched; renewal restores exactly the subscription-suspended routes.
* A background asyncio worker (`workers/subscription_scanner.py`, default 60 s)
  scans for due subscriptions, expires them, notifies the affected tenant and
  writes audit records. Other tenants are unaffected (engine-tested).
* Payment integration deliberately not included (structure is gateway-ready).

## 5. Channel authorization & onboarding (manual model)

* `saas/channel_auth.py` validates, against the shared account: source read
  access (membership via participant lookup; public-channel warning when not a
  member), target posting rights (admin `post_messages` for broadcast channels,
  member in groups), and per-feature rights for edit/delete/pin sync —
  requesting **only** the permissions a feature needs.
* Validation runs: on route creation (all wizards + `.add`), before route
  resume, and continuously via the **failure circuit breaker**
  (`saas/health.py`, hooked into `stats.record` — zero engine-file changes):
  after N consecutive delivery failures only the affected route is suspended
  with a clear tenant notification; recovery is one tap.
* Onboarding flow: /start → auto-registration (workspace + subscription +
  onboarding record) → Help & Setup instructions → Add Route wizard with live
  validation → configure → activate. Progress is tracked per tenant
  (`saas_onboarding`).

## 6. Files

### Newly created (implementation)

| File | Purpose |
|---|---|
| `saas/__init__.py`, `saas/store.py` | SaaS schema + CRUD (tenants, users, memberships, plans, subscriptions, audit, onboarding, channel checks) on both backends, backup/restore |
| `saas/auth.py` | identity resolution → AuthContext, auto-registration, rate limiting, 5 s context cache |
| `saas/authz.py` | ownership guards, platform-owner role checks, route limits |
| `saas/subscriptions.py` | subscription lifecycle + route suspension/resumption semantics |
| `saas/channel_auth.py` | channel permission validation (source/target/feature rights) |
| `saas/routes_service.py` | the single tenant-aware route create/delete/pause/resume service |
| `saas/notifier.py` | tenant notifications via the Assistant Bot |
| `saas/health.py` | consecutive-failure circuit breaker |
| `saas/dashboard_helpers.py` | customer subscription/usage/help screen builders |
| `workers/__init__.py`, `workers/subscription_scanner.py` | subscription expiry worker |
| `assistant/saas_dashboard.py` | customer `sa:` screens dispatcher |
| `assistant/owner_dashboard.py` | platform-owner `own:` console |

### Newly created (tests, 105 tests — most run on both backends)

`tests/test_tenant_isolation.py` (26) · `tests/test_saas_subscriptions.py` (16) ·
`tests/test_channel_auth.py` (16) · `tests/test_saas_store.py` (21) ·
`tests/test_saas_dashboard.py` (24) · `tests/test_startup_smoke.py` (2)

### Newly created (documentation)

`AUDIT_REPORT.md` · `MIGRATION.md` · `DEPLOYMENT.md` · this report; README
rewritten header + updated project structure; `.env.example` extended.

### Modified in the isolated copy (20 files)

| File | Change |
|---|---|
| `database/database.py` | tenant columns on `forwards` (tenant/suspended/reason); tenant-scoped `chat_settings`, `regex_rules`, `replacements` (safe SQLite table rebuilds + Mongo index changes); tenant-filtered queries (`get_forward_rules`, detailed variant); `get_targets_for_source` excludes suspended; `get_route_row/owner`, tenant route counters; suspend/resume primitives with route-cache invalidation; restore/migration paths keep old backups compatible |
| `database/extensions.py` | `history_jobs.tenant_id`; tenant-scoped `set_route_active`; `duplicate_route` tenant attribution; `get_tenant_stats_summary`; SCHEMA_VERSION 3 with independent v2 marker |
| `modules/route_config.py` | `RouteConfig` carries `tenant_id`/suspension and loads regex/chat-settings/replacements in the route's tenant scope; cache lists exclude suspended routes |
| `modules/stats.py` | one hook: `saas.health.note(...)` (inert in legacy mode) |
| `bot.py` | SaaS bootstrap + subscription-worker start after plugin load; failure-safe (legacy fallback) |
| `config.py` | SaaS settings (SAAS_ENABLED, AUTO_REGISTER, TRIAL_DAYS, DEFAULT_PLAN/MAX_ROUTES, ROUTE_FAILURE_THRESHOLD, RATE_LIMIT, SCAN_INTERVAL) |
| `assistant/menu.py` | role-aware /start: legacy dashboard (unchanged in legacy mode) or the tenant workspace menu + owner-console button |
| `assistant/callbacks.py` | SaaS authentication on every callback, route guards on every action, tenant-scoped listings (chat lists show only the tenant's channels in SaaS mode), owner-only DB dashboard/join/super-users |
| `assistant/x10_dashboard.py` | dispatch-level ownership guards for route/button/job actions; tenant-scoped routes list and statistics; resume validates channels + subscription; hub shows suspension reason |
| `assistant/x10_conversation.py` | tenant-bound wizard state, ownership guards, route creation via `routes_service` (limits + channel validation + audit) |
| `assistant/regex_conversation.py` | same tenant binding for the legacy wizards; route creation via the service; super-user add restricted to the platform owner |
| `assistant/db_dashboard.py` | backups now include the SaaS collections |
| `commands/channel_manager.py`, `commands/routes.py`, `commands/transform.py` | operator commands act on the owner tenant; `.add` validates channels; `.resume` clears failure suspensions |
| `tests/conftest.py` | SaaS fixtures (bootstrapped environment, two customers, both backends); state reset extended |
| `tests/test_database_x10.py` | schema-version assertion adapted to the v2+v3 markers (semantics preserved) |
| `.env.example`, `README.md`, `requirements.txt` | configuration/docs (no new runtime dependencies; test deps documented) |

### Existing modules preserved untouched

`core/*` (client, logger, permissions, typography, utils, safe_regex, db_async),
`modules/forwarder.py`, `modules/sync.py`, `modules/scheduler.py`,
`modules/loop_guard.py`, `modules/filters.py`, `modules/textproc.py`,
`modules/media_types.py`, `modules/media_replace.py`, `modules/auto_react.py`,
`modules/history_clone.py`, `loader.py`, `login.py`, all deployment files,
and the entire original test-suite logic (one bookkeeping assertion adapted as
documented above).

## 7. Database changes (both backends)

| Table | Change |
|---|---|
| `forwards` | + `tenant_id` (0 = legacy/owner scope), + `suspended`, + `suspend_reason`; UNIQUE(source, target) kept — a pair belongs to one tenant |
| `chat_settings` | key becomes `(tenant_id, source_id)` |
| `regex_rules` | key becomes `(tenant_id, source_id, rule_name)` |
| `replacements` | key becomes `(tenant_id, source_id, target_id, find_text)` |
| `history_jobs` | + `tenant_id` |
| NEW `saas_*` | tenants, users, memberships, plans, subscriptions, audit_logs, onboarding, channel_checks, meta |

All migrations are additive, idempotent, run automatically on start, preserve
every row (legacy rows → owner tenant), and are covered by tests including a
backup/restore round-trip. See `MIGRATION.md` for the rollback strategy.

## 8. Tests executed

```
270 passed, 2 skipped in 19.43s     (python3 -m pytest tests/ -q)
```

| Suite | Tests | Result |
|---|---|---|
| Original engine regression (forwarder, sync, textproc, filters, scheduler, loop guard, typography, safe_regex, history clone, database X10, loader, dashboard) | 167 | ✅ all pass unchanged (proves the engine behaviour is preserved) |
| Tenant isolation matrix (spec §12 scenarios 1–10, both backends) | 26 | ✅ |
| Subscriptions & simultaneous forwarding & circuit breaker & connection recovery | 16 | ✅ |
| Channel authorization validation | 16 | ✅ |
| SaaS store lifecycle (bootstrap, plans, audit, onboarding, backup/restore) | 21 | ✅ |
| SaaS dashboards (menus, owner console, wizard validation, unauthenticated users) | 24 | ✅ |
| Startup smoke (full boot sequence, no duplicate handlers, legacy mode) | 2 | ✅ |

The 2 skips are the original suite's pre-existing platform-specific skips
(benchmark suite), not related to this work.

**Not executed (honest disclosure):** no test contacted Telegram — live
forwarding against real channels, real permission revocation, and real
Assistant-Bot rendering were not run because no Telegram credentials are
available in this environment (and the specification forbids using the
production session). These paths are covered by the fake-client harness that
the original project itself uses for its engine tests.

## 9. Security validation results

* ✅ Tenant-aware authorization on every callback/command (guards + rate limit).
* ✅ Owner/customer role separation; customers cannot reach the owner console
  (tested); privileged accesses audited.
* ✅ Callback-data forgery cannot bypass authorization (tested with crafted
  callback ids).
* ✅ Repository/service calls cannot bypass tenant ownership (tested directly).
* ✅ Secrets: environment-only (`.env.example` contains placeholders only); no
  hardcoded credentials; session strings/tokens never logged or exposed; logs
  carry chat ids, not secrets.
* ✅ Input validation preserved (regex timeout guard, button URL validation) and
  extended (rate limiting, wizard tenant binding, channel identifiers resolved
  through the engine's `resolve_chat`).
* ⚠️ Documented residual: the shared Telegram account can inherently read every
  channel it is a member of (by design of the finalized architecture); backups
  sent to Saved Messages contain channel ids/statistics; DB-dashboard restore
  remains a powerful owner-only tool.

## 10. Known limitations

1. No payment gateway yet (subscription structure is gateway-ready, by design).
2. Plan editing is database-level (`saas_plans` rows) — no owner-console screen
   for plan management yet; renew/trial/suspend/cancel are covered by the console.
3. The failure circuit breaker threshold is global (`SAAS_ROUTE_FAILURE_THRESHOLD`),
   not per-plan.
4. Channel validation cannot prove posting rights in groups where the account
   is a plain non-member (Telegram offers no dry-run); it reports
   "unverified" and the first live send is the final check.
5. Live Telegram behaviour (real FloodWaits, real permission revocation timing)
   is validated through the fake-client harness, not against Telegram itself
   (no credentials available; production session use forbidden).
6. Owner console route list shows the first 40 routes (pagination not
   implemented there; the customer route list is paginated).

## 11. How to run the isolated version

See **DEPLOYMENT.md**. Short version:

```bash
pip install -r requirements.txt && pip install pytest pytest-asyncio mongomock
cp .env.example .env      # fill API_ID, API_HASH, OWNER_ID, BOT_TOKEN
python3 login.py          # session for the dedicated shared account → .env
python3 -m pytest tests/ -q     # 270 passed, 2 skipped
python3 bot.py
```

## 12. Final acceptance criteria — status

| # | Criterion | Status |
|---|---|---|
| 1 | Existing forwarding engine remains functional | ✅ 167 original tests pass unchanged |
| 2 | One dedicated Telegram account serves all tenants | ✅ single client lifecycle preserved |
| 3 | Each customer has completely isolated application data | ✅ enforced at 3 layers, tested |
| 4 | Customers cannot access/modify other customers' resources | ✅ isolation matrix (26 tests) |
| 5 | Owner has separate administrative access | ✅ owner console, role-guarded, audited |
| 6 | Multiple customers operate simultaneously | ✅ engine-tested incl. shared sources |
| 7 | Subscription expiry affects only the relevant customer | ✅ engine-tested incl. renewal recovery |
| 8 | Channel permissions validated correctly | ✅ onboarding/activation/breaker tested |
| 9 | Application runs independently in a separate environment | ✅ self-contained project, Docker/Heroku/systemd instructions |
| 10 | Complete implementation available as a separate project | ✅ this isolated build |
| 11 | Existing live TeleFlow deployment remains untouched | ✅ nothing outside this workspace was modified |

---

# Follow-up Fixes (2)

## Fix A — Private channel joining restored

**Root cause.** The SaaS build had made the original **Join Chat** button
owner-only (`assistant/callbacks.py`, `menu:join`) and dropped it from the
customer menu, so customers could only type a numeric ID — which Telegram
never shows for private channels. The original `core/utils.perform_join()`
also only returned a success string; it never resolved the joined channel's
ID, so it could not feed route creation.

**Fix.** `core/utils.connect_chat()` (next to the original `perform_join`,
which is untouched) implements the Telegram-correct flow with the ONE shared
account: `messages.checkChatInvite` first — if the account is already a
member, `ChatInviteAlready` carries the channel and nothing is joined;
otherwise `messages.importChatInvite` joins and its response carries the
channel; public channels resolve by @username and join via
`channels.joinChannel`; numeric IDs keep working. Expired / invalid /
revoked links, flood waits and "private channel given by ID while not a
member" each return a clear message. The resolved ID is stored per tenant in
the new `saas_channels` registry.

**Customer flow.** ⊕ **Join Channel** (menu + `menu:join`) → send invite link
/ @username / ID → "✓ Connected: <title>" with ◆ Use as Source / ◎ Use as
Target. ☰ **My Channels** lists the tenant's channels. The Add Route wizard
accepts invite links for *both* source and target.

## Fix B — No automatic subscription on registration

**Root cause.** `saas/auth.py::register_customer()` created an **active**
subscription on the default plan (or a trial when `SAAS_TRIAL_DAYS` was set)
at registration time, without any owner action.

**Fix.** Registration now creates only a `pending` subscription row (plan =
default plan, as a proposal). `get_active_subscription()` ignores it, so
`subscription_ok` is False: the customer cannot create or resume routes
(Add Route / Use as Source / Use as Target are blocked with a clear alert),
but can connect channels. Only the Owner Console grants access: ▸ Approve 30d,
◷ Trial 7d, ◈ Assign <plan>, ↺ Renew 30d, ▮▮ Suspend, ⊘ Cancel — all
audited, all refused for non-owners (tested). `SAAS_TRIAL_DAYS` was removed.

**Subscription screen.** Shows the actual state — **Current Plan** (Free when
nothing is active), **Subscription Status** (Pending / Not Subscribed /
Active / Trial / Expired / Suspended / Cancelled), **Expiry Date** only when
applicable, **Available Plans**, and a ✉ **Contact Owner** button: a
`https://t.me/<owner>` link from `OWNER_USERNAME` (or resolved from
`OWNER_ID` through the shared account), otherwise a button that relays the
request to the owner. No username is hardcoded.

## Files modified

| File | Change |
|---|---|
| `core/utils.py` | `connect_chat()`, `ConnectResult`, `INVITE_LINK_RE` (new); `perform_join` unchanged |
| `saas/store.py` | `SUB_PENDING`; `saas_channels` table/collection + `add_channel` / `list_channels` / `get_channel` / `remove_channel`; backup includes it; no automatic trial plan |
| `saas/auth.py` | `register_customer()` creates a **pending** row, never an active/trial one |
| `saas/authz.py` | clear "No active subscription" message for unapproved customers |
| `saas/channel_auth.py` | not-a-member guidance points to ⊕ Join Channel / invite link |
| `saas/dashboard_helpers.py` | rewritten `subscription_view` (plan / status / expiry / plans), `resolve_owner_username`, `contact_owner_rows`, `contact_request_text`; help + welcome texts |
| `assistant/saas_dashboard.py` | actions `join`, `channels`, `chdel`, `chsrc`, `chtgt`, `contact`; `channels_view` |
| `assistant/x10_conversation.py` | `chan_connect` step; `_resolve_chat_or_invite` (invite links in both route steps); "Use as Target" preset; `_finish_route` |
| `assistant/x10_dashboard.py` | Add Route blocked without an entitlement |
| `assistant/menu.py` | ⊕ Join Channel and ☰ My Channels on the customer menu |
| `assistant/callbacks.py` | `menu:join` works for customers again (tenant-bound wizard) |
| `assistant/owner_dashboard.py` | Approve / Assign-plan buttons, activation notification |
| `config.py`, `.env.example` | `OWNER_USERNAME` added; `SAAS_TRIAL_DAYS` removed |
| `README.md`, `DEPLOYMENT.md`, `MIGRATION.md` | behaviour documented |
| `tests/conftest.py` | customers are approved by the owner in the fixture (as in production); wizard state reset |
| `tests/test_saas_store.py`, `tests/test_saas_dashboard.py` | adapted to the pending/approval workflow |
| `tests/test_channel_connect.py` (new), `tests/test_subscription_approval.py` (new) | 48 tests |

## Database changes

* New table / collection `saas_channels` (`tenant_id`, `chat_id`, `title`,
  `kind`, `origin`, `added_at`; PK `(tenant_id, chat_id)`). Created
  automatically on the next start by `init_saas_schema()` (idempotent).
* New subscription status value `pending` (TEXT column — no schema change).
* Nothing is migrated or deleted. Subscriptions that were auto-created by the
  previous build remain in the database; cancel them from the Owner Console
  if they were not intended.

## Test results

```
318 passed, 2 skipped in 21.09s      (python3 -m pytest tests/ -q)
```

New: `test_channel_connect.py` — 22 tests (private invite join / already a
member / expired / invalid links, public @username and t.me links, numeric
IDs, private-by-ID without membership, the Join Channel wizard, My Channels
isolation, Add Route with invite links on both sides, blocked without a
subscription). `test_subscription_approval.py` — 26 tests (registration
grants nothing, no route creation before approval, truthful subscription
screen in Pending / Active / Expired states, Contact Owner link / lookup /
relay, customers cannot approve themselves, owner approve / assign / extend /
revoke). Most run on both SQLite and MongoDB.
