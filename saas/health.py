"""
saas/health.py
──────────────
Per-route consecutive-failure circuit breaker (permission-loss detection).

Hooked into ``modules.stats.record`` — the engine already counts every
sent/failed result there, so the hot path gains a single function call and
the forwarder itself stays untouched. After N consecutive failures a route is
suspended with reason 'failures' (only that route), the tenant is notified
and the event audited.

Inert in legacy mode (SaaS not bootstrapped) and when
SAAS_ROUTE_FAILURE_THRESHOLD=0.
"""
import config
from core.logger import logger

_consecutive = {}        # (source_id, target_id) -> failures since last success
_notified = set()        # keys already suspended+notified in this process


def _enabled():
    try:
        if not config.SAAS_ENABLED:
            return False
        threshold = int(config.SAAS_ROUTE_FAILURE_THRESHOLD or 0)
    except Exception:
        return False
    if threshold <= 0:
        return False
    from saas import store
    return store.is_bootstrapped()


def note(source_id, target_id, kind):
    """Called from modules.stats.record on every send result."""
    if kind == "sent":
        _consecutive.pop((int(source_id), int(target_id)), None)
        return
    if kind != "failed" or not _enabled():
        return
    key = (int(source_id), int(target_id))
    _consecutive[key] = _consecutive.get(key, 0) + 1
    threshold = int(config.SAAS_ROUTE_FAILURE_THRESHOLD)
    if _consecutive.get(key, 0) >= threshold and key not in _notified:
        _trip(key, threshold)


def _trip(key, threshold):
    source_id, target_id = key
    _notified.add(key)
    try:
        from saas import subscriptions as subs, store, notifier
        from database import database as _db
        ok = subs.suspend_route(source_id, target_id, subs.REASON_FAILURES,
                                detail=f"{threshold} consecutive send failures")
        if not ok:
            return
        owner = _db.get_route_owner(source_id, target_id)
        logger.error(f"Route {source_id}->{target_id} auto-suspended after "
                     f"{threshold} consecutive failures (owner tenant: {owner}).")
        if owner:
            notifier.notify_tenant_soon(
                owner,
                "▲ **Route suspended**\n\n"
                f"◆ `{source_id}` ➜ ◎ `{target_id}` was paused automatically after "
                f"{threshold} consecutive delivery failures.\n\n"
                "Most likely the TeleFlow account lost a permission (removed from the "
                "source, or posting/publishing rights revoked in the target). Restore the "
                "permission, then resume the route from **My Routes → Route → ▸ Resume**.")
    except Exception as e:
        logger.error(f"Failure circuit breaker error for {key}: {e}", exc_info=True)


def reset(source_id, target_id):
    _consecutive.pop((int(source_id), int(target_id)), None)
    _notified.discard((int(source_id), int(target_id)))


def clear():
    _consecutive.clear()
    _notified.clear()
