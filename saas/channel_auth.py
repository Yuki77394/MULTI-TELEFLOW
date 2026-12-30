"""
saas/channel_auth.py
────────────────────
Manual-onboarding channel authorization checks, run against the ONE shared
TeleFlow account.

Only the rights a feature actually needs are requested (specification §6):

  forwarding     source: the account can read the channel (is a member)
                 target: the account can post (admin post rights in a
                 broadcast channel; regular member in groups where posting
                 is allowed)
  edit sync      the account authored the copies → can edit its own messages;
                 channel-admin edit_messages is reported when present
  delete sync    same for deletions (own messages / delete_messages)
  pin sync       admin pin_messages right in the target
  reactions      available to any account that can post

These checks are diagnostics for onboarding and route activation: the engine
remains the runtime source of truth and repeated failures trip the route's
circuit breaker (saas/health.py) which suspends only the affected route.

Implementation notes (Telethon):
  * ``get_entity`` resolves any chat the account has seen; it says nothing
    about membership, so membership is verified with ``get_permissions`` /
    participant lookups.
  * ``get_permissions(chat, 'me')`` returns a ParticipantPermissions object
    whose ``is_admin`` + the underlying participant's admin_rights carry
    post/edit/delete/pin flags.
"""
from telethon import errors as tl_errors

from core.logger import logger
from saas import store


class ChannelCheckResult:
    __slots__ = ("ok", "detail", "warnings")

    def __init__(self, ok, detail="", warnings=None):
        self.ok = ok
        self.detail = detail
        self.warnings = warnings or []

    def __bool__(self):
        return self.ok


def _admin_rights(participant):
    """(post, edit, delete, pin) booleans from a participant object."""
    rights = getattr(participant, "admin_rights", None)
    if rights is None:                      # creator → every right
        if getattr(participant, "custom_title", None) is not None or \
                type(participant).__name__ == "ChannelParticipantCreator":
            return True, True, True, True
        return None
    return (bool(getattr(rights, "post_messages", False)),
            bool(getattr(rights, "edit_messages", False)),
            bool(getattr(rights, "delete_messages", False)),
            bool(getattr(rights, "pin_messages", False)))


async def _me_participant(client, chat_id):
    """The shared account's participant object for a chat, or None."""
    try:
        perms = await client.get_permissions(chat_id, "me")
        return perms
    except Exception:
        return None


async def check_source(client, chat_id) -> ChannelCheckResult:
    """Can the shared account RECEIVE messages from this channel?"""
    try:
        entity = await client.get_entity(chat_id)
    except Exception as e:
        return ChannelCheckResult(False, f"cannot resolve the channel ({_short_err(e)}) — "
                                         "is the TeleFlow account a member?")

    is_channel = getattr(entity, "broadcast", False)
    perms = await _me_participant(client, chat_id)
    if perms is not None:
        return ChannelCheckResult(True, "member of the source channel")

    # Not a participant (or permissions not readable). Public channels can be
    # read without membership, but UPDATES only arrive for chats in the dialog
    # list — warn instead of failing so public-channel operators can proceed.
    try:
        await client.get_messages(chat_id, limit=1)
        if is_channel:
            return ChannelCheckResult(
                True, "readable public channel, but the TeleFlow account is NOT a member — "
                      "connect it with ⊕ Join Channel (send its @username or invite link) "
                      "or forwarding will not trigger",
                warnings=["not a member: updates may not arrive"])
        return ChannelCheckResult(True, "readable chat")
    except Exception as e:
        return ChannelCheckResult(False, f"no access to this channel ({_short_err(e)}) — "
                                         "the TeleFlow account is not a member. Use ⊕ Join Channel and "
                                         "send the channel's invite link (https://t.me/+…) first")


