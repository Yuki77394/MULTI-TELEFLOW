import os
import time
from dotenv import load_dotenv

# Record start time for uptime tracking
START_TIME = time.time()

# Load variables from .env file
load_dotenv()

API_ID = os.getenv("API_ID")
if API_ID:
    try:
        API_ID = int(API_ID)
    except ValueError:
        pass

API_HASH = os.getenv("API_HASH")
SESSION_STRING = os.getenv("SESSION_STRING")

# OWNER_ID can be integer user ID, or string username, or None
OWNER_ID = os.getenv("OWNER_ID")
if OWNER_ID:
    try:
        OWNER_ID = int(OWNER_ID)
    except ValueError:
        pass

# Owner's Telegram @username (with or without @). HTTPS fallback
# (https://t.me/<username>) for the direct owner-chat buttons when OWNER_ID
# is not a numeric id. Optional.
OWNER_USERNAME = os.getenv("OWNER_USERNAME", "").strip().lstrip("@")

# Bot Token for Assistant
BOT_TOKEN = os.getenv("BOT_TOKEN")

# Auto-react to the UserBot's own copied/forwarded messages in target
# channels (3 reactions if the account has Telegram Premium, else 1).
# Set AUTO_REACT_ENABLED=false in .env to turn this off.
AUTO_REACT_ENABLED = os.getenv("AUTO_REACT_ENABLED", "true").strip().lower() not in ("false", "0", "no")

# ── SaaS control layer ────────────────────────────────────────────────────────
# SAAS_ENABLED=false restores the exact pre-SaaS single-tenant behaviour
# (no tenant scoping, old authorization semantics). The SaaS tables are still
# created, but never bootstrapped, so the engine and dashboard act exactly as
# the original TeleFlow.
def _flag(name, default):
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")

SAAS_ENABLED = _flag("SAAS_ENABLED", "true")

# Automatically create a workspace (tenant) when an unknown Telegram user
# starts the bot. The workspace starts on the FREE plan (no subscription row):
# customers request a plan themselves (Subscription → Subscription Plans);
# only the owner approves, assigns or extends plans (Owner Console).
# false = invite-only.
SAAS_AUTO_REGISTER = _flag("SAAS_AUTO_REGISTER", "true")

# Name and route limit of the default plan the owner's quick "Approve 30d"
# action assigns. The six purchasable plans (names, durations, prices, route
# limits) are configured centrally in saas/plan_catalog.py.
SAAS_DEFAULT_PLAN = os.getenv("SAAS_DEFAULT_PLAN", "Starter").strip() or "Starter"
SAAS_DEFAULT_MAX_ROUTES = int(os.getenv("SAAS_DEFAULT_MAX_ROUTES", "3") or 3)

# Consecutive send failures on one route before it is auto-suspended with a
# "failures" reason (permission loss detection). 0 disables the circuit breaker.
SAAS_ROUTE_FAILURE_THRESHOLD = int(os.getenv("SAAS_ROUTE_FAILURE_THRESHOLD", "10") or 10)

# Callback/command rate limit per user per minute (0 = unlimited).
SAAS_RATE_LIMIT_PER_MINUTE = int(os.getenv("SAAS_RATE_LIMIT_PER_MINUTE", "40") or 40)

# Seconds between subscription-expiry scans (background worker).
SAAS_SCAN_INTERVAL = int(os.getenv("SAAS_SCAN_INTERVAL", "60") or 60)
