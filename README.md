# 🚀 TeleFlow

> **A powerful Telegram Channel Automation Platform built with Telethon — now with a multi-tenant SaaS control layer.**

> ⚠ **This is the isolated SaaS implementation.** It is a complete, independently
> deployable project; the original single-tenant TeleFlow repository and its live
> deployment are untouched (see `AUDIT_REPORT.md`, `MIGRATION.md`,
> `DEPLOYMENT.md`, `IMPLEMENTATION_REPORT.md`).

# 🏢 SaaS edition (this build)

**One dedicated Telegram account serves every tenant; each customer's application
data is strictly isolated.**

* **Shared account, isolated data** — the operator's userbot account forwards for
  all customers. Routes, settings, replacements, message mappings, statistics,
  subscriptions and onboarding progress are scoped per tenant and enforced at the
  authorization, service *and* repository layers (callback data is never trusted).
* **Customer dashboard** — ◆ My Routes, ⊕ Add Route (with channel-authorization
  validation), ⊕ Join Channel (private channels via invite link `https://t.me/+…`,
  public ones via @username — the shared account joins and the channel ID is
  resolved automatically and saved under ☰ My Channels), ◫ Subscription,
  ◉ Usage, ❔ Help & Setup: only the customer's own records are ever listed or
  reachable.
* **Owner console** — ♛ all customers, pending plan requests (✉ Requests),
  per-customer subscription management (approve / reject / renew / trial /
  assign / suspend / cancel), all routes, user blocking, audit trail, system
  status. Ordinary customers can never reach it — their ♛ OWNER CONSOLE and
  ✉ CONTACT OWNER buttons (one copy, top of the main menu) are NATIVE
  Telegram user-profile buttons that open the owner's profile directly
  from OWNER_ID (no URL button, no intermediate message).
* **Subscriptions & plans** — registering grants **nothing**: every new
  customer starts on the **Free plan** and cannot create routes until the
  owner activates a subscription. Customers choose one of the six centrally
  configured plans (◆ Subscription Plans: 1/2/3/6/9/12 months — see
  `saas/plan_catalog.py`), get the purchase instructions with a ✉ Contact
  Developer button, and the owner approves (activates the requested plan for
  its own duration), rejects, assigns, extends or trials from the Owner
  Console. Customer-facing states are exactly FREE / PENDING / ACTIVE /
  EXPIRED / REJECTED (route limits enforced per plan); expiry or revocation
  pauses **only** the affected customer's routes and renewal restores exactly
  those. Payment processing is deliberately not included — purchase and
  activation happen through the developer.
* **Manual onboarding model** — customers add the shared account to their
  channels themselves; the bot validates source read access, target posting
  rights and the per-feature rights (edit / delete / pin sync) before a route is
  created or resumed, and a failure circuit-breaker suspends only the affected
  route with a clear notification when permissions are revoked.
* **Single server, no new infrastructure** — plain asyncio workers (subscription
  scanner), SQLite *or* MongoDB, no Redis, no microservices.
* **Legacy mode** — `SAAS_ENABLED=false` restores the exact original
  single-tenant behaviour; the original 167-test engine suite still passes
  unchanged (268 tests total).

SaaS documentation: `AUDIT_REPORT.md` (pre-implementation audit) ·
`MIGRATION.md` (non-destructive migration + rollback) ·
`DEPLOYMENT.md` (setup, local testing, deployment, operations) ·
`IMPLEMENTATION_REPORT.md` (the full implementation report).


> **A powerful Telegram Channel Automation Platform built with Telethon.**

TeleFlow is a modular, enterprise-ready Telegram UserBot designed to automate channel management, forwarding, copying, synchronization, filtering, and large-scale message distribution.

Unlike traditional Telegram forward bots, TeleFlow is built around a scalable architecture that can evolve into a complete Telegram automation platform with plugins, scheduling, analytics, synchronization, and AI-powered workflows.

---

# ✨ Features

Everything below is implemented and covered by the automated test suite (`tests/`).

## Forwarding engine
* Copy mode (no "Forwarded from" header) **and** native forward mode — per route
* One → One, One → Many, Many → One and Many → Many routing; **chain routing** (A → B → C) with origin-chain loop prevention
* Per-route pause / resume, duplicate, reset, delete (with confirmation), cycle detection on creation
* Per-route posting delay (0–300 s) with bounded FIFO queues — a delay or FloodWait on one target never blocks another
* Precise media kinds: text, photo, video, GIF, document, audio, voice, round video, sticker, poll, contact, location
* Albums: bounded buffering, per-item filtering, grouped send, per-item message mapping
* Inline buttons: keep source URL buttons, turn them into text links, both, or remove; add **custom destination buttons**
* Media replacement per route (photo/video/audio/file… replaced by your own file, stored once in Saved Messages)
* History cloning: copy recent messages through the route's filters and transformations — resumable, duplicate-free, with progress and error report
* FloodWait-aware re-queue, expired-file-reference refresh, long-caption splitting, failures logged with a reason and counted

