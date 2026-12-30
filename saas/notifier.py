"""
saas/notifier.py
────────────────
Best-effort tenant notifications through the Assistant Bot. Fire-and-forget:
never raises into the caller, never blocks the engine.
"""
import asyncio

from core.logger import logger
from saas import store


def _bot_client():
    try:
        from core.client import bot_client
        return bot_client
    except Exception:
        return None


async def notify_user(telegram_id, text):
    bot = _bot_client()
    if not bot or not telegram_id:
        return False
    try:
        await bot.send_message(int(telegram_id), text, link_preview=False)
        return True
    except Exception as e:
        logger.warning(f"Could not notify user {telegram_id}: {e}")
        return False


def notify_user_soon(telegram_id, text):
    """Schedule a notification without awaiting it (from sync code)."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    loop.create_task(notify_user(telegram_id, text))
    return True


async def notify_tenant(tenant_id, text):
    """Send to every member of a tenant. Returns the number delivered."""
    sent = 0
    for m in store.members_of_tenant(tenant_id):
        if await notify_user(m["user_id"], text):
            sent += 1
    return sent


def notify_tenant_soon(tenant_id, text):
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    loop.create_task(notify_tenant(tenant_id, text))
    return True
