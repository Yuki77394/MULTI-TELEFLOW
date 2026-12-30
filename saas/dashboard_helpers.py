"""
saas/dashboard_helpers.py
────────────────────────
Shared text builders for the SaaS dashboards (customer + owner). Pure
functions where possible so they can be unit-tested without Telegram.

Customer-facing subscription states (exactly five, derived — never stored
as raw DB strings on the customer screens):

  FREE      no subscription row — the default of every new workspace
  PENDING   a plan request is waiting for the owner
  ACTIVE    an activated plan (paid or trial) whose period has not ended
  EXPIRED   the period ended (paid-plan privileges are gone)
  REJECTED  the owner declined the request / stopped the subscription

All owner-contact buttons (✉ Contact Owner and ♛ Owner Console at the top
of the main menu, ✉ Contact Owner on the subscription screen, ✉ Contact
Developer on the purchase screen) share ONE mechanism: the NATIVE Telegram
user-profile button (:meth:`core.typography.Button.user_profile`) built from
the configured ``OWNER_ID`` — it opens the owner's profile directly, with no
URL button and no intermediate message.
"""
import datetime
import time

from core.typography import Button

from saas import store
from saas.store import (SUB_PENDING, SUB_TRIAL, SUB_ACTIVE, SUB_EXPIRED, SUB_REJECTED,
                        SUB_SUSPENDED, SUB_CANCELLED)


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


# Precise internal states — used by the OWNER console only.
SUB_STATES = {
    SUB_PENDING: "◔ Pending",
    SUB_TRIAL: "◔ Trial",
    SUB_ACTIVE: "● Active",
    SUB_EXPIRED: "▲ Expired",
    SUB_REJECTED: "⊘ Rejected",
    SUB_SUSPENDED: "▮▮ Suspended",
    SUB_CANCELLED: "⊘ Cancelled",
    None: "◇ Free",
}


def _expiry_text(sub):
    """Expiry date of an active/trial subscription, or None when not applicable."""
    end = sub.get("current_period_end") if sub else None
    if not end:
        return "no end date" if sub else None
    return datetime.datetime.fromtimestamp(int(end)).strftime("%Y-%m-%d %H:%M UTC")


# ─── customer-facing subscription snapshot ────────────────────────────────

def subscription_snapshot(tenant_id):
    """The workspace's REAL subscription state, derived on the fly so it can
    never disagree with the database (even in the seconds before the expiry
    scanner materializes an ended period). Returns a dict:

      state        free / pending / active / expired / rejected / suspended
      label        the five customer-facing states (◇ Free, ◔ Pending,
                   ● Active, ▲ Expired, ⊘ Rejected; ▮▮ Suspended only when
                   the operator explicitly suspends)
      plan_name    plan on the ACTIVE row, else "Free"
      expiry       expiry line for the active plan, else None
      requested    "1 Month ($4.29)" while a request is pending, else None
      can_forward  True only with an activated, unexpired plan
    """
    if tenant_id is None:
        return {"state": "free", "label": "◇ Free", "plan_name": "Free",
                "expiry": None, "requested": None, "can_forward": False}

    active = store.get_active_subscription(tenant_id)      # trial / active row
    latest = store.latest_subscription(tenant_id) or {}
    now = int(time.time())

    if active and active.get("current_period_end") is not None \
            and int(active["current_period_end"]) < now:
        active = None        # period over — the scanner materializes the row soon

    if active:
        plan = store.get_plan(active["plan_id"]) or {}
        state, label, plan_name = "active", "● Active", plan.get("name") or "—"
        expiry = _expiry_text(active)
    else:
        st = latest.get("status")
        plan_name, expiry = "Free", None
        if st == SUB_PENDING:
            state, label = "pending", "◔ Pending"
        elif st in (SUB_REJECTED, SUB_CANCELLED):
            state, label = "rejected", "⊘ Rejected"
        elif st == SUB_SUSPENDED:
            state, label = "suspended", "▮▮ Suspended"
        elif st in (SUB_EXPIRED, SUB_ACTIVE, SUB_TRIAL):
            # expired — or an active/trial row whose period has just ended and
            # that the expiry scanner has not materialized yet
            state, label = "expired", "▲ Expired"
        else:
            state, label = "free", "◇ Free"

    requested = None
    if state == "pending":
        req = store.get_plan(latest.get("plan_id")) or {}
        if req:
            requested = req.get("name", "—")
            if req.get("price_note"):
                requested += f" ({req['price_note']})"

    return {"state": state, "label": label, "plan_name": plan_name,
            "expiry": expiry, "requested": requested,
            "can_forward": state == "active"}


def subscription_line(tenant_id, with_plan=True):
    """One-line subscription status reused by every customer screen (main
    dashboard, Usage, Routes, Status) so they can never disagree."""
    snap = subscription_snapshot(tenant_id)
    line = snap["label"]
    if with_plan and snap["state"] == "active":
        line += f" — {snap['plan_name']}"
    return line


