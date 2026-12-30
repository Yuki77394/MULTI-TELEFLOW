"""
tests/test_startup_smoke.py
──────────────────────────
Simulates the bot.py startup sequence (database init, SaaS bootstrap, plugin
loading) with dummy credentials and no network — everything the process does
before it would connect to Telegram. Catches import cycles, missing schemas
and duplicate handler registration.
"""
import os
import sys
import tempfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def asyncio_run(coro):
    import asyncio
    return asyncio.get_event_loop().run_until_complete(coro)


@pytest.fixture
def scratch(tmp_path, monkeypatch):
    """Fresh working directory + dummy credentials, like conftest does for the
    engine tests."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("API_ID", "12345")
    monkeypatch.setenv("API_HASH", "0" * 32)
    monkeypatch.delenv("MONGO_URI", raising=False)
    os.makedirs("data", exist_ok=True)
    try:
        from telethon.sessions import StringSession
        monkeypatch.setenv("SESSION_STRING", StringSession().save())
    except Exception:
        monkeypatch.setenv("SESSION_STRING", "")
    return tmp_path


def test_full_startup_sequence(scratch, monkeypatch):
    """init_db → SaaS bootstrap → plugin loading, exactly like bot.py."""
    import database.database as db
    db.DB_PATH = str(scratch / "data" / "userbot.db")
    db.MONGO_URI = None
    db.is_mongo_active = False
    db.mongo_db = None
    db.init_db()

    from saas import store
    store.init_saas_schema()
    owner_tenant = store.bootstrap(owner_telegram_id=999)
    assert store.is_bootstrapped()
    assert store.owner_tenant_id() == owner_tenant
    assert store.get_user(999)["role"] == "owner"

    # plugin loading: every module registers without raising, exactly once
    from core.client import client, bot_client
    from loader import load_plugins, load_assistant_plugins

    class CountingClient:
        """Records registrations to prove no handler is added twice."""
        def __init__(self):
            self.counts = {}

        def on(self, event=None):
            def deco(fn):
                name = event.__name__ if isinstance(event, type) else type(event).__name__
                self.counts[name] = self.counts.get(name, 0) + 1
                return fn
            return deco

    fake_bot = CountingClient()
    monkeypatch.setattr("core.client.bot_client", fake_bot)
    load_plugins(client, fake_bot)
    load_assistant_plugins(fake_bot)

    # commands are registered on the assistant bot, feature modules on the userbot
    assert fake_bot.counts.get("NewMessage", 0) >= 10
    assert fake_bot.counts.get("CallbackQuery", 0) >= 4      # x10 + legacy + sa + own
    # the SaaS dashboards use ONE CallbackQuery handler each — no duplicates:
    # (x10_dashboard 1 + callbacks 1 + saas_dashboard 1 + owner_dashboard 1 + regex_conversation's menu:add)
    assert fake_bot.counts.get("CallbackQuery", 0) == 5

    # the subscription scanner runs one pass without error
    from workers import subscription_scanner
    expired = asyncio_run(subscription_scanner.scan_once())
    assert expired == 0


def test_saas_disabled_is_legacy(scratch, monkeypatch):
    """SAAS_ENABLED=false keeps the platform in legacy mode."""
    monkeypatch.setattr("config.SAAS_ENABLED", False)
    import database.database as db
    db.DB_PATH = str(scratch / "data" / "userbot.db")
    db.MONGO_URI = None
    db.is_mongo_active = False
    db.mongo_db = None
    db.init_db()
    from saas import store, auth
    assert not store.is_bootstrapped()

    class E:
        sender_id = 42
    ctx = asyncio_run(auth.resolve(E()))
    assert ctx.legacy and not ctx.authorized      # legacy auth: not owner/super user