async def check_target(client, chat_id) -> ChannelCheckResult:
    """Can the shared account PUBLISH in this chat?"""
    try:
        entity = await client.get_entity(chat_id)
    except Exception as e:
        return ChannelCheckResult(False, f"cannot resolve the channel ({_short_err(e)}) — "
                                         "is the TeleFlow account a member?")
    is_broadcast = bool(getattr(entity, "broadcast", False))

    perms = await _me_participant(client, chat_id)
    participant = getattr(perms, "participant", None) if perms else None
    if participant is not None:
        rights = _admin_rights(participant)
        if rights is None:
            # plain member
            if is_broadcast:
                return ChannelCheckResult(False, "only admins can post in a broadcast channel — "
                                                 "grant the TeleFlow account post rights")
            return ChannelCheckResult(True, "member with posting rights")
        post, _edit, _delete, _pin = rights
        if post:
            return ChannelCheckResult(True, "admin with post rights")
        if not is_broadcast:
            return ChannelCheckResult(True, "member with posting rights")
        return ChannelCheckResult(False, "admin without post_messages right — "
                                         "grant the 'Post Messages' permission")

    # No participant info: try the pragmatic write probe (dry send is not
    # possible without posting; fall back to a read + document the risk).
    try:
        await client.get_messages(chat_id, limit=1)
    except Exception as e:
        return ChannelCheckResult(False, f"no access to the channel ({_short_err(e)})")
    if is_broadcast:
        return ChannelCheckResult(False, "cannot confirm post rights in this broadcast channel "
                                         "— make the TeleFlow account an admin with 'Post Messages'")
    return ChannelCheckResult(True, "chat readable; posting will be verified on first send",
                              warnings=["post rights unverified"])


async def check_sync_rights(client, chat_id, features) -> dict:
    """Per-feature rights map for a TARGET channel.
    features: iterable over ('edit', 'delete', 'pin', 'reaction')."""
    features = set(features)
    out = {f: ChannelCheckResult(True, "n/a") for f in features}
    try:
        entity = await client.get_entity(chat_id)
    except Exception as e:
        for f in features:
            out[f] = ChannelCheckResult(False, f"cannot resolve the channel ({_short_err(e)})")
        return out

    perms = await _me_participant(client, chat_id)
    participant = getattr(perms, "participant", None) if perms else None
    rights = _admin_rights(participant) if participant is not None else None

    for f in features:
        if f == "pin":
            if rights is None:
                out[f] = ChannelCheckResult(
                    False, "pin sync needs admin 'Pin Messages' right in the target channel")
            else:
                _p, _e, _d, pin = rights
                out[f] = (ChannelCheckResult(True, "admin with pin rights") if pin
                          else ChannelCheckResult(False, "grant the 'Pin Messages' admin right"))
        elif f in ("edit", "delete"):
            # The copies are the account's own messages; editing/deleting own
            # messages is allowed for authors. Admin rights make it explicit.
            if rights is None:
                out[f] = ChannelCheckResult(True, f"allowed for the account's own copies",
                                            warnings=["not an admin: only own messages can be "
                                                      f"{f}ed"])
            else:
                _p, edit, delete, _pin = rights
                has = edit if f == "edit" else delete
                out[f] = ChannelCheckResult(True, f"admin with {f} rights" if has
                                            else f"allowed for own messages")
        elif f == "reaction":
            out[f] = ChannelCheckResult(True, "reactions available to the posting account")
    return out


async def validate_route_channels(client, tenant_id, source_id, target_id,
                                  sync_features=(), record=True):
    """Full onboarding/activation check for a route. Returns
    (ok, [line, …]) — lines are human-readable for the Telegram UI."""
    lines, ok = [], True
    src = await check_source(client, source_id)
    lines.append(f"◆ Source `{source_id}`: {'✓' if src.ok else '✗'} {src.detail}")
    ok = ok and src.ok
    tgt = await check_target(client, target_id)
    lines.append(f"◎ Target `{target_id}`: {'✓' if tgt.ok else '✗'} {tgt.detail}")
    ok = ok and tgt.ok
    if sync_features:
        rights = await check_sync_rights(client, target_id, sync_features)
        for feat, res in rights.items():
            if res.ok:
                lines.append(f"⇌ {feat} sync: ✓ {res.detail}")
            else:
                lines.append(f"⇌ {feat} sync: ▲ {res.detail} (route still works; this sync "
                             f"feature will fail until granted)")
    if record:
        try:
            store.record_channel_check(tenant_id, source_id, "source", src.ok, src.detail)
            store.record_channel_check(tenant_id, target_id, "target", tgt.ok, tgt.detail)
        except Exception as e:
            logger.debug(f"channel check recording failed: {e}")
    return ok, lines


def _short_err(e):
    name = type(e).__name__
    text = str(e or "").strip()
    if isinstance(e, tl_errors.UserNotParticipantError):
        return "account is not a participant"
    if isinstance(e, tl_errors.ChannelPrivateError):
        return "channel is private or the account has no access"
    return f"{name}" + (f": {text[:120]}" if text and text != name else "")
