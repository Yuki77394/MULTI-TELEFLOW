"""
saas/subscriptions.py
─────────────────────
Subscription lifecycle: expiry, renewal, suspension, cancellation.

The effect of a subscription state on FORWARDING is materialized in the
engine's own tables: ``forwards.suspended`` (with ``suspend_reason``) — a
column the hot path already filters on. This keeps the engine's per-message
cost at zero (no subscription lookup per message) and makes the state durable
across restarts, while the user's own pause choice (``is_active``) is never
touched:

  * expire  → suspended=1, suspend_reason='subscription' for ALL routes of the
              tenant (data preserved, other tenants untouched);
  * renew   → suspended=0 only for routes suspended with reason 'subscription'
              (routes suspended for permission failures stay suspended);
  * account suspension works the same way with reason 'account'.

Payment integration is deliberately out of scope; the structure (plans,
periods, states) is what a gateway will later drive.
"""
import time

from core.logger import logger
from database import database as _db
from saas import store
from saas.store import (SUB_ACTIVE, SUB_TRIAL, SUB_PENDING, SUB_REJECTED, SUB_EXPIRED,
                        SUB_SUSPENDED, SUB_CANCELLED,
                        TENANT_ACTIVE, TENANT_SUSPENDED, TENANT_DISABLED)

REASON_SUBSCRIPTION = "subscription"
REASON_ACCOUNT = "account"
REASON_FAILURES = "failures"


def _now():
    return int(time.time())


def effective_state(tenant_id):
    """(can_forward, reason) for a tenant — used by guards and dashboards."""
    tenant = store.get_tenant(tenant_id)
    if not tenant or tenant.get("status") != TENANT_ACTIVE:
        return False, "tenant account not active"
    sub = store.get_active_subscription(tenant_id)
    if not sub:
        return False, "no active subscription"
    if sub.get("status") not in (SUB_TRIAL, SUB_ACTIVE):
        return False, f"subscription {sub.get('status')}"
    end = sub.get("current_period_end")
    if end is not None and int(end) < _now():
        return False, "subscription period ended"
    return True, None


def expire_due_subscriptions(now=None):
    """Mark due subscriptions expired and suspend their tenants' routes.
    Returns the list of (tenant_id, subscription_id) that changed."""
    now = now or _now()
    changed = []
    for sub in store.subscriptions_due_for_expiry(now):
        tenant_id = sub["tenant_id"]
        store.update_subscription(sub["id"], status=SUB_EXPIRED)
        _db.suspend_tenant_routes(tenant_id, REASON_SUBSCRIPTION)
        store.audit(tenant_id, None, "subscription.expired",
                    entity_type="subscription", entity_id=sub["id"],
                    details=f"period ended at {sub.get('current_period_end')}")
        changed.append((tenant_id, sub["id"]))
        logger.info(f"Subscription #{sub['id']} of tenant #{tenant_id} expired; routes suspended.")
    if changed:
        from saas import auth as _auth
        _auth.invalidate()
    return changed


def renew_subscription(tenant_id, days=30, plan_id=None, actor_user_id=None):
    """Renew (or start) a subscription and restore only subscription-suspended
    routes. Returns the new subscription id."""
    now = _now()
    latest = store.latest_subscription(tenant_id) or {}
    plan_id = plan_id or latest.get("plan_id")
    if plan_id is None:
        plan = store.get_plan_by_name(_default_plan_name())
        plan_id = plan["id"] if plan else None
    end = now + int(days) * 86400 if days and int(days) > 0 else None
    sub_id = store.create_subscription(tenant_id, plan_id, status=SUB_ACTIVE,
                                       period_start=now, period_end=end)
    _db.resume_tenant_routes(tenant_id, only_reason=REASON_SUBSCRIPTION)
    store.audit(tenant_id, actor_user_id, "subscription.renewed",
                entity_type="subscription", entity_id=sub_id,
                details=f"{days or '∞'} days, plan #{plan_id}")
    from saas import auth as _auth
    _auth.invalidate()
    return sub_id


def start_trial(tenant_id, days=7, plan_id=None, actor_user_id=None):
    """Owner-side: start a trial (status ``trial``) — the same privileges as
    an activated plan for a limited time. Returns the new subscription id."""
    now = _now()
    latest = store.latest_subscription(tenant_id) or {}
    plan_id = plan_id or latest.get("plan_id")
    if plan_id is None:
        plan = store.get_plan_by_name(_default_plan_name())
        plan_id = plan["id"] if plan else None
    end = now + int(days) * 86400 if days and int(days) > 0 else None
    sub_id = store.create_subscription(tenant_id, plan_id, status=SUB_TRIAL,
                                       period_start=now, period_end=end)
    _db.resume_tenant_routes(tenant_id, only_reason=REASON_SUBSCRIPTION)
    store.audit(tenant_id, actor_user_id, "subscription.trial_started",
                entity_type="subscription", entity_id=sub_id,
                details=f"{days or '∞'} days, plan #{plan_id}")
    from saas import auth as _auth
    _auth.invalidate()
    return sub_id


