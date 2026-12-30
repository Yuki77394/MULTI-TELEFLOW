"""
tests/test_subscription_approval.py
────────────────────────────────────
The subscription workflow (subscription-system overhaul):

  * every new user/workspace starts on the FREE plan by default — no
    subscription row, no entitlement, no misleading "Pending" state;
  * the Subscription screen shows the real state (FREE / PENDING / ACTIVE /
    EXPIRED / REJECTED) with the plan, expiry and requested plan;
  * forwarding is impossible until the owner approves / assigns / extends;
  * plan selection NEVER activates anything — it records a pending request
    and shows the purchase instructions with the ✉ Contact Developer button;
  * only the owner console can approve or reject (customers cannot
    self-approve); approval activates the requested plan for its own
    duration, updates the route limit and resumes forwarding;
  * after approval the customer can create routes again.
"""
import time

import pytest

from database import database as db
from saas import auth, authz, store, subscriptions, routes_service
from saas.auth import PermissionDenied
from tests.conftest import register_pending
from tests.fakes import FakeClient
from tests.fake_events import FakeCallbackEvent, rows_to_data
from tests.test_saas_dashboard import FakeBotMessage

NEW_USER = 3003
SRC, TGT = -100111, -100222


@pytest.fixture
def env(saas, monkeypatch):
    import core.client
    fake_userbot = FakeClient()
    monkeypatch.setattr(core.client, "client", fake_userbot)
    b = FakeClient()
    monkeypatch.setattr(core.client, "bot_client", b)        # notifications go to the fake bot
    import assistant.saas_dashboard as sa_dash, assistant.x10_dashboard as dash, \
        assistant.x10_conversation as wiz, assistant.owner_dashboard as own
    dash.register(b)
    wiz.register(b)
    sa_dash.register(b)
    own.register(b)
    saas.bot, saas.userbot = b, fake_userbot
    return saas


async def ctx_of(saas, user_id):
    class E:
        sender_id = user_id
    return await saas.auth.resolve(E())


def _url(button):
    return getattr(button, "url", None) or getattr(getattr(button, "type", None), "url", None)


def _url_buttons(rows):
    return [b for row in rows for b in row if _url(b)]


def _btn_text(button):
    return getattr(button, "text", None) or getattr(getattr(button, "type", None), "text", None)


def _btn_style(button):
    """The colour style of a button: 'primary' / 'success' / 'danger'."""
    style = getattr(button, "style", None) or getattr(getattr(button, "type", None), "style", None)
    if style is None:
        return None
    if getattr(style, "bg_success", None):
        return "success"
    if getattr(style, "bg_danger", None):
        return "danger"
    if getattr(style, "bg_primary", None):
        return "primary"
    return None


def _profile_buttons(rows):
    """All native user-profile buttons of a keyboard."""
    out = []
    for row in rows or []:
        for b in row:
            t = getattr(b, "type", None) or getattr(getattr(b, "type", None), "type", None)
            if getattr(t, "user_id", None) is not None:
                out.append(b)
    return out


async def _async(v):
    return v


# ─── 1. registration grants nothing: FREE by default ───────────────────────

@pytest.mark.asyncio
async def test_new_user_is_free_by_default(saas):
    tid, sub = register_pending(saas, NEW_USER)
    assert sub is None                                  # no subscription row at all
    assert store.get_active_subscription(tid) is None
    ctx = await ctx_of(saas, NEW_USER)
    assert ctx.authorized                      # may use the workspace…
    assert ctx.subscription_ok is False        # …but holds no entitlement
    assert subscriptions.effective_state(tid) == (False, "no active subscription")


@pytest.mark.asyncio
async def test_new_user_cannot_create_routes(saas):
    tid, _ = register_pending(saas, NEW_USER)
    ctx = await ctx_of(saas, NEW_USER)
    res = await routes_service.create_route(ctx, None, SRC, TGT, validate_channels=False)
    assert not res.ok and not res.created and res.reason == "limit"
    assert "No active subscription" in res.message
    assert db.get_route_owner(SRC, TGT) is None
    with pytest.raises(PermissionDenied):
        await authz.check_route_limit(ctx)
    # a route cannot be sneaked in through the pause/resume path either
    assert routes_service.set_route_active(ctx, SRC, TGT, True) is False


@pytest.mark.asyncio
async def test_add_route_button_is_blocked_before_approval(env):
    tid, _ = register_pending(env, NEW_USER)
    import assistant.x10_conversation as wiz
    ev = FakeCallbackEvent(b"x10:rtadd", sender_id=NEW_USER)
    await env.bot.trigger("CallbackQuery", ev)
    assert ev.answers and "No active subscription" in ev.answers[-1][0] and ev.answers[-1][1]
    assert NEW_USER not in wiz.x10_state              # the wizard never started


