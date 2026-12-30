"""
saas/authz.py
─────────────
Authorization guards for every customer-facing operation.

Two layers of defence:
  1. these guards validate the AuthContext against the *resource* before any
     handler runs (callback data is never trusted as proof of ownership);
  2. the repository functions in database.database / database.extensions
     accept a ``tenant_id`` that is included in every WHERE clause, so even a
     direct service call cannot cross a tenant boundary.

The platform owner (users.role == 'owner') may inspect and manage every
tenant's resources through the owner console — each such access is audited.
"""
from core.logger import logger
from saas import store
from saas.auth import AuthContext, PermissionDenied


def _saas_on(ctx: AuthContext) -> bool:
    return not ctx.legacy


async def require_authenticated(ctx: AuthContext) -> None:
    if not ctx.authorized:
        raise PermissionDenied(ctx.reason or "unauthorized")


async def require_subscription(ctx: AuthContext) -> None:
    """For operations that need an entitlement (create/activate routes,
    history copying). A freshly registered customer has none until the owner
    approves a plan."""
    await require_authenticated(ctx)
    if _saas_on(ctx) and not ctx.platform_owner and not ctx.subscription_ok:
        sub = ctx.subscription
        if sub is None:
            raise PermissionDenied("No active subscription — open ◫ Subscription and "
                                   "contact the owner to get a plan")
        raise PermissionDenied(f"subscription {sub.get('status')} — routes are paused "
                               "until the owner renews it")


async def require_platform_owner(ctx: AuthContext) -> None:
    await require_authenticated(ctx)
    if _saas_on(ctx) and not ctx.platform_owner:
        raise PermissionDenied("platform owner only")


def can_access_route(ctx: AuthContext, source_id, target_id) -> bool:
    """True when ctx's tenant owns the route (or ctx is the platform owner).
    Legacy mode: every authorized user (original TeleFlow behaviour)."""
    if not ctx.authorized:
        return False
    if ctx.legacy or ctx.platform_owner:
        return True
    from database import database as _db
    row = _db.get_route_owner(source_id, target_id)
    if row is None:
        return False
    return int(row) == int(ctx.tenant_id)


async def require_route(ctx: AuthContext, source_id, target_id) -> None:
    await require_authenticated(ctx)
    if not can_access_route(ctx, source_id, target_id):
        # Do not reveal whether the route exists at all.
        raise PermissionDenied("route not found")
    if ctx.platform_owner and not ctx.legacy and ctx.tenant_id is not None:
        owner = _route_owner(source_id, target_id)
        if owner is not None and int(owner) != int(ctx.tenant_id):
            store.audit(tenant_id=owner, actor_user_id=ctx.telegram_id,
                        action="owner.route_access", entity_type="route",
                        entity_id=f"{source_id}->{target_id}",
                        details="platform owner inspected a customer route")


def _route_owner(source_id, target_id):
    from database import database as _db
    return _db.get_route_owner(source_id, target_id)


def can_access_tenant(ctx: AuthContext, tenant_id) -> bool:
    """Owner console reach: own tenant or platform owner."""
    if not ctx.authorized:
        return False
    if ctx.legacy or ctx.platform_owner:
        return True
    return ctx.tenant_id is not None and int(tenant_id) == int(ctx.tenant_id)


async def require_tenant(ctx: AuthContext, tenant_id) -> None:
    await require_authenticated(ctx)
    if not can_access_tenant(ctx, tenant_id):
        raise PermissionDenied("tenant not found")
    if ctx.platform_owner and not ctx.legacy and int(tenant_id) != int(ctx.tenant_id or 0):
        store.audit(tenant_id=tenant_id, actor_user_id=ctx.telegram_id,
                    action="owner.tenant_access", entity_type="tenant", entity_id=tenant_id)


async def check_route_limit(ctx: AuthContext) -> None:
    """Enforce the plan's route limit before creating a route."""
    if ctx.legacy or ctx.platform_owner:
        return
    await require_subscription(ctx)
    from database import database as _db
    limit = route_limit_for(ctx.tenant_id)
    current = _db.count_tenant_routes(ctx.tenant_id)
    if limit is not None and current >= limit:
        raise PermissionDenied(f"route limit reached ({current}/{limit} on your plan)")


def route_limit_for(tenant_id):
    """Max routes for a tenant (plan-based). None = unlimited."""
    sub = store.get_active_subscription(tenant_id)
    if not sub:
        return 0
    plan = store.get_plan(sub["plan_id"])
    if not plan:
        return 0
    return int(plan.get("max_routes", 0))


def tenant_route_usage(tenant_id):
    from database import database as _db
    return {"routes": _db.count_tenant_routes(tenant_id),
            "active": _db.count_tenant_routes(tenant_id, active_only=True),
            "limit": route_limit_for(tenant_id)}


def guard(callback_fn):
    """Decorator for bot handlers: resolves the context, applies the rate
    limit and translates PermissionDenied into a Telegram alert."""
    async def wrapper(event, *args, **kwargs):
        from saas import auth as _auth
        try:
            ctx = await _auth.resolve(event)
        except Exception as e:
            logger.error(f"auth resolve failed: {e}", exc_info=True)
            ctx = AuthContext(authorized=False, reason="internal error")
        if ctx.authorized and not _auth.rate_limit(ctx.telegram_id):
            try:
                await event.answer("▲ Slow down — too many requests.", alert=True)
            except Exception:
                pass
            return None
        try:
            return await callback_fn(event, ctx, *args, **kwargs)
        except PermissionDenied as e:
            try:
                await event.answer(f"▲ {e}", alert=True)
            except Exception:
                pass
            return None
    wrapper.__name__ = callback_fn.__name__
    return wrapper
