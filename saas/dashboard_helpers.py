"""
saas/dashboard_helpers.py
────────────────────────
Shared text builders for the SaaS dashboards (customer + owner). Pure
functions where possible so they can be unit-tested without Telegram.
"""
import datetime
import time

from core.typography import Button

from saas import store
from saas.store import (SUB_PENDING, SUB_TRIAL, SUB_ACTIVE, SUB_EXPIRED, SUB_SUSPENDED,
                        SUB_CANCELLED)


def fmt_period(sub):
    if not sub:
        return "—"
    end = sub.get("current_period_end")
    if not end:
        return "active (no end date)"
    remaining = int(end) - int(time.time())
    if remaining <= 0:
        return f"ended {datetime.datetime.fromtimestamp(int(end)).strftime('%Y-%m-%d')}"
    days = remaining // 86400
    hrs = (remaining % 86400) // 3600
    return f"{days}d {hrs}h left (until {datetime.datetime.fromtimestamp(int(end)).strftime('%Y-%m-%d %H:%M')} UTC)"


SUB_STATES = {
    SUB_PENDING: "◔ Pending",
    SUB_TRIAL: "◔ Trial",
    SUB_ACTIVE: "● Active",
    SUB_EXPIRED: "▲ Expired",
    SUB_SUSPENDED: "▮▮ Suspended",
    SUB_CANCELLED: "⊘ Cancelled",
    None: "⊘ None",
}


def _expiry_text(sub):
    """Expiry date of an active/trial subscription, or None when not applicable."""
    end = sub.get("current_period_end") if sub else None
    if not end:
        return "no end date" if sub else None
    return datetime.datetime.fromtimestamp(int(end)).strftime("%Y-%m-%d %H:%M UTC")


def available_plans():
    """Plans a customer can be assigned (the owner's internal plan is hidden)."""
    return [p for p in store.list_plans(active_only=True) if p.get("name") != "Internal"]


def subscription_view(ctx, contact_rows=None, plans=None):
    """(text, rows) for the customer subscription screen.

    Shows the ACTUAL state: the current plan (Free when nothing is active),
    the subscription status (Pending / Not Subscribed / Active / Trial /
    Expired / Suspended / Cancelled), the expiry date when applicable, and the
    plans the owner can assign. ``contact_rows`` is the Contact Owner button
    (a t.me link when the owner's username is known, otherwise a relay button).
    """
    active = ctx.subscription                     # trial / active row, or None
    latest = store.latest_subscription(ctx.tenant_id) if ctx.tenant_id is not None else None
    tenant = ctx.tenant or {}
    from saas import authz
    usage = authz.tenant_route_usage(ctx.tenant_id) if ctx.tenant_id is not None \
        else {"routes": 0, "active": 0, "limit": None}

    if active:
        plan = store.get_plan(active["plan_id"])
        plan_name = plan.get("name") if plan else "—"
        status = SUB_STATES.get(active.get("status"), active.get("status"))
    else:
        plan_name = "Free"
        status = SUB_STATES.get(latest.get("status")) if latest else "⊘ Not subscribed"

    lines = [
        "◫ **Subscription**",
        "",
        f"◈ **Current Plan:** {plan_name}",
        f"◫ **Subscription Status:** {status}",
    ]
    expiry = _expiry_text(active)
    if expiry is not None:                        # only when applicable
        lines.append(f"◷ **Expiry Date:** {expiry}")
    lines += [
        "",
        f"▣ **Workspace:** {tenant.get('name', '—')}",
        f"◆ **Routes:** {usage['active']} active / {usage['routes']} total"
        + (f" (plan limit {usage['limit']})" if usage["limit"] is not None else ""),
        "",
    ]
    if active:
        lines.append("✓ Forwarding is enabled on your active routes.")
    else:
        lines.append("▲ Forwarding is **not enabled** on this workspace. Choose a plan below "
                     "and contact the owner to activate it.")

    plans = plans if plans is not None else available_plans()
    if plans:
        lines += ["", "◈ **Available Plans:**"]
        for p in plans:
            note = f" — {p['price_note']}" if p.get("price_note") else ""
            lines.append(f"• {p['name']}: up to {p['max_routes']} routes{note}")

    if contact_rows is None:
        contact_rows = [[Button.inline("✉ Contact Owner", b"sa:contact")]]
    rows = [
        [Button.inline("◉ Usage", b"sa:usage"), Button.inline("◆ My Routes", b"x10:routes:0")],
        contact_rows[0],
        [Button.inline("◄ Main Menu", b"menu:back")],
    ]
    return "\n".join(lines), rows


# ─── Contact Owner ─────────────────────────────────────────────────────────

async def resolve_owner_username():
    """The owner's @username for a t.me link: OWNER_USERNAME when configured,
    otherwise looked up through the shared account from OWNER_ID (cached)."""
    import config
    username = (getattr(config, "OWNER_USERNAME", "") or "").strip().lstrip("@")
    if username:
        return username
    username = store.get_meta("owner_username") or None
    if username:
        return username
    owner_id = getattr(config, "OWNER_ID", None)
    if not isinstance(owner_id, int):
        return None
    try:
        from core.client import client
        entity = await client.get_entity(owner_id)
        username = getattr(entity, "username", None)
        if username:
            store.set_meta("owner_username", username)
            return username
    except Exception:
        pass
    return None