# ─── 2. the subscription screen tells the truth ────────────────────────────

@pytest.mark.asyncio
async def test_subscription_screen_free_by_default(env):
    tid, _ = register_pending(env, NEW_USER)
    ev = FakeCallbackEvent(b"sa:sub", sender_id=NEW_USER)
    await env.bot.trigger("CallbackQuery", ev)
    text, rows = ev.edits[-1]
    assert "Current Plan:** Free" in text
    assert "Subscription Status:** ◇ Free" in text            # FREE, not "Pending"
    assert "Expiry Date:" not in text                         # not applicable
    assert "not enabled" in text
    data = rows_to_data(rows)
    assert "sa:contact" in data                               # Contact Owner button
    assert "sa:plans" in data and "x10:routes:0" not in data  # PLANS replaced MY ROUTES


@pytest.mark.asyncio
async def test_subscription_screen_pending_after_plan_request(env):
    tid, _ = register_pending(env, NEW_USER)
    plan = store.get_plan_by_name("1 Month") or store.create_plan("1 Month", price_note="$4.29")
    subscriptions.request_plan(tid, plan["id"], NEW_USER)
    env.auth.invalidate()
    ev = FakeCallbackEvent(b"sa:sub", sender_id=NEW_USER)
    await env.bot.trigger("CallbackQuery", ev)
    text, rows = ev.edits[-1]
    assert "Current Plan:** Free" in text                     # still no entitlement
    assert "Subscription Status:** ◔ Pending" in text
    assert "Requested Plan:** 1 Month" in text
    assert "not enabled" in text                               # nothing was activated


@pytest.mark.asyncio
async def test_subscription_screen_after_approval_shows_plan_and_expiry(env):
    tid, _ = register_pending(env, NEW_USER)
    subscriptions.renew_subscription(tid, days=30, actor_user_id=env.owner_tg)
    env.auth.invalidate()
    ev = FakeCallbackEvent(b"sa:sub", sender_id=NEW_USER)
    await env.bot.trigger("CallbackQuery", ev)
    text = ev.edits[-1][0]
    assert "Current Plan:** Starter" in text
    assert "Subscription Status:** ● Active" in text
    assert "Expiry Date:**" in text and "UTC" in text
    assert "Forwarding is enabled" in text


@pytest.mark.asyncio
async def test_subscription_screen_expired_rejected_and_free_states(env):
    tid, _ = register_pending(env, NEW_USER)
    # ACTIVE → EXPIRED (the period ended; the scanner materializes it)
    subscriptions.renew_subscription(tid, days=30, actor_user_id=env.owner_tg)
    sub = store.get_active_subscription(tid)
    store.update_subscription(sub["id"], current_period_end=int(time.time()) - 10)
    env.auth.invalidate()
    ev = FakeCallbackEvent(b"sa:sub", sender_id=NEW_USER)
    await env.bot.trigger("CallbackQuery", ev)
    text = ev.edits[-1][0]
    assert "Current Plan:** Free" in text and "Subscription Status:** ▲ Expired" in text
    assert "Expiry Date:" not in text

    # PENDING → REJECTED (the owner declined the request)
    plan = store.get_plan_by_name("1 Month") or store.create_plan("1 Month", price_note="$4.29")
    subscriptions.request_plan(tid, plan["id"], NEW_USER)
    subscriptions.reject_request(tid, actor_user_id=env.owner_tg)
    env.auth.invalidate()
    ev = FakeCallbackEvent(b"sa:sub", sender_id=NEW_USER)
    await env.bot.trigger("CallbackQuery", ev)
    text = ev.edits[-1][0]
    assert "Subscription Status:** ⊘ Rejected" in text
    assert "Current Plan:** Free" in text
    assert "not enabled" in text


# ─── 3. Contact Owner / OWNER CONSOLE / Contact Developer: native profile ──

@pytest.mark.asyncio
async def test_contact_owner_is_a_native_profile_button(env, monkeypatch):
    """OWNER_ID configured → ✉ Contact Owner is a native user-profile button
    that opens the owner's Telegram profile (no URL button)."""
    import config
    monkeypatch.setattr(config, "OWNER_ID", env.owner_tg)
    monkeypatch.setattr(config, "OWNER_USERNAME", "")
    register_pending(env, NEW_USER)
    ev = FakeCallbackEvent(b"sa:sub", sender_id=NEW_USER)
    await env.bot.trigger("CallbackQuery", ev)
    rows = ev.edits[-1][1]
    profiles = _profile_buttons(rows)
    assert profiles and getattr(profiles[0].type, "user_id") == env.owner_tg
    assert not _url_buttons(rows)                       # no URL button at all
    assert "sa:contact" not in rows_to_data(rows)
    assert _btn_style(profiles[0]) == "success"        # green: assistance


