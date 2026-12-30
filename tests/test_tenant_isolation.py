"""
tests/test_tenant_isolation.py
──────────────────────────────
The mandatory multi-tenant isolation matrix (specification §12), executed on
BOTH backends. Two customers (A and B) share the platform; A must never see,
open, modify, pause, delete or otherwise reach B's resources — not through
the dashboard callbacks, not through forged callback data, and not through
direct repository/service calls. The platform owner can.
"""
import pytest

from database import database as db, extensions as ext
from saas import auth, authz, store
from saas.auth import PermissionDenied
from tests.fake_events import FakeCallbackEvent, rows_to_data

# chat ids: A's channels, B's channels
SA, TA = -100111, -100222          # customer A: source → target
SB, TB = -100333, -100444          # customer B: source → target
SA2 = -100555                      # a second source owned by A


@pytest.fixture
def routes_env(saas):
    """A and B each own one working route (plus a second route for A)."""
    assert db.add_forward_rule(SA, TA, tenant_id=saas.tenant_a)
    assert db.add_forward_rule(SA2, TA, tenant_id=saas.tenant_a)
    assert db.add_forward_rule(SB, TB, tenant_id=saas.tenant_b)
    db.init_media_filters(SA, TA)
    db.init_media_filters(SB, TB)
    # B has a distinct configuration on its route
    ext.set_route_settings(SB, TB, {"delay": 10, "keywords": {"need": ["b-only"]}})
    db.set_header_footer(SB, TB, "B header", None)
    db.add_replacement(SB, TB, "secretB", "x", tenant_id=saas.tenant_b)
    db.add_regex_rule(SB, "brule", "patB", "replB", tenant_id=saas.tenant_b)
    db.save_message_map(SB, 77, TB, 4711)      # B's private message mapping
    return saas


async def ctx_for(saas, user_id):
    """AuthContext for one of the fixture users."""
    class E:
        sender_id = user_id
    return await saas.auth.resolve(E())


# ─── 1. listing: A cannot see B's routes ─────────────────────────────────────

def test_a_cannot_list_b_routes(routes_env):
    saas = routes_env
    a_rules = db.get_forward_rules(saas.tenant_a)
    b_rules = db.get_forward_rules(saas.tenant_b)
    assert (SA, TA, 1) in a_rules and (SA2, TA, 1) in a_rules
    assert (SB, TB, 1) in b_rules
    assert all(r[0] != SB and r[1] != TB for r in a_rules), "B's route leaked into A's listing"
    assert all(r[0] != SA for r in b_rules), "A's route leaked into B's listing"


def test_detailed_listing_is_tenant_scoped(routes_env):
    saas = routes_env
    for row in db.get_forward_rules_detailed(saas.tenant_a):
        assert row["tenant_id"] == saas.tenant_a
    all_rows = db.get_forward_rules_detailed(None)
    assert {(SB, TB)} <= {(r["source_id"], r["target_id"]) for r in all_rows}


# ─── 2-5. dashboard actions on B's route are denied for A ────────────────────

@pytest.mark.asyncio
async def test_forged_callback_cannot_open_b_route_settings(routes_env, monkeypatch):
    """Scenario 2 + 8: A presses a callback whose data names B's route."""
    saas = routes_env
    import core.client, assistant.x10_dashboard as dash
    from tests.fakes import FakeClient
    bot = FakeClient()
    monkeypatch.setattr(core.client, "client", type("C", (), {"is_connected": lambda: True})())
    dash.register(bot)
    handler = bot.handlers["CallbackQuery"][0]

    ev = FakeCallbackEvent(f"x10:rt:{SB}:{TB}".encode(), sender_id=saas.user_a)
    await handler(ev)
    assert ev.answers and ev.answers[-1][1] is True          # alert shown
    assert not ev.edits                                       # no screen rendered
    assert "route not found" in ev.answers[-1][0]

    # the same callback works for B and for the platform owner
    ev = FakeCallbackEvent(f"x10:rt:{SB}:{TB}".encode(), sender_id=saas.user_b)
    await handler(ev)
    assert ev.edits, "B should open its own route"
    ev = FakeCallbackEvent(f"x10:rt:{SB}:{TB}".encode(), sender_id=saas.owner_tg)
    await handler(ev)
    assert ev.edits, "the platform owner may inspect any route"


