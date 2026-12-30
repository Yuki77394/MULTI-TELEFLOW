"""
tests/test_subscription_approval.py
────────────────────────────────────
The subscription workflow (specification §5 of the fix request):

  * registering grants NOTHING — no active, trial or paid subscription;
  * the Subscription screen shows the real state (Free / Pending / Not
    Subscribed, expiry only when applicable) and a Contact Owner button;
  * forwarding is impossible until the owner approves / assigns / extends;
  * only the owner console can do that (customers cannot self-approve);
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


# ─── 1. registration grants nothing ────────────────────────────────────────

@pytest.mark.asyncio
async def test_new_user_has_no_entitlement(saas):
    tid, sub = register_pending(saas, NEW_USER)
    assert sub["status"] == store.SUB_PENDING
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
async def test_subscription_screen_before_approval(env):
    tid, _ = register_pending(env, NEW_USER)
    ev = FakeCallbackEvent(b"sa:sub", sender_id=NEW_USER)
    await env.bot.trigger("CallbackQuery", ev)
    text, rows = ev.edits[-1]
    assert "Current Plan:** Free" in text
    assert "Subscription Status:** ◔ Pending" in text
    assert "Expiry Date:" not in text                 # not applicable
    assert "not enabled" in text and "Available Plans" in text
    assert "sa:contact" in rows_to_data(rows)         # Contact Owner button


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
async def test_subscription_screen_expired_and_not_subscribed_states(env):
    tid, _ = register_pending(env, NEW_USER)
    subscriptions.renew_subscription(tid, days=30, actor_user_id=env.owner_tg)
    sub = store.get_active_subscription(tid)
    store.update_subscription(sub["id"], current_period_end=int(time.time()) - 10)
    subscriptions.expire_due_subscriptions()
    env.auth.invalidate()
    ev = FakeCallbackEvent(b"sa:sub", sender_id=NEW_USER)
    await env.bot.trigger("CallbackQuery", ev)
    text = ev.edits[-1][0]
    assert "Current Plan:** Free" in text and "Subscription Status:** ▲ Expired" in text
    assert "Expiry Date:" not in text


# ─── 3. Contact Owner ──────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_contact_owner_is_a_telegram_link_when_username_configured(env, monkeypatch):
    import config
    monkeypatch.setattr(config, "OWNER_USERNAME", "@the_real_owner")
    register_pending(env, NEW_USER)
    ev = FakeCallbackEvent(b"sa:sub", sender_id=NEW_USER)
    await env.bot.trigger("CallbackQuery", ev)
    rows = ev.edits[-1][1]
    url_buttons = [b for row in rows for b in row
                   if getattr(b, "url", None) or getattr(getattr(b, "type", None), "url", None)]
    assert url_buttons and _url(url_buttons[0]) == "https://t.me/the_real_owner"
    assert "sa:contact" not in rows_to_data(rows)


@pytest.mark.asyncio
async def test_contact_owner_username_resolved_from_owner_id(env, monkeypatch):
    """No OWNER_USERNAME: the shared account looks up the owner's username."""
    import config, core.client, types
    monkeypatch.setattr(config, "OWNER_USERNAME", "")
    monkeypatch.setattr(config, "OWNER_ID", env.owner_tg)
    monkeypatch.setattr(core.client, "client", type("U", (), {
        "get_entity": lambda self, x: _async(type("E", (), {"username": "resolved_owner"})())})())
    register_pending(env, NEW_USER)
    ev = FakeCallbackEvent(b"sa:sub", sender_id=NEW_USER)
    await env.bot.trigger("CallbackQuery", ev)
    rows = ev.edits[-1][1]
    url_buttons = [b for row in rows for b in row
                   if getattr(b, "url", None) or getattr(getattr(b, "type", None), "url", None)]
    assert url_buttons and _url(url_buttons[0]) == "https://t.me/resolved_owner"
    assert store.get_meta("owner_username") == "resolved_owner"


@pytest.mark.asyncio
async def test_contact_owner_relays_request_when_no_username(env, monkeypatch):
    import config
    monkeypatch.setattr(config, "OWNER_USERNAME", "")
    monkeypatch.setattr(config, "OWNER_ID", env.owner_tg)
    tid, _ = register_pending(env, NEW_USER)
    ev = FakeCallbackEvent(b"sa:contact", sender_id=NEW_USER)
    await env.bot.trigger("CallbackQuery", ev)
    # the owner received the request through the Assistant Bot
    sent = env.bot.sent_to(env.owner_tg)
    assert sent and "Subscription request" in sent[0]["text"] and str(NEW_USER) in sent[0]["text"]
    assert any("sent to the owner" in (a[0] or "") for a in ev.answers)
    assert any(l["action"] == "subscription.requested" for l in store.get_audit_logs(tid))


def _url(button):
    return getattr(button, "url", None) or getattr(getattr(button, "type", None), "url", None)


async def _async(v):
    return v


# ─── 4. only the owner can approve / assign / extend / revoke ──────────────

@pytest.mark.asyncio
async def test_customer_cannot_approve_themselves(env):
    tid, _ = register_pending(env, NEW_USER)
    for data in (f"own:renew:{tid}:30", f"own:assign:{tid}:1", f"own:trial:{tid}:7"):
        ev = FakeCallbackEvent(data.encode(), sender_id=NEW_USER)
        await env.bot.trigger("CallbackQuery", ev)
        assert ev.answers and "Owner only" in ev.answers[-1][0] and ev.answers[-1][1]
        assert not ev.edits
    assert store.get_active_subscription(tid) is None


@pytest.mark.asyncio
async def test_owner_approves_from_console_then_customer_can_create_routes(env):
    tid, _ = register_pending(env, NEW_USER)
    # owner console shows an Approve button for a customer without entitlement
    ev = FakeCallbackEvent(f"own:tenant:{tid}".encode(), sender_id=env.owner_tg)
    await env.bot.trigger("CallbackQuery", ev)
    text, rows = ev.edits[-1]
    assert "Pending" in text and f"own:renew:{tid}:30" in rows_to_data(rows)

    ev = FakeCallbackEvent(f"own:renew:{tid}:30".encode(), sender_id=env.owner_tg)
    await env.bot.trigger("CallbackQuery", ev)
    sub = store.get_active_subscription(tid)
    assert sub and sub["status"] == "active"
    assert any("activated" in (a[0] or "").lower() for a in ev.answers)
    # the customer was notified and can now add a route
    assert env.bot.sent_to(NEW_USER) and "activated" in env.bot.sent_to(NEW_USER)[0]["text"]
    env.auth.invalidate()
    ctx = await ctx_of(env, NEW_USER)
    assert ctx.subscription_ok
    res = await routes_service.create_route(ctx, env.userbot, SRC, TGT, validate_channels=False)
    assert res.created and db.get_route_owner(SRC, TGT) == tid
    # approval was audited
    assert any(l["action"] == "subscription.renewed" for l in store.get_audit_logs(tid))


@pytest.mark.asyncio
async def test_owner_assigns_a_specific_plan_and_extends(env):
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
