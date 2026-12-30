"""
saas/auth.py
────────────
Identity resolution for every Assistant-Bot interaction.

An incoming Telegram user (identified by ``event.sender_id`` — their personal
account, never a session) is resolved to an :class:`AuthContext`:

  * the SaaS user record (role, status),
  * their active tenant (first membership; the platform owner also keeps the
    owner tenant),
  * the effective tenant state (account + subscription).

Legacy mode: when the SaaS layer is not bootstrapped (fresh install with
SAAS_ENABLED=false, or the pre-SaaS test-suite mode) the context degrades to
the original TeleFlow authorization (owner + super users) with ``legacy=True``
so every existing screen keeps working exactly as before.
"""
import time

from core.logger import logger
from saas import store
from saas.store import ROLE_OWNER, USER_ACTIVE, TENANT_ACTIVE

# Short-lived cache of resolved identities (invalidated on writes that matter).
_CTX_TTL = 5.0
_cache = {}          # telegram_id -> (expires_monotonic, AuthContext)


class PermissionDenied(Exception):
    """Raised by guards; callers turn it into a Telegram alert."""


class AuthContext:
    __slots__ = ("user", "tenant_id", "platform_owner", "tenant", "subscription",
                 "legacy", "authorized", "reason")

    def __init__(self, user=None, tenant_id=None, platform_owner=False, tenant=None,
                 subscription=None, legacy=False, authorized=False, reason=None):
        self.user = user                      # saas_users row or None (legacy)
        self.tenant_id = tenant_id            # active tenant id or None
        self.platform_owner = platform_owner  # platform operator (ROLE_OWNER)
        self.tenant = tenant                  # saas_tenants row or None
        self.subscription = subscription      # effective subscription row or None
        self.legacy = legacy                  # True → pre-SaaS behaviour
        self.authorized = authorized
        self.reason = reason

    @property
    def telegram_id(self):
        if self.user:
            return self.user["telegram_id"]
        return None

    @property
    def tenant_active(self):
        return bool(self.tenant) and self.tenant.get("status") == TENANT_ACTIVE

    @property
    def subscription_ok(self):
        """True when the tenant may operate routes (subscription not expired)."""
        if self.legacy or self.platform_owner:
            return True
        if not self.tenant_active:
            return False
        sub = self.subscription
        if not sub:
            return False
        if sub.get("status") not in (store.SUB_TRIAL, store.SUB_ACTIVE):
            return False
        end = sub.get("current_period_end")
        return end is None or int(end) >= int(time.time())


def invalidate(user_id=None):
    """Drop cached contexts (after role/subscription/tenant writes)."""
    if user_id is None:
        _cache.clear()
    else:
        _cache.pop(int(user_id), None)


async def _legacy_check(event) -> bool:
    """Original TeleFlow authorization (owner + super users + outgoing)."""
    from core.permissions import is_authorized
    return await is_authorized(event)


async def resolve(event, register_unknown=None) -> AuthContext:
    """Resolve the sender of a bot event to an AuthContext.

    ``register_unknown``: None → use config.SAAS_AUTO_REGISTER; explicit bool
    overrides (used by /start onboarding). Never raises.
    """
    sender_id = getattr(event, "sender_id", None)
    if not sender_id:
        sender = None
        try:
            sender = await event.get_sender()
        except Exception:
            sender = None
        sender_id = getattr(sender, "id", None)
    if not sender_id:
        return AuthContext(authorized=False, reason="unknown sender")

    now = time.monotonic()
    hit = _cache.get(int(sender_id))
    if hit and hit[0] > now:
        return hit[1]

    ctx = await _resolve_uncached(event, int(sender_id), register_unknown)
    _cache[int(sender_id)] = (now + _CTX_TTL, ctx)
    return ctx