@pytest.mark.asyncio
async def test_owner_console_button_is_a_native_profile_button(env, monkeypatch):
    """The customers' ♛ OWNER CONSOLE opens the owner's profile natively —
    one copy, at the TOP of the main menu; no admin console for customers."""
    import config
    from assistant import menu
    monkeypatch.setattr(config, "OWNER_ID", env.owner_tg)
    monkeypatch.setattr(config, "OWNER_USERNAME", "")
    register_pending(env, NEW_USER)
    menu.register(env.bot)                       # the /start dashboard handler
    ev = FakeBotMessage("/start", NEW_USER)
    await env.bot.trigger("NewMessage", ev)
    text, rows = ev.responses[0]
    data = rows_to_data(rows)
    # no administrative console and no URL buttons for customers
    assert "own:menu" not in data
    assert not _url_buttons(rows)
    # exactly ONE Contact Owner and ONE Owner Console, both profile buttons
    labels = [(_btn_text(b), b) for row in rows for b in row]
    contacts = [(t, b) for t, b in labels if t and "ᴄᴏɴᴛᴀᴄᴛ ᴏᴡɴᴇʀ" in t]
    consoles = [(t, b) for t, b in labels if t and "ᴏᴡɴᴇʀ ᴄᴏɴsᴏʟᴇ" in t]
    assert len(contacts) == 1 and len(consoles) == 1    # no duplicates
    for _, b in contacts + consoles:
        assert getattr(b.type, "user_id") == env.owner_tg   # the OWNER_ID profile
        assert _btn_style(b) == "success"                    # green
    # the contact pair is the FIRST row of the keyboard (the top)
    first = [_btn_text(b) for b in rows[0]]
    assert any("ᴄᴏɴᴛᴀᴄᴛ ᴏᴡɴᴇʀ" in t for t in first) and any("ᴏᴡɴᴇʀ ᴄᴏɴsᴏʟᴇ" in t for t in first)


@pytest.mark.asyncio
async def test_contact_owner_username_resolved_to_profile_button(env, monkeypatch):
    """OWNER_ID configured as @username → the shared account resolves the
    numeric id; the button is still the native profile button."""
    import config, core.client
    monkeypatch.setattr(config, "OWNER_ID", "@the_real_owner")
    monkeypatch.setattr(config, "OWNER_USERNAME", "")

    class _Ent:
        id = 424242
    async def _get_entity(x):
        return _Ent()
    monkeypatch.setattr(core.client, "client",
                        type("U", (), {"get_entity": staticmethod(_get_entity)})())
    register_pending(env, NEW_USER)
    ev = FakeCallbackEvent(b"sa:sub", sender_id=NEW_USER)
    await env.bot.trigger("CallbackQuery", ev)
    profiles = _profile_buttons(ev.edits[-1][1])
    assert profiles and getattr(profiles[0].type, "user_id") == 424242
    assert not _url_buttons(ev.edits[-1][1])


@pytest.mark.asyncio
async def test_contact_owner_relays_request_when_no_owner_configured(env, monkeypatch):
    import config
    monkeypatch.setattr(config, "OWNER_USERNAME", "")
    monkeypatch.setattr(config, "OWNER_ID", None)
    tid, _ = register_pending(env, NEW_USER)
    ev = FakeCallbackEvent(b"sa:sub", sender_id=NEW_USER)
    await env.bot.trigger("CallbackQuery", ev)
    # graceful fallback: the in-bot relay button (still no URL button)
    assert "sa:contact" in rows_to_data(ev.edits[-1][1])
    assert not _url_buttons(ev.edits[-1][1])

    ev = FakeCallbackEvent(b"sa:contact", sender_id=NEW_USER)
    await env.bot.trigger("CallbackQuery", ev)
    assert ev.answers                      # the relay explains the misconfiguration
    assert not env.bot.sent_to(env.owner_tg)


# ─── 4. plan selection: pending request + purchase instructions ────────────

