"""
tests/test_saas_subscriptions.py
────────────────────────────────
Subscription isolation and recovery (specification §12):

  * expiring customer A pauses ONLY A's routes (engine-level check: B's
    forwarding continues through the real dispatch pipeline);
  * A's records remain preserved (routes, settings, mappings);
  * A can recover after renewal — user-paused routes stay paused;
  * the shared Telegram account stays connected throughout;
  * account suspension / cancellation behave the same way.

Plus the simultaneous-forwarding matrix and the failure circuit breaker.
"""
import asyncio

import pytest

from database import database as db, extensions as ext
from modules import forwarder, route_config, stats
from saas import store, subscriptions
from tests.fakes import FakeClient, FakeMessage
from tests.fake_events import FakeCallbackEvent

SA, TA = -100111, -100222
SB, TB = -100333, -100444


@pytest.fixture
def engine(saas, monkeypatch):
    """Both tenants forward through the real engine on a fake shared account."""
    import core.client
    fake = FakeClient()
    monkeypatch.setattr(core.client, "client", fake)

    assert db.add_forward_rule(SA, TA, tenant_id=saas.tenant_a)
    assert db.add_forward_rule(SB, TB, tenant_id=saas.tenant_b)
    db.init_media_filters(SA, TA)
    db.init_media_filters(SB, TB)
    # each tenant configures its own route differently
    db.set_header_footer(SA, TA, "A-HDR", None)
    db.add_replacement(SA, TA, "alpha", "ALPHA", tenant_id=saas.tenant_a)
    ext.set_route_settings(SB, TB, {"delay": 0, "style": {"bold": True}})
    db.add_replacement(SB, TB, "beta", "BETA", tenant_id=saas.tenant_b)
    route_config.invalidate_route()
    forwarder.register(fake)
    saas.fake = fake
    return saas


async def _send(client, chat_id, text):
    msg = FakeMessage(chat_id, text)
    await client.trigger_new(msg)
    # zero-delay routes send inline; give album timers/queued sends a beat
    for _ in range(4):
        await asyncio.sleep(0.01)
    return msg


# ─── simultaneous forwarding with per-tenant settings ───────────────────────

@pytest.mark.asyncio
async def test_both_tenants_forward_simultaneously_with_own_settings(engine):
    saas = engine
    await _send(saas.fake, SA, "hello alpha world")
    # A's target received the message with A's header and replacement…
    a_sends = saas.fake.sent_to(TA)
    assert a_sends and a_sends[0]["type"] == "message"
    assert "A-HDR" in a_sends[0]["text"] and "ALPHA" in a_sends[0]["text"]
    # …and B's target was not involved
    assert saas.fake.sent_to(TB) == []

    await _send(saas.fake, SB, "hello beta world")
    b_sends = saas.fake.sent_to(TB)
    assert b_sends and "BETA" in b_sends[0]["text"]
    # B's message must NOT carry A's header
    assert "A-HDR" not in b_sends[0]["text"]
    assert saas.fake.sent_to(TA) == [] or \
        all("A-HDR" in s["text"] for s in saas.fake.sent_to(TA))


@pytest.mark.asyncio
async def test_one_tenants_failure_does_not_stop_the_other(engine):
    saas = engine
    saas.fake.fail_targets = {TA}                      # A's target rejects writes
    await _send(saas.fake, SA, "a message")            # A's copy fails…
    await _send(saas.fake, SB, "b message")            # …B still forwards
    assert saas.fake.sent_to(TB) and saas.fake.sent_to(TB)[0]["type"] == "message"
    assert saas.fake.sent_to(TA) == []


@pytest.mark.asyncio
async def test_shared_source_fans_out_to_both_tenants(engine):
    """Two customers routing from the SAME source channel: both targets get a
    copy, each with its own tenant's transformations."""
    saas = engine
    assert db.add_forward_rule(SA, TB, tenant_id=saas.tenant_b)
    db.init_media_filters(SA, TB)
    db.add_replacement(SA, TB, "alpha", "B-ALPHA", tenant_id=saas.tenant_b)
    route_config.invalidate_route()

    await _send(saas.fake, SA, "shared alpha msg")
    a_sends, b_sends = saas.fake.sent_to(TA), saas.fake.sent_to(TB)
    assert a_sends and "ALPHA" in a_sends[0]["text"]
    assert b_sends and "B-ALPHA" in b_sends[0]["text"] and "A-HDR" not in b_sends[0]["text"]


# ─── subscription expiry isolation ──────────────────────────────────────────

def _expire_tenant(saas, tenant_id):
    sub = store.get_active_subscription(tenant_id)
    assert sub, "tenant must have an active subscription"
    store.update_subscription(sub["id"], current_period_end=1000)   # long past
    from saas import auth as _auth
    _auth.invalidate()
    return subscriptions.expire_due_subscriptions()