async def contact_owner_rows():
    """The Contact Owner button: a direct t.me conversation link when the
    owner's username is known, otherwise a button that relays the request."""
    from core import typography
    username = await resolve_owner_username()
    if username:
        return [[Button.url(typography.small_caps("✉ Contact Owner"), f"https://t.me/{username}")]]
    return [[Button.inline("✉ Contact Owner", b"sa:contact")]]


def contact_request_text(ctx):
    user = ctx.user or {}
    name = user.get("first_name") or user.get("username") or "—"
    uname = f" (@{user['username']})" if user.get("username") else ""
    tenant = ctx.tenant or {}
    return ("✉ **Subscription request**\n\n"
            f"▣ **User:** {name}{uname}\n"
            f"♙ **ID:** `{ctx.telegram_id}`\n"
            f"☰ **Workspace:** {tenant.get('name', '—')} (`#{ctx.tenant_id}`)\n\n"
            "Open ♛ Owner Console → Customers to approve, assign a plan or start a trial.")


def usage_view(tenant_id, days=7):
    """(text, rows) for the customer usage screen."""
    from database import extensions as _ext
    summary = _ext.get_tenant_stats_summary(tenant_id, days)
    tot = summary["total"]
    lines = [
        f"◉ **Usage — last {days} days**",
        "",
        f"✓ Sent: **{tot['sent']}**  ·  ✗ Failed: **{tot['failed']}**  ·  ▸ Skipped: **{tot['skipped']}**",
        f"Success rate: **{tot['success_rate'] if tot['success_rate'] is not None else '—'}%**",
    ]
    if summary["per_route"]:
        lines.append("")
        lines.append("**Per route:**")
        for b in summary["per_route"][:10]:
            rate = f"{b['success_rate']}%" if b.get("success_rate") is not None else "—"
            lines.append(f"• `{b['source_id']}` ➜ `{b['target_id']}`: ✓ {b['sent']} ✗ {b['failed']} ({rate})")
    daily = summary.get("daily") or {}
    if daily:
        lines.append("")
        lines.append("**Daily:**")
        for day, v in list(daily.items())[-7:]:
            lines.append(f"• {day}: ✓ {v['sent']} ✗ {v['failed']} ▸ {v['skipped']}")
    rows = [
        [Button.inline("7 days", b"sa:usage:7"), Button.inline("30 days", b"sa:usage:30"),
         Button.inline("365 days", b"sa:usage:365")],
        [Button.inline("◫ Subscription", b"sa:sub")],
        [Button.inline("◄ Main Menu", b"menu:back")],
    ]
    return "\n".join(lines), rows


HELP_TEXT = (
    "❔ **Help & Onboarding**\n\n"
    "TeleFlow forwards messages from your **source** channel to your **target** "
    "channel through one shared, operator-managed Telegram account.\n\n"
    "☰ **Setup in 4 steps**\n"
    "1 ▸ Tap **⊕ Join Channel** and send the channel's **invite link** "
    "(`https://t.me/+…`), its **@username** (public channels) or its ID — the "
    "TeleFlow account joins and the channel is saved under ☰ My Channels. "
    "Private channels have no username, so use their invite link.\n"
    "2 ▸ In the **target** channel, grant the account the rights it needs:\n"
    "     • Forwarding → admin with **Post Messages** (broadcast channels) or "
    "member (groups)\n"
    "     • Edit/Delete sync → it edits/deletes only its own copies\n"
    "     • Pin sync → admin with **Pin Messages**\n"
    "3 ▸ Tap **⊕ Add Route** (or ◆ Use as Source / ◎ Use as Target in ☰ My Channels) "
    "and send source and target — IDs, @usernames or invite links all work; "
    "TeleFlow validates access before creating.\n"
    "4 ▸ Open the route to configure filters, text, buttons, sync — everything "
    "is optional.\n\n"
    "◫ Forwarding requires an active plan: see ◫ Subscription → ✉ Contact Owner.\n\n"
    "ℹ Only the permissions a feature needs are ever requested. Your data "
    "(routes, settings, mappings, statistics) is isolated to your workspace."
)


def help_view():
    rows = [
        [Button.inline("⊕ Add Route", b"x10:rtadd"), Button.inline("◆ My Routes", b"x10:routes:0")],
        [Button.inline("◄ Main Menu", b"menu:back")],
    ]
    return HELP_TEXT, rows


async def tenant_welcome(event, ctx):
    """(text, rows) reply for an authenticated SaaS user pressing /start."""
    from assistant.menu import saas_dashboard_text, saas_menu_buttons
    text = saas_dashboard_text(ctx.platform_owner)
    hint = None
    if not ctx.platform_owner and not ctx.subscription_ok:
        hint = ("☞ **Next:** ⊕ Join Channel to connect your channels, then ◫ Subscription → "
                "✉ Contact Owner to get a plan.\n\n☞ **Choose an action:**")
    else:
        onboard = store.get_onboarding(ctx.tenant_id)
        if onboard and onboard.get("step") != "done":
            hint = ("☞ **Start with ⊕ Join Channel / ⊕ Add Route** (see ❔ Help & Setup for "
                    "the channel setup steps).\n\n☞ **Choose an action:**")
    if hint:
        text = text.replace("☞ **Choose an action:**", hint)
    return text, saas_menu_buttons(ctx.platform_owner)


async def welcome_unregistered(event):
    """Reply for unknown users when auto-registration is disabled."""
    await event.respond(
        "▣ **TeleFlow**\n\n"
        "This is a private forwarding service. Your Telegram account is not "
        "registered yet — please contact the operator to get access.",
        link_preview=False)
