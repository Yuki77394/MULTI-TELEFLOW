"""
saas/routes_service.py
──────────────────────
The single entry point for CREATING a route (used by every wizard and the
operator commands). Centralizes:

  * tenant attribution (the acting context's tenant),
  * plan route-limit enforcement,
  * duplicate-pair protection (a pair belongs to exactly one tenant),
  * loop detection (delegated to the existing engine check),
  * channel authorization validation (manual onboarding model),
  * audit logging.

In legacy mode (SaaS not bootstrapped) it degrades to the original
add_forward_rule behaviour.
"""
from core.logger import logger
from database import database as _db
from database import extensions as _ext
from saas import store, channel_auth
from saas.auth import AuthContext, PermissionDenied
from saas import authz


class RouteCreationResult:
    __slots__ = ("ok", "created", "message", "lines", "reason")

    def __init__(self, ok, created, message, lines=None, reason=None):
        self.ok = ok                  # may the flow continue?
        self.created = created        # was the route actually created?
        self.message = message        # short verdict for alerts
        self.lines = lines or []      # detailed lines for the screen
        self.reason = reason

    def __bool__(self):
        return self.ok


async def create_route(ctx: AuthContext, client, source_id, target_id,
                       validate_channels=True, sync_features=()):
    """Create (or re-activate) a route for ctx's tenant. `client` is the shared
    userbot client used for channel validation. Returns RouteCreationResult."""
    tenant_id = ctx.tenant_id
    legacy = ctx.legacy

    # 1. limit + subscription (SaaS mode only)
    if not legacy:
        try:
            await authz.check_route_limit(ctx)
        except PermissionDenied as e:
            return RouteCreationResult(False, False, str(e), reason="limit")

    # 2. duplicate pair owned by another tenant?
    owner = _db.get_route_owner(source_id, target_id)
    if owner is not None and not legacy and int(owner) != _tid_of(ctx):
        # never reveal whose route it is
        return RouteCreationResult(
            False, False, "this source → target pair is already in use",
            ["✗ This exact source → target pair is already configured on the "
             "platform. Use a different pair."], reason="duplicate")

    # 3. loop detection (engine's own graph walk)
    if _ext.makes_loop(source_id, target_id):
        return RouteCreationResult(
            False, False, "route would loop",
            ["▲ This route would let messages travel in a circle (the target "
             "already forwards back to the source). It was not added."],
            reason="loop")

    # 4. channel authorization (manual onboarding model) — hard failures block
    lines = []
    if validate_channels and client is not None:
        try:
            ok, lines = await channel_auth.validate_route_channels(
                client, _tid_of(ctx), source_id, target_id, sync_features=sync_features)
            if not ok:
                return RouteCreationResult(
                    False, False, "channel authorization failed",
                    lines + ["", "Add the TeleFlow account to the channels with the rights "
                             "shown above, then try again."], reason="channels")
        except PermissionDenied:
            raise
        except Exception as e:
            logger.warning(f"Channel validation skipped ({type(e).__name__}: {e}) — "
                           "creating the route anyway; failures will trip the breaker.")
            lines.append(f"▲ Channel validation could not run ({type(e).__name__}); "
                         "the route was created and will be monitored.")

    # 5. create
    ok = _db.add_forward_rule(source_id, target_id, tenant_id=None if legacy else tenant_id)
    if not ok:
        return RouteCreationResult(False, False, "could not save the route",
                                   reason="db")
    _db.init_media_filters(source_id, target_id)

    if not legacy:
        store.audit(tenant_id, ctx.telegram_id, "route.created", entity_type="route",
                    entity_id=f"{source_id}->{target_id}")
        try:
            store.set_onboarding(tenant_id, "done", source_id, target_id)
        except Exception:
            pass
    from modules import route_config
    route_config.invalidate_route(source_id, target_id)
    return RouteCreationResult(True, True, "route created", lines)


def _tid_of(ctx):
    return 0 if ctx.tenant_id is None else int(ctx.tenant_id)


def delete_route(ctx: AuthContext, source_id, target_id) -> bool:
    """Delete a route the context's tenant owns (guard + scoped delete)."""
    if not ctx.legacy:
        if not authz.can_access_route(ctx, source_id, target_id):
            return False
    ok = _db.remove_forward_rule(source_id, target_id,
                                 tenant_id=None if ctx.legacy else ctx.tenant_id)
    if ok:
        _ext.delete_route_data(source_id, target_id)
        _ext.delete_route_legacy_data(source_id, target_id)
        if not ctx.legacy:
            store.audit(ctx.tenant_id, ctx.telegram_id, "route.deleted", entity_type="route",
                        entity_id=f"{source_id}->{target_id}")
        from modules import route_config
        from modules.scheduler import scheduler
        scheduler.cancel_route((int(source_id), int(target_id)))
        route_config.invalidate_route(source_id, target_id)
    return ok


def set_route_active(ctx: AuthContext, source_id, target_id, active: bool) -> bool:
    """Pause/resume guard: resume requires an active subscription."""
    if not ctx.legacy:
        if not authz.can_access_route(ctx, source_id, target_id):
            return False
        if active:
            # subscription gate: no resume while the subscription is inactive
            if not ctx.platform_owner and not ctx.subscription_ok:
                return False
            # a subscription-suspended route resumes only through renewal
            row = _db.get_route_row(source_id, target_id)
            if row and row.get("suspended") and row.get("suspend_reason") == "subscription":
                return False
    ok = _ext.set_route_active(source_id, target_id, active,
                               tenant_id=None if ctx.legacy else ctx.tenant_id)
    if ok and not ctx.legacy:
        store.audit(ctx.tenant_id, ctx.telegram_id,
                    "route.activated" if active else "route.paused", entity_type="route",
                    entity_id=f"{source_id}->{target_id}")
        if active:
            from saas import subscriptions as subs
            # permission-failure suspensions clear on explicit resume
            row = _db.get_route_row(source_id, target_id)
            if row and row.get("suspend_reason") == subs.REASON_FAILURES:
                subs.resume_route(source_id, target_id)
            from saas import health
            health.reset(source_id, target_id)
    return ok