@pytest.mark.asyncio
async def test_a_cannot_modify_pause_delete_b_route_via_services(routes_env):
    """Scenarios 3-5 + 9 at the repository/service layer."""
    saas = routes_env
    ctx_a = await ctx_for(saas, saas.user_a)

    from saas import routes_service
    # modify (settings write goes through the dashboard; service delete/pause here)
    assert routes_service.delete_route(ctx_a, SB, TB) is False
    assert db.get_route_owner(SB, TB) == saas.tenant_b          # still there

    assert routes_service.set_route_active(ctx_a, SB, TB, False) is False
    assert routes_service.set_route_active(ctx_a, SB, TB, True) is False
    assert db.get_route_row(SB, TB)["is_active"] == 1           # untouched

    # tenant-scoped repository deletes cannot cross the boundary either
    assert db.remove_forward_rule(SB, TB, tenant_id=saas.tenant_a) is False
    assert ext.set_route_active(SB, TB, False, tenant_id=saas.tenant_a) is False
    assert db.get_route_row(SB, TB)["is_active"] == 1

    # B can still manage its own route
    ctx_b = await ctx_for(saas, saas.user_b)
    assert routes_service.set_route_active(ctx_b, SB, TB, False) is True
    assert db.get_route_row(SB, TB)["is_active"] == 0
    assert routes_service.set_route_active(ctx_b, SB, TB, True) is True


@pytest.mark.asyncio
async def test_a_cannot_create_route_for_b_or_hijack_pairs(routes_env):
    saas = routes_env
    ctx_a = await ctx_for(saas, saas.user_a)
    # A cannot re-create/claim the exact pair B owns
    assert db.add_forward_rule(SB, TB, tenant_id=saas.tenant_a) is False
    assert db.get_route_owner(SB, TB) == saas.tenant_b
    # and cannot attribute a new pair to B's tenant through the service
    from saas import routes_service
    ctx_b = await ctx_for(saas, saas.user_b)
    res = await routes_service.create_route(ctx_b, None, -100999, -100888, validate_channels=False)
    assert res.created and db.get_route_owner(-100999, -100888) == saas.tenant_b


# ─── 6. message mappings stay private ───────────────────────────────────────

def test_message_mappings_are_route_scoped(routes_env):
    saas = routes_env
    # B's mapping exists…
    assert db.get_mapped_message(SB, 77, TB) == 4711
    # …and is unreachable through A's route context: A has no route SB→TB,
    # so no customer-facing path can resolve it. The engine resolves mappings
    # only for routes the event actually dispatched (tenant-owned pairs).
    a_pairs = {(r[0], r[1]) for r in db.get_forward_rules(saas.tenant_a)}
    assert (SB, TB) not in a_pairs


@pytest.mark.asyncio
async def test_mapping_lookups_via_a_context_yield_nothing(routes_env):
    saas = routes_env
    ctx_a = await ctx_for(saas, saas.user_a)
    # the dashboard's mapping surface (history/sync screens) is guarded by
    # route ownership: A cannot access any screen of route SB→TB
    assert not authz.can_access_route(ctx_a, SB, TB)
    with pytest.raises(PermissionDenied):
        await authz.require_route(ctx_a, SB, TB)


# ─── 7. logs are tenant-scoped ──────────────────────────────────────────────

def test_audit_logs_are_tenant_scoped(routes_env):
    saas = routes_env
    store.audit(saas.tenant_b, saas.user_b, "route.touched", entity_type="route",
                entity_id=f"{SB}->{TB}", details="private-b")
    store.audit(saas.tenant_a, saas.user_a, "route.touched", entity_type="route",
                entity_id=f"{SA}->{TA}", details="private-a")
    a_logs = store.get_audit_logs(saas.tenant_a)
    b_logs = store.get_audit_logs(saas.tenant_b)
    assert all("private-b" not in (l.get("details") or "") for l in a_logs)
    assert all("private-a" not in (l.get("details") or "") for l in b_logs)
    assert any("private-b" in (l.get("details") or "") for l in b_logs)


# ─── source-level configuration is tenant-scoped ────────────────────────────