# ─── contact owner / developer (one mechanism everywhere) ──────────────────

_owner_profile_id_cache = None


def clear_owner_profile_cache():
    """Drop the cached owner-id lookup (test isolation)."""
    global _owner_profile_id_cache
    _owner_profile_id_cache = None


def _cached_owner_profile_id():
    """The owner's numeric id if it is already known without a lookup
    (numeric OWNER_ID, or a previous successful username resolution)."""
    import config
    owner_id = getattr(config, "OWNER_ID", None)
    if isinstance(owner_id, int):
        return owner_id
    return _owner_profile_id_cache


async def resolve_owner_profile_id():
    """The owner's numeric Telegram id for the native profile buttons:
    OWNER_ID when numeric, otherwise looked up from OWNER_ID/OWNER_USERNAME
    through the shared account (cached). None when not configured or the
    lookup fails — callers then fall back to the in-bot relay."""
    global _owner_profile_id_cache
    cached = _cached_owner_profile_id()
    if cached is not None:
        return cached
    import config
    username = (str(getattr(config, "OWNER_ID", None) or "").strip().lstrip("@")) or \
        (getattr(config, "OWNER_USERNAME", "") or "").strip().lstrip("@")
    if not username:
        return None
    try:
        from core.client import client
        entity = await client.get_entity(username)
        _owner_profile_id_cache = int(entity.id)
        return _owner_profile_id_cache
    except Exception:
        return None


def _profile_button(label, user_id, style=Button.SUCCESS):
    """A native user-profile button (green — customer assistance)."""
    return Button.user_profile(label, user_id, style=style)


async def owner_contact_rows():
    """The customers' direct line to the developer — ONE row at the top of
    the main menu: ✉ Contact Owner and ♛ Owner Console open the owner's
    Telegram profile natively. Single relay button when the owner is not
    resolvable on this deployment."""
    uid = await resolve_owner_profile_id()
    if uid:
        return [[_profile_button("✉ Contact Owner", uid),
                 _profile_button("♛ Owner Console", uid)]]
    return [[Button.inline("✉ Contact Owner", b"sa:contact")]]


async def contact_owner_rows():
    """The ✉ Contact Owner button of the subscription screen: opens the
    owner's profile natively; in-bot relay fallback."""
    uid = await resolve_owner_profile_id()
    if uid:
        return [[_profile_button("✉ Contact Owner", uid)]]
    return [[Button.inline("✉ Contact Owner", b"sa:contact")]]


async def contact_developer_rows():
    """The ✉ Contact Developer button of the purchase screen: opens the
    owner's (developer's) profile natively; in-bot relay fallback."""
    uid = await resolve_owner_profile_id()
    if uid:
        return [[_profile_button("✉ Contact Developer", uid)]]
    return [[Button.inline("✉ Contact Developer", b"sa:contact")]]


def available_plans():
    """Plans a customer can be assigned (the owner's internal plan is hidden)."""
    return [p for p in store.list_plans(active_only=True) if p.get("name") != "Internal"]


def subscription_view(ctx, contact_rows=None):
    """(text, rows) for the customer subscription screen.

    Shows the workspace's REAL state: the current plan (Free until a
    subscription is activated), one of the five clear subscription states,
    the expiry date when applicable and the requested plan while a request
    is pending. ◆ My Routes was replaced by ◆ PLAN — route
    management stays in the main dashboard.
    """
    snap = subscription_snapshot(ctx.tenant_id)
    tenant = ctx.tenant or {}
    from saas import authz
    usage = authz.tenant_route_usage(ctx.tenant_id) if ctx.tenant_id is not None \
        else {"routes": 0, "active": 0, "limit": None}

    lines = [
        "◫ **Subscription**",
        "",
        f"◈ **Current Plan:** {snap['plan_name']}",
        f"◫ **Subscription Status:** {snap['label']}",
    ]
    if snap["expiry"]:
        lines.append(f"◷ **Expiry Date:** {snap['expiry']}")
    if snap["requested"]:
        lines.append(f"◈ **Requested Plan:** {snap['requested']}")
    lines += [
        "",
        f"▣ **Workspace:** {tenant.get('name', '—')}",
        f"◆ **Routes:** {usage['active']} active / {usage['routes']} total"
        + (f" (plan limit {usage['limit']})" if usage["limit"] is not None else ""),
        "",
    ]
    if snap["can_forward"]:
        lines.append("✓ Forwarding is enabled on your active routes.")
    else:
        lines.append("▲ Forwarding is **not enabled** on this workspace. Open "
                     "◆ PLAN below, choose a plan and contact "
                     "the owner to activate it.")

    if contact_rows is None:
        contact_rows = [[Button.inline("✉ Contact Owner", b"sa:contact")]]
    rows = [
        [Button.inline("◉ Usage", b"sa:usage"),
         Button.inline("◆ PLAN", b"sa:plans")],
        contact_rows[0],
        [Button.inline("◄ Main Menu", b"menu:back")],
    ]
    return "\n".join(lines), rows