@pytest.mark.asyncio
async def test_plans_screen_shows_six_catalog_plans(env):
    from saas.plan_catalog import ensure_catalog_plans, PLANS
    from core.typography import small_caps
    ensure_catalog_plans()
    ev = FakeCallbackEvent(b"sa:plans", sender_id=env.user_a)
    await env.bot.trigger("CallbackQuery", ev)
    text, rows = ev.edits[-1]
    data = rows_to_data(rows)
    labels = [t for row in rows for b in row for t in [_btn_text(b)] if t]
    for entry in PLANS:                                       # 1 MONTH — $4.29 …
        assert small_caps(f"◆ {entry['name']} — {entry['price']}") in labels
    assert len([d for d in data if d.startswith("sa:plan:")]) == 6
    assert "sa:sub" in data and "menu:back" in data            # back navigation


@pytest.mark.asyncio
async def test_plan_selection_shows_purchase_instructions_and_never_activates(env, monkeypatch):
    import config
    monkeypatch.setattr(config, "OWNER_ID", env.owner_tg)
    monkeypatch.setattr(config, "OWNER_USERNAME", "")
    from saas.plan_catalog import ensure_catalog_plans
    ensure_catalog_plans()
    tid, _ = register_pending(env, NEW_USER)

    plan = store.get_plan_by_name("1 Month")
    ev = FakeCallbackEvent(f"sa:plan:{plan['id']}".encode(), sender_id=NEW_USER)
    await env.bot.trigger("CallbackQuery", ev)
    text, rows = ev.edits[-1]
    # the selected plan name and price are shown dynamically
    assert "You have selected:** 1 Month" in text
    assert "Price:** $4.29" in text
    assert "contact our developer" in text
    # ✉ Contact Developer opens the owner's profile natively (green); ◀ Back
    # to Plans returns (red — back/exit action)
    profiles = _profile_buttons(rows)
    assert profiles and getattr(profiles[0].type, "user_id") == env.owner_tg
    assert _btn_style(profiles[0]) == "success"
    assert not _url_buttons(rows)
    back = [b for row in rows for b in row if _btn_text(b) and "ʙᴀᴄᴋ ᴛᴏ ᴘʟᴀɴs" in _btn_text(b)]
    assert back and _btn_style(back[0]) == "danger"
    assert "sa:plans" in rows_to_data(rows)
    # the request was recorded as PENDING — nothing was activated
    latest = store.latest_subscription(tid)
    assert latest and latest["status"] == "pending" and latest["plan_id"] == plan["id"]
    assert store.get_active_subscription(tid) is None
    # the owner was notified with customer, workspace and selected plan
    sent = env.bot.sent_to(env.owner_tg)
    assert sent and "Subscription Request" in sent[-1]["text"]
    assert "1 Month" in sent[-1]["text"] and str(NEW_USER) in sent[-1]["text"]


@pytest.mark.asyncio
async def test_reselecting_the_same_plan_does_not_stack_requests_or_spam(env, monkeypatch):
    import config
    monkeypatch.setattr(config, "OWNER_ID", env.owner_tg)
    monkeypatch.setattr(config, "OWNER_USERNAME", "")
    from saas.plan_catalog import ensure_catalog_plans
    ensure_catalog_plans()
    tid, _ = register_pending(env, NEW_USER)
    plan = store.get_plan_by_name("1 Month")

    for _ in range(3):
        ev = FakeCallbackEvent(f"sa:plan:{plan['id']}".encode(), sender_id=NEW_USER)
        await env.bot.trigger("CallbackQuery", ev)
    assert len(env.bot.sent_to(env.owner_tg)) == 1           # notified once

    other = store.get_plan_by_name("3 Months")
    ev = FakeCallbackEvent(f"sa:plan:{other['id']}".encode(), sender_id=NEW_USER)
    await env.bot.trigger("CallbackQuery", ev)
    latest = store.latest_subscription(tid)
    assert latest["plan_id"] == other["id"]                  # updated in place
    assert len(env.bot.sent_to(env.owner_tg)) == 2           # change notified again


@pytest.mark.asyncio
async def test_unknown_plan_button_is_rejected(env):
    tid, _ = register_pending(env, NEW_USER)
    ev = FakeCallbackEvent(b"sa:plan:99999", sender_id=NEW_USER)
    await env.bot.trigger("CallbackQuery", ev)
    assert ev.answers and ev.answers[-1][1]                   # alert, nothing changed
    assert store.latest_subscription(tid) is None


# ─── 5. only the owner can approve / reject / assign / extend ──────────────

