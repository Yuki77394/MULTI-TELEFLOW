"""
assistant/owner_dashboard.py
────────────────────────────
Platform-owner console, dispatched on the ``own:`` callback prefix. Reachable
ONLY for users with the platform-owner role (config.OWNER_ID's account) —
every callback re-validates the role, so a customer can never open it (the
customer OWNER CONSOLE button is a deep link to the owner's private chat).

  own:menu                      overview (tenants, routes, system, requests)
  own:tenants                   customer list          → own:tenant:<id> detail
  own:requests                  pending plan requests (customer + selected plan)
  own:tenant:<id>               subscription mgmt, status, limits, members
  own:approve:<tid>             activate the requested plan for its own duration
  own:reject:<tid>              decline the pending request (state → Rejected)
  own:renew:<tid>:<days>        renew / activate with a custom duration
  own:trial:<tid>:<days>        start a trial
  own:assign:<tid>:<pid>        assign a specific plan for its own duration
  own:tsusp:<tid> / own:tact:<tid>     pause / re-activate a customer account
  own:tcancel:<tid>             cancel subscription
  own:routes                    every route on the platform
  own:logs                      audit trail
  own:users                     user list with block / unblock

When a subscription is activated (approve / renew / trial / assign) the
subscription row, the plan, the route limit and the workspace's forwarding
permissions are all updated together (saas.subscriptions.renew_subscription
resumes the subscription-suspended routes); the customer's dashboard reflects
the change immediately. Every privileged action writes an audit record.
"""
import datetime
import time

from telethon import events

from core.logger import logger
from core.typography import Button

from saas import auth, store, subscriptions
from saas.auth import PermissionDenied
from saas.plan_catalog import duration_days
from saas.store import (SUB_PENDING, SUB_TRIAL, SUB_ACTIVE, SUB_EXPIRED, SUB_REJECTED,
                        SUB_SUSPENDED, SUB_CANCELLED,
                        TENANT_ACTIVE, TENANT_SUSPENDED, TENANT_DISABLED,
                        USER_ACTIVE, USER_BLOCKED)
from saas.dashboard_helpers import SUB_STATES, fmt_period, available_plans

PREFIX = "own:"
TENANTS_PER_PAGE = 6


def _b(label, action, *args, style=None):
    return Button.inline(label, (PREFIX + ":".join([action] + [str(a) for a in args])).encode(),
                         style=style)


async def _to_thread(fn, *a, **kw):
    import asyncio
    return await asyncio.to_thread(fn, *a, **kw)


# ─── views (pure, unit-testable) ───────────────────────────────────────────

def menu_view(stats):
    t = stats
    lines = [
        "♛ **Owner Console**",
        "",
        f"▣ **Tenants:** {t['tenants']} ({t['tenants_active']} active)",
        f"▣ **Users:** {t['users']} ({t['users_blocked']} blocked)",
        f"▣ **Routes:** {t['routes']} ({t['routes_active']} forwarding)",
        f"◫ **Subscriptions:** {t['subs_active']} active · {t['subs_expired']} expired"
        f" · ◔ {t['subs_pending']} pending requests",
        "",
        f"⊙ **Uptime:** `{t['uptime']}` · **DB:** `{t['db']}`",
    ]
    rows = [
        [_b("☰ All Customers", "tenants"), _b("✉ Requests", "requests")],
        [_b("❐ All Routes", "routes"), _b("❱ Recent Logs", "logs")],
        [_b("♙ Users", "users")],
        [Button.inline("◄ Main Menu", b"menu:back")],
    ]
    return "\n".join(lines), rows


