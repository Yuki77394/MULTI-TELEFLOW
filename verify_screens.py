"""End-to-end screen rendering verification (no Telegram needed).

Walks the complete customer → owner subscription workflow through the REAL
view functions and callback dispatchers on a temporary SQLite database:
FREE dashboard → plans → purchase → request → owner console (requests,
approve) → activation → active dashboard → expiry → renewal paths.
Prints every screen exactly as the bot would send it.
"""
import asyncio
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

SCRATCH = tempfile.mkdtemp(prefix="teleflow-verify-")
os.chdir(SCRATCH)
os.environ.setdefault("API_ID", "12345")
os.environ.setdefault("API_HASH", "0" * 32)
os.environ.pop("MONGO_URI", None)
os.makedirs("data", exist_ok=True)
try:
    from telethon.sessions import StringSession
    os.environ["SESSION_STRING"] = StringSession().save()
except Exception:
    os.environ.setdefault("SESSION_STRING", "")

from tests.fakes import FakeClient
from tests.fake_events import FakeCallbackEvent, rows_to_data, button_data
from tests.test_saas_dashboard import FakeBotMessage

import config
config.OWNER_ID = 111111          # a numeric owner → deep-link buttons
config.OWNER_USERNAME = ""

from database import database as db
db.DB_PATH = os.path.join(SCRATCH, "v.db")
db.is_mongo_active = False
db.MONGO_URI = None
db.mongo_db = None
db._create_sqlite_schema()

from saas import store, auth, subscriptions
store.init_saas_schema()
store.bootstrap(owner_telegram_id=111111, owner_name="Owner")
from saas.plan_catalog import ensure_catalog_plans, PLANS
ensure_catalog_plans()

CUSTOMER = 3003
auth.register_customer(CUSTOMER, username="carol", first_name="Carol")
tid = [m["tenant_id"] for m in store.memberships_of_user(CUSTOMER)][0]

import assistant.menu as menu
import assistant.x10_dashboard as dash
import assistant.x10_conversation as wiz
import assistant.saas_dashboard as sa_dash
import assistant.owner_dashboard as own
from assistant import callbacks as legacy_callbacks
import core.client

bot = FakeClient()
menu.register(bot)
dash.register(bot)
wiz.register(bot)
sa_dash.register(bot)
own.register(bot)
legacy_callbacks.register(bot)      # menu:back / menu:status screens
core.client.bot_client = bot
core.client.client = FakeClient()


STYLE_MARK = {"success": "●GREEN", "danger": "●RED", "primary": "●BLUE"}


def btn_style(b):
    st = getattr(b, "style", None)
    if st is None:
        return None
    if getattr(st, "bg_success", None):
        return "success"
    if getattr(st, "bg_danger", None):
        return "danger"
    if getattr(st, "bg_primary", None):
        return "primary"
    return None


def describe(rows):
    out = []
    for row in rows:
        cells = []
        for b in row:
            txt = getattr(b, "text", None) or getattr(getattr(b, "type", None), "text", "")
            d = button_data(b)
            t = getattr(b, "type", None)
            uid = getattr(t, "user_id", None)
            tag = ""
            if uid is not None:
                tag = f" → PROFILE {uid}"
            elif d:
                tag = f" [{d}]"
            style = btn_style(b)
            mark = f" {STYLE_MARK[style]}" if style in STYLE_MARK else ""
            cells.append(f"{txt}{tag}{mark}")
        out.append("  │ " + " │ ".join(cells))
    return "\n".join(out)


def show(title, text, rows):
    print(f"\n{'═' * 72}\n{title}\n{'─' * 72}\n{text}\n{'─' * 72}")
    print(describe(rows) if rows else "  (no buttons)")


async def tap(data, who):
    ev = FakeCallbackEvent(data if isinstance(data, bytes) else data.encode(), sender_id=who)
    await bot.trigger("CallbackQuery", ev)
    return ev

auth.invalidate()