@pytest.mark.asyncio
async def test_customer_cannot_approve_or_reject_themselves(env):
    tid, _ = register_pending(env, NEW_USER)
    plan = store.get_plan_by_name("1 Month") or store.create_plan("1 Month", price_note="$4.29")
    subscriptions.request_plan(tid, plan["id"], NEW_USER)
    for data in (f"own:renew:{tid}:30", f"own:assign:{tid}:1", f"own:trial:{tid}:7",
                 f"own:approve:{tid}", f"own:reject:{tid}"):
        ev = FakeCallbackEvent(data.encode(), sender_id=NEW_USER)
        await env.bot.trigger("CallbackQuery", ev)
        assert ev.answers and "Owner only" in ev.answers[-1][0] and ev.answers[-1][1]
        assert not ev.edits
    assert store.get_active_subscription(tid) is None


@pytest.mark.asyncio
async def test_owner_approves_the_requested_plan_for_its_own_duration(env):
    from saas.plan_catalog import ensure_catalog_plans
    ensure_catalog_plans()
    tid, _ = register_pending(env, NEW_USER)
    plan = store.get_plan_by_name("3 Months")
    subscriptions.request_plan(tid, plan["id"], NEW_USER)
    env.auth.invalidate()

    # the console shows the pending request with the selected plan
    ev = FakeCallbackEvent(f"own:tenant:{tid}".encode(), sender_id=env.owner_tg)
    await env.bot.trigger("CallbackQuery", ev)
    text, rows = ev.edits[-1]
    assert "Pending" in text and "Requested Plan:** 3 Months" in text
    data = rows_to_data(rows)
    assert f"own:approve:{tid}" in data and f"own:reject:{tid}" in data

    ev = FakeCallbackEvent(f"own:approve:{tid}".encode(), sender_id=env.owner_tg)
    await env.bot.trigger("CallbackQuery", ev)
    sub = store.get_active_subscription(tid)
    assert sub and sub["status"] == "active" and sub["plan_id"] == plan["id"]
    days = (sub["current_period_end"] - sub["current_period_start"]) // 86400
    assert days == 90                                        # 3 months × 30 days
    assert authz.route_limit_for(tid) == plan["max_routes"]
    # the customer was notified and can now create a route
    assert env.bot.sent_to(NEW_USER) and "activated" in env.bot.sent_to(NEW_USER)[0]["text"]
    env.auth.invalidate()
    ctx = await ctx_of(env, NEW_USER)
    assert ctx.subscription_ok
    res = await routes_service.create_route(ctx, env.userbot, SRC, TGT, validate_channels=False)
    assert res.created and db.get_route_owner(SRC, TGT) == tid
    assert any(l["action"] == "subscription.renewed" for l in store.get_audit_logs(tid))


@pytest.mark.asyncio
async def test_owner_rejects_the_request(env):
    from saas.plan_catalog import ensure_catalog_plans
    ensure_catalog_plans()
    tid, _ = register_pending(env, NEW_USER)
    plan = store.get_plan_by_name("1 Month")
    subscriptions.request_plan(tid, plan["id"], NEW_USER)

    ev = FakeCallbackEvent(f"own:reject:{tid}".encode(), sender_id=env.owner_tg)
    await env.bot.trigger("CallbackQuery", ev)
    latest = store.latest_subscription(tid)
    assert latest["status"] == "rejected"
    assert store.get_active_subscription(tid) is None        # still no entitlement
    assert env.bot.sent_to(NEW_USER) and "declined" in env.bot.sent_to(NEW_USER)[0]["text"]
    env.auth.invalidate()
    ctx = await ctx_of(env, NEW_USER)
    assert not ctx.subscription_ok
    # the customer can request again after a rejection
    sid, changed = subscriptions.request_plan(tid, plan["id"], NEW_USER)
    assert changed and store.latest_subscription(tid)["status"] == "pending"


@pytest.mark.asyncio
async def test_owner_requests_view_lists_pending_requests(env):
    from saas.plan_catalog import ensure_catalog_plans
    ensure_catalog_plans()
    tid, _ = register_pending(env, NEW_USER)
    plan = store.get_plan_by_name("1 Month")
    subscriptions.request_plan(tid, plan["id"], NEW_USER)

    ev = FakeCallbackEvent(b"own:requests", sender_id=env.owner_tg)
    await env.bot.trigger("CallbackQuery", ev)
    text, rows = ev.edits[-1]
    assert "Subscription Requests" in text
    assert "1 Month" in text and "$4.29" in text and str(tid) in text
    assert f"own:tenant:{tid}" in rows_to_data(rows)