def tenants_view(tenants, page=0):
    total = max(1, (len(tenants) + TENANTS_PER_PAGE - 1) // TENANTS_PER_PAGE)
    page = max(0, min(page, total - 1))
    chunk = tenants[page * TENANTS_PER_PAGE:(page + 1) * TENANTS_PER_PAGE]
    lines = [f"☰ **Customers** — {len(tenants)} total", ""]
    rows = []
    icons = {TENANT_ACTIVE: "●", TENANT_SUSPENDED: "▮▮", TENANT_DISABLED: "⊘"}
    for t in chunk:
        icon = icons.get(t.get("status"), "•")
        # an active subscription outranks a newer renewal request in the list
        sub = store.get_active_subscription(t["id"]) or store.latest_subscription(t["id"])
        sub_s = SUB_STATES.get(sub.get("status") if sub else None, "—")
        lines.append(f"{icon} `#{t['id']}` {t.get('name', '—')} — {sub_s}")
        rows.append([_b(f"{icon} #{t['id']} {str(t.get('name', '—'))[:28]}", "tenant", t["id"])])
    if not tenants:
        lines.append("_No customers yet._")
    nav = []
    if page > 0:
        nav.append(_b("◄ Previous", "tenants", page - 1))
    if page < total - 1:
        nav.append(_b("Next ►", "tenants", page + 1))
    if nav:
        rows.append(nav)
    lines.append(f"\n▤ Page {page + 1}/{total}")
    rows.append([Button.inline("◄ Console", b"own:menu")])
    return "\n".join(lines), rows


def requests_view(entries):
    """(text, rows) for ✉ Requests — one row per pending plan request, showing
    the customer, the workspace and the selected plan with its price."""
    lines = ["✉ **Subscription Requests**", ""]
    rows = []
    if not entries:
        lines.append("_No pending requests. Customers create them from "
                     "◫ Subscription → ◆ PLAN._")
    for t, sub, plan in entries:
        name = plan.get("name") if plan else "—"
        price = f" ({plan['price_note']})" if plan and plan.get("price_note") else ""
        days = duration_days(plan)
        lines.append(f"◔ `#{t['id']}` {t.get('name', '—')} — {name}{price} · {days}d")
        rows.append([_b(f"▸ #{t['id']} {str(t.get('name', '—'))[:24]} — {name}",
                        "tenant", t["id"])])
    rows.append([Button.inline("◄ Console", b"own:menu")])
    return "\n".join(lines), rows


def tenant_view(t, sub, plan, usage, members, plans=None, pending=None, pending_plan=None):
    """Customer detail. ``sub`` is the effective subscription (active one if
    any, else the latest row); ``pending``/``pending_plan`` describe an open
    plan request (which may also be a renewal on top of an active sub)."""
    if not t:
        return "✗ **Customer not found.**", [[Button.inline("◄ Customers", b"own:tenants")]]
    sub_s = SUB_STATES.get(sub.get("status") if sub else None, "◇ Free")
    entitled = bool(sub) and sub.get("status") in (SUB_TRIAL, SUB_ACTIVE)
    # the period line is meaningful only while entitled (or just ended)
    period = f" · {fmt_period(sub)}" if sub and sub.get("status") in (SUB_TRIAL, SUB_ACTIVE,
                                                                     SUB_EXPIRED) else ""
    status = {TENANT_ACTIVE: "● active", TENANT_SUSPENDED: "▮▮ suspended",
              TENANT_DISABLED: "⊘ disabled"}.get(t.get("status"), t.get("status"))
    member_ids = ", ".join(f"`{m['user_id']}`" for m in members) or "_none_"
    lines = [
        f"☰ **Customer `#{t['id']}`** — {t.get('name', '—')}",
        "",
        f"▣ **Account:** {status}",
        f"◫ **Subscription:** {sub_s}{period}",
        f"◈ **Plan:** {plan.get('name') if plan else '—'}"
        + (f" (limit {plan.get('max_routes')} routes)" if plan else ""),
    ]
    rows = []
    if pending:
        req_name = pending_plan.get("name") if pending_plan else "—"
        req_price = f" ({pending_plan['price_note']})" if pending_plan and pending_plan.get("price_note") else ""
        lines.append(f"◈ **Requested Plan:** {req_name}{req_price} · "
                     f"{duration_days(pending_plan)}d")
        rows.append([_b(f"▸ Approve — {req_name}", "approve", t["id"]),
                     _b("⊘ Reject Request", "reject", t["id"])])
    elif entitled:
        rows.append([_b("↺ Renew 30d", "renew", t["id"], 30),
                     _b("◷ Trial 7d", "trial", t["id"], 7)])
    else:
        rows.append([_b("▸ Approve 30d", "renew", t["id"], 30),
                     _b("◷ Trial 7d", "trial", t["id"], 7)])
    lines += [
        f"◆ **Routes:** {usage['active']} active / {usage['routes']} total"
        + (f" of {usage['limit']}" if usage["limit"] is not None else ""),
        f"♙ **Members:** {member_ids}",
        f"◷ **Created:** {datetime.datetime.fromtimestamp(int(t.get('created_at') or 0)).strftime('%Y-%m-%d')}",
    ]
    rows.append([_b("▮▮ Suspend", "tsusp", t["id"]), _b("▸ Activate", "tact", t["id"])])
    rows.append([_b("⊘ Cancel sub", "tcancel", t["id"])])
    # assign a specific plan (owner-only entitlement management), two per row
    # — green: assigning a plan activates it for the customer
    assign = []
    for p in (plans if plans is not None else available_plans()):
        if plan and p["id"] == plan.get("id") and entitled and not pending:
            continue
        assign.append(_b(f"◈ {p['name']}", "assign", t["id"], p["id"],
                         style=Button.SUCCESS))
        if len(assign) == 2:
            rows.append(assign)
            assign = []
    if assign:
        rows.append(assign)
    rows.append([_b("☰ Customers", "tenants")])
    return "\n".join(lines), rows


def routes_view(detailed, names=None):
    names = names or {}
    lines = [f"❐ **All Routes** — {len(detailed)} total", ""]
    rows = []
    if not detailed:
        lines.append("_No routes on the platform._")
    for r in detailed[:40]:
        icon = "●" if (r["is_active"] and not r["suspended"]) else ("▮▮" if r["suspended"] else "○")
        reason = f" ({r['suspend_reason']})" if r.get("suspended") and r.get("suspend_reason") else ""
        lines.append(f"{icon} `#{r['tenant_id']}` {names.get(r['source_id'], r['source_id'])} ➜ "
                     f"{names.get(r['target_id'], r['target_id'])}{reason}")
    if len(detailed) > 40:
        lines.append(f"\n… and {len(detailed) - 40} more")
    rows.append([Button.inline("◄ Console", b"own:menu")])
    return "\n".join(lines), rows


def logs_view(logs):
    lines = ["❱ **Recent Activity (audit trail)**", ""]
    if not logs:
        lines.append("_No entries._")
    for l in logs[:25]:
        when = datetime.datetime.fromtimestamp(int(l.get("created_at") or 0)).strftime("%m-%d %H:%M")
        who = f"u{l.get('actor_user_id')}" if l.get("actor_user_id") else "system"
        ent = f" {l.get('entity_type')}:{l.get('entity_id')}" if l.get("entity_type") else ""
        lines.append(f"• `{when}` t{l.get('tenant_id')} {who} — {l.get('action')}{ent}")
    rows = [[Button.inline("↻ Refresh", b"own:logs")], [Button.inline("◄ Console", b"own:menu")]]
    return "\n".join(lines), rows


def users_view(users):
    lines = ["♙ **Users**", ""]
    rows = []
    for u in users[:40]:
        icon = "●" if u.get("status") == USER_ACTIVE else "⊘"
        role = "♛ owner" if u.get("role") == "owner" else "customer"
        lines.append(f"{icon} `{u['telegram_id']}` {u.get('first_name') or u.get('username') or '—'} — {role}")
        if u.get("role") != "owner":
            if u.get("status") == USER_ACTIVE:
                rows.append([_b(f"⊘ Block {u['telegram_id']}", "ublock", u["telegram_id"], 1)])
            else:
                rows.append([_b(f"▸ Unblock {u['telegram_id']}", "ublock", u["telegram_id"], 0)])
    rows.append([Button.inline("◄ Console", b"own:menu")])
    return "\n".join(lines), rows


# ─── handlers ──────────────────────────────────────────────────────────────

def _console_stats():
    from database import database as _db
    from database.database import get_db_status
    import config
    tenants = store.list_tenants()
    subs = []
    pending = 0
    for t in tenants:
        s = store.get_active_subscription(t["id"]) or store.latest_subscription(t["id"])
        if s:
            subs.append(s.get("status"))
        if s is None:
            continue
        latest = store.latest_subscription(t["id"])
        if latest and latest.get("status") == SUB_PENDING:
            pending += 1
    users = _all_users()
    return {
        "tenants": len(tenants),
        "tenants_active": sum(1 for t in tenants if t.get("status") == TENANT_ACTIVE),
        "users": len(users),
        "users_blocked": sum(1 for u in users if u.get("status") == USER_BLOCKED),
        "routes": _db.get_route_count_all(),
        "routes_active": _db.get_active_route_count_all(),
        "subs_active": sum(1 for s in subs if s in (SUB_TRIAL, SUB_ACTIVE)),
        "subs_expired": sum(1 for s in subs if s == SUB_EXPIRED),
        "subs_pending": pending,
        "uptime": str(datetime.timedelta(seconds=int(time.time() - config.START_TIME))),
        "db": get_db_status()[0],
    }


def _all_users():
    if store._db.is_mongo_active:
        return list(store._db.mongo_db.saas_users.find({}, {"_id": 0}).sort("telegram_id", 1))
    import sqlite3
    conn = sqlite3.connect(store._db.DB_PATH, timeout=10)
    try:
        keys = ("telegram_id", "username", "first_name", "role", "status", "created_at", "last_seen_at")
        rows = conn.execute(f"SELECT {', '.join(keys)} FROM saas_users ORDER BY telegram_id").fetchall()
        return [dict(zip(keys, r)) for r in rows]
    finally:
        conn.close()


def register(bot_client):
    @bot_client.on(events.CallbackQuery)
    async def owner_callback_handler(event):
        data = event.data
        if not isinstance(data, bytes) or not data.startswith(PREFIX.encode()):
            return
        # role check FIRST — ordinary customers must never reach a handler
        try:
            ctx = await auth.resolve(event)
        except Exception:
            await _alert(event, "▲ Internal error.")
            return
        if ctx.legacy:
            await _alert(event, "▲ The SaaS layer is not active on this deployment.")
            return
        if not ctx.platform_owner:
            from core.logger import logger as _lg
            _lg.warning(f"Non-owner user {ctx.telegram_id} attempted an owner console action "
                        f"({data!r}).")
            await _alert(event, "▲ Owner only!")
            return
        if not auth.rate_limit(ctx.telegram_id):
            await _alert(event, "▲ Slow down.")
            return
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            await _alert(event, "▲ Invalid request")
            return
        parts = text[len(PREFIX):].split(":")
        action, args = parts[0], parts[1:]
        try:
            await _dispatch(event, ctx, action, args)
        except (ValueError, IndexError):
            await _alert(event, "▲ Invalid request.")
        except Exception as e:
            logger.error(f"own callback {text!r} failed: {e}", exc_info=True)
            await _alert(event, "✗ Something went wrong. See logs.")


async def _dispatch(event, ctx, action, args):
    from database import database as _db
    from database.database import get_db_status

    if action == "menu":
        stats = await _to_thread(_console_stats)
        await _render(event, *menu_view(stats))

    elif action == "tenants":
        page = int(args[0]) if args else 0
        tenants = await _to_thread(store.list_tenants)
        await _render(event, *tenants_view(tenants, page))

    elif action == "requests":
        entries = []
        for t in await _to_thread(store.list_tenants):
            latest = await _to_thread(store.latest_subscription, t["id"])
            if latest and latest.get("status") == SUB_PENDING:
                plan = await _to_thread(store.get_plan, latest["plan_id"])
                entries.append((t, latest, plan))
        await _render(event, *requests_view(entries))

    elif action == "tenant":
        tid = int(args[0])
        t = await _to_thread(store.get_tenant, tid)
        sub = await _to_thread(store.get_active_subscription, tid) \
            or await _to_thread(store.latest_subscription, tid)
        plan = await _to_thread(store.get_plan, sub["plan_id"]) if sub else None
        from saas import authz
        usage = await _to_thread(authz.tenant_route_usage, tid)
        members = await _to_thread(store.members_of_tenant, tid)
        plans = await _to_thread(available_plans)
        latest = await _to_thread(store.latest_subscription, tid)
        pending = latest if latest and latest.get("status") == SUB_PENDING else None
        pending_plan = await _to_thread(store.get_plan, pending["plan_id"]) if pending else None
        await _render(event, *tenant_view(t, sub, plan, usage, members, plans,
                                          pending=pending, pending_plan=pending_plan))

    elif action == "approve":
        # activate the customer's requested plan for the plan's own duration
        tid = int(args[0])
        latest = await _to_thread(store.latest_subscription, tid)
        if not latest or latest.get("status") != SUB_PENDING:
            await event.answer("▲ No pending request.", alert=True)
            return
        plan = await _to_thread(store.get_plan, latest["plan_id"])
        days = duration_days(plan)
        await _to_thread(subscriptions.renew_subscription, tid, days=days,
                         plan_id=latest["plan_id"], actor_user_id=ctx.telegram_id)
        plan_name = plan["name"] if plan else "—"
        from saas import notifier
        await notifier.notify_tenant(
            tid, f"✓ **Subscription activated** — plan **{plan_name}** for {days} days.\n"
                 f"▸ Your routes can now be created and resumed.")
        await event.answer(f"✓ Activated {plan_name} {days}d")
        await _dispatch(event, ctx, "tenant", [str(tid)])

    elif action == "reject":
        # decline the pending request — the customer stays on the Free plan
        tid = int(args[0])
        latest = await _to_thread(store.latest_subscription, tid)
        if not latest or latest.get("status") != SUB_PENDING:
            await event.answer("▲ No pending request.", alert=True)
            return
        plan = await _to_thread(store.get_plan, latest["plan_id"])
        await _to_thread(subscriptions.reject_request, tid, actor_user_id=ctx.telegram_id)
        plan_name = plan["name"] if plan else "—"
        from saas import notifier
        await notifier.notify_tenant(
            tid, f"⊘ **Subscription request declined**\n\n"
                 f"Your request for plan **{plan_name}** was not approved.\n"
                 "You can choose a different plan in ◫ Subscription or contact "
                 "the owner for details.")
        await event.answer("⊘ Request rejected")
        await _dispatch(event, ctx, "tenant", [str(tid)])

    elif action in ("renew", "trial"):
        tid, days = int(args[0]), int(args[1]) if len(args) > 1 else 30
        status = SUB_TRIAL if action == "trial" else SUB_ACTIVE
        was_active = await _to_thread(store.get_active_subscription, tid) is not None
        if status == SUB_TRIAL:
            sub_id = await _to_thread(subscriptions.start_trial, tid, days=days,
                                     actor_user_id=ctx.telegram_id)
        else:
            sub_id = await _to_thread(subscriptions.renew_subscription, tid, days=days,
                                      actor_user_id=ctx.telegram_id)
        sub = await _to_thread(store.get_active_subscription, tid)
        plan = await _to_thread(store.get_plan, sub["plan_id"]) if sub else None
        plan_name = plan["name"] if plan else "—"
        verb = ("renewed" if was_active else "activated") if status == SUB_ACTIVE else "started (trial)"
        from saas import notifier
        await notifier.notify_tenant(
            tid, f"✓ **Subscription {verb}** — plan **{plan_name}** for {days} days.\n"
                 f"▸ Your routes can now be created and resumed.")
        await event.answer(f"✓ {verb.title()} {plan_name} {days}d")
        await _dispatch(event, ctx, "tenant", [str(tid)])

    elif action == "assign":
        tid, pid = int(args[0]), int(args[1])
        plan = await _to_thread(store.get_plan, pid)
        if not plan or not plan.get("is_active"):
            await event.answer("✗ Unknown plan", alert=True)
            return
        days = duration_days(plan)                     # the plan's own duration
        await _to_thread(subscriptions.renew_subscription, tid, days=days, plan_id=pid,
                         actor_user_id=ctx.telegram_id)
        from saas import notifier
        await notifier.notify_tenant(
            tid, f"✓ **Subscription activated** — plan **{plan['name']}** for {days} days.\n"
                 f"▸ Your routes can now be created and resumed.")
        await event.answer(f"✓ Assigned {plan['name']} {days}d")
        await _dispatch(event, ctx, "tenant", [str(tid)])

    elif action == "tsusp":
        tid = int(args[0])
        await _to_thread(subscriptions.set_tenant_status, tid, TENANT_SUSPENDED,
                         actor_user_id=ctx.telegram_id)
        await event.answer("▮▮ Customer suspended")
        await _dispatch(event, ctx, "tenant", [str(tid)])

    elif action == "tact":
        tid = int(args[0])
        await _to_thread(subscriptions.set_tenant_status, tid, TENANT_ACTIVE,
                         actor_user_id=ctx.telegram_id)
        await event.answer("▸ Customer activated")
        await _dispatch(event, ctx, "tenant", [str(tid)])

    elif action == "tcancel":
        tid = int(args[0])
        await _to_thread(subscriptions.cancel_subscription, tid, actor_user_id=ctx.telegram_id)
        await event.answer("⊘ Subscription cancelled")
        await _dispatch(event, ctx, "tenant", [str(tid)])

    elif action == "routes":
        detailed = await _to_thread(_db.get_forward_rules_detailed, None)
        from assistant.callbacks import get_chat_name
        from core.client import client
        names = {}
        for r in detailed:
            for cid in (r["source_id"], r["target_id"]):
                if cid not in names:
                    names[cid] = await get_chat_name(client, cid)
        await _render(event, *routes_view(detailed, names))

    elif action == "logs":
        logs = await _to_thread(store.get_audit_logs, None, 30)
        await _render(event, *logs_view(logs))

    elif action == "users":
        users = await _to_thread(_all_users)
        await _render(event, *users_view(users))

    elif action == "ublock":
        uid, blocked = int(args[0]), args[1] == "1"
        await _to_thread(store.update_user_status, uid,
                         USER_BLOCKED if blocked else USER_ACTIVE)
        await _to_thread(store.audit, None, ctx.telegram_id,
                        "user.blocked" if blocked else "user.unblocked",
                        "user", uid)
        auth.invalidate(uid)
        await event.answer("⊘ Blocked" if blocked else "▸ Unblocked")
        await _dispatch(event, ctx, "users", [])

    else:
        await _alert(event, "▲ Unknown action.")


async def _render(event, text, rows):
    text = text if len(text) < 4000 else text[:3990] + "\n…"
    try:
        await event.edit(text, buttons=rows, link_preview=False)
    except Exception as e:
        if "MessageNotModified" in type(e).__name__:
            return
        logger.warning(f"owner dashboard render failed: {type(e).__name__}: {e}")
        try:
            await event.answer("▲ Could not refresh the screen.", alert=True)
        except Exception:
            pass


async def _alert(event, text):
    try:
        await event.answer(text, alert=True)
    except Exception:
        pass
