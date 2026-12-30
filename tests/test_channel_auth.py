"""
tests/test_channel_auth.py
─────────────────────────
Channel authorization validation (specification §6 + §12): manual onboarding
checks run against the ONE shared account. Scenarios:

  * missing source access          * missing target posting permission
  * revoked pin permission         * revoked delete permission
  * plain-member target in a group * restored permissions

The fake client simulates Telethon's get_entity / get_permissions /
get_messages behaviour for broadcast channels, groups and participants.
"""
import pytest

from saas import channel_auth
from saas.channel_auth import (check_source, check_target, check_sync_rights,
                               validate_route_channels)

SRC, TGT = -100111, -100222


class FakeChannel:
    def __init__(self, chat_id, broadcast):
        self.id = abs(chat_id) % 10**10
        self.broadcast = broadcast
        self.title = f"Chat {chat_id}"


class FakeParticipant:                     # what Telethon returns for 'me'
    def __init__(self, kind, admin_rights=None):
        self.kind = kind
        self.admin_rights = admin_rights
        if kind == "creator":
            self.custom_title = "owner"


class Rights:
    def __init__(self, post=False, edit=False, delete=False, pin=False):
        self.post_messages = post
        self.edit_messages = edit
        self.delete_messages = delete
        self.pin_messages = pin


class PermView:
    def __init__(self, participant):
        self.participant = participant
        self.is_admin = participant.kind in ("admin", "creator")
        self.is_creator = participant.kind == "creator"


class ChannelAuthClient:
    """Configurable stand-in for the shared TeleFlow account."""

    def __init__(self):
        self.entities = {}          # chat_id → FakeChannel
        self.membership = {}        # chat_id → FakeParticipant | None (not a member)
        self.readable = set()       # chats whose history can be read
        self.fail_entity = set()    # chats that cannot be resolved

    def add_chat(self, chat_id, broadcast, participant=None, readable=True):
        self.entities[chat_id] = FakeChannel(chat_id, broadcast)
        self.membership[chat_id] = participant
        if readable:
            self.readable.add(chat_id)
        return self

    async def get_entity(self, chat_id):
        if chat_id in self.fail_entity or chat_id not in self.entities:
            raise ValueError(f"Could not find the input entity for {chat_id}")
        return self.entities[chat_id]

    async def get_permissions(self, chat_id, who):
        p = self.membership.get(chat_id)
        if p is None:
            from telethon.errors import UserNotParticipantError
            raise UserNotParticipantError(request=None)
        return PermView(p)

    async def get_messages(self, chat_id, limit=1, **kw):
        if chat_id not in self.readable:
            from telethon.errors import ChannelPrivateError
            raise ChannelPrivateError(request=None)
        return []


ADMIN_POST = FakeParticipant("admin", Rights(post=True, edit=True, delete=True, pin=True))
ADMIN_NOPOST = FakeParticipant("admin", Rights())
CREATOR = FakeParticipant("creator")
MEMBER = FakeParticipant("member")


# ─── source access ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_missing_source_access():
    c = ChannelAuthClient()                     # nothing joined
    res = await check_source(c, SRC)
    assert not res.ok and "member" in res.detail

@pytest.mark.asyncio
async def test_source_member_ok():
    c = ChannelAuthClient().add_chat(SRC, broadcast=True, participant=MEMBER)
    res = await check_source(c, SRC)
    assert res.ok

@pytest.mark.asyncio
async def test_public_source_without_membership_warns():
    c = ChannelAuthClient().add_chat(SRC, broadcast=True, participant=None, readable=True)
    res = await check_source(c, SRC)
    assert res.ok and res.warnings and "NOT a member" in res.detail


# ─── target posting rights ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_missing_target_posting_permission():
    """Broadcast channel where the account is a plain member → cannot post."""
    c = ChannelAuthClient().add_chat(TGT, broadcast=True, participant=MEMBER)
    res = await check_target(c, TGT)
    assert not res.ok and "post" in res.detail.lower()

@pytest.mark.asyncio
async def test_admin_without_post_right_rejected():
    c = ChannelAuthClient().add_chat(TGT, broadcast=True, participant=ADMIN_NOPOST)
    res = await check_target(c, TGT)
    assert not res.ok and "Post Messages" in res.detail

@pytest.mark.asyncio
async def test_admin_with_post_right_ok():
    c = ChannelAuthClient().add_chat(TGT, broadcast=True, participant=ADMIN_POST)
    res = await check_target(c, TGT)
    assert res.ok and "post rights" in res.detail

@pytest.mark.asyncio
async def test_creator_can_post():
    c = ChannelAuthClient().add_chat(TGT, broadcast=True, participant=CREATOR)
    res = await check_target(c, TGT)
    assert res.ok

@pytest.mark.asyncio
async def test_group_member_can_post():
    c = ChannelAuthClient().add_chat(TGT, broadcast=False, participant=MEMBER)
    res = await check_target(c, TGT)
    assert res.ok


# ─── feature-specific sync rights ───────────────────────────────────────────

@pytest.mark.asyncio
async def test_revoked_pin_permission():
    c = ChannelAuthClient().add_chat(TGT, broadcast=True, participant=ADMIN_NOPOST)
    rights = await check_sync_rights(c, TGT, ("pin",))
    assert not rights["pin"].ok and "Pin Messages" in rights["pin"].detail

@pytest.mark.asyncio
async def test_revoked_delete_permission_for_admin():
    """An admin without delete_messages is informed; own-message deletions
    (the normal case for the account's copies) remain allowed."""
    c = ChannelAuthClient().add_chat(TGT, broadcast=True, participant=ADMIN_NOPOST)
    rights = await check_sync_rights(c, TGT, ("delete",))
    assert rights["delete"].ok

@pytest.mark.asyncio
async def test_full_admin_passes_all_sync_rights():
    c = ChannelAuthClient().add_chat(TGT, broadcast=True, participant=ADMIN_POST)
    rights = await check_sync_rights(c, TGT, ("edit", "delete", "pin", "reaction"))
    assert all(r.ok for r in rights.values())

@pytest.mark.asyncio
async def test_restored_permissions_pass_again():
    c = ChannelAuthClient().add_chat(TGT, broadcast=True, participant=ADMIN_NOPOST)
    assert not (await check_target(c, TGT)).ok
    c.membership[TGT] = ADMIN_POST               # permission restored
    assert (await check_target(c, TGT)).ok


# ─── the full route validation used by onboarding ───────────────────────────

@pytest.mark.asyncio
async def test_validate_route_channels_blocks_on_hard_failure(saas):
    c = ChannelAuthClient().add_chat(SRC, broadcast=True, participant=MEMBER) \
                            .add_chat(TGT, broadcast=True, participant=MEMBER)
    ok, lines = await validate_route_channels(c, saas.tenant_a, SRC, TGT,
                                              sync_features=("pin",))
    assert not ok
    assert any("Source" in l for l in lines) and any("Target" in l for l in lines)
    assert any("pin" in l for l in lines)
    # validation attempts are recorded for the tenant
    from saas import store
    checks = store.latest_channel_checks(saas.tenant_a)
    assert len(checks) >= 2

@pytest.mark.asyncio
async def test_validate_route_channels_ok(saas):
    c = ChannelAuthClient().add_chat(SRC, broadcast=True, participant=MEMBER) \
                            .add_chat(TGT, broadcast=True, participant=ADMIN_POST)
    ok, lines = await validate_route_channels(c, saas.tenant_a, SRC, TGT)
    assert ok and any("✓" in l for l in lines)