# ─── plan selection screens ────────────────────────────────────────────────

def plans_view(plans=None):
    """(text, rows) for the ◆ Subscription Plans screen: one inline button per
    purchasable plan (name + price), exactly as configured in
    saas.plan_catalog."""
    if plans is None:
        from saas.plan_catalog import purchasable_plans
        plans = purchasable_plans()
    lines = [
        "◆ **Subscription Plans**",
        "",
        "Choose a plan to activate forwarding on your workspace:",
        "",
    ]
    rows = []
    for p in plans:
        price = p.get("price_note") or "—"
        rows.append([Button.inline(f"◆ {p['name']} — {price}",
                                   f"sa:plan:{p['id']}".encode(),
                                   style=Button.SUCCESS)])     # request plan
    lines.append("_Selecting a plan does not activate it — the developer "
                 "activates your subscription manually after purchase._")
    rows.append([Button.inline("◫ Back to Subscription", b"sa:sub")])
    rows.append([Button.inline("◄ Main Menu", b"menu:back")])
    return "\n".join(lines), rows


def purchase_view(plan, contact_rows=None):
    """(text, rows) after a customer selected a plan: purchase instructions
    with the dynamically-selected plan name and price, ✉ Contact Developer
    (direct private chat with the owner) and ◀ Back to Plans."""
    name = plan.get("name", "—")
    price = plan.get("price_note") or "—"
    text = (
        "◆ **Subscription Purchase**\n\n"
        f"◈ **You have selected:** {name}\n"
        f"◇ **Price:** {price}\n\n"
        "To purchase this subscription and activate forwarding on your "
        "workspace, please contact our developer directly.\n\n"
        "Our developer will assist you with the purchase process and "
        "manually activate your subscription.\n\n"
        "Click the button below to contact the developer."
    )
    if contact_rows is None:
        contact_rows = [[Button.inline("✉ Contact Developer", b"sa:contact")]]
    rows = [contact_rows[0],
            [Button.inline("◀ Back to Plans", b"sa:plans")]]
    return text, rows


def contact_request_text(ctx):
    user = ctx.user or {}
    name = user.get("first_name") or user.get("username") or "—"
    uname = f" (@{user['username']})" if user.get("username") else ""
    tenant = ctx.tenant or {}
    return ("✉ **Subscription request**\n\n"
            f"▣ **User:** {name}{uname}\n"
            f"♙ **ID:** `{ctx.telegram_id}`\n"
            f"☰ **Workspace:** {tenant.get('name', '—')} (`#{ctx.tenant_id}`)\n\n"
            "Open ♛ Owner Console → ✉ Requests to approve or reject.")


def usage_view(tenant_id, days=7):
    """(text, rows) for the customer usage screen."""
    from database import extensions as _ext
    summary = _ext.get_tenant_stats_summary(tenant_id, days)
    tot = summary["total"]
    lines = [
        f"◉ **Usage — last {days} days**",
        "",
        f"◫ **Subscription:** {subscription_line(tenant_id)}",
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
    "◫ Forwarding requires an active plan: see ◫ Subscription → "
    "◆ PLAN, then ✉ Contact Owner to purchase and activate it.\n\n"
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
    from assistant.menu import SAAS_MENU_TEXT, saas_menu_buttons
    from core.typography import fit
    rows = await saas_menu_buttons(ctx.platform_owner)
    text = SAAS_MENU_TEXT
    if not ctx.platform_owner:
        # the dashboard communicates the workspace's subscription state
        text = text.replace("☞ **Choose an action:**",
                            f"◫ **Subscription:** {subscription_line(ctx.tenant_id)}"
                            "\n\n☞ **Choose an action:**")
    hint = None
    if not ctx.platform_owner and not ctx.subscription_ok:
        hint = ("☞ **Next:** ◫ Subscription → ◆ PLAN to choose a "
                "plan, then ✉ Contact Owner to activate forwarding.\n\n"
                "☞ **Choose an action:**")
    else:
        onboard = store.get_onboarding(ctx.tenant_id)
        if onboard and onboard.get("step") != "done":
            hint = ("☞ **Start with ⊕ Join Channel / ⊕ Add Route** (see ❔ Help & "
                    "Setup for the channel setup steps).\n\n☞ **Choose an action:**")
    if hint:
        text = text.replace("☞ **Choose an action:**", hint)
    return fit(text, rows), rows


async def welcome_unregistered(event):
    """Reply for unknown users when auto-registration is disabled."""
    await event.respond(
        "▣ **TeleFlow**\n\n"
        "This is a private forwarding service. Your Telegram account is not "
        "registered yet — please contact the operator to get access.",
        link_preview=False)
