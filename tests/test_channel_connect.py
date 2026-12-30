"""
tests/test_channel_connect.py
─────────────────────────────
Private/public channel connection through the ONE shared Telegram account
(core.utils.connect_chat) and the customer-facing Join Channel flow.

The fake client speaks the same API Telethon does: messages.checkChatInvite →
ChatInvite (not a member) / ChatInviteAlready (already a member),
messages.importChatInvite → Updates carrying the joined channel,
channels.joinChannel, get_entity, get_permissions. Scenarios:

  * private invite link, account not a member  → joins, resolves the ID
  * private invite link, account already member → resolves WITHOUT re-joining
  * expired / invalid invite links             → clear errors, nothing joined
  * public @username / t.me link / numeric ID  → original behaviour preserved
  * private channel given by ID, not a member  → asks for the invite link
  * the Add Route wizard accepts invite links for source AND target
  * the Join Channel wizard stores the channel per tenant (isolation)
"""
import pytest

from telethon import utils
from telethon.tl.types import Channel, ChatInvite, ChatInviteAlready, Updates
from telethon.tl.functions.messages import CheckChatInviteRequest, ImportChatInviteRequest
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.errors import (InviteHashExpiredError, InviteHashInvalidError,
                             UserAlreadyParticipantError, UserNotParticipantError,
                             UsernameNotOccupiedError, ChannelPrivateError)

from core.utils import connect_chat, INVITE_LINK_RE
from database import database as db
from saas import store, auth
from tests.fakes import FakeClient
from tests.fake_events import FakeCallbackEvent, rows_to_data
from tests.test_saas_dashboard import FakeBotMessage

SRC_ID, TGT_ID = 987, 988          # raw channel ids (peer ids become -100…987 / -100…988)


def _peer(raw_id):
    return utils.get_peer_id(Channel(id=raw_id, title="x", photo=None, date=None, megagroup=False,
                                     broadcast=True, verified=False, scam=False, fake=False,
                                     restricted=False, signatures=False, min=False, access_hash=1))


SRC, TGT = _peer(SRC_ID), _peer(TGT_ID)
SRC2 = _peer(989)


class Rights:
    def __init__(self, post=False, edit=False, delete=False, pin=False):
        self.post_messages, self.edit_messages = post, edit
        self.delete_messages, self.pin_messages = delete, pin


class FakeMember:
    def __init__(self, admin_rights=None):
        self.admin_rights = admin_rights


class FakePerms:
    def __init__(self, participant):
        self.participant = participant


def _channel(raw_id, title, broadcast=True, username=None):
    return Channel(id=raw_id, title=title, photo=None, date=None, megagroup=not broadcast,
                   broadcast=broadcast, verified=False, scam=False, fake=False, restricted=False,
                   signatures=False, min=False, access_hash=raw_id, username=username)


class TelegramFake:
    """The shared TeleFlow account as Telegram sees it."""

    def __init__(self):
        self.members = set()           # raw channel ids the account belongs to
        self.calls = []                # API request type names, in order
        self.invites = {}              # hash → dict(chat, expired)
        self.public = {}               # username → Channel
        self.by_id = {}                # raw id → Channel
        self.admin_rights = {}         # raw id → Rights

    def add_private(self, invite_hash, raw_id, title, member=False, admin=False, expired=False,
                    broadcast=True):
        chat = _channel(raw_id, title, broadcast=broadcast)
        self.invites[invite_hash] = {"chat": chat, "expired": expired}
        self.by_id[raw_id] = chat
        if member:
            self.members.add(raw_id)
        if admin:
            self.admin_rights[raw_id] = Rights(post=True, edit=True, delete=True, pin=True)
        return self

    def add_public(self, username, raw_id, title, member=False, admin=False, broadcast=True):
        chat = _channel(raw_id, title, broadcast=broadcast, username=username)
        self.public[username.lower()] = chat
        self.by_id[raw_id] = chat
        if member:
            self.members.add(raw_id)
        if admin:
            self.admin_rights[raw_id] = Rights(post=True)
        return self

    # -- Telegram API ---------------------------------------------------------
    async def __call__(self, request):
        name = type(request).__name__
        self.calls.append(name)
        if name == "CheckChatInviteRequest":
            info = self.invites.get(request.hash)
            if info is None:
                raise InviteHashInvalidError(request=None)
            if info["expired"]:
                raise InviteHashExpiredError(request=None)
            chat = info["chat"]
            if chat.id in self.members:
                return ChatInviteAlready(chat=chat)
            return ChatInvite(title=chat.title, photo=None, participants_count=3, color=None)
        if name == "ImportChatInviteRequest":
            info = self.invites.get(request.hash)
            if info is None:
                raise InviteHashInvalidError(request=None)
            if info["expired"]:
                raise InviteHashExpiredError(request=None)
            chat = info["chat"]
            if chat.id in self.members:
                raise UserAlreadyParticipantError(request=None)
            self.members.add(chat.id)
            return Updates(updates=[], chats=[chat], users=[], date=None, seq=0)
        if name == "JoinChannelRequest":
            self.members.add(request.channel.id)
            return Updates(updates=[], chats=[request.channel], users=[], date=None, seq=0)
        raise NotImplementedError(name)

    async def get_entity(self, x):
        if isinstance(x, int):
            raw = abs(int(x)) - 1000000000000
            chat = self.by_id.get(raw)
            if chat is not None and (raw in self.members or chat.username):
                return chat
            raise ValueError(f"Could not find the input entity for PeerChannel(id={raw})")
        username = str(x).lstrip("@").lower()
        chat = self.public.get(username)
        if chat is None:
            raise UsernameNotOccupiedError(request=None)
        return chat

    async def get_permissions(self, chat_id, who):
        raw = abs(int(chat_id)) - 1000000000000
        if raw not in self.members:
            raise UserNotParticipantError(request=None)
        return FakePerms(FakeMember(self.admin_rights.get(raw)))

    async def get_messages(self, chat_id, limit=1, **kw):
        raw = abs(int(chat_id)) - 1000000000000
        if raw in self.members or (raw in self.by_id and self.by_id[raw].username):
            return []
        raise ChannelPrivateError(request=None)


