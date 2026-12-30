import re
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import ImportChatInviteRequest
from core.logger import logger

async def respond(event, text):
    """Edits the message if outgoing, otherwise replies if incoming."""
    if event.out:
        try:
            return await event.edit(text)
        except Exception:
            return await event.respond(text)
    else:
        return await event.reply(text)

async def edit_or_reply(msg, text, event=None):
    """Tries to edit the message. If blocked, deletes it and sends a new message."""
    try:
        return await msg.edit(text)
    except Exception:
        try:
            await msg.delete()
        except Exception:
            pass
        
        # Send a new message instead of editing
        if event:
            return await event.respond(text)
        else:
            return await msg.respond(text)

async def perform_join(client, invite_input):
    """Core logic to join a public username or private invite link."""
    invite_input = invite_input.strip()
    
    # Check for private invite link (extract invite hash)
    match = re.search(r'(?:\+|joinchat/|join/)([^/?#\s]+)', invite_input)
    if match:
        hash_val = match.group(1)
        logger.info(f"UserBot joining private chat via hash: {hash_val}")
        await client(ImportChatInviteRequest(hash_val))
        return "✓ **Successfully joined private chat!**"
    else:
        # Public username or public link
        username = invite_input
        if '/' in invite_input:
            username = invite_input.split('/')[-1]
        if not username.startswith('@') and not invite_input.startswith('t.me'):
            username = '@' + username
            
        logger.info(f"UserBot joining public chat: {username}")
        await client(JoinChannelRequest(username))
        return f"✓ **Successfully joined public chat:** `{username}`"


# ─── Channel connection (shared account) ─────────────────────────────────────
# Resolves a channel for route management from ANY of the inputs a customer
# can realistically provide — a private invite link, a public @username / t.me
# link, or a numeric ID — joining it with the shared account when needed.
#
# Telegram API rules honoured here:
#   * a private channel has no username; its numeric ID is not discoverable by
#     ordinary users in the official apps. The only way in is an invite link
#     (t.me/+<hash>, t.me/joinchat/<hash>, tg://join?invite=<hash>).
#   * messages.checkChatInvite says whether the account is ALREADY a member
#     (ChatInviteAlready carries the channel) before anything is joined;
#     messages.importChatInvite is only called when it is not, and its
#     response carries the joined channel.
#   * a public channel can be resolved by username and joined with
#     channels.joinChannel; a private channel given by ID that the account is
#     not a member of cannot be joined — the customer must supply an invite.

INVITE_LINK_RE = re.compile(r'(?:t\.me/(?:\+|joinchat/)|tg://join\?invite=)([A-Za-z0-9_-]+)', re.I)
_PUBLIC_LINK_RE = re.compile(r'^(?:https?://)?(?:www\.)?t\.me/([A-Za-z0-9_]+)/?$', re.I)


class ConnectResult:
    """Outcome of connecting one channel with the shared account.
    kind: 'channel' (broadcast) | 'group' (supergroup / group);
    origin: 'invite' | 'public' | 'id' — how the customer identified it."""
    __slots__ = ("ok", "chat_id", "title", "kind", "origin", "already_member", "message")

    def __init__(self, ok, chat_id=None, title=None, kind=None, origin=None,
                 already_member=False, message=""):
        self.ok = ok
        self.chat_id = chat_id
        self.title = title
        self.kind = kind
        self.origin = origin
        self.already_member = already_member
        self.message = message

    def __bool__(self):
        return self.ok


def _title_of(entity):
    title = getattr(entity, "title", None)
    if title:
        return str(title)
    first = getattr(entity, "first_name", None) or ""
    last = getattr(entity, "last_name", None) or ""
    full = f"{first} {last}".strip()
    return full or getattr(entity, "username", None) or f"Chat {getattr(entity, 'id', '?')}"


def _kind_of(entity):
    if getattr(entity, "broadcast", False):
        return "channel"
    if getattr(entity, "megagroup", False) or type(entity).__name__ == "Chat":
        return "group"
    return "channel"


def _channel_from_updates(updates):
    """The Channel object inside an updates response (list or single)."""
    chats = getattr(updates, "chats", None)
    if chats is None:
        chats = []
    if not isinstance(chats, (list, tuple)):
        chats = [chats]
    for chat in chats:
        if type(chat).__name__ == "Channel":
            return chat
    short = getattr(updates, "chat", None)
    if short is not None and type(short).__name__ == "Channel":
        return short
    return None


def _invite_error_text(e):
    from telethon.errors import (InviteHashExpiredError, InviteHashInvalidError, InviteHashEmptyError,
                                 ChannelPrivateError, FloodWaitError)
    if isinstance(e, (InviteHashExpiredError,)):
        return "this invite link has expired — ask an admin of the channel for a new link"
    if isinstance(e, (InviteHashInvalidError, InviteHashEmptyError)):
        return "this is not a valid Telegram invite link"
    if isinstance(e, ChannelPrivateError):
        return "the channel is private and the TeleFlow account cannot join it (it may be banned) — ask the channel admin"
    if isinstance(e, FloodWaitError):
        return f"Telegram is limiting joins right now — please retry in {getattr(e, 'seconds', 'a few')}s"
    return f"Telegram rejected the invite link ({type(e).__name__})"