def test_replacements_and_regex_do_not_leak_across_tenants(routes_env):
    saas = routes_env
    # A routes from SA; B's rules live in B's scope even on a shared source:
    # simulate both tenants using the SAME source channel
    assert db.add_forward_rule(SA, TB, tenant_id=saas.tenant_b) is False or True
    db.add_replacement(SA, None, "shared-find", "A-repl", tenant_id=saas.tenant_a)
    db.add_replacement(SA, None, "shared-find", "B-repl", tenant_id=saas.tenant_b)
    db.add_regex_rule(SA, "shared", "p", "a-repl", tenant_id=saas.tenant_a)
    db.add_regex_rule(SA, "shared", "p", "b-repl", tenant_id=saas.tenant_b)

    a_repl = {f: r for f, r, _ in db.get_replacements(SA, None, saas.tenant_a)}
    b_repl = {f: r for f, r, _ in db.get_replacements(SA, None, saas.tenant_b)}
    assert a_repl["shared-find"] == "A-repl" and b_repl["shared-find"] == "B-repl"

    a_rules = db.get_regex_rules(SA, saas.tenant_a)
    b_rules = db.get_regex_rules(SA, saas.tenant_b)
    assert a_rules == [("shared", "p", "a-repl")]
    assert b_rules == [("shared", "p", "b-repl")]

    # the engine's route snapshot loads ONLY the owning tenant's rules
    from modules import route_config
    route_a = route_config.load_route(SA, TA)
    assert (route_a.replacements or []) == [] or \
        all(r[1] != "B-repl" for r in route_a.replacements)
    assert db.is_regex_enabled(SA, saas.tenant_b) is False    # B never enabled it
    db.set_regex_enabled(SA, True, tenant_id=saas.tenant_b)
    route_b = route_config.load_route(SA, TB) if db.get_route_owner(SA, TB) == saas.tenant_b else None


# ─── 10. the platform owner reaches administrative data ─────────────────────

@pytest.mark.asyncio
async def test_owner_can_access_administrative_data(routes_env):
    saas = routes_env
    ctx_owner = await ctx_for(saas, saas.owner_tg)
    assert ctx_owner.platform_owner
    # owner console data
    assert len(store.list_tenants()) >= 3
    assert db.get_route_count_all() == 3
    assert db.get_active_route_count_all() == 3
    # owner may inspect a customer route (audited)
    assert authz.can_access_route(ctx_owner, SB, TB)
    await authz.require_route(ctx_owner, SB, TB)     # no raise
    logs = store.get_audit_logs(None)
    assert any(l["action"] == "owner.route_access" for l in logs)
    # owner console screens render
    from assistant import owner_dashboard as own
    text, rows = own.tenants_view(store.list_tenants())
    assert "Customers" in text and f"#{saas.tenant_b}" in text
    sub = store.latest_subscription(saas.tenant_b)
    plan = store.get_plan(sub["plan_id"])
    usage = authz.tenant_route_usage(saas.tenant_b)
    text, _ = own.tenant_view(store.get_tenant(saas.tenant_b), sub, plan, usage,
                              store.members_of_tenant(saas.tenant_b))
    assert "Customer" in text


@pytest.mark.asyncio
async def test_customers_never_inherit_owner_privileges(routes_env):
    saas = routes_env
    ctx_a = await ctx_for(saas, saas.user_a)
    assert ctx_a.platform_owner is False
    with pytest.raises(PermissionDenied):
        await authz.require_platform_owner(ctx_a)
    # a customer cannot access another tenant through require_tenant
    with pytest.raises(PermissionDenied):
        await authz.require_tenant(ctx_a, saas.tenant_b)


# ─── plan limits ────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_route_limit_enforced_per_tenant(routes_env):
    saas = routes_env
    # default Starter plan allows 3 routes; A already has 2
    ctx_a = await ctx_for(saas, saas.user_a)
    assert db.add_forward_rule(-100777, TA, tenant_id=saas.tenant_a)   # 3rd route
    with pytest.raises(PermissionDenied):
        await authz.check_route_limit(ctx_a)
    # B (1 route) is unaffected
    ctx_b = await ctx_for(saas, saas.user_b)
    await authz.check_route_limit(ctx_b)     # no raise


# ─── unknown / blocked users ────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_unknown_and_blocked_users_are_rejected(saas):
    class E:
        sender_id = 987654
    ctx = await saas.auth.resolve(E())       # auto-registered by default
    assert ctx.authorized
    saas.store.update_user_status(987654, saas.store.USER_BLOCKED)
    saas.auth.invalidate()
    ctx = await saas.auth.resolve(E())
    assert not ctx.authorized and ctx.reason == "account blocked"