# ─── core.utils.connect_chat ────────────────────────────────────────────────

def test_invite_link_regex_distinguishes_link_formats():
    assert INVITE_LINK_RE.search("https://t.me/+AbCdEfGh123").group(1) == "AbCdEfGh123"
    assert INVITE_LINK_RE.search("t.me/joinchat/AbCdEfGh").group(1) == "AbCdEfGh"
    assert INVITE_LINK_RE.search("tg://join?invite=AbCdEfGh").group(1) == "AbCdEfGh"
    assert not INVITE_LINK_RE.search("https://t.me/mypublicchannel")
    assert not INVITE_LINK_RE.search("-1001234567890")


@pytest.mark.asyncio
async def test_private_invite_not_member_joins_and_resolves_id():
    tg = TelegramFake().add_private("AbCdEfGh", SRC_ID, "Private News")
    res = await connect_chat(tg, "https://t.me/+AbCdEfGh")
    assert res.ok and res.chat_id == SRC and res.title == "Private News"
    assert res.kind == "channel" and res.origin == "invite" and res.already_member is False
    assert "CheckChatInviteRequest" in tg.calls and "ImportChatInviteRequest" in tg.calls
    assert tg.calls.index("CheckChatInviteRequest") < tg.calls.index("ImportChatInviteRequest")
    assert SRC_ID in tg.members


@pytest.mark.asyncio
async def test_private_invite_already_member_resolves_without_joining():
    tg = TelegramFake().add_private("AbCdEfGh", SRC_ID, "Private News", member=True)
    res = await connect_chat(tg, "https://t.me/+AbCdEfGh")
    assert res.ok and res.chat_id == SRC and res.already_member is True
    assert "ImportChatInviteRequest" not in tg.calls          # never re-joins


@pytest.mark.asyncio
async def test_expired_invite_link_is_reported_not_joined():
    tg = TelegramFake().add_private("OldHash", SRC_ID, "Private News", expired=True)
    res = await connect_chat(tg, "https://t.me/+OldHash")
    assert not res.ok and "expired" in res.message
    assert SRC_ID not in tg.members


@pytest.mark.asyncio
async def test_invalid_invite_link_is_reported():
    tg = TelegramFake()
    res = await connect_chat(tg, "https://t.me/+NoSuchHash")
    assert not res.ok and "not a valid" in res.message
    assert "ImportChatInviteRequest" not in tg.calls


@pytest.mark.asyncio
async def test_public_username_joins_when_not_member():
    tg = TelegramFake().add_public("publicnews", SRC_ID, "Public News")
    res = await connect_chat(tg, "@publicnews")
    assert res.ok and res.chat_id == SRC and res.origin == "public" and res.already_member is False
    assert "JoinChannelRequest" in tg.calls and SRC_ID in tg.members
    # t.me link form resolves the same channel
    res = await connect_chat(tg, "https://t.me/publicnews")
    assert res.ok and res.already_member is True


@pytest.mark.asyncio
async def test_public_channel_already_member_and_numeric_id():
    tg = TelegramFake().add_public("publicnews", SRC_ID, "Public News", member=True)
    res = await connect_chat(tg, "https://t.me/publicnews")
    assert res.ok and res.already_member is True and "JoinChannelRequest" not in tg.calls
    res = await connect_chat(tg, str(SRC))                     # numeric id keeps working
    assert res.ok and res.chat_id == SRC and res.origin == "id" and res.already_member is True


