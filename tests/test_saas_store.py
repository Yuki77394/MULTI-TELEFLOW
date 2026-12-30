"""
tests/test_saas_store.py
───────────────────────
SaaS control-store lifecycle on BOTH backends: bootstrap idempotency, legacy
row mapping, user/tenant/membership CRUD, plans, subscriptions, audit,
onboarding records, backup/restore round-trip of the SaaS collections.
"""
import time

import pytest

from database import database as db
from saas import store, subscriptions


SA, TA = -100111, -100222


def test_bootstrap_is_idempotent(saas):
    owner1 = store.bootstrap(owner_telegram_id=saas.owner_tg)
    owner2 = store.bootstrap(owner_telegram_id=saas.owner_tg)
    assert owner1 == owner2 == saas.owner_tenant
    assert store.is_bootstrapped()
    assert store.owner_tenant_id() == saas.owner_tenant
    # default plans exist
    names = {p["name"] for p in store.list_plans()}
    assert "Internal" in names and "Starter" in names


def test_bootstrap_maps_legacy_rows_to_owner_tenant(saas_sqlite):
    """Pre-SaaS rows (tenant 0) become the owner tenant's — never deleted."""
    env = saas_sqlite
    assert db.get_route_owner(SA, TA) is None      # fixture registered nothing yet
    # simulate a pre-SaaS route created before bootstrap… (fixture bootstraps
    # first, so emulate by writing a tenant-0 row directly)
    conn = __import__("sqlite3").connect(db.DB_PATH)
    conn.execute("INSERT OR REPLACE INTO forwards (source_id, target_id, is_active, tenant_id) "
                 "VALUES (?, ?, 1, 0)", (SA, TA))
    conn.commit()
    conn.close()
    store._map_legacy_rows_to_tenant(env.owner_tenant)
    assert db.get_route_owner(SA, TA) == env.owner_tenant


def test_user_and_membership_crud(saas):
    store.upsert_user(777, username="carol", first_name="Carol")
    u = store.get_user(777)
    assert u["role"] == "customer" and u["status"] == "active"
    store.add_membership(777, saas.tenant_a, role="viewer")
    assert store.get_membership(777, saas.tenant_a)["role"] == "viewer"
    assert 777 in [m["user_id"] for m in store.members_of_tenant(saas.tenant_a)]
    assert saas.tenant_a in [m["tenant_id"] for m in store.memberships_of_user(777)]
    assert store.remove_membership(777, saas.tenant_a)
    assert store.get_membership(777, saas.tenant_a) is None
    store.update_user_status(777, "blocked")
    assert store.get_user(777)["status"] == "blocked"
    store.touch_user(777, username="carol2")
    assert store.get_user(777)["username"] == "carol2"


def test_tenant_lifecycle(saas):
    tid = store.create_tenant("Acme", notes="test")
    t = store.get_tenant(tid)
    assert t["name"] == "Acme" and t["status"] == "active" and t["notes"] == "test"
    store.update_tenant(tid, status="suspended", name="Acme2")
    t = store.get_tenant(tid)
    assert t["status"] == "suspended" and t["name"] == "Acme2"
    assert tid in [x["id"] for x in store.list_tenants()]


def test_subscription_lifecycle(saas):
    tid = store.create_tenant("SubLifecycle")
    plan = store.get_plan_by_name("Starter")
    sid = store.create_subscription(tid, plan["id"], period_end=int(time.time()) + 86400)
    sub = store.get_active_subscription(tid)
    assert sub["id"] == sid and sub["status"] == "active"
    store.update_subscription(sid, status="cancelled", cancelled_at=int(time.time()))
    assert store.get_active_subscription(tid) is None
    assert store.latest_subscription(tid)["id"] == sid