def request_plan(tenant_id, plan_id, actor_user_id=None):
    """Record a customer's plan selection as the workspace's pending
    subscription request.

    NEVER grants an entitlement — activation stays with the owner (Owner
    Console → Approve). Re-selecting another plan updates the open request
    in place instead of stacking rows; re-selecting the same plan is a
    no-op. Returns ``(subscription_id, changed)`` — ``changed`` tells the
    caller whether the owner should be notified again.
    """
    plan = store.get_plan(plan_id)
    plan_name = plan.get("name") if plan else f"#{plan_id}"
    latest = store.latest_subscription(tenant_id)
    if latest and latest.get("status") == SUB_PENDING:
        if int(latest.get("plan_id") or 0) == int(plan_id):
            return latest["id"], False
        store.update_subscription(latest["id"], plan_id=int(plan_id))
        store.audit(tenant_id, actor_user_id, "subscription.requested",
                    entity_type="subscription", entity_id=latest["id"],
                    details=f"requested plan changed to {plan_name}")
        from saas import auth as _auth
        _auth.invalidate()
        return latest["id"], True
    sub_id = store.create_subscription(tenant_id, int(plan_id), status=SUB_PENDING)
    store.audit(tenant_id, actor_user_id, "subscription.requested",
                entity_type="subscription", entity_id=sub_id,
                details=f"requested plan {plan_name}")
    from saas import auth as _auth
    _auth.invalidate()
    return sub_id, True


def reject_request(tenant_id, actor_user_id=None, reason=None):
    """Owner-side: mark the workspace's pending plan request as rejected.
    The customer keeps Free-plan privileges (no forwarding). Returns the
    rejected subscription id, or None when there was no pending request."""
    latest = store.latest_subscription(tenant_id)
    if not latest or latest.get("status") != SUB_PENDING:
        return None
    store.update_subscription(latest["id"], status=SUB_REJECTED)
    store.audit(tenant_id, actor_user_id, "subscription.rejected",
                entity_type="subscription", entity_id=latest["id"],
                details=reason or "request declined by operator")
    from saas import auth as _auth
    _auth.invalidate()
    return latest["id"]


def suspend_subscription(tenant_id, actor_user_id=None, reason=None):
    """Admin pause: subscription marked suspended, routes suspended."""
    sub = store.get_active_subscription(tenant_id)
    if sub:
        store.update_subscription(sub["id"], status=SUB_SUSPENDED)
    _db.suspend_tenant_routes(tenant_id, REASON_SUBSCRIPTION)
    store.audit(tenant_id, actor_user_id, "subscription.suspended",
                details=reason or "suspended by operator")
    from saas import auth as _auth
    _auth.invalidate()


def cancel_subscription(tenant_id, actor_user_id=None):
    sub = store.get_active_subscription(tenant_id)
    if sub:
        store.update_subscription(sub["id"], status=SUB_CANCELLED, cancelled_at=_now())
    _db.suspend_tenant_routes(tenant_id, REASON_SUBSCRIPTION)
    store.audit(tenant_id, actor_user_id, "subscription.cancelled")
    from saas import auth as _auth
    _auth.invalidate()


def set_tenant_status(tenant_id, status, actor_user_id=None):
    """Platform-level account status (active/suspended/disabled)."""
    store.update_tenant(tenant_id, status=status)
    if status == TENANT_ACTIVE:
        _db.resume_tenant_routes(tenant_id, only_reason=REASON_ACCOUNT)
    else:
        _db.suspend_tenant_routes(tenant_id, REASON_ACCOUNT)
    store.audit(tenant_id, actor_user_id, "tenant.status", entity_type="tenant",
                entity_id=tenant_id, details=f"status={status}")
    from saas import auth as _auth
    _auth.invalidate()


def _default_plan_name():
    import config
    return getattr(config, "SAAS_DEFAULT_PLAN", "Starter")


# ─── per-route failure suspension (permission-loss detection) ──────────────

def suspend_route(source_id, target_id, reason, detail=None):
    ok = _db.suspend_route(source_id, target_id, reason)
    if ok:
        owner = _db.get_route_owner(source_id, target_id)
        store.audit(owner, None, f"route.suspended.{reason}", entity_type="route",
                    entity_id=f"{source_id}->{target_id}", details=detail)
        from modules import route_config
        route_config.invalidate_route(source_id, target_id)
    return ok


def resume_route(source_id, target_id):
    ok = _db.resume_route(source_id, target_id)
    if ok:
        owner = _db.get_route_owner(source_id, target_id)
        store.audit(owner, None, "route.resumed", entity_type="route",
                    entity_id=f"{source_id}->{target_id}")
        from modules import route_config
        route_config.invalidate_route(source_id, target_id)
    return ok