@pytest.mark.asyncio
async def test_private_channel_by_id_not_member_requires_invite_link():
    tg = TelegramFake().add_private("AbCdEfGh", SRC_ID, "Private News")   # account not a member
    res = await connect_chat(tg, str(SRC))
    assert not res.ok and "invite link" in res.message
    # …and the invite link is what makes it work
    res = await connect_chat(tg, "https://t.me/+AbCdEfGh")
    assert res.ok


@pytest.mark.asyncio
async def test_unknown_username_is_reported():
    tg = TelegramFake()
    res = await connect_chat(tg, "@does_not_exist_anywhere")
    assert not res.ok and "no Telegram channel" in res.message


# ─── customer flow through the bot ─────────────────────────────────────────

@pytest.fixture
def env(saas, monkeypatch):
    import core.client
    tg = TelegramFake()
    monkeypatch.setattr(core.client, "client", tg)
    b = FakeClient()
    import assistant.saas_dashboard as sa_dash, assistant.x10_dashboard as dash, \
        assistant.x10_conversation as wiz
    dash.register(b)
    wiz.register(b)
    sa_dash.register(b)
    saas.bot, saas.tg = b, tg
    return saas


@pytest.mark.asyncio
async def test_join_wizard_saves_channel_and_offers_route_buttons(env):
    env.tg.add_private("AbCdEfGh", SRC_ID, "Private News")
    ev = FakeCallbackEvent(b"sa:join", sender_id=env.user_a)
    await env.bot.trigger("CallbackQuery", ev)
    assert ev.edits and "Join Channel" in ev.edits[-1][0] and "invite link" in ev.edits[-1][0]

    msg = FakeBotMessage("https://t.me/+AbCdEfGh", env.user_a)
    await env.bot.trigger("NewMessage", msg)
    text, rows = msg.responses[-1]
    assert "Connected: Private News" in text and f"`{SRC}`" in text
    assert "has joined" in text
    data = rows_to_data(rows)
    assert f"sa:chsrc:{SRC}" in data and f"sa:chtgt:{SRC}" in data and "sa:channels" in data
    # stored for THIS tenant only, and audited
    chans = store.list_channels(env.tenant_a)
    assert [c["chat_id"] for c in chans] == [SRC] and chans[0]["title"] == "Private News"
    assert store.list_channels(env.tenant_b) == []
    assert any(l["action"] == "channel.connected" for l in store.get_audit_logs(env.tenant_a))


@pytest.mark.asyncio
async def test_join_wizard_reports_expired_link_and_keeps_retrying(env):
    env.tg.add_private("OldHash", SRC_ID, "Private News", expired=True)
    env.tg.add_private("GoodHash", SRC_ID, "Private News")
    import assistant.x10_conversation as wiz
    from tests.fake_events import FakeCallbackEvent as FCE
    await wiz.begin(FCE(b"sa:join", sender_id=env.user_a), "chan_connect")
    msg = FakeBotMessage("https://t.me/+OldHash", env.user_a)
    await env.bot.trigger("NewMessage", msg)
    assert "Could not connect" in msg.responses[-1][0] and "expired" in msg.responses[-1][0]
    assert env.user_a in wiz.x10_state                         # wizard still open → retry
    msg = FakeBotMessage("https://t.me/+GoodHash", env.user_a)
    await env.bot.trigger("NewMessage", msg)
    assert "Connected: Private News" in msg.responses[-1][0]
    assert env.user_a not in wiz.x10_state                    # finished