def test_subscriptions_due_for_expiry(saas):
    plan = store.get_plan_by_name("Starter")
    now = int(time.time())
    store.create_subscription(saas.tenant_a, plan["id"], period_end=now - 10)   # overdue
    store.create_subscription(saas.tenant_b, plan["id"], period_end=now + 99999)
    due = store.subscriptions_due_for_expiry(now)
    assert saas.tenant_a in [s["tenant_id"] for s in due]
    assert saas.tenant_b not in [s["tenant_id"] for s in due]
    # subscriptions with no end date never expire
    endless = store.create_subscription(saas.tenant_b, plan["id"], period_end=None)
    assert endless not in [s["id"] for s in store.subscriptions_due_for_expiry(now)]


def test_effective_state(saas):
    ok, _ = subscriptions.effective_state(saas.tenant_a)
    assert ok
    # expired → not ok
    sub = store.get_active_subscription(saas.tenant_a)
    store.update_subscription(sub["id"], current_period_end=1)
    ok, reason = subscriptions.effective_state(saas.tenant_a)
    assert not ok and "ended" in reason
    # suspended tenant → not ok
    sub = store.get_active_subscription(saas.tenant_b) or \
        store.create_subscription(saas.tenant_b, store.get_plan_by_name("Starter")["id"],
                                  period_end=None)
    store.update_tenant(saas.tenant_b, status="suspended")
    ok, reason = subscriptions.effective_state(saas.tenant_b)
    assert not ok


def test_audit_roundtrip(saas):
    store.audit(saas.tenant_a, saas.user_a, "test.action", entity_type="route",
                entity_id="1->2", details="hello")
    logs = store.get_audit_logs(saas.tenant_a, limit=5)
    assert any(l["action"] == "test.action" and l["details"] == "hello" for l in logs)
    assert all(l["tenant_id"] == saas.tenant_a for l in logs)


def test_onboarding_records(saas):
    store.set_onboarding(saas.tenant_a, "welcome")
    o = store.get_onboarding(saas.tenant_a)
    assert o["step"] == "welcome"
    store.set_onboarding(saas.tenant_a, "validate", source_id=SA, target_id=TA)
    o = store.get_onboarding(saas.tenant_a)
    assert o["step"] == "validate" and o["source_id"] == SA


def test_saas_backup_restore_roundtrip(saas):
    store.audit(saas.tenant_a, saas.user_a, "before.backup")
    backup = store.export_saas_collections()
    assert backup.get("saas_tenants") and backup.get("saas_users")
    # mutate, then restore
    store.create_tenant("ToBeWiped")
    report = store.restore_saas_collections(backup)
    assert report.get("saas_tenants") == len(backup["saas_tenants"])
    assert "ToBeWiped" not in [t["name"] for t in store.list_tenants()]
    assert any(l["action"] == "before.backup" for l in store.get_audit_logs(saas.tenant_a))


def test_registration_never_grants_a_subscription(saas):
    """A newly registered customer holds NO entitlement: the workspace is on
    the FREE plan (no subscription row at all) until the customer requests a
    plan — which records a 'pending' request, never an entitlement."""
    saas.auth.register_customer(5150, username="dave", first_name="Dave")
    memberships = store.memberships_of_user(5150)
    assert memberships
    tid = memberships[0]["tenant_id"]
    assert store.get_active_subscription(tid) is None            # nothing active / trial
    assert store.latest_subscription(tid) is None                # Free: no request yet
    ok, reason = subscriptions.effective_state(tid)
    assert not ok and reason == "no active subscription"
    # requesting a plan records a pending request — still grants nothing
    plan = store.get_plan_by_name("Starter") or store.create_plan("Starter")
    sid, changed = subscriptions.request_plan(tid, plan["id"], 5150)
    assert changed and sid
    assert store.latest_subscription(tid)["status"] == "pending"
    assert store.get_active_subscription(tid) is None
    ok, _ = subscriptions.effective_state(tid)
    assert not ok
    # only the owner's mechanism grants access
    subscriptions.renew_subscription(tid, days=30, actor_user_id=saas.owner_tg)
    assert store.get_active_subscription(tid)["status"] == "active"
    ok, _ = subscriptions.effective_state(tid)
    assert ok