@pytest.mark.asyncio
async def test_owner_assigns_a_specific_plan_and_extends(env):
    from saas.plan_catalog import ensure_catalog_plans
    ensure_catalog_plans()
    tid, _ = register_pending(env, NEW_USER)
    premium = store.create_plan("Premium", max_routes=25, price_note="$9/mo")
    ev = FakeCallbackEvent(f"own:tenant:{tid}".encode(), sender_id=env.owner_tg)
    await env.bot.trigger("CallbackQuery", ev)
    assert f"own:assign:{tid}:{premium['id']}" in rows_to_data(ev.edits[-1][1])

    ev = FakeCallbackEvent(f"own:assign:{tid}:{premium['id']}".encode(), sender_id=env.owner_tg)
    await env.bot.trigger("CallbackQuery", ev)
    sub = store.get_active_subscription(tid)
    assert sub["plan_id"] == premium["id"]
    assert authz.route_limit_for(tid) == 25
    # extend by another 30 days from now
    before = sub["current_period_end"]
    ev = FakeCallbackEvent(f"own:renew:{tid}:30".encode(), sender_id=env.owner_tg)
    await env.bot.trigger("CallbackQuery", ev)
    after = store.get_active_subscription(tid)["current_period_end"]
    assert after >= before


@pytest.mark.asyncio
async def test_owner_assign_honors_catalog_plan_durations(env):
    from saas.plan_catalog import ensure_catalog_plans, PLANS
    ensure_catalog_plans()
    tid, _ = register_pending(env, NEW_USER)
    for entry in PLANS:                                     # 1m → 30d … 12m → 360d
        plan = store.get_plan_by_name(entry["name"])
        ev = FakeCallbackEvent(f"own:assign:{tid}:{plan['id']}".encode(), sender_id=env.owner_tg)
        await env.bot.trigger("CallbackQuery", ev)
        sub = store.get_active_subscription(tid)
        days = (sub["current_period_end"] - sub["current_period_start"]) // 86400
        assert days == entry["months"] * 30
        assert authz.route_limit_for(tid) == entry["max_routes"]


@pytest.mark.asyncio
async def test_owner_starts_a_real_trial(env):
    tid, _ = register_pending(env, NEW_USER)
    ev = FakeCallbackEvent(f"own:trial:{tid}:7".encode(), sender_id=env.owner_tg)
    await env.bot.trigger("CallbackQuery", ev)
    sub = store.get_active_subscription(tid)
    assert sub and sub["status"] == "trial"
    env.auth.invalidate()
    ctx = await ctx_of(env, NEW_USER)
    assert ctx.subscription_ok


@pytest.mark.asyncio
async def test_owner_revocation_stops_forwarding(env):
    tid, _ = register_pending(env, NEW_USER)
    subscriptions.renew_subscription(tid, days=30, actor_user_id=env.owner_tg)
    env.auth.invalidate()
    ctx = await ctx_of(env, NEW_USER)
    assert (await routes_service.create_route(ctx, env.userbot, SRC, TGT,
                                              validate_channels=False)).created
    ev = FakeCallbackEvent(f"own:tcancel:{tid}".encode(), sender_id=env.owner_tg)
    await env.bot.trigger("CallbackQuery", ev)
    assert store.get_active_subscription(tid) is None
    assert db.get_route_row(SRC, TGT)["suspended"] == 1            # forwarding stopped
    assert db.get_route_row(SRC, TGT)["is_active"] == 1            # data preserved
    # …and the customer cannot lift it themselves
    env.auth.invalidate()
    ctx = await ctx_of(env, NEW_USER)
    assert routes_service.set_route_active(ctx, SRC, TGT, True) is False


# ─── 6. UI corrections: PLAN label, colours, no duplicate buttons ──────────

@pytest.mark.asyncio
async def test_subscription_screen_plan_button_label(env):
    """The subscription screen shows the compact USAGE | ◆ PLAN pair (two
    columns, no overflow) and no MY ROUTES."""
    ev = FakeCallbackEvent(b"sa:sub", sender_id=env.user_a)
    await env.bot.trigger("CallbackQuery", ev)
    rows = ev.edits[-1][1]
    data = rows_to_data(rows)
    assert "sa:usage" in data and "sa:plans" in data
    row1 = rows[0]
    assert len(row1) == 2                                  # two-column layout kept
    labels = [_btn_text(b) for b in row1]
    assert any(t and t.endswith("ᴘʟᴀɴ") for t in labels), labels    # ◆ PLAN fits
    assert not any(t and "sᴜʙsᴄʀɪᴘᴛɪᴏɴ ᴘʟᴀɴs" in t for t in labels)  # old long label gone
    assert "x10:routes:0" not in data


