# Subscription System Overhaul — Change Report

Complete rework of the subscription lifecycle, the customer-facing plan
purchase flow and the owner-side activation workflow. The architecture,
database schema, engine and every pre-existing feature are preserved.

## 1. Subscription logic (fixed)

* **FREE by default** — `saas/auth.py::register_customer` no longer creates a
  misleading *pending* subscription row at registration. A new workspace has
  **no** subscription row: the Subscription screen shows
  `Current Plan: Free / Subscription Status: ◇ Free`. (Pre-existing users
  and rows are untouched.)
* **Five clear customer-facing states** — derived on the fly by
  `saas/dashboard_helpers.py::subscription_snapshot`, so the screens can
  never disagree with the database (an ended-but-not-yet-scanned period
  already displays as Expired):
  `◇ FREE`, `◔ PENDING`, `● ACTIVE` (incl. trial), `▲ EXPIRED`, `⊘ REJECTED`
  (a cancelled subscription is displayed as Rejected; operator suspensions
  still show as `▮▮ Suspended`).
* **PENDING is now meaningful** — a pending row exists only when the customer
  actually requested a plan. Re-selecting a plan updates the open request in
  place (no row stacking); re-selecting the same plan is a no-op (the owner is
  notified only on real changes).
* **Expired subscriptions lose paid privileges immediately** —
  `AuthContext.subscription_ok` and `subscriptions.effective_state` both check
  the period end against the current time (the 60 s scanner materializes the
  row and suspends the tenant's routes afterwards). Route creation, resume and
  per-route activation all stay blocked.
* **Consistency everywhere** — the main dashboard (`/start`), Status screen,
  Usage screen, Routes screen and Subscription screen all render the same
  `subscription_line(...)` state, plan name and expiry.
* **Workspace isolation** — every subscription operation resolves the tenant
  from the authenticated `AuthContext`, never from callback data. The full
  tenant-isolation matrix still passes.

## 2. OWNER CONSOLE button — direct owner chat for customers

`assistant/menu.py`:

* **Customers** get a `♛ OWNER CONSOLE` (and `✉ CONTACT OWNER`) button —
  ONE copy, at the TOP of the main menu — that opens the owner's Telegram
  profile directly through the native user-profile button
  (`InlineButtonTypeUserProfile`, built from OWNER_ID; a username is
  resolved through the shared account). No internal dashboard, no admin
  controls, no other bot, no URL button, no intermediate message.
* **The platform owner** keeps the real `♛ Owner Console` (`own:menu`), and
  every `own:` callback re-validates the platform-owner role, so a customer
  can never trigger an administrative action.
* **Graceful degradation** — with no owner configured the buttons are simply
  omitted and the in-bot relay (`sa:contact`) remains.
* One mechanism everywhere: `saas/dashboard_helpers.py::owner_chat_url` backs
  OWNER CONSOLE, Contact Owner and Contact Developer (no duplicate/inconsistent
  contact paths).

## 3. MY ROUTES → SUBSCRIPTION PLANS

The subscription screen (`subscription_view`) now shows
`◉ Usage | ◆ Subscription Plans` instead of `◉ Usage | ◆ My Routes`. Route
management itself is unchanged (the main dashboard still has ◆ My Routes,
⊕ Add Route, route hub, etc.).

## 4. Six subscription plans — `saas/plan_catalog.py` (new)

Central configuration, seeded into `saas_plans` idempotently on **every**
startup (`ensure_catalog_plans`, also called from `bootstrap()`), so prices
and route limits can be changed in one file and never drift:

| Plan        | Duration | Price (display) | Route limit |
|-------------|----------|----------------|-------------|
| 1 Month     | 30 days  | $4.29          | 10          |
| 2 Months    | 60 days  | $8.58          | 15          |
| 3 Months    | 90 days  | $10.73         | 20          |
| 6 Months    | 180 days | $19.32         | 30          |
| 9 Months    | 270 days | $38.61         | 40          |
| 12 Months   | 360 days | $34.34         | 60          |

(Reference pricing reduced by exactly 50%; route limits are sensible
defaults, configurable in the catalog. No payment processing is implemented.)

## 5. Plan selection → contact developer

`sa:plans` renders one inline button per purchasable plan
(`◆ 1 Month — $4.29` …). `sa:plan:<id>` records the pending request, notifies
the owner (customer, workspace, selected plan, price, duration) and renders
the purchase screen with the **dynamically selected** plan and price:
`◈ You have selected: <plan>` / `◇ Price: <price>` + instructions +
`✉ CONTACT DEVELOPER` (native owner-profile button) + `◀ BACK TO PLANS`.
Selecting a plan **never** activates a subscription.

## 6. Owner-side activation — `assistant/owner_dashboard.py`

* **✉ Requests** view: every pending request with customer, workspace,
  selected plan, price and duration.
* **▸ Approve** — activates the *requested* plan for the plan's own catalog
  duration; **⊘ Reject Request** — marks it Rejected and notifies the customer.
* **◈ Assign** — activates any plan for *its own* duration (previously a fixed
  30 days regardless of plan).
* **↺ Renew N d / ◷ Trial N d** — custom durations; trials now create real
  `trial` rows (the old code silently created active ones).
* Suspension / reactivation / cancellation unchanged. Every activation updates
  subscription status, plan, start date, expiry, the plan's route limit and
  the workspace's forwarding permissions together, notifies the customer, and
  is audited.

## Database changes

**None.** No migrations, no new tables or columns — only:

* a new `rejected` value for the existing `saas_subscriptions.status` column,
* six new `saas_plans` rows seeded from the catalog (additive, idempotent),
* new-user registrations no longer create a subscription row.

Existing users, subscriptions, plans and routes are fully preserved.

## Files modified / added

| File | Change |
|------|--------|
| `saas/plan_catalog.py` | **new** — central plan configuration + seeding |
| `saas/dashboard_helpers.py` | subscription snapshot/line, five states, `owner_chat_url`, plans/purchase views, usage & welcome lines |
| `saas/subscriptions.py` | `request_plan`, `reject_request`, `start_trial` |
| `saas/auth.py` | FREE-plan registration, `clear_rate_limits` |
| `saas/store.py` | `SUB_REJECTED`, `update_plan`, catalog seeding in bootstrap |
| `assistant/menu.py` | customer OWNER CONSOLE profile button (top row); owner keeps `own:menu` |
| `assistant/saas_dashboard.py` | `sa:plans` / `sa:plan:<id>` actions, owner-request notification |
| `assistant/owner_dashboard.py` | requests view, approve/reject, per-plan durations, trial fix |
| `assistant/callbacks.py` | Status screen shows the real subscription state |
| `assistant/x10_dashboard.py` | Routes screen subscription line |
| `bot.py` | catalog seeded on every start |
| `config.py`, `.env.example` | documentation of the new defaults |
| `tests/*` | updated to the new lifecycle + 18 new tests |

## Testing

`pytest tests/` — **336 passed, 2 skipped** (baseline before the overhaul:
318 passed, 2 skipped), covering: FREE default, plan screens and prices,
purchase flow (dynamic plan/price, pending request, owner notification, no
auto-activation), owner approve/reject/assign/trial durations, native profile buttons,
all five display states, expiry behavior, tenant isolation, and the full
forwarding/engine regression suite on both SQLite and MongoDB backends.
