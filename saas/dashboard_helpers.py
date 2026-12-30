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
from saas.store import SUB_TRIAL, SUB_ACTIVE, SUB_EXPIRED, SUB_SUSPENDED, SUB_CANCELLED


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
    SUB_TRIAL: "◔ Trial",
    SUB_ACTIVE: "● Active",
    SUB_EXPIRED: "▲ Expired",
    SUB_SUSPENDED: "▮▮ Suspended",
    SUB_CANCELLED: "⊘ Cancelled",
    None: "⊘ None",
}


def subscription_view(ctx):
    """(text, rows) for the customer subscription screen."""
    sub = ctx.subscription
    tenant = ctx.tenant or {}
    plan = store.get_plan(sub["plan_id"]) if sub else None
    from saas import authz
    usage = authz.tenant_route_usage(ctx.tenant_id)
    status = SUB_STATES.get(sub.get("status") if sub else None, sub.get("status") if sub else "None")
    lines = [
        "◫ **Subscription**",
        "",
        f"▣ **Workspace:** {tenant.get('name', '—')}",
        f"▣ **Account status:** {'● active' if ctx.tenant_active else '▲ ' + str(tenant.get('status'))}",
        f"◫ **Subscription:** {status}",
        f"◈ **Plan:** {plan.get('name') if plan else '—'}"
        + (f" — {plan.get('price_note')}" if plan and plan.get("price_note") else ""),
        f"◷ **Period:** {fmt_period(sub)}",
        "",
        f"◆ **Routes:** {usage['active']} active / {usage['routes']} total"
        + (f" (plan limit {usage['limit']})" if usage["limit"] is not None else ""),
    ]
    if ctx.subscription_ok:
        lines.append("")
        lines.append("✓ Forwarding is enabled on your routes.")
    else:
        lines.append("")
        lines.append("▲ Your routes are **paused** (data preserved). They resume "
                     "automatically after renewal.")
    rows = [
        [Button.inline("◉ Usage", b"sa:usage"), Button.inline("◆ My Routes", b"x10:routes:0")],
        [Button.inline("◄ Main Menu", b"menu:back")],
    ]
    return "\n".join(lines), rows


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
    "1 ▸ Add the TeleFlow account (ask the operator for its @username) to your "
    "**source** channel — as a normal member is enough for public channels; for "
    "private channels invite it like any subscriber.\n"
    "2 ▸ Add it to your **target** channel and grant it the rights it needs:\n"
    "     • Forwarding → admin with **Post Messages** (broadcast channels) or "
    "member (groups)\n"
    "     • Edit/Delete sync → it edits/deletes only its own copies\n"
    "     • Pin sync → admin with **Pin Messages**\n"
    "3 ▸ Tap **⊕ Add Route** and send the source and target IDs "
    "(`-100…` numbers or @usernames) — TeleFlow validates access before creating.\n"
    "4 ▸ Open the route to configure filters, text, buttons, sync — everything "
    "is optional.\n\n"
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
    onboard = store.get_onboarding(ctx.tenant_id)
    text = saas_dashboard_text(ctx.platform_owner)
    if onboard and onboard.get("step") != "done":
        text = text.replace("☞ **Choose an action:**",
                            "☞ **Start with ⊕ Add Route** (see ❔ Help & Setup for the "
                            "channel setup steps).\n\n☞ **Choose an action:**")
    return text, saas_menu_buttons(ctx.platform_owner)


async def welcome_unregistered(event):
    """Reply for unknown users when auto-registration is disabled."""
    await event.respond(
        "▣ **TeleFlow**\n\n"
        "This is a private forwarding service. Your Telegram account is not "
        "registered yet — please contact the operator to get access.",
        link_preview=False)