@pytest.mark.asyncio
async def test_button_colours_match_purpose(env, monkeypatch):
    """Coloured Telegram buttons, strict rules: RED = back / cancel / exit /
    destructive, GREEN = special / administrative / important actions,
    BLUE = ordinary navigation and information — consistently everywhere."""
    import config
    from saas.plan_catalog import ensure_catalog_plans
    ensure_catalog_plans()
    from core.typography import Button

    # classifier sanity: same purpose → same colour everywhere
    # RED: back / cancel / exit / destructive
    assert Button.infer_style("◄ Back to Route") == Button.DANGER
    assert Button.infer_style("◀ Back to Plans") == Button.DANGER
    assert Button.infer_style("◫ Back to Subscription") == Button.DANGER
    assert Button.infer_style("⊗ Cancel") == Button.DANGER
    assert Button.infer_style("■ Stop") == Button.DANGER
    assert Button.infer_style("↺ Reset Settings") == Button.DANGER
    assert Button.infer_style("⊘ Reject Request") == Button.DANGER
    assert Button.infer_style("✘ Yes, delete") == Button.DANGER
    assert Button.infer_style("⊘") == Button.DANGER            # bare delete button
    # GREEN: special / administrative / important actions
    assert Button.infer_style("✉ Contact Owner") == Button.SUCCESS
    assert Button.infer_style("♛ Owner Console") == Button.SUCCESS
    assert Button.infer_style("✉ Contact Developer") == Button.SUCCESS
    assert Button.infer_style("▸ Approve — 1 Month") == Button.SUCCESS
    assert Button.infer_style("⊕ Add Route") == Button.SUCCESS
    assert Button.infer_style("⊕ Join Channel") == Button.SUCCESS
    assert Button.infer_style("❐ Duplicate") == Button.SUCCESS
    # BLUE: ordinary navigation / information
    assert Button.infer_style("◄ Main Menu") == Button.PRIMARY
    assert Button.infer_style("◄ Console") == Button.PRIMARY      # destination nav
    assert Button.infer_style("◄ Previous") == Button.PRIMARY     # pagination
    assert Button.infer_style("▮▮ Pause") == Button.PRIMARY       # reversible toggle
    assert Button.infer_style("↻ Refresh") == Button.PRIMARY

    # main menu: contact pair + Add Route + Join Channel green, nav blue
    monkeypatch.setattr(config, "OWNER_ID", env.owner_tg)
    monkeypatch.setattr(config, "OWNER_USERNAME", "")
    from assistant import menu
    menu.register(env.bot)
    ev = FakeBotMessage("/start", env.user_a)
    await env.bot.trigger("NewMessage", ev)
    rows = ev.responses[0][1]

    def _style_of(word):
        return [_btn_style(b) for row in rows for b in row
                if _btn_text(b) and word in _btn_text(b)]
    assert _style_of("ᴄᴏɴᴛᴀᴄᴛ ᴏᴡɴᴇʀ") == ["success"]
    assert _style_of("ᴏᴡɴᴇʀ ᴄᴏɴsᴏʟᴇ") == ["success"]
    assert _style_of("ᴀᴅᴅ ʀᴏᴜᴛᴇ") == ["success"]
    assert _style_of("ᴊᴏɪɴ ᴄʜᴀɴɴᴇʟ") == ["success"]
    assert _style_of("ᴍʏ ʀᴏᴜᴛᴇs") == ["primary"]
    assert _style_of("ᴍʏ ᴄʜᴀɴɴᴇʟs") == ["primary"]
    assert _style_of("ᴜsᴀɢᴇ") == ["primary"]
    assert _style_of("ʜᴇʟᴘ") == ["primary"]
    assert _style_of("sᴜʙsᴄʀɪᴘᴛɪᴏɴ") == ["primary"]

    # subscription screen: USAGE / PLAN / Main Menu blue, Contact green
    ev = FakeCallbackEvent(b"sa:sub", sender_id=env.user_a)
    await env.bot.trigger("CallbackQuery", ev)
    rows = ev.edits[-1][1]
    usage = [b for row in rows for b in row if _btn_text(b) and "ᴜsᴀɢᴇ" in _btn_text(b)]
    plan = [b for row in rows for b in row if _btn_text(b) and _btn_text(b).endswith("ᴘʟᴀɴ")]
    main = [b for row in rows for b in row if _btn_text(b) and "ᴍᴀɪɴ ᴍᴇɴᴜ" in _btn_text(b)]
    assert usage and _btn_style(usage[0]) == "primary"
    assert plan and _btn_style(plan[0]) == "primary"
    assert main and _btn_style(main[0]) == "primary"

    # plans screen: six plan buttons green (request plan), back red
    ev = FakeCallbackEvent(b"sa:plans", sender_id=env.user_a)
    await env.bot.trigger("CallbackQuery", ev)
    rows = ev.edits[-1][1]
    plan_btns = [b for row in rows for b in row
                 if _btn_text(b) and "$" in _btn_text(b)]
    assert len(plan_btns) == 6 and all(_btn_style(b) == "success" for b in plan_btns)
    back = [b for row in rows for b in row if _btn_text(b) and "ʙᴀᴄᴋ ᴛᴏ" in _btn_text(b)]
    assert back and _btn_style(back[0]) == "danger"

    # owner console tenant view: Approve green, Reject red, Assign green
    tid, _ = register_pending(env, NEW_USER)
    store_plan = store.get_plan_by_name("1 Month")
    subscriptions.request_plan(tid, store_plan["id"], NEW_USER)
    ev = FakeCallbackEvent(f"own:tenant:{tid}".encode(), sender_id=env.owner_tg)
    await env.bot.trigger("CallbackQuery", ev)
    rows = ev.edits[-1][1]
    approve = [b for row in rows for b in row if _btn_text(b) and "ᴀᴘᴘʀᴏᴠᴇ" in _btn_text(b)]
    reject = [b for row in rows for b in row if _btn_text(b) and "ʀᴇᴊᴇᴄᴛ" in _btn_text(b)]
    assign = [b for row in rows for b in row if _btn_text(b) and _btn_text(b).startswith("◈")
              and "ᴍᴏɴᴛʜ" in _btn_text(b)]
    assert approve and _btn_style(approve[0]) == "success"
    assert reject and _btn_style(reject[0]) == "danger"
    assert assign and all(_btn_style(b) == "success" for b in assign)

    # route hub: Delete Route + Reset red, Duplicate green, toggles blue
    assert db.add_forward_rule(SRC, TGT, tenant_id=tid)
    env.auth.invalidate()
    ev = FakeCallbackEvent(f"x10:rt:{SRC}:{TGT}".encode(), sender_id=NEW_USER)
    await env.bot.trigger("CallbackQuery", ev)
    rows = ev.edits[-1][1]
    delete = [b for row in rows for b in row if _btn_text(b) and "ᴅᴇʟᴇᴛᴇ ʀᴏᴜᴛᴇ" in _btn_text(b)]
    reset = [b for row in rows for b in row if _btn_text(b) and "ʀᴇsᴇᴛ" in _btn_text(b)]
    dup = [b for row in rows for b in row if _btn_text(b) and "ᴅᴜᴘʟɪᴄᴀᴛᴇ" in _btn_text(b)]
    routes_back = [b for row in rows for b in row if _btn_text(b) and "ʀᴏᴜᴛᴇs" in _btn_text(b)]
    assert delete and _btn_style(delete[0]) == "danger"
    assert reset and _btn_style(reset[0]) == "danger"
    assert dup and _btn_style(dup[0]) == "success"
    assert routes_back and all(_btn_style(b) == "primary" for b in routes_back)