## Filters
* Keyword whitelist / blacklist, any (OR) / all (AND), case sensitivity, whole-word matching
* Sender whitelist / blacklist (IDs or @usernames)
* Presence conditions: only / none of URLs, Telegram links, inline buttons, captions
* Per-route media-type toggles (13 kinds)

## Text & formatting (Telegram entities preserved, UTF-16 safe)
* Plain replacements with entities, per source or per target
* Regex rules with validation and a hard match timeout (catastrophic patterns cannot hang the bot)
* Link operations: keep / remove / replace @mentions, web links, Telegram links; remove all links
* Header / footer with markdown, premium emoji and `[label](url)` hyperlinks
* Whole-message bold, small caps, `(text).fontname` inline fonts, `{literal}` protection
* Original text removal

## Synchronization (per-route toggles)
* Edits (text, caption, buttons rebuilt, media change detected), deletions, replies, pins (incl. unpin-all), reactions (emoji + custom emoji)

## Platform
* SQLite **and** MongoDB backends with identical behaviour; additive, versioned migrations
* Assistant Bot dashboard: ◆ Manage Routes hub with dedicated screens for every feature, pagination, confirmation dialogs, empty states — rendered in bold small caps with plain Unicode symbols
* Statistics: sent / failed / skipped per route per day, success rates, daily series
* Backup / restore covering legacy and X10 collections; owner-only super-user management
* No new blocking calls on the event loop: route configuration is cached, database work runs off-loop

# 🗺️ Development Roadmap

## Core

* ✅ UserBot Framework
* ✅ Command System
* ✅ Logging
* ✅ Configuration
* ✅ Restart Support

## Forward Engine

* ✅ One → One
* ✅ One → Many
* ✅ Many → One
* ✅ Many → Many

## Automation

* ✅ Forward Mode
* ✅ Copy Mode
* ✅ Delay Queue
* ✅ Retry / FloodWait re-queue
* Scheduler

## Database

* ✅ SQLite & MongoDB
* ✅ Channel Settings
* ✅ Filters
* ✅ Keywords
* ✅ History-copy jobs
* ✅ Statistics

## Filters

* ✅ Keyword Filter
* ✅ Regex Filter
* ✅ Media Filter
* ✅ Blacklist / Whitelist (keywords & senders)

## Synchronization

* ✅ Edit Sync
* ✅ Delete Sync
* ✅ Reply / Pin / Reaction Sync
* ✅ Message Mapping

## Analytics

* ✅ Daily Statistics (weekly/monthly via date range)
* ✅ Success Rate
* ✅ Failed / Skipped Messages

## Enterprise Features

* Async Worker Queue
* Multi Worker Support
* Priority Queue
* Message Cache
* Rate Limiter
* FloodWait Recovery
* Plugin System
* Hot Reload
* Backup & Restore
* JSON Import / Export
* Docker Support
* REST API
* FastAPI Dashboard
* GitHub Actions CI/CD

---

# 📁 Project Structure

```
bot.py               entry point: DB init → SaaS bootstrap → plugin load → clients
config.py            env settings incl. the SaaS control variables
loader.py            dynamic plugin loader
core/                client, logger, permissions, typography, utils, safe_regex, db_async
modules/             THE FORWARDING ENGINE (forwarder, sync, route_config, scheduler,
                     loop_guard, filters, textproc, media_types, media_replace,
                     history_clone, stats, auto_react)
commands/            operator commands on the userbot / bot (.add .pause .mode …)
assistant/           Assistant Bot UI: menu, callbacks, x10_dashboard, wizards,
                     saas_dashboard (customer), owner_dashboard (operator),
                     db_dashboard, media_filter_menu
saas/                SaaS control layer: store (schema/CRUD), auth (identity),
                     authz (guards), subscriptions, channel_auth (onboarding
                     validation), routes_service, notifier, health (circuit
                     breaker), dashboard_helpers, ratelimit
workers/             background workers (subscription scanner)
database/            engine schema + queries (SQLite & MongoDB), X10 extensions
tests/               automated tests: engine regression + SaaS isolation matrix
data/                SQLite database (when MONGO_URI is not set)
logs/                runtime logs
```

# 🛠️ Technology Stack

* Python
* Telethon
* SQLite
* asyncio
* python-dotenv
* Logging
* regex (hard regex timeout)
* Docker (Dockerfile included)

---

# 🎯 Vision

TeleFlow is designed to grow from a lightweight Telegram UserBot into a complete Telegram Channel Automation Platform capable of managing multiple channels, synchronizing content, filtering messages, scheduling automation, and supporting future AI-powered workflows.

---

# 📌 Planned Future Features

* Many → Many Forwarding
* Edit & Delete Synchronization
* Smart Filters
* AI-Based Content Processing
* Scheduled Forwarding
* Web Dashboard
* Multi-Account Support
* Plugin Marketplace
* Analytics Dashboard
* REST API
* Docker Deployment
* Cloud Hosting
* Enterprise Automation

---

# 🤝 Contributing

Contributions, feature requests, and improvements are welcome. Feel free to fork the repository, open issues, or submit pull requests.

---

# 📄 License

This project is released under the MIT License.