async def _resolve_uncached(event, sender_id, register_unknown) -> AuthContext:
    import config

    # ── legacy mode ─────────────────────────────────────────────────────────
    if not store.is_bootstrapped() or not getattr(config, "SAAS_ENABLED", True):
        ok = await _legacy_check(event)
        return AuthContext(legacy=True, authorized=ok,
                           reason=None if ok else "unauthorized (legacy mode)")

    # ── SaaS mode ───────────────────────────────────────────────────────────
    user = store.get_user(sender_id)
    if user is None:
        allow = (register_unknown if register_unknown is not None
                 else getattr(config, "SAAS_AUTO_REGISTER", True))
        if not allow:
            return AuthContext(authorized=False, reason="not registered")
        user = register_customer(sender_id,
                                 username=_sender_username(event),
                                 first_name=_sender_first_name(event))
        if user is None:
            return AuthContext(authorized=False, reason="registration failed")
    else:
        try:
            store.touch_user(sender_id, username=_sender_username(event),
                             first_name=_sender_first_name(event))
        except Exception:
            pass

    if user.get("status") != USER_ACTIVE:
        return AuthContext(user=user, authorized=False, reason="account blocked")

    memberships = store.memberships_of_user(sender_id)
    platform_owner = user.get("role") == ROLE_OWNER

    # active tenant = owner tenant for the platform owner, else first membership
    tenant_id = None
    if platform_owner:
        tenant_id = store.owner_tenant_id() or (memberships[0]["tenant_id"] if memberships else None)
    if tenant_id is None and memberships:
        for m in memberships:
            t = store.get_tenant(m["tenant_id"])
            if t and t.get("status") == TENANT_ACTIVE:
                tenant_id = m["tenant_id"]
                break
        if tenant_id is None:
            tenant_id = memberships[0]["tenant_id"]

    tenant = store.get_tenant(tenant_id) if tenant_id else None
    sub = store.get_active_subscription(tenant_id) if tenant_id else None
    authorized = tenant is not None
    return AuthContext(user=user, tenant_id=tenant_id, platform_owner=platform_owner,
                       tenant=tenant, subscription=sub, legacy=False, authorized=authorized,
                       reason=None if authorized else "no tenant")


def register_customer(telegram_id, username=None, first_name=None, name=None):
    """Create a personal tenant + membership + default subscription for a new
    customer. Returns the user row, or None when the user already existed."""
    if store.get_user(telegram_id):
        return None
    label = name or (first_name or username or f"customer {telegram_id}")
    user = store.upsert_user(telegram_id, username=username, first_name=first_name,
                             role=store.ROLE_CUSTOMER, status=USER_ACTIVE)
    tenant_id = store.create_tenant(f"{label} — tenant #{telegram_id}")
    store.add_membership(telegram_id, tenant_id, role="admin")
    store.ensure_default_plans()
    plan = store.get_plan_by_name(_default_plan_name()) or store.create_plan(_default_plan_name())
    trial_days = int(getattr(__import__("config"), "SAAS_TRIAL_DAYS", 0) or 0)
    now = int(time.time())
    if trial_days > 0:
        store.create_subscription(tenant_id, plan["id"], status=store.SUB_TRIAL,
                                  period_start=now, period_end=now + trial_days * 86400)
    else:
        store.create_subscription(tenant_id, plan["id"], status=store.SUB_ACTIVE,
                                  period_start=now, period_end=None)
    store.set_onboarding(tenant_id, "welcome")
    store.audit(tenant_id, telegram_id, "customer.registered",
                details=f"tenant #{tenant_id} created on plan {plan['name']}")
    invalidate(telegram_id)
    return user


def _default_plan_name():
    import config
    return getattr(config, "SAAS_DEFAULT_PLAN", "Starter")


def _sender_username(event):
    sender = getattr(event, "sender", None)
    return getattr(sender, "username", None) if sender else None


def _sender_first_name(event):
    sender = getattr(event, "sender", None)
    if sender is None:
        try:
            sender = getattr(event, "_sender", None)
        except Exception:
            sender = None
    return getattr(sender, "first_name", None) if sender else None


# ─── rate limiting ─────────────────────────────────────────────────────────

_rate = {}            # telegram_id -> (window_start, count)


def rate_limit(telegram_id, limit_per_minute=None) -> bool:
    """True when the action is allowed. Simple fixed-window limiter."""
    import config
    if limit_per_minute is None:
        limit_per_minute = int(getattr(config, "SAAS_RATE_LIMIT_PER_MINUTE", 40) or 0)
    if not limit_per_minute or telegram_id is None:
        return True
    now = int(time.time())
    window = now - (now % 60)
    key = (int(telegram_id), window)
    entry = _rate.get(key)
    if entry is None:
        _rate[key] = 1
        if len(_rate) > 5000:                      # keep the map bounded
            for k in [k for k, _v in _rate.items() if k[1] < window][:-2000]:
                _rate.pop(k, None)
        return True
    if entry >= limit_per_minute:
        return False
    _rate[key] = entry + 1
    return True