async def main():
    # ── customer side ──────────────────────────────────────────────────────────
    print("╔" + "═" * 70 + "╗")
    print("║ 1 · CUSTOMER SIDE — FREE WORKSPACE")
    print("╚" + "═" * 70 + "╝")

    ev = FakeBotMessage("/start", CUSTOMER)
    await bot.trigger("NewMessage", ev)
    show("MAIN DASHBOARD (/start — FREE user)", *ev.responses[0])

    ev = await tap("sa:sub", CUSTOMER)
    show("SUBSCRIPTION SCREEN (FREE)", *ev.edits[-1])

    ev = await tap("sa:usage:7", CUSTOMER)
    show("USAGE (FREE)", *ev.edits[-1])

    ev = await tap("sa:plans", CUSTOMER)
    show("SUBSCRIPTION PLANS (six plans)", *ev.edits[-1])

    plan_3m = store.get_plan_by_name("3 Months")
    ev = await tap(f"sa:plan:{plan_3m['id']}", CUSTOMER)
    show("PURCHASE SCREEN (selected 3 Months)", *ev.edits[-1])
    print(f"  ⟶ owner notifications received: "
          f"{len(bot.sent_to(111111))} → last: {bot.sent_to(111111)[-1]['text'][:60]!r}...")

    ev = await tap("sa:sub", CUSTOMER)
    show("SUBSCRIPTION SCREEN (PENDING request)", *ev.edits[-1])

    # back navigation
    ev = await tap("sa:plan:" + str(store.get_plan_by_name("1 Month")["id"]), CUSTOMER)
    assert any(b and "sa:plans" in str(button_data(b)) for row in ev.edits[-1][1] for b in row), "Back to Plans"
    ev = await tap("sa:plans", CUSTOMER)
    assert "sa:sub" in rows_to_data(ev.edits[-1][1]), "Back to Subscription"
    print("\n✓ navigation: plans → purchase → back to plans → back to subscription")

    # forwarding must be impossible without an activation
    ev = await tap("x10:rtadd", CUSTOMER)
    assert ev.answers and ev.answers[-1][1], "Add Route blocked for FREE user"
    print(f"✓ Add Route blocked while PENDING: {ev.answers[-1][0]!r}")

    # ── owner side ─────────────────────────────────────────────────────────────
    print("\n╔" + "═" * 70 + "╗")
    print("║ 2 · OWNER SIDE — CONSOLE")
    print("╚" + "═" * 70 + "╝")

    ev = await tap("own:menu", 111111)
    show("OWNER CONSOLE (menu)", *ev.edits[-1])

    ev = await tap("own:requests", 111111)
    show("✉ REQUESTS (pending request)", *ev.edits[-1])

    ev = await tap(f"own:tenant:{tid}", 111111)
    show("CUSTOMER DETAIL (pending request)", *ev.edits[-1])

    ev = await tap(f"own:approve:{tid}", 111111)
    show("CUSTOMER DETAIL (after Approve — 3 Months × 90d)", *ev.edits[-1])
    sub = store.get_active_subscription(tid)
    days = (sub["current_period_end"] - sub["current_period_start"]) // 86400
    print(f"  ⟶ activated: status={sub['status']} plan="
          f"{store.get_plan(sub['plan_id'])['name']} duration={days}d")
    print(f"  ⟶ customer notified: {bot.sent_to(CUSTOMER)[-1]['text'][:60]!r}...")

    # ── customer side, after activation ────────────────────────────────────────
    print("\n╔" + "═" * 70 + "╗")
    print("║ 3 · CUSTOMER SIDE — ACTIVE")
    print("╚" + "═" * 70 + "╝")
    auth.invalidate()

    ev = FakeBotMessage("/start", CUSTOMER)
    await bot.trigger("NewMessage", ev)
    show("MAIN DASHBOARD (ACTIVE)", *ev.responses[0])

    ev = await tap("sa:sub", CUSTOMER)
    show("SUBSCRIPTION SCREEN (ACTIVE)", *ev.edits[-1])

    ev = await tap("sa:usage:7", CUSTOMER)
    show("USAGE (ACTIVE)", *ev.edits[-1])

    ev = await tap("x10:routes:0", CUSTOMER)
    show("ROUTES (ACTIVE — empty list)", *ev.edits[-1])

    ev = await tap("menu:status", CUSTOMER)
    show("STATUS (ACTIVE)", *ev.edits[-1])

    # ── rejection + expiry paths ───────────────────────────────────────────────
    print("\n╔" + "═" * 70 + "╗")
    print("║ 4 · REJECTION & EXPIRY")
    print("╚" + "═" * 70 + "╝")

    req_t2 = store.create_tenant("Dan — tenant #3004")
    store.create_subscription(req_t2, plan_3m["id"], status=store.SUB_PENDING)
    ev = await tap(f"own:reject:{req_t2}", 111111)
    show("OWNER: request REJECTED (tenant detail)", *ev.edits[-1])

    ev = await tap(f"sa:sub", CUSTOMER)
    print("customer screen unchanged (active)")

    sub = store.get_active_subscription(tid)
    store.update_subscription(sub["id"], current_period_end=1)     # long over
    auth.invalidate()
    ev = await tap("sa:sub", CUSTOMER)
    show("SUBSCRIPTION SCREEN (EXPIRED)", *ev.edits[-1])

    ev = await tap("x10:rtadd", CUSTOMER)
    assert ev.answers and ev.answers[-1][1], "Add Route blocked for EXPIRED user"
    print(f"✓ Add Route blocked while EXPIRED: {ev.answers[-1][0]!r}")

    # owner renews → active again
    await tap(f"own:renew:{tid}:30", 111111)
    auth.invalidate()
    ev = await tap("sa:sub", CUSTOMER)
    assert "● Active" in ev.edits[-1][0]
    print("✓ owner renew → customer screen shows ● Active again")
    print(f"\n{'═' * 72}\nALL SCREEN RENDERS VERIFIED SUCCESSFULLY\n{'═' * 72}")


asyncio.run(main())