@pytest.mark.asyncio
async def test_no_duplicate_contact_buttons_in_main_menu(env, monkeypatch):
    """The /start keyboard carries the contact pair exactly ONCE (top row);
    the bottom of the keyboard has no extra Contact/Owner buttons."""
    import config
    from assistant import menu
    monkeypatch.setattr(config, "OWNER_ID", env.owner_tg)
    monkeypatch.setattr(config, "OWNER_USERNAME", "")
    register_pending(env, NEW_USER)
    menu.register(env.bot)
    ev = FakeBotMessage("/start", NEW_USER)
    await env.bot.trigger("NewMessage", ev)
    text, rows = ev.responses[0]
    labels = [(_btn_text(b) or "") for row in rows for b in row]
    assert sum("ᴄᴏɴᴛᴀᴄᴛ ᴏᴡɴᴇʀ" in t for t in labels) == 1
    assert sum("ᴏᴡɴᴇʀ ᴄᴏɴsᴏʟᴇ" in t for t in labels) == 1
    # the last row is a normal menu row, not a contact duplicate
    last = [_btn_text(b) for b in rows[-1]]
    assert not any("ᴄᴏɴᴛᴀᴄᴛ" in t or "ᴄᴏɴsᴏʟᴇ" in t for t in last), last
    # all original menu buttons still present and functional
    data = rows_to_data(rows)
    for cb in ("x10:routes:0", "x10:rtadd", "sa:join", "sa:sub",
               "sa:channels", "sa:usage", "sa:help", "menu:status"):
        assert cb in data, cb