@pytest.mark.asyncio
async def test_expiry_pauses_only_a_and_preserves_data(engine):
    saas = engine
    await _send(saas.fake, SA, "before expiry")                    # baseline
    assert saas.fake.sent_to(TA)

    changed = _expire_tenant(saas, saas.tenant_a)
    assert changed, "one subscription should have expired"
    assert all(t == saas.tenant_a for t, _s in changed)

    # engine-level: A's route no longer forwards, B's does
    n_a = len(saas.fake.sent_to(TA))
    n_b = len(saas.fake.sent_to(TB))
    await _send(saas.fake, SA, "after expiry")
    await _send(saas.fake, SB, "after expiry")
    assert len(saas.fake.sent_to(TA)) == n_a, "A's routes must be paused"
    assert len(saas.fake.sent_to(TB)) == n_b + 1, "B must keep forwarding"

    # A's records are preserved (routes, settings, mappings, ownership)
    row = db.get_route_row(SA, TA)
    assert row and row["tenant_id"] == saas.tenant_a
    assert row["is_active"] == 1                    # user's own choice untouched
    assert row["suspended"] == 1 and row["suspend_reason"] == "subscription"
    h, f, _, _ = db.get_header_footer(SA, TA)
    assert h == "A-HDR"
    assert db.get_replacements(SA, TA, saas.tenant_a)
    assert store.get_tenant(saas.tenant_a)["status"] == "active"   # account intact

    # the shared account (the fake client) is still 'connected'
    assert saas.fake.is_connected()


@pytest.mark.asyncio
async def test_recovery_after_renewal_restores_only_subscription_suspensions(engine):
    saas = engine
    # A expires; A also has a route the user paused personally
    assert db.add_forward_rule(SA2 := -100555, TA, tenant_id=saas.tenant_a)
    db.init_media_filters(SA2, TA)
    ext.set_route_active(SA2, TA, False, tenant_id=saas.tenant_a)   # user-paused
    _expire_tenant(saas, saas.tenant_a)

    subscriptions.renew_subscription(saas.tenant_a, days=30, actor_user_id=saas.owner_tg)

    row_main = db.get_route_row(SA, TA)
    assert row_main["suspended"] == 0, "subscription suspension must clear"
    assert row_main["is_active"] == 1
    row_paused = db.get_route_row(SA2, TA)
    assert row_paused["is_active"] == 0, "user-paused route stays paused after renewal"
    assert row_paused["suspended"] == 0

    # engine resumes A's forwarding
    route_config.invalidate_route()
    await _send(saas.fake, SA, "after renewal")
    texts = [s["text"] for s in saas.fake.sent_to(TA)]
    assert any("after renewal" in t for t in texts)


@pytest.mark.asyncio
async def test_account_suspension_and_cancelled_subscription(engine):
    saas = engine
    subscriptions.set_tenant_status(saas.tenant_a, "suspended", actor_user_id=saas.owner_tg)
    assert db.get_route_row(SA, TA)["suspend_reason"] == "account"
    # activation restores only 'account' suspensions
    subscriptions.set_tenant_status(saas.tenant_a, "active", actor_user_id=saas.owner_tg)
    assert db.get_route_row(SA, TA)["suspended"] == 0

    subscriptions.cancel_subscription(saas.tenant_a, actor_user_id=saas.owner_tg)
    assert db.get_route_row(SA, TA)["suspended"] == 1
    assert db.get_route_row(SB, TB)["suspended"] == 0


@pytest.mark.asyncio
async def test_expired_customer_cannot_resume_routes(engine):
    from saas import routes_service
    _expire_tenant(engine, engine.tenant_a)

    class E:
        sender_id = engine.user_a
    from saas import auth as _auth
    ctx_a = await _auth.resolve(E())
    assert not ctx_a.subscription_ok
    # the service layer refuses to resume while the subscription is inactive
    assert routes_service.set_route_active(ctx_a, SA, TA, True) is False
    # the dashboard resume button answers with a renewal hint (guarded in
    # h_resume before any state change)
    import assistant.x10_dashboard as dash
    from tests.fakes import FakeClient as FC
    bot = FC()
    dash.register(bot)
    handler = bot.handlers["CallbackQuery"][0]
    ev = FakeCallbackEvent(f"x10:rtresume:{SA}:{TA}".encode(), sender_id=engine.user_a)
    await handler(ev)
    assert ev.answers and "Subscription" in (ev.answers[-1][0] or "")
    assert db.get_route_row(SA, TA)["is_active"] == 1     # untouched


# ─── failure circuit breaker (permission-loss detection) ────────────────────

@pytest.mark.asyncio
async def test_consecutive_failures_suspend_only_the_affected_route(engine, monkeypatch):
    saas = engine
    monkeypatch.setattr("config.SAAS_ROUTE_FAILURE_THRESHOLD", 3)
    saas.fake.fail_targets = {TA}
    for i in range(3):                                # 3 consecutive failures
        await _send(saas.fake, SA, f"fail {i}")
    row = db.get_route_row(SA, TA)
    assert row["suspended"] == 1 and row["suspend_reason"] == "failures"
    # B's route untouched
    assert db.get_route_row(SB, TB)["suspended"] == 0
    await _send(saas.fake, SB, "still fine")
    assert len(saas.fake.sent_to(TB)) >= 1
    # the suspension was audited on the owning tenant
    logs = store.get_audit_logs(saas.tenant_a)
    assert any(l["action"] == "route.suspended.failures" for l in logs)
    # and recovery works: permission restored → resume
    saas.fake.fail_targets = set()
    from saas import routes_service
    from saas import auth as _auth

    class E:
        sender_id = saas.user_a
    ctx_a = await _auth.resolve(E())
    assert routes_service.set_route_active(ctx_a, SA, TA, True) is True
    assert db.get_route_row(SA, TA)["suspended"] == 0
    await _send(saas.fake, SA, "recovered")
    assert any("recovered" in s["text"] for s in saas.fake.sent_to(TA))
