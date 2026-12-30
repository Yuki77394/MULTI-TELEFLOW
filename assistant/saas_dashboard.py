"""
assistant/saas_dashboard.py
───────────────────────────
Customer-facing SaaS screens, dispatched on the ``sa:`` callback prefix:

  sa:sub          subscription status          sa:usage[:days]   usage stats
  sa:help         onboarding & permissions

One CallbackQuery handler (same dispatcher pattern as the x10 dashboard — it
returns immediately for foreign prefixes), authenticated through the SaaS
context and rate-limited. Every screen only ever reads the authenticated
tenant's own data.
"""
from telethon import events

from core.logger import logger
from core.typography import Button

from saas import auth
from saas.dashboard_helpers import subscription_view, usage_view, help_view
from saas.auth import PermissionDenied

PREFIX = "sa:"


def _b(label, action, *args):
    return Button.inline(label, (PREFIX + ":".join([action] + [str(a) for a in args])).encode())


async def _to_thread(fn, *a):
    import asyncio
    return await asyncio.to_thread(fn, *a)


def register(bot_client):
    @bot_client.on(events.CallbackQuery)
    async def saas_callback_handler(event):
        data = event.data
        if not isinstance(data, bytes) or not data.startswith(PREFIX.encode()):
            return                                   # not ours: other handlers deal with it
        try:
            ctx = await auth.resolve(event)
        except Exception as e:
            logger.error(f"sa auth resolve failed: {e}", exc_info=True)
            await _alert(event, "▲ Internal error.")
            return
        if not ctx.authorized:
            await _alert(event, "▲ Unauthorized!")
            return
        if not auth.rate_limit(ctx.telegram_id):
            await _alert(event, "▲ Slow down — too many requests.")
            return
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            await _alert(event, "▲ Invalid request")
            return
        parts = text[len(PREFIX):].split(":")
        action, args = parts[0], parts[1:]
        try:
            if action == "sub":
                await _render(event, *subscription_view(ctx))
            elif action == "usage":
                days = int(args[0]) if args else 7
                await _render(event, *await _to_thread(usage_view, ctx.tenant_id, days))
            elif action == "help":
                await _render(event, *help_view())
            else:
                await _alert(event, "▲ Unknown action. Reopen the menu.")
        except PermissionDenied as e:
            await _alert(event, f"▲ {e}")
        except (ValueError, IndexError):
            await _alert(event, "▲ Invalid request.")
        except Exception as e:
            logger.error(f"sa callback {text!r} failed: {e}", exc_info=True)
            await _alert(event, "✗ Something went wrong. See logs.")


async def _render(event, text, rows):
    text = text if len(text) < 4000 else text[:3990] + "\n…"
    try:
        await event.edit(text, buttons=rows, link_preview=False)
    except Exception as e:
        if "MessageNotModified" in type(e).__name__:
            return
        logger.warning(f"saas dashboard render failed: {type(e).__name__}: {e}")
        try:
            await event.answer("▲ Could not refresh the screen.", alert=True)
        except Exception:
            pass


async def _alert(event, text):
    try:
        await event.answer(text, alert=True)
    except Exception:
        pass
