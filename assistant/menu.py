from telethon import events
from core.logger import logger
from core.permissions import is_authorized
from core.typography import Button, fit, small_caps

async def is_bot_owner(event):
    """Legacy authorization check (owner + super users). Kept for the
    userbot-side commands and the pre-SaaS dashboard; the SaaS dashboards
    resolve a full AuthContext instead."""
    return await is_authorized(event)

MAIN_MENU_TEXT = (
    "▣ **Welcome to TeleFlow Control Dashboard!**\n\n"
    "Manage your Telegram Channel Automation Platform dynamically. "
    "All changes apply in real-time.\n\n"
    "☞ **Choose an action:**"
)

# Three rows of two buttons. "Manage Chats" (menu:chats_src) is no longer on
# the dashboard; its screens and handlers in assistant/callbacks.py are kept.
# Callback data is unchanged for every button.
MAIN_MENU_BUTTONS = [
    [
        Button.inline("◆ Manage Routes", b"x10:routes:0"),
        Button.inline("◉ Statistics",     b"x10:statsall:7"),
    ],
    [
        Button.inline("⊕ Join Chat",      b"menu:join"),
        Button.inline("⊙ System Status",  b"menu:status"),
    ],
    [
        Button.inline("♛ Super Users",    b"menu:super_users"),
        Button.inline("▣ DB Dashboard",   b"menu:db"),
    ],
]


def dashboard_text():
    """Dashboard caption, widened to the button rows so both share one width."""
    return fit(MAIN_MENU_TEXT, MAIN_MENU_BUTTONS)


# ─── SaaS main menu (role-aware) ───────────────────────────────────────────

SAAS_MENU_TEXT = (
    "▣ **TeleFlow — Your Workspace**\n\n"
    "Create and manage forwarding routes for your channels. "
    "Everything below shows **only your** routes and settings.\n\n"
    "☞ **Choose an action:**"
)

SAAS_CUSTOMER_BUTTONS = [
    [
        Button.inline("◆ My Routes",   b"x10:routes:0"),
        Button.inline("⊕ Add Route",   b"x10:rtadd"),
    ],
    [
        Button.inline("⊕ Join Channel", b"sa:join"),
        Button.inline("◫ Subscription", b"sa:sub"),
    ],
    [
        Button.inline("☰ My Channels", b"sa:channels"),
        Button.inline("◉ Usage",        b"sa:usage"),
    ],
    [
        Button.inline("❔ Help & Setup", b"sa:help"),
        Button.inline("⊙ Status",       b"menu:status"),
    ],
]

# The platform owner's administrative console (own: callbacks re-validate the
# role on every action — ordinary customers can never open it).
SAAS_OWNER_CONSOLE_ROWS = [
    [Button.inline("♛ Owner Console", b"own:menu")],
]


def _owner_contact_rows():
    """Customers' direct line to the developer: the OWNER CONSOLE (and ✉
    Contact Owner) buttons open the owner's private Telegram chat through
    the tg://user?id=OWNER_ID deep link (https://t.me fallback) — never an
    internal dashboard, never another bot. Empty when the owner is not
    configured (the in-bot relay in ◫ Subscription still works)."""
    from saas.dashboard_helpers import owner_chat_url
    url = owner_chat_url()
    if not url:
        return []
    return [[Button.url(small_caps("✉ Contact Owner"), url),
             Button.url(small_caps("♛ Owner Console"), url)]]


def saas_menu_buttons(platform_owner: bool):
    rows = [list(r) for r in SAAS_CUSTOMER_BUTTONS]
    if platform_owner:
        rows.extend([list(r) for r in SAAS_OWNER_CONSOLE_ROWS])
    else:
        rows.extend(_owner_contact_rows())
    return rows


def saas_dashboard_text(platform_owner: bool):
    rows = saas_menu_buttons(platform_owner)
    return fit(SAAS_MENU_TEXT, rows)


async def dashboard_reply(event):
    """(text, rows) for /start — legacy dashboard or the tenant workspace menu."""
    from saas import auth
    ctx = await auth.resolve(event)
    if ctx.legacy:
        return dashboard_text(), MAIN_MENU_BUTTONS
    if not ctx.authorized:
        return None, None
    return saas_dashboard_text(ctx.platform_owner), saas_menu_buttons(ctx.platform_owner)


def register(bot_client):
    @bot_client.on(events.NewMessage(pattern='/start'))
    async def start_handler(event):
        from saas import auth
        ctx = await auth.resolve(event)
        if ctx.legacy:
            if not await is_bot_owner(event):
                logger.warning(f"Unauthorized /start from ID: {event.sender_id}")
                return
            # The dashboard is the only /start reply of the Assistant Bot
            # (commands/start.py stands back whenever an Assistant Bot exists).
            await event.respond(dashboard_text(), buttons=MAIN_MENU_BUTTONS)
            return

        # ── SaaS mode ────────────────────────────────────────────────────────
        if not ctx.authorized:
            from saas.dashboard_helpers import welcome_unregistered
            await welcome_unregistered(event)
            return
        from saas.dashboard_helpers import tenant_welcome
        text, rows = await tenant_welcome(event, ctx)
        # buttons MUST be a keyword argument: Message.respond() forwards its
        # positional arguments to AssistantClient.send_message(), where
        # `buttons` is keyword-only (passing it positionally raises TypeError).
        await event.respond(text, buttons=rows)
