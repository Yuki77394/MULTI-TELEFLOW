"""
assistant/saas_dashboard.py
───────────────────────────
Customer-facing SaaS screens, dispatched on the ``sa:`` callback prefix:

  sa:sub          subscription status (actual plan, status, expiry, plans,
                  ✉ Contact Owner)                 sa:usage[:days]   usage stats
  sa:help         onboarding & permissions         sa:contact        relay a request to the owner
  sa:join         ⊕ Join Channel wizard (invite link / @username / ID)
  sa:channels     ☰ My Channels (connected channels) → use as source / target
  sa:chdel:<id>   forget a channel                 sa:chsrc / sa:chtgt <id>  start a route with it

One CallbackQuery handler (same dispatcher pattern as the x10 dashboard — it
returns immediately for foreign prefixes), authenticated through the SaaS
context and rate-limited. Every screen only ever reads the authenticated
tenant's own data.
"""
from telethon import events

from core.logger import logger
from core.typography import Button

from saas import auth, store
from saas.dashboard_helpers import (subscription_view, usage_view, help_view,
                                    contact_owner_rows, contact_request_text)
from saas.auth import PermissionDenied

PREFIX = "sa:"


def _b(label, action, *args):
    return Button.inline(label, (PREFIX + ":".join([action] + [str(a) for a in args])).encode())


async def _to_thread(fn, *a):
    import asyncio
    return await asyncio.to_thread(fn, *a)


def channels_view(tenant_id):
    """(text, rows) for ☰ My Channels — the tenant's connected channels."""
    chans = store.list_channels(tenant_id)
    lines = ["☰ **My Channels**", "",
             "Channels the TeleFlow account has joined for your workspace.", ""]
    rows = []
    if not chans:
        lines.append("_None yet. Tap ⊕ Join Channel and send an invite link or @username._")
    for c in chans:
        icon = "☰" if c.get("kind") != "group" else "❖"
        origin = {"invite": "invite link", "public": "@username", "id": "ID"}.get(c.get("origin"), "")
        lines.append(f"{icon} {c.get('title') or '—'} (`{c['chat_id']}`)"
                     + (f" · {origin}" if origin else ""))
        rows.append([_b("◆ Use as Source", "chsrc", c["chat_id"]),
                     _b("◎ Use as Target", "chtgt", c["chat_id"])])
        rows.append([_b(f"⊗ Remove {str(c.get('title') or c['chat_id'])[:24]}", "chdel", c["chat_id"])])
    rows.append([_b("⊕ Join Channel", "join")])
    rows.append([Button.inline("◄ Main Menu", b"menu:back")])
    return "\n".join(lines), rows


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
            await _dispatch(event, ctx, action, args, text)
        except PermissionDenied as e:
            await _alert(event, f"▲ {e}")
        except (ValueError, IndexError):
            await _alert(event, "▲ Invalid request.")
        except Exception as e:
            logger.error(f"sa callback {text!r} failed: {e}", exc_info=True)
            await _alert(event, "✗ Something went wrong. See logs.")


async def _dispatch(event, ctx, action, args, text):
    if action == "sub":
        contact = await contact_owner_rows()
        plans = await _to_thread(_available_plans)
        await _render(event, *subscription_view(ctx, contact_rows=contact, plans=plans))

    elif action == "usage":
        days = int(args[0]) if args else 7
        await _render(event, *await _to_thread(usage_view, ctx.tenant_id, days))

    elif action == "help":
        await _render(event, *help_view())

    elif action == "contact":
        await _contact_owner(event, ctx)

    # ── channels: connect / list / use ─────────────────────────────────────
    elif action == "join":
        from assistant.x10_conversation import begin
        await begin(event, "chan_connect")

    elif action == "channels":
        await _render(event, *await _to_thread(channels_view, ctx.tenant_id))

    elif action == "chdel":
        cid = int(args[0])
        ok = await _to_thread(store.remove_channel, ctx.tenant_id, cid)
        await event.answer("⊗ Removed from My Channels" if ok else "✗ Not found", alert=not ok)
        await _render(event, *await _to_thread(channels_view, ctx.tenant_id))

    elif action in ("chsrc", "chtgt"):
        # starting a route needs an entitlement — check before the wizard runs
        if not ctx.platform_owner and not ctx.subscription_ok:
            await _alert(event, "▲ No active subscription — open ◫ Subscription and "
                                "contact the owner to get a plan.")
            return
        cid = int(args[0])
        if await _to_thread(store.get_channel, ctx.tenant_id, cid) is None:
            await _alert(event, "▲ Channel not found.")
            return
        from assistant.x10_conversation import begin
        if action == "chsrc":
            await begin(event, "rt_add_target", new_source=cid)
        else:
            await begin(event, "rt_add_source", preset_target=cid)

    else:
        await _alert(event, "▲ Unknown action. Reopen the menu.")


def _available_plans():
    from saas.dashboard_helpers import available_plans
    return available_plans()


async def _contact_owner(event, ctx):
    """Relay button (used when the owner has no resolvable @username): sends
    the request to the owner through the Assistant Bot."""
    import config
    owner_id = getattr(config, "OWNER_ID", None)
    if not isinstance(owner_id, int):
        await _alert(event, "▲ The owner is not configured on this deployment (OWNER_ID).")
        return
    from saas import notifier
    ok = await notifier.notify_user(owner_id, contact_request_text(ctx))
    await _to_thread(store.audit, ctx.tenant_id, ctx.telegram_id, "subscription.requested")
    if ok:
        await event.answer("✉ Your request was sent to the owner.")
    else:
        await _alert(event, "▲ Could not reach the owner right now — please message them directly.")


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
