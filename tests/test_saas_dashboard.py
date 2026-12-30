"""
tests/test_saas_dashboard.py
───────────────────────────
SaaS dashboard behaviour: role-aware menus, customer subscription/usage/help
screens, owner console access control, the tenant-scoped route-add wizard
(with channel validation) and Telegram connection recovery.
"""
import asyncio

import pytest

import assistant.menu as menu
import assistant.saas_dashboard as sa_dash
import assistant.owner_dashboard as own
import assistant.x10_dashboard as dash
import assistant.x10_conversation as wiz
from database import database as db, extensions as ext
from modules import route_config, forwarder
from saas import auth, store
from tests.fakes import FakeClient, FakeMessage
from tests.fake_events import FakeCallbackEvent, rows_to_data

SRC, TGT = -100111, -100222


class FakeBotMessage:
    """NewMessage-ish event for the Assistant Bot."""
    def __init__(self, text, sender_id, client=None):
        self.text = text
        self.message = FakeMessage(0, text)
        self.sender_id = sender_id
        self.chat_id = 555
        self.out = False
        self.client = client
        self.responses = []

    async def respond(self, text=None, *, buttons=None, **kw):  # keyword-only like Telethon
        self.responses.append((text, buttons))
        m = type("Msg", (), {"id": 1})()
        m.edit = lambda *a, **k: _noop()
        return m

    async def get_sender(self):
        return None


async def _noop(*a, **k):
    return None


@pytest.fixture
def bot(saas, monkeypatch):
    import core.client
    fake_userbot = FakeClient()
    monkeypatch.setattr(core.client, "client", fake_userbot)
    b = FakeClient()
    dash.register(b)
    wiz.register(b)
    sa_dash.register(b)
    own.register(b)
    saas.bot = b
    saas.userbot = fake_userbot
    return saas


@pytest.fixture
def menu_bot(bot):
    """bot + the /start menu handler (FakeClient applies no patterns, so the
    menu is registered separately from the wizard's NewMessage handler)."""
    menu.register(bot.bot)
    return bot


# ─── /start and the role-aware menu ────────────────────────────────────────

@pytest.mark.asyncio
async def test_start_shows_tenant_workspace_for_customer(menu_bot):
    bot = menu_bot
    ev = FakeBotMessage("/start", bot.user_a)
    await bot.bot.trigger("NewMessage", ev)
    assert len(ev.responses) == 1
    text, rows = ev.responses[0]
    assert "Your Workspace" in text
    data = rows_to_data(rows)
    assert "x10:routes:0" in data and "sa:sub" in data and "sa:help" in data
    assert "own:menu" not in data            # customers never see the console


@pytest.mark.asyncio
async def test_start_shows_owner_console_for_platform_owner(menu_bot):
    bot = menu_bot
    ev = FakeBotMessage("/start", bot.owner_tg)
    await bot.bot.trigger("NewMessage", ev)
    text, rows = ev.responses[0]
    assert "Your Workspace" in text
    assert "own:menu" in rows_to_data(rows)


# ─── customer screens ──────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_subscription_screen(bot):
    assert db.add_forward_rule(SRC, TGT, tenant_id=bot.tenant_a)
    bot.auth.invalidate(bot.user_a)
    ev = FakeCallbackEvent(b"sa:sub", sender_id=bot.user_a)
    await bot.bot.trigger("CallbackQuery", ev)
    assert ev.edits
    text, rows = ev.edits[-1]
    assert "Current Plan:** Starter" in text                 # the approved plan
    assert "Subscription Status:** ● Active" in text
    assert "Expiry Date:" in text                            # applicable for an active plan
    data = rows_to_data(rows)
    assert "sa:usage" in data and "sa:plans" in data
    # ◆ Subscription Plans replaced MY ROUTES on this screen
    assert "x10:routes:0" not in data
    # Contact Owner: a relay button when the owner has no resolvable deep link
    assert "sa:contact" in data
    assert "sa:sub" not in data


