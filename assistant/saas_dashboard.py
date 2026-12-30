"""
assistant/saas_dashboard.py
──────────────────────────
Customer-facing SaaS screens, dispatched on the ``sa:`` callback prefix:

  sa:sub          subscription status (actual plan, state, expiry, requested
                  plan, ✉ Contact Owner)
  sa:plans        ◆ Subscription Plans screen — one button per plan
  sa:plan:<id>    purchase instructions for the selected plan (records the
                  pending request; NEVER activates the subscription)
  sa:usage[:days] usage stats                      sa:help   onboarding help
  sa:contact      relay a request to the owner (fallback when the owner has
                  no resolvable deep link)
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

from saas import auth, store, subscriptions
from saas.dashboard_helpers import (subscription_view, usage_view, help_view,
                                    plans_view, purchase_view,
                                    contact_owner_rows, contact_developer_rows)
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
        await _render(event, *subscription_view(ctx, contact_rows=contact))

    elif action == "usage":
        days = int(args[0]) if args else 7
        await _render(event, *await _to_thread(usage_view, ctx.tenant_id, days))

    elif action == "help":
        await _render(event, *help_view())

    elif action == "contact":
        await _contact_owner(event, ctx)

    # ── subscription plans: browse → select → contact the developer ───────
    elif action == "plans":
        from saas.plan_catalog import purchasable_plans
        plans = await _to_thread(purchasable_plans)
        await _render(event, *plans_view(plans))

    elif action == "plan":
        pid = int(args[0])
        plan = await _to_thread(store.get_plan, pid)
        if not plan or not plan.get("is_active"):
            await _alert(event, "▲ This plan is not available.")
            return
        from saas.plan_catalog import duration_days
        # selecting a plan records the pending request (never an entitlement)
        _sub_id, changed = await _to_thread(
            subscriptions.request_plan, ctx.tenant_id, pid, ctx.telegram_id)
        if changed:
            await _notify_owner_request(ctx, plan, duration_days(plan))
        contact = await contact_developer_rows()
        await _render(event, *purchase_view(plan, contact_rows=contact))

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


async def _notify_owner_request(ctx, plan, days):
    """Best-effort: tell the owner a plan was requested (customer, workspace,
    selected plan, price, duration) so they can approve or reject it from
    the Owner Console. Never raises into the customer's flow."""
    import config
    from saas import notifier
    owner_id = getattr(config, "OWNER_ID", None)
    if not isinstance(owner_id, int):
        return                     # not reachable by direct message → the console still shows it
    try:
        user = ctx.user or {}
        name = user.get("first_name") or user.get("username") or "—"
        uname = f" (@{user['username']})" if user.get("username") else ""
        tenant = ctx.tenant or {}
        price = plan.get("price_note") or "—"
        await notifier.notify_user(
            owner_id,
            "✉ **Subscription Request**\n\n"
            f"▣ **User:** {name}{uname}\n"
            f"♙ **ID:** `{ctx.telegram_id}`\n"
            f"☰ **Workspace:** {tenant.get('name', '—')} (`#{ctx.tenant_id}`)\n"
            f"◈ **Selected Plan:** {plan.get('name', '—')} ({price})\n"
            f"◷ **Duration:** {days} days\n\n"
            "Open ♛ Owner Console → ✉ Requests to approve or reject.")
    except Exception as e:
        logger.warning(f"Could not notify the owner of a plan request: {e}")


async def _contact_owner(event, ctx):
    """Relay fallback (used when the owner has no deep link configured):
    sends the request to the owner through the Assistant Bot."""
    import config
    from saas.dashboard_helpers import contact_request_text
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