async def _is_member(client, chat_id):
    """The shared account's participant object for a chat, or None."""
    try:
        perms = await client.get_permissions(chat_id, "me")
        return getattr(perms, "participant", perms)
    except Exception:
        return None


async def connect_chat(client, text) -> ConnectResult:
    """Connect a channel with the shared account and resolve its chat ID.

    Accepts a private invite link, a public @username / t.me link, or a numeric
    channel ID. Joins when the account is not a member yet (private links and
    public channels); reports clearly when it cannot."""
    text = (text or "").strip()
    m = INVITE_LINK_RE.search(text)
    if m:
        return await _connect_invite(client, m.group(1))
    return await _connect_public(client, text)


async def _connect_invite(client, invite_hash) -> ConnectResult:
    from telethon.tl.functions.messages import CheckChatInviteRequest, ImportChatInviteRequest
    from telethon.tl.types import ChatInviteAlready
    from telethon.errors import UserAlreadyParticipantError
    from telethon import utils

    try:
        info = await client(CheckChatInviteRequest(hash=invite_hash))
    except Exception as e:
        return ConnectResult(False, origin="invite", message=_invite_error_text(e))

    if isinstance(info, ChatInviteAlready):
        chat = info.chat
        return ConnectResult(True, utils.get_peer_id(chat), _title_of(chat), _kind_of(chat),
                             origin="invite", already_member=True,
                             message="the TeleFlow account is already a member")

    try:
        updates = await client(ImportChatInviteRequest(hash=invite_hash))
    except UserAlreadyParticipantError:
        info = await client(CheckChatInviteRequest(hash=invite_hash))
        if isinstance(info, ChatInviteAlready):
            chat = info.chat
            return ConnectResult(True, utils.get_peer_id(chat), _title_of(chat), _kind_of(chat),
                                 origin="invite", already_member=True,
                                 message="the TeleFlow account is already a member")
        return ConnectResult(False, origin="invite",
                             message="the TeleFlow account is already a member, but the channel could not be resolved")
    except Exception as e:
        return ConnectResult(False, origin="invite", message=_invite_error_text(e))

    chat = _channel_from_updates(updates)
    if chat is None:
        return ConnectResult(False, origin="invite",
                             message="the channel was joined, but Telegram did not return its details — "
                                     "open the channel once with the TeleFlow account and try again")
    return ConnectResult(True, utils.get_peer_id(chat), _title_of(chat), _kind_of(chat),
                         origin="invite", already_member=False, message="joined")


async def _connect_public(client, text) -> ConnectResult:
    from telethon.tl.functions.channels import JoinChannelRequest
    from telethon import utils
    from telethon.errors import (FloodWaitError, ChannelPrivateError, UsernameNotOccupiedError,
                                 UsernameInvalidError)

    raw = text.strip()
    m = _PUBLIC_LINK_RE.match(raw)
    if m:
        raw = m.group(1)
    username = raw.lstrip("@")
    if not username:
        return ConnectResult(False, message="send an invite link (https://t.me/+…), a @username or a channel ID")

    entity = None
    if username.lstrip("-").isdigit():
        as_int = int(username)
        try:
            entity = await client.get_entity(as_int)
        except Exception:
            if as_int > 0:                          # bare channel id without the -100 prefix
                try:
                    entity = await client.get_entity(int(f"-100{username}"))
                except Exception:
                    entity = None
        if entity is None:
            return ConnectResult(False, origin="id",
                                 message="the TeleFlow account cannot see that channel — for a private "
                                          "channel, send its invite link (https://t.me/+…) instead")
    else:
        try:
            entity = await client.get_entity(f"@{username}" if not username.startswith("@") else username)
        except (UsernameNotOccupiedError, UsernameInvalidError):
            return ConnectResult(False, origin="public",
                                 message=f"no Telegram channel with the username @{username} exists — "
                                          f"check it, or send an invite link")
        except ChannelPrivateError:
            return ConnectResult(False, origin="public",
                                 message="that channel is private — send its invite link (https://t.me/+…)")
        except Exception as e:
            return ConnectResult(False, origin="public",
                                 message=f"could not look up @{username} ({type(e).__name__})")

    chat_id = utils.get_peer_id(entity)
    title, kind = _title_of(entity), _kind_of(entity)
    origin = "id" if username.lstrip("-").isdigit() else "public"

    if await _is_member(client, chat_id):
        return ConnectResult(True, chat_id, title, kind, origin=origin, already_member=True,
                             message="the TeleFlow account is already a member")

    if getattr(entity, "username", None):
        try:
            await client(JoinChannelRequest(entity))
        except FloodWaitError as e:
            return ConnectResult(False, chat_id, title, kind, origin=origin,
                                 message=f"Telegram is limiting joins right now — please retry in {e.seconds}s")
        except Exception as e:
            return ConnectResult(False, chat_id, title, kind, origin=origin,
                                 message=f"could not join @{entity.username} ({type(e).__name__})")
        return ConnectResult(True, chat_id, title, kind, origin=origin, already_member=False,
                             message="joined")

    return ConnectResult(False, chat_id, title, kind, origin=origin,
                         message=f"the TeleFlow account is not a member of “{title}” — this is a private "
                                 f"channel, so send its invite link (https://t.me/+…) instead")