@pytest.mark.asyncio
async def test_usage_screen_is_tenant_scoped(bot):
    assert db.add_forward_rule(SRC, TGT, tenant_id=bot.tenant_a)
    assert db.add_forward_rule(-100333, -100444, tenant_id=bot.tenant_b)
    ext.bump_route_stats(SRC, TGT, sent=5)
    ext.bump_route_stats(-100333, -100444, sent=50)     # B's traffic
    ev = FakeCallbackEvent(b"sa:usage:7", sender_id=bot.user_a)
    await bot.bot.trigger("CallbackQuery", ev)
    text = ev.edits[-1][0]
    assert "Sent: **5**" in text
    assert "50" not in text.split("Success")[0].replace("50", "50") or "**50**" not in text


@pytest.mark.asyncio
async def test_help_screen(bot):
    ev = FakeCallbackEvent(b"sa:help", sender_id=bot.user_a)
    await bot.bot.trigger("CallbackQuery", ev)
    text = ev.edits[-1][0]
    assert "Onboarding" in text and "Post Messages" in text


# ─── owner console access control ──────────────────────────────────────────

@pytest.mark.asyncio
async def test_customer_cannot_open_owner_console(bot):
    ev = FakeCallbackEvent(b"own:menu", sender_id=bot.user_a)
    await bot.bot.trigger("CallbackQuery", ev)
    assert ev.answers and ev.answers[-1][1] is True      # alert
    assert "Owner only" in ev.answers[-1][0]
    assert not ev.edits


@pytest.mark.asyncio
async def test_owner_console_renders_for_owner(bot):
    db.add_forward_rule(SRC, TGT, tenant_id=bot.tenant_a)
    ev = FakeCallbackEvent(b"own:menu", sender_id=bot.owner_tg)
    await bot.bot.trigger("CallbackQuery", ev)
    text = ev.edits[-1][0]
    assert "Owner Console" in text and "Tenants:" in text and "Routes:" in text

    ev = FakeCallbackEvent(b"own:tenants", sender_id=bot.owner_tg)
    await bot.bot.trigger("CallbackQuery", ev)
    assert "Customers" in ev.edits[-1][0]

    ev = FakeCallbackEvent(f"own:tenant:{bot.tenant_b}".encode(), sender_id=bot.owner_tg)
    await bot.bot.trigger("CallbackQuery", ev)
    text, rows = ev.edits[-1]
    assert f"#{bot.tenant_b}" in text and "Subscription" in text
    data = rows_to_data(rows)
    assert f"own:renew:{bot.tenant_b}:30" in data and f"own:tsusp:{bot.tenant_b}" in data

    ev = FakeCallbackEvent(b"own:routes", sender_id=bot.owner_tg)
    await bot.bot.trigger("CallbackQuery", ev)
    assert "All Routes" in ev.edits[-1][0] and str(SRC) in ev.edits[-1][0]


@pytest.mark.asyncio
async def test_owner_renew_restores_customer_routes(bot, monkeypatch):
    from saas import subscriptions
    db.add_forward_rule(SRC, TGT, tenant_id=bot.tenant_a)
    sub = store.get_active_subscription(bot.tenant_a)
    store.update_subscription(sub["id"], current_period_end=1000)
    subscriptions.expire_due_subscriptions()
    assert db.get_route_row(SRC, TGT)["suspended"] == 1

    ev = FakeCallbackEvent(f"own:renew:{bot.tenant_a}:30".encode(), sender_id=bot.owner_tg)
    await bot.bot.trigger("CallbackQuery", ev)
    assert db.get_route_row(SRC, TGT)["suspended"] == 0
    assert store.get_active_subscription(bot.tenant_a)["status"] == "active"
    # the renewal was audited
    assert any(l["action"] == "subscription.renewed"
               for l in store.get_audit_logs(bot.tenant_a))


# ─── route-add wizard with channel validation ──────────────────────────────

class _NoAccessClient(FakeClient):
    """Shared account that cannot even resolve the target channel."""
    async def get_entity(self, x):
        if x == TGT:
            raise ValueError("Could not find the input entity")
        return await super().get_entity(x)


