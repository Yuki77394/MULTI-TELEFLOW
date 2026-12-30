"""
workers/subscription_scanner.py
───────────────────────────────
Periodic subscription-expiry scan (default every 60 s, SAAS_SCAN_INTERVAL).

For every subscription whose period has ended:
  * the subscription row is marked expired;
  * the tenant's routes are suspended with reason 'subscription' (the user's
    own pause state is preserved; other tenants are untouched);
  * the tenant is notified through the Assistant Bot;
  * an audit record is written.

Renewal (saas.subscriptions.renew_subscription) restores exactly the routes
suspended for that reason. The scan is idempotent: an already-expired
subscription is never returned twice by the store query.
"""
import asyncio

from core.logger import logger


async def scan_once():
    """One expiry pass. Returns the number of subscriptions expired."""
    from core.db_async import db_call
    from saas import subscriptions, store, notifier
    from saas.store import SUB_EXPIRED

    changed = await db_call(subscriptions.expire_due_subscriptions)
    for tenant_id, sub_id in changed:
        try:
            tenant = store.get_tenant(tenant_id)
            name = tenant.get("name") if tenant else f"tenant #{tenant_id}"
            await notifier.notify_tenant(
                tenant_id,
                "▲ **Subscription expired**\n\n"
                f"Workspace **{name}**: your subscription period has ended.\n\n"
                "• Your routes are paused and safely preserved\n"
                "• Forwarding resumes automatically after renewal\n\n"
                "Contact the TeleFlow operator to renew.")
        except Exception as e:
            logger.warning(f"Expiry notification for tenant #{tenant_id} failed: {e}")
    return len(changed)


async def run(interval=None):
    """Forever-loop; never raises (a failing pass is logged and retried)."""
    import config
    interval = interval or int(getattr(config, "SAAS_SCAN_INTERVAL", 60) or 60)
    logger.info(f"Subscription scanner started (interval {interval}s).")
    while True:
        try:
            expired = await scan_once()
            if expired:
                logger.info(f"Subscription scanner: {expired} subscription(s) expired.")
        except Exception as e:
            logger.error(f"Subscription scanner pass failed: {e}", exc_info=True)
        await asyncio.sleep(max(15, interval))


def start():
    """Start the scanner on the running loop (idempotent)."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    global _task
    if _task is None or _task.done():
        _task = loop.create_task(run())
    return _task


_task = None