@pytest.mark.asyncio
async def test_my_channels_screen_and_use_as_buttons(env):
    store.add_channel(env.tenant_a, SRC, "Private News", "channel", "invite")
    store.add_channel(env.tenant_b, TGT, "Someone Elses", "channel", "invite")
    ev = FakeCallbackEvent(b"sa:channels", sender_id=env.user_a)
    await env.bot.trigger("CallbackQuery", ev)
    text, rows = ev.edits[-1]
    assert "Private News" in text and "Someone Elses" not in text      # isolated
    data = rows_to_data(rows)
    assert f"sa:chsrc:{SRC}" in data and f"sa:chdel:{SRC}" in data and "sa:join" in data
    assert f"sa:chsrc:{TGT}" not in data

    # ◆ Use as Source → the route wizard asks only for the target
    import assistant.x10_conversation as wiz
    ev = FakeCallbackEvent(f"sa:chsrc:{SRC}".encode(), sender_id=env.user_a)
    await env.bot.trigger("CallbackQuery", ev)
    assert wiz.x10_state[env.user_a]["step"] == "rt_add_target"
    assert wiz.x10_state[env.user_a]["new_source"] == SRC
    assert "Target" in ev.edits[-1][0]
    wiz.x10_state.pop(env.user_a, None)

    # another tenant's channel cannot be used as a preset either
    ev = FakeCallbackEvent(f"sa:chtgt:{TGT}".encode(), sender_id=env.user_a)
    await env.bot.trigger("CallbackQuery", ev)
    assert any("not found" in (a[0] or "").lower() for a in ev.answers)
    assert env.user_a not in wiz.x10_state

    # ◎ Use as Target (own channel) → asks only for the source
    store.add_channel(env.tenant_a, SRC2, "Private Target", "channel", "invite")
    ev = FakeCallbackEvent(f"sa:chtgt:{SRC2}".encode(), sender_id=env.user_a)
    await env.bot.trigger("CallbackQuery", ev)
    st = wiz.x10_state[env.user_a]
    assert st["step"] == "rt_add_source" and st["preset_target"] == SRC2
    wiz.x10_state.pop(env.user_a, None)

    # removing is scoped to the owning tenant
    ev = FakeCallbackEvent(f"sa:chdel:{TGT}".encode(), sender_id=env.user_a)
    await env.bot.trigger("CallbackQuery", ev)
    assert any("Not found" in (a[0] or "") for a in ev.answers)
    assert store.get_channel(env.tenant_b, TGT) is not None
    ev = FakeCallbackEvent(f"sa:chdel:{SRC}".encode(), sender_id=env.user_a)
    await env.bot.trigger("CallbackQuery", ev)
    assert store.get_channel(env.tenant_a, SRC) is None


@pytest.mark.asyncio
async def test_route_wizard_accepts_invite_links_for_source_and_target(env):
    """Source and target given as private invite links: the account joins both,
    the IDs are resolved automatically and the route is created with them."""
    env.tg.add_private("SrcHash", SRC_ID, "Private Source")
    env.tg.add_private("TgtHash", TGT_ID, "Private Target", admin=True)   # posting rights granted
    ev = FakeCallbackEvent(b"x10:rtadd", sender_id=env.user_a)
    await env.bot.trigger("CallbackQuery", ev)
    msg = FakeBotMessage("https://t.me/+SrcHash", env.user_a)
    await env.bot.trigger("NewMessage", msg)
    assert "Source" in msg.responses[-1][0] and "Connected" in msg.responses[-1][0]
    msg2 = FakeBotMessage("https://t.me/+TgtHash", env.user_a)
    await env.bot.trigger("NewMessage", msg2)
    text = msg2.responses[-1][0]
    assert "Route created" in text
    assert db.get_route_owner(SRC, TGT) == env.tenant_a
    assert SRC_ID in env.tg.members and TGT_ID in env.tg.members
    # both channels remembered for the tenant
    assert {c["chat_id"] for c in store.list_channels(env.tenant_a)} == {SRC, TGT}
    assert store.get_onboarding(env.tenant_a)["step"] == "done"


@pytest.mark.asyncio
async def test_route_wizard_reports_unjoinable_target(env):
    env.tg.add_private("SrcHash", SRC_ID, "Private Source")
    env.tg.add_private("Dead", TGT_ID, "Dead Target", expired=True)
    ev = FakeCallbackEvent(b"x10:rtadd", sender_id=env.user_a)
    await env.bot.trigger("CallbackQuery", ev)
    await env.bot.trigger("NewMessage", FakeBotMessage("https://t.me/+SrcHash", env.user_a))
    msg = FakeBotMessage("https://t.me/+Dead", env.user_a)
    await env.bot.trigger("NewMessage", msg)
    assert "Could not connect" in msg.responses[-1][0] and "expired" in msg.responses[-1][0]
    assert db.get_route_owner(SRC, TGT) is None


@pytest.mark.asyncio
async def test_use_as_source_without_subscription_is_blocked(saas, monkeypatch):
    """Joining channels is free; turning them into routes needs an entitlement."""
    import core.client, assistant.saas_dashboard as sa_dash, assistant.x10_conversation as wiz
    from tests.conftest import register_pending
    tid, _sub = register_pending(saas, 3003)
    store.add_channel(tid, SRC, "Private News", "channel", "invite")
    b = FakeClient()
    monkeypatch.setattr(core.client, "client", FakeClient())
    sa_dash.register(b)
    wiz.register(b)
    ev = FakeCallbackEvent(f"sa:chsrc:{SRC}".encode(), sender_id=3003)
    await b.trigger("CallbackQuery", ev)
    assert ev.answers and "No active subscription" in ev.answers[-1][0] and ev.answers[-1][1]
    assert 3003 not in wiz.x10_state


def test_customer_menu_offers_join_and_channels():
    import assistant.menu as menu
    data = rows_to_data(menu.SAAS_CUSTOMER_BUTTONS)
    assert "sa:join" in data and "sa:channels" in data and "x10:rtadd" in data
    assert "sa:sub" in data and "sa:contact" not in data and "own:menu" not in data