@pytest.mark.asyncio
async def test_route_add_wizard_validates_channels(bot, monkeypatch):
    async def fixed_resolve(client, text):
        return int(text)
    monkeypatch.setattr(wiz, "resolve_chat", fixed_resolve)

    # step 1: source
    ev = FakeCallbackEvent(b"x10:rtadd", sender_id=bot.user_a)
    await bot.bot.trigger("CallbackQuery", ev)
    assert ev.edits and "Step 1/2" in ev.edits[-1][0]

    msg = FakeBotMessage(str(SRC), bot.user_a)
    await bot.bot.trigger("NewMessage", msg)
    assert msg.responses and "Target" in msg.responses[-1][0]
    assert f"`{SRC}`" in msg.responses[-1][0]

    # step 2: target the shared account has no access to → refused
    bot.userbot = _NoAccessClient()
    import core.client
    core.client.client = bot.userbot
    msg2 = FakeBotMessage(str(TGT), bot.user_a)
    await bot.bot.trigger("NewMessage", msg2)
    text = msg2.responses[-1][0]
    assert "not created" in text.lower()
    assert db.get_route_owner(SRC, TGT) is None


@pytest.mark.asyncio
async def test_route_add_wizard_creates_validated_route(bot, monkeypatch):
    async def fixed_resolve(client, text):
        return int(text)
    monkeypatch.setattr(wiz, "resolve_chat", fixed_resolve)

    ev = FakeCallbackEvent(b"x10:rtadd", sender_id=bot.user_a)
    await bot.bot.trigger("CallbackQuery", ev)
    msg = FakeBotMessage(str(SRC), bot.user_a)
    await bot.bot.trigger("NewMessage", msg)
    msg2 = FakeBotMessage(str(TGT), bot.user_a)
    await bot.bot.trigger("NewMessage", msg2)
    text = msg2.responses[-1][0]
    assert "Route created" in text
    assert db.get_route_owner(SRC, TGT) == bot.tenant_a
    # onboarding advanced to done
    assert store.get_onboarding(bot.tenant_a)["step"] == "done"


# ─── Telegram connection recovery ──────────────────────────────────────────

@pytest.mark.asyncio
async def test_connection_recovery_no_duplicates(saas, monkeypatch):
    """Shared account disconnects and reconnects: route data intact, no
    duplicate forwarding after recovery (loop-guard + duplicate suppression)."""
    import core.client
    fake = FakeClient()
    monkeypatch.setattr(core.client, "client", fake)
    db.add_forward_rule(SRC, TGT, tenant_id=saas.tenant_a)
    db.init_media_filters(SRC, TGT)
    route_config.invalidate_route()
    forwarder.register(fake)

    msg = FakeMessage(SRC, "one")
    await fake.trigger_new(msg)
    await asyncio.sleep(0.02)
    assert len(fake.sent_to(TGT)) == 1

    # 'disconnect' — the same event redelivered after reconnection must not
    # produce a second copy (duplicate-event suppression)
    await fake.trigger_new(msg)
    await asyncio.sleep(0.02)
    assert len(fake.sent_to(TGT)) == 1

    # a genuinely new message after recovery flows normally
    msg2 = FakeMessage(SRC, "two")
    await fake.trigger_new(msg2)
    await asyncio.sleep(0.02)
    assert len(fake.sent_to(TGT)) == 2
    texts = [s["text"] for s in fake.sent_to(TGT)]
    assert texts == ["one", "two"]


# ─── unauthenticated users ─────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_unregistered_user_gets_no_dashboard(saas, monkeypatch):
    monkeypatch.setattr("config.SAAS_AUTO_REGISTER", False)
    import core.client
    monkeypatch.setattr(core.client, "client", FakeClient())
    b = FakeClient()
    menu.register(b)
    saas.auth.invalidate()
    ev = FakeBotMessage("/start", 98765)
    await b.trigger("NewMessage", ev)
    assert ev.responses and "not registered" in ev.responses[0][0]
    assert not any("Workspace" in (t or "") for t, _ in ev.responses)
