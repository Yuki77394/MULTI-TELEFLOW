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

# Automatically create a tenant + trial subscription when an unknown Telegram
# user starts the bot (the manual-onboarding flow of the specification).
# With false, unknown users receive the welcome text but no tenant.
SAAS_AUTO_REGISTER = _flag("SAAS_AUTO_REGISTER", "true")

# Days of trial a freshly registered customer gets (0 = start active).
SAAS_TRIAL_DAYS = int(os.getenv("SAAS_TRIAL_DAYS", "0") or 0)

# Name and route limit of the default plan every new customer starts on.
SAAS_DEFAULT_PLAN = os.getenv("SAAS_DEFAULT_PLAN", "Starter").strip() or "Starter"
SAAS_DEFAULT_MAX_ROUTES = int(os.getenv("SAAS_DEFAULT_MAX_ROUTES", "3") or 3)

# Consecutive send failures on one route before it is auto-suspended with a
# "failures" reason (permission loss detection). 0 disables the circuit breaker.
SAAS_ROUTE_FAILURE_THRESHOLD = int(os.getenv("SAAS_ROUTE_FAILURE_THRESHOLD", "10") or 10)

# Callback/command rate limit per user per minute (0 = unlimited).
SAAS_RATE_LIMIT_PER_MINUTE = int(os.getenv("SAAS_RATE_LIMIT_PER_MINUTE", "40") or 40)

# Seconds between subscription-expiry scans (background worker).
SAAS_SCAN_INTERVAL = int(os.getenv("SAAS_SCAN_INTERVAL", "60") or 60)
