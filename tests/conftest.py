"""
tests/conftest.py
─────────────────
Test harness: every test runs in an isolated working directory with either a
temporary SQLite database or a mocked MongoDB (mongomock), so the real
``data/userbot.db`` and any real MongoDB are never touched.
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# Run from a scratch directory so logs/ and data/ created at import time go there.
_SCRATCH = tempfile.mkdtemp(prefix="teleflow-tests-")
os.chdir(_SCRATCH)

# core/client.py builds TelegramClient objects at import time (never connected
# in tests); it refuses to start without credentials, so provide dummies.
os.environ.setdefault("API_ID", "12345")
os.environ.setdefault("API_HASH", "0" * 32)
os.environ.pop("MONGO_URI", None)
os.makedirs("data", exist_ok=True)
try:  # an in-memory session so core/client.py never opens a session file
    from telethon.sessions import StringSession
    os.environ["SESSION_STRING"] = StringSession().save()
except Exception:
    os.environ.setdefault("SESSION_STRING", "")

import pytest  # noqa: E402


def _fresh_globals(db):
    """Reset X10 in-memory state between tests."""
    from modules import loop_guard, stats, route_config
    from modules.media_replace import _cache
    loop_guard.clear()
    stats._buffer.clear()
    stats._runtime.clear()
    stats._buffered = 0
    route_config.cache.invalidate_route()
    _cache.clear()
    try:                                   # SaaS caches (auth contexts, breaker)
        from saas import auth as _saas_auth, health as _saas_health
        _saas_auth.invalidate()
        _saas_auth.clear_rate_limits()    # the limiter is process-global
        _saas_health.clear()
    except Exception:
        pass
    try:                                   # owner profile-id lookup cache
        from saas import dashboard_helpers as _dh
        _dh.clear_owner_profile_cache()
    except Exception:
        pass
    try:                                   # open wizards must never leak across tests
        import assistant.x10_conversation as _wiz, assistant.regex_conversation as _legacy_wiz
        _wiz.x10_state.clear()
        _legacy_wiz.conversations.clear()
    except Exception:
        pass
    return db


@pytest.fixture
def sqlite_db(tmp_path, monkeypatch):
    """Legacy + X10 schema on a temporary SQLite file."""
    import database.database as db
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr(db, "is_mongo_active", False)
    monkeypatch.setattr(db, "MONGO_URI", None)
    monkeypatch.setattr(db, "mongo_db", None)
    db._create_sqlite_schema()
    return _fresh_globals(db)


@pytest.fixture
def mongo_db(monkeypatch):
    """All collections in mongomock (same API surface as pymongo)."""
    import mongomock
    import database.database as db
    from database import extensions
    client = mongomock.MongoClient()
    mdb = client["teleflow_test"]
    monkeypatch.setattr(db, "mongo_client", client)
    monkeypatch.setattr(db, "mongo_db", mdb)
    monkeypatch.setattr(db, "is_mongo_active", True)
    extensions.ensure_mongo_indexes()
    return _fresh_globals(db)


@pytest.fixture(params=["sqlite", "mongo"])
def backend(request):
    """Run a test against BOTH backends; yields the module + backend name."""
    if request.param == "sqlite":
        return request.getfixturevalue("sqlite_db"), "sqlite"
    return request.getfixturevalue("mongo_db"), "mongo"


@pytest.fixture
def fake_client():
    from tests.fakes import FakeClient
    return FakeClient()


# ─── SaaS fixtures ─────────────────────────────────────────────────────────────

OWNER_TG = 1          # platform owner's Telegram id
USER_A = 1001         # customer A
USER_B = 1002         # customer B


def _make_saas_env(db, backend_name, tmp_path=None):
    """Bootstrap the SaaS layer over a fresh engine schema and register the
    platform owner + two customers. Registration alone grants NOTHING (every
    workspace starts on the Free plan, exactly like production); the owner
    then approves both through the subscription mechanism (renew_subscription),
    which is what the existing SaaS tests assume."""
    from saas import store, auth, subscriptions
    store.init_saas_schema()
    owner_tenant = store.bootstrap(owner_telegram_id=OWNER_TG, owner_name="Owner")
    auth.register_customer(USER_A, username="alice", first_name="Alice")
    auth.register_customer(USER_B, username="bob", first_name="Bob")
    tenant_a = [m["tenant_id"] for m in store.memberships_of_user(USER_A)][0]
    tenant_b = [m["tenant_id"] for m in store.memberships_of_user(USER_B)][0]
    for tid in (tenant_a, tenant_b):
        assert store.get_active_subscription(tid) is None          # Free plan
        subscriptions.renew_subscription(tid, days=30, actor_user_id=OWNER_TG)   # owner approves
    auth.invalidate()
    return type("SaasEnv", (), {
        "db": db, "backend": backend_name, "store": store, "auth": auth,
        "owner_tenant": owner_tenant, "tenant_a": tenant_a, "tenant_b": tenant_b,
        "owner_tg": OWNER_TG, "user_a": USER_A, "user_b": USER_B,
    })()


def register_pending(saas, telegram_id, username="newbie", first_name="Newbie"):
    """Register a customer WITHOUT owner approval (the state every new user is
    in). Returns (tenant_id, latest_subscription_row)."""
    saas.auth.register_customer(telegram_id, username=username, first_name=first_name)
    tid = [m["tenant_id"] for m in saas.store.memberships_of_user(telegram_id)][0]
    saas.auth.invalidate()
    return tid, saas.store.latest_subscription(tid)


@pytest.fixture
def saas_sqlite(tmp_path, monkeypatch):
    import database.database as db
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr(db, "is_mongo_active", False)
    monkeypatch.setattr(db, "MONGO_URI", None)
    monkeypatch.setattr(db, "mongo_db", None)
    db._create_sqlite_schema()
    return _make_saas_env(_fresh_globals(db), "sqlite", tmp_path)


@pytest.fixture
def saas_mongo(monkeypatch):
    import mongomock
    import database.database as db
    from database import extensions
    client = mongomock.MongoClient()
    mdb = client["teleflow_saas_test"]
    monkeypatch.setattr(db, "mongo_client", client)
    monkeypatch.setattr(db, "mongo_db", mdb)
    monkeypatch.setattr(db, "is_mongo_active", True)
    extensions.ensure_mongo_indexes()
    return _make_saas_env(_fresh_globals(db), "mongo")


@pytest.fixture(params=["sqlite", "mongo"])
def saas(request):
    """SaaS environment on BOTH backends."""
    if request.param == "sqlite":
        return request.getfixturevalue("saas_sqlite")
    return request.getfixturevalue("saas_mongo")

